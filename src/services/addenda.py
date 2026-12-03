"""Amend the operational contract only after an owner reviews a signed copy."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import logging
from pathlib import Path
import shutil
from uuid import uuid4
from types import SimpleNamespace

from sqlalchemy import func, or_, select

from src.integrations.addenda import (AddendumError, addendum_guide, addendum_lines, apply_changes,
    generate_addendum_files, numbered_clauses, parse_addendum, signature, stage_basis, validate_stage_date)
from src.integrations.bank_simulation import business_today
from src.integrations.document_workflow import checked_path, compare_document, extract_document_text, file_hash, signed_day
from src.integrations.reminders import balance_status
from src.integrations.invoices import InvoiceInputError
from src.integrations.contract_terms import ContractInputError
from src.models import (AccountingDocument, Addendum, AgencyLegalEntity, Contract, ContractCompletion,
    ContractService, ContractStatus, DocumentArchiveJob, InvoiceAndPayment, Obligation, ObligationStatus,
    PaymentAllocation, PaymentStatus, Project, RegistryContractStatus, ServiceOffering, UserRole)
from src.services.access import active_user_for_update, visible_projects
from src.services.audit import add_audit
from src.services.invoices import InvoiceService
from src.services.workspace import Screen

logger = logging.getLogger(__name__)
LABELS = {'preview':'Проверка анкеты','draft':'Подготовлено, не подписано','scheduled':'Подписано, ожидает даты',
          'applied':'Применено','blocked':'Применение остановлено: нужна сверка','cancelled':'Отменено'}


class AddendumService(InvoiceService):
    @asynccontextmanager
    async def tx(self, telegram_id, private, action, *, owner=False):
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                if not private or actor is None or actor.role not in (UserRole.OWNER, UserRole.PM, UserRole.SALES) or owner and actor.role != UserRole.OWNER:
                    raise AddendumError('Действие недоступно. Изменения подтверждает собственник в личном чате.')
                yield session, actor
                self.audit(session, actor, action)
        except Exception as error:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity='addenda',
                    target_id=None, action=action, reason='validation_or_access' if isinstance(error, (InvoiceInputError, ContractInputError)) else 'operation_failed',
                    result='denied' if isinstance(error, (InvoiceInputError, ContractInputError)) else 'failed')
            raise

    def audit(self, session, actor, action, target=None, reason='private_staff'):
        add_audit(session, actor=actor, actor_telegram_id=actor.telegram_id if actor else None,
                  target_entity='addenda', target_id=target, action=action, reason=reason, result='success')

    async def ensure_open(self, session, contract):
        if contract.status != ContractStatus.SIGNED or contract.registry_status == RegistryContractStatus.ARCHIVED or await session.get(ContractCompletion, contract.id):
            raise AddendumError('Допсоглашение доступно для подписанного, ещё не завершённого договора.')

    async def baseline(self, session, contract, project):
        def fields(obj, names):
            out = {}
            for key in names.split():
                value = getattr(obj, key)
                out[key] = value.isoformat() if isinstance(value, date) else str(value) if isinstance(value, Decimal) else value
            return out
        services = (await session.execute(select(ContractService, ServiceOffering.name).join(ServiceOffering).where(
            ContractService.contract_id == contract.id).order_by(ContractService.id).with_for_update(of=ContractService))).all()
        stages = (await session.scalars(select(Obligation).where(Obligation.contract_id == contract.id)
            .order_by(Obligation.id).with_for_update())).all()
        return {'contract':fields(contract, 'total_amount subject start_date end_date executor_legal_entity_id'),
            'customer':fields(project, 'legal_entity_name inn kpp ogrn address signer_name signer_position signer_basis bank_details'),
            'revision':(contract.terms_json or {}).get('applied_addendum_id'),
            'services':{str(s.id):fields(s, 'amount currency scope_json') | {'name':name} for s,name in services},
            'stages':{str(s.id):fields(s, 'stage_name due_date amount_due period_start period_end currency due_event due_offset_days due_day_type') for s in stages}}

    async def executor(self, session, key):
        row = await session.get(AgencyLegalEntity, key, with_for_update=True, populate_existing=True) if key else None
        if not row:
            raise AddendumError('Проверьте юридическое лицо исполнителя и его внутренний ID.')
        return {k:getattr(row,k) for k in ('id','name','inn','kpp','ogrn','address','signer_name','signer_position','signer_basis','bank_details')}

    async def validate(self, session, contract, project, changes, before):
        await self.ensure_open(session, contract)
        if contract.currency != 'RUB':
            raise AddendumError('Сейчас допсоглашения поддерживают только RUB.')
        if changes['document_date'] < (contract.agreement_date or contract.start_date or date.min).isoformat():
            raise AddendumError('Дата допсоглашения не может быть раньше договора.')
        # Explicit clause edits are the authoritative human-reviewed text, not LLM output.
        after = apply_changes(before, changes)
        end = after['contract'].get('end_date')
        if end and (any(s.get('period_end') and s['period_end'] > end for s in after['stages'].values())
                    or any(s['period_end'] > end for s in changes['new_stages'])):
            raise AddendumError('Расчётные периоды выходят за окончание договора. Явно укажите новый срок.')
        if 'end_date' in changes['contract'] and changes['contract']['end_date'] != before['contract'].get('end_date'):
            if any(not s.get('period_start') or not s.get('period_end') for s in before['stages'].values()):
                raise AddendumError('Сначала сверьте явные расчётные периоды старого графика. Изменение срока не должно менять их автоматически.')
        if changes['stages'] or changes['new_stages'] or 'end_date' in changes['contract']:
            from src.integrations.closing_documents import closing_periods, ClosingInputError
            def day(value):
                return date.fromisoformat(value) if value else None
            trial = SimpleNamespace(currency=contract.currency,start_date=day(after['contract'].get('start_date')),
                end_date=day(after['contract'].get('end_date')))
            rows = [SimpleNamespace(id=int(key),amount_due=Decimal(s['amount_due']),currency=contract.currency,
                period_start=day(s.get('period_start')),period_end=day(s.get('period_end')))
                for key,s in after['stages'].items()]
            rows += [SimpleNamespace(id=-index-1,amount_due=Decimal(s['amount_due']),currency=contract.currency,
                period_start=day(s['period_start']),period_end=day(s['period_end'])) for index,s in enumerate(changes['new_stages'])]
            try:
                closing_periods(trial,rows)
            except ClosingInputError as error:
                raise AddendumError(str(error)) from None
        if changes['services'] or changes['stages'] or changes['new_stages'] or 'total_amount' in changes['contract']:
            # Issued closing documents lock the period's accounting basis.
            closed = (await session.scalars(select(AccountingDocument).where(AccountingDocument.contract_id == contract.id,
                AccountingDocument.document_type.in_(('act','upd'))))).all()
            for key in changes['stages']:
                stage = await session.get(Obligation, int(key), with_for_update=True)
                if (not stage or stage.contract_id != contract.id or stage.amount_paid != 0
                    or await session.scalar(select(AccountingDocument.id).where(AccountingDocument.obligation_id == stage.id).limit(1))
                    or await session.scalar(select(InvoiceAndPayment.id).where(InvoiceAndPayment.obligation_id == stage.id).limit(1))
                    or await session.scalar(select(PaymentAllocation.id).where(PaymentAllocation.obligation_id == stage.id).limit(1))
                    or any(d.period_start == (stage.period_start or contract.start_date) for d in closed)):
                    raise AddendumError('Нельзя менять оплаченный, выставленный, закрытый или прошлый этап. Создайте отдельный новый этап и проведите сверку.')
                validate_stage_date(before['stages'][key], changes['effective_date'])
            if any(d.period_start == date.fromisoformat(s['period_start']) for d in closed for s in changes['new_stages']):
                raise AddendumError('Нельзя добавлять начисление в уже закрытый период.')
            # Price changes must describe the complete resulting billing amount for a one-time contract.
            if (contract.terms_json or {}).get('billing_type') == 'one_time':
                total = sum(Decimal(s['amount_due']) for s in after['stages'].values()) + sum(Decimal(s['amount_due']) for s in changes['new_stages'])
                if total != Decimal(after['contract']['total_amount']):
                    raise AddendumError('Для разового договора сумма всего графика должна совпадать со стоимостью договора.')
        if changes['customer'] or changes['bank']:
            # Project requisites are shared; refuse an implicit change to other signed contracts.
            other = await session.scalar(select(Contract.id).where(Contract.project_id == project.id,
                Contract.id != contract.id, Contract.status == ContractStatus.SIGNED,
                Contract.registry_status != RegistryContractStatus.ARCHIVED).limit(1))
            if other:
                raise AddendumError('У юрлица есть другие действующие договоры. Изменение общих реквизитов требует отдельной сверки всех договоров.')
        last = await session.scalar(select(func.max(Addendum.effective_date)).where(
            Addendum.contract_id == contract.id, Addendum.status == 'applied'))
        if last and date.fromisoformat(changes['effective_date']) < last:
            raise AddendumError('Дата не может предшествовать уже применённому допсоглашению.')
        return after

    async def context(self, telegram_id, contract_id, *, private=True):
        async with self.tx(telegram_id, private, 'addendum_start', owner=True) as (session, actor):
            contract, project = await self.contract(session, actor, contract_id)
            await self.ensure_open(session, contract)
            before = await self.baseline(session, contract, project)
            lines = addendum_guide(before, business_today())
            executors = (await session.scalars(select(AgencyLegalEntity).order_by(AgencyLegalEntity.id).limit(30))).all()
            lines += [f'Юрлицо исполнителя ID {e.id}: {e.name}' for e in executors]
            return Screen('\n\n'.join(lines), (('Отмена', f'add:list:{contract.id}'),))

    async def preview(self, telegram_id, contract_id, text, request_key, *, private=True):
        async with self.tx(telegram_id, private, 'addendum_preview', owner=True) as (session, actor):
            contract, project = await self.contract(session, actor, contract_id)
            if not isinstance(request_key,str) or len(request_key) != 32 or any(c not in '0123456789abcdef' for c in request_key):
                raise AddendumError('Начните создание допсоглашения заново.')
            existing = await session.scalar(select(Addendum).where(Addendum.contract_id == contract.id, Addendum.request_key == request_key))
            if existing:
                return existing.id
            changes = parse_addendum(text)
            await self.ensure_open(session, contract)
            # Validate exact references against the original plus already applied edits.
            from src.integrations.addenda import effective_clause_sources
            reference_path = checked_path(self.root, contract.file_docx_path or contract.file_pdf_path or '')
            source_text = await asyncio.to_thread(extract_document_text, reference_path)
            previous = (await session.scalars(select(Addendum).where(Addendum.contract_id == contract.id,
                Addendum.status == 'applied').order_by(Addendum.sequence))).all()
            clauses = effective_clause_sources(source_text, [a.snapshot_json for a in previous])
            if any(ref not in clauses for ref in changes['clauses']):
                raise AddendumError('Номер изменяемого пункта не найден однозначно в действующем тексте. Проверьте пункт и исходный файл.')
            before = await self.baseline(session, contract, project)
            after = await self.validate(session, contract, project, changes, before)
            pending = await session.scalar(select(Addendum.id).where(Addendum.contract_id == contract.id,
                Addendum.status.in_(('preview','draft','scheduled','blocked'))).limit(1))
            if pending:
                raise AddendumError('У договора уже есть незавершённое допсоглашение. Примените или отмените его перед следующим.')
            sequence = (await session.scalar(select(func.max(Addendum.sequence)).where(Addendum.contract_id == contract.id)) or 0)+1
            snapshot = {'schema':1, 'contract_id':contract.id, 'contract_number':contract.contract_number,
                'reference_path':str(reference_path),'reference_sha256':await asyncio.to_thread(file_hash,reference_path),
                'base_version':contract.version, 'agreement_date':str(contract.agreement_date or contract.start_date or ''),
                'currency':contract.currency, 'changes':changes, 'before':before, 'after':after,
                'executor':await self.executor(session, contract.executor_legal_entity_id),
                'new_executor':await self.executor(session, after['contract']['executor_legal_entity_id']),
                'number':f'ДС-{contract.id}-{sequence}'}
            row = Addendum(contract_id=contract.id, sequence=sequence, request_key=request_key, status='preview',
                effective_date=date.fromisoformat(changes['effective_date']), snapshot_json=snapshot,
                baseline_signature=signature(before), created_by=actor.id)
            session.add(row); await session.flush()
            self.audit(session, actor, 'addendum_preview_saved', row.id, 'explicit_changes')
            return row.id

    async def record(self, session, actor, key):
        contract_id = await session.scalar(select(Addendum.contract_id).join(Contract).join(Project).where(
            Addendum.id == key, Project.id.in_(visible_projects(actor).with_only_columns(Project.id))))
        if contract_id is None:
            raise AddendumError('Допсоглашение не найдено среди доступных вам данных.')
        contract, project = await self.contract(session, actor, contract_id)
        row = await session.get(Addendum, key, with_for_update=True)
        return row, contract, project

    async def fresh(self, session, row, contract, project):
        reference = checked_path(self.root,row.snapshot_json['reference_path'])
        if await asyncio.to_thread(file_hash,reference) != row.snapshot_json['reference_sha256']:
            raise AddendumError('Исходный текст договора изменился. Применение остановлено до сверки.')
        before = await self.baseline(session, contract, project)
        if signature(before) != row.baseline_signature:
            raise AddendumError('Условия, реквизиты или график изменились после просмотра. Отмените эту анкету и подготовьте новую.')
        if (await self.executor(session, before['contract']['executor_legal_entity_id']) != row.snapshot_json['executor'] or
            await self.executor(session, row.snapshot_json['after']['contract']['executor_legal_entity_id']) != row.snapshot_json['new_executor']):
            raise AddendumError('Реквизиты исполнителя изменились. Подготовьте допсоглашение заново.')
        await self.validate(session, contract, project, row.snapshot_json['changes'], before)

    async def issue(self, telegram_id, key, token, *, private=True):
        directory = None
        try:
            async with self.tx(telegram_id, private, 'addendum_issue', owner=True) as (session, actor):
                row, contract, project = await self.record(session, actor, key)
                if token != signature(row.snapshot_json):
                    raise AddendumError('Подтверждение устарело. Откройте допсоглашение заново.')
                if row.status in ('draft','scheduled','applied'):
                    return row.id
                if row.status != 'preview':
                    raise AddendumError('Создание файла недоступно в текущем состоянии.')
                await self.fresh(session, row, contract, project)
                directory = self.root/'addenda'/uuid4().hex
                word,pdf = await asyncio.to_thread(generate_addendum_files, row.snapshot_json, directory,
                    libreoffice_path=getattr(self.settings,'libreoffice_path',None))
                row.file_docx_path, row.file_pdf_path = str(word), str(pdf)
                row.file_docx_sha256, row.file_pdf_sha256 = await asyncio.to_thread(lambda:(file_hash(word),file_hash(pdf)))
                row.status = 'draft'
                for kind,path,digest in [('addendum_docx',word,row.file_docx_sha256),('addendum_pdf',pdf,row.file_pdf_sha256)]:
                    session.add(DocumentArchiveJob(job_key=f'addendum:{row.id}:{kind}', contract_id=contract.id,
                        kind=kind,file_path=str(path),file_sha256=digest,status='pending',attempts=0))
                self.audit(session,actor,'addendum_files_confirmed',row.id,'owner_confirmed')
                return row.id
        except Exception:
            if directory:
                try:
                    async with self.sessions() as session:
                        saved = await session.scalar(select(Addendum.id).where(Addendum.file_docx_path == str(directory/'addendum.docx')))
                    if saved is None:
                        await asyncio.to_thread(shutil.rmtree,directory,True)
                except Exception:
                    pass
            raise

    async def list(self, telegram_id, contract_id, *, private=True, page=0):
        if type(page) is not int or not 0 <= page <= 10000:
            raise AddendumError('Некорректная страница.')
        async with self.tx(telegram_id,private,'addenda_list') as (session,actor):
            contract,_ = await self.contract(session,actor,contract_id)
            rows = (await session.scalars(select(Addendum).where(Addendum.contract_id == contract.id)
                .order_by(Addendum.sequence.desc()).offset(page*8).limit(9))).all()
            lines = [f'Допсоглашения · договор № {contract.contract_number}',
                'Условия меняются после проверки подписанного экземпляра собственником, с указанной даты. История сохраняется.']
            buttons = [(f'{r.snapshot_json["number"]} · {LABELS[r.status]}',f'add:view:{r.id}') for r in rows[:8]]
            if not rows:
                lines.append('Допсоглашений пока нет.')
            if actor.role == UserRole.OWNER:
                buttons.append(('Создать допсоглашение',f'add:new:{contract.id}'))
            if page:
                buttons.append(('Назад',f'add:list:{contract.id}:{page-1}'))
            if len(rows)>8:
                buttons.append(('Далее',f'add:list:{contract.id}:{page+1}'))
            buttons.append(('К договору',f'desk:contract:{contract.id}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def view(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_view') as (session,actor):
            row,contract,_ = await self.record(session,actor,key)
            lines = [LABELS[row.status], *addendum_lines(row.snapshot_json)]
            c,before = row.snapshot_json['changes'],row.snapshot_json['before']
            for field,value in c['contract'].items():
                label = {'total_amount':'Стоимость','subject':'Предмет','end_date':'Окончание','executor_legal_entity_id':'ID исполнителя'}[field]
                lines.append(f'{label}: было {before["contract"].get(field)} → станет {value}')
            for stage,value in c['stages'].items():
                old = before['stages'][stage]
                lines.append(f'Этап {stage}: было {stage_basis(old)}, {old["amount_due"]} ₽ → станет {value["due_date"]}, {value["amount_due"]} ₽')
                if old.get('due_event'):
                    lines.append('Привязка этого этапа к событию будет снята: сроком оплаты станет указанная календарная дата.')
            jobs = (await session.scalars(select(DocumentArchiveJob).where(
                DocumentArchiveJob.job_key.like(f'addendum:{row.id}:%')).order_by(DocumentArchiveJob.id))).all()
            archive_labels = {'pending':'в очереди','running':'выгружается','retry':'ожидает повтора','synced':'сохранён','failed':'ошибка'}
            lines += [f'Drive · {job.kind}: {archive_labels[job.status]}' for job in jobs]
            if row.error_code:
                lines.append('Автоматическое применение остановлено: изменились исходные данные. Нужна проверка собственником.')
            buttons = []
            if actor.role == UserRole.OWNER:
                if row.status == 'preview':
                    buttons.append(('Подтвердить условия и создать Word/PDF',f'add:issue:{row.id}:{signature(row.snapshot_json)}'))
                if row.status == 'draft':
                    buttons.append(('Загрузить подписанный экземпляр',f'add:upload:{row.id}'))
                if row.signed_path:
                    buttons.append(('Проверить подписанный экземпляр',f'add:review:{row.id}'))
                if row.status in ('preview','draft','scheduled','blocked'):
                    buttons.append(('Отменить допсоглашение',f'add:cancelask:{row.id}'))
            if row.file_docx_path:
                buttons.append(('Word без подписей',f'add:file:{row.id}:docx'))
            if row.file_pdf_path:
                buttons.append(('PDF без подписей',f'add:file:{row.id}:pdf'))
            if actor.role == UserRole.OWNER and any(job.status == 'failed' for job in jobs):
                buttons.append(('Повторить выгрузку на Drive',f'add:retry:{row.id}'))
            buttons.append(('Обновить',f'add:view:{row.id}'))
            buttons.append(('Все допсоглашения',f'add:list:{contract.id}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def file(self, telegram_id, key, extension, *, private=True):
        if extension not in ('docx','pdf','signed'):
            raise AddendumError('Недопустимый формат.')
        async with self.tx(telegram_id,private,'addendum_download',owner=extension=='signed') as (session,actor):
            row,_,_ = await self.record(session,actor,key)
            stored = getattr(row, 'signed_path' if extension=='signed' else f'file_{extension}_path')
            digest = getattr(row, 'signed_sha256' if extension=='signed' else f'file_{extension}_sha256')
            if not stored or not digest:
                raise AddendumError('Файл не зарегистрирован.')
            path = checked_path(self.root,stored)
            def read():
                data = path.read_bytes()
                if sha256(data).hexdigest() != digest:
                    raise AddendumError('Контрольная сумма файла изменилась. Выдача заблокирована.')
                return data,path.suffix
            return await asyncio.to_thread(read)

    async def upload_context(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_upload_start',owner=True) as (session,actor):
            row,contract,_ = await self.record(session,actor,key)
            await self.ensure_open(session,contract)
            if row.status != 'draft':
                raise AddendumError('Загрузка доступна только для подготовленного допсоглашения.')
            return row.snapshot_json['number']

    async def upload(self, telegram_id, key, content, suffix, day, *, private=True):
        path = None
        try:
            async with self.tx(telegram_id,private,'addendum_signed_upload',owner=True) as (session,actor):
                row,contract,project = await self.record(session,actor,key)
                if row.status != 'draft':
                    raise AddendumError('Экземпляр уже принят или допсоглашение отменено.')
                await self.fresh(session,row,contract,project)
                signing = signed_day(day)
                if signing < date.fromisoformat(row.snapshot_json['changes']['document_date']):
                    raise AddendumError('Дата подписания не может быть раньше даты документа.')
                if suffix not in ('.pdf','.docx') or not 0<len(content)<=10*1024*1024:
                    raise AddendumError('Пришлите PDF или DOCX до 10 МБ.')
                if row.signed_path:
                    if row.signed_sha256 == sha256(content).hexdigest() and row.signed_date == signing:
                        return
                    raise AddendumError('Экземпляр уже загружен. Для другого файла отмените эту анкету и создайте новую.')
                directory = self.root/'addenda_signed'/str(row.id)
                await asyncio.to_thread(directory.mkdir,parents=True,exist_ok=True)
                path = directory/(uuid4().hex+suffix)
                await asyncio.to_thread(path.write_bytes,content)
                uploaded = await asyncio.to_thread(extract_document_text,path)
                reference = checked_path(self.root,row.file_docx_path)
                if await asyncio.to_thread(file_hash,reference) != row.file_docx_sha256:
                    raise AddendumError('Исходный файл изменён. Регистрация остановлена.')
                reference_text = await asyncio.to_thread(extract_document_text,reference)
                checks = await asyncio.to_thread(compare_document,uploaded,reference_text,
                    number=row.snapshot_json['number'],customer_inn=project.inn,
                    executor_inn=row.snapshot_json['executor']['inn'],amount=Decimal(row.snapshot_json['after']['contract']['total_amount']))
                if sha256(content).hexdigest() in (row.file_docx_sha256,row.file_pdf_sha256):
                    checks['warnings'].append('Файл совпадает с неподписанным оригиналом. Проверьте подписи вручную.')
                row.signed_path,row.signed_sha256,row.signed_date = str(path),sha256(content).hexdigest(),signing
                row.checks_json = checks
                self.audit(session,actor,'addendum_signed_uploaded',row.id,'owner_file_pending_review')
        except Exception:
            if path:
                try:
                    async with self.sessions() as session:
                        saved = await session.scalar(select(Addendum.id).where(Addendum.signed_path == str(path)))
                    if not saved:
                        await asyncio.to_thread(path.unlink,missing_ok=True)
                except Exception:
                    pass
            raise

    async def review(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_review',owner=True) as (session,actor):
            row,_,_ = await self.record(session,actor,key)
            if not row.signed_path:
                raise AddendumError('Сначала загрузите подписанный экземпляр.')
            checks = row.checks_json or {}
            lines = ['Проверьте файл, подписи обеих сторон и каждое изменение условий вручную.',
                'Автоматическая сверка не устанавливает подлинность подписей.',
                f'Дата подписания: {row.signed_date}. Вступление: {row.effective_date}.']
            lines += [str(x) for x in checks.get('warnings',[])][:10]
            lines.append('Результат сверки: '+str(checks.get('summary') or checks.get('similarity') or 'сравнение сохранено'))
            buttons = [('Получить загруженный экземпляр',f'add:file:{row.id}:signed')]
            if row.status == 'draft':
                token = signature({'snapshot':row.snapshot_json,'signed':row.signed_sha256,'date':str(row.signed_date)})
                buttons.append(('Подписи и условия проверены — принять',f'add:accept:{row.id}:{token}'))
            buttons.append(('К допсоглашению',f'add:view:{row.id}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def accept(self, telegram_id, key, token, *, private=True):
        async with self.tx(telegram_id,private,'addendum_accept',owner=True) as (session,actor):
            row,contract,project = await self.record(session,actor,key)
            expected = signature({'snapshot':row.snapshot_json,'signed':row.signed_sha256,'date':str(row.signed_date)})
            if token != expected or not row.signed_path:
                raise AddendumError('Подтверждение устарело. Проверьте загруженный экземпляр заново.')
            if row.status in ('scheduled','applied'):
                return
            if row.status != 'draft':
                raise AddendumError('Экземпляр недоступен для подтверждения.')
            await self.fresh(session,row,contract,project)
            path = checked_path(self.root,row.signed_path)
            if await asyncio.to_thread(file_hash,path) != row.signed_sha256:
                raise AddendumError('Подписанный файл изменён. Подтверждение заблокировано.')
            row.approved_by,row.approved_at,row.status = actor.id,datetime.now(timezone.utc),'scheduled'
            session.add(DocumentArchiveJob(job_key=f'addendum:{row.id}:signed',contract_id=contract.id,
                kind='addendum_signed',file_path=str(path),file_sha256=row.signed_sha256,status='pending',attempts=0))
            self.audit(session,actor,'addendum_signature_confirmed',row.id,'owner_manual_review')
            if row.effective_date <= business_today():
                await self.apply(session,row,contract,project)

    async def apply(self, session, row, contract, project):
        await self.fresh(session,row,contract,project)
        path = checked_path(self.root,row.signed_path)
        if await asyncio.to_thread(file_hash,path) != row.signed_sha256:
            raise AddendumError('Подписанный файл изменён. Применение остановлено.')
        changes = row.snapshot_json['changes']
        for key,value in changes['contract'].items():
            setattr(contract,key,Decimal(value) if key=='total_amount' else date.fromisoformat(value) if key=='end_date' else value)
        for key,value in changes['customer'].items():
            setattr(project,key,value)
        if changes['bank']:
            project.bank_details = {**(project.bank_details or {}),**changes['bank']}
        for key,value in changes['services'].items():
            service = await session.get(ContractService,int(key),with_for_update=True)
            service.amount = Decimal(value)
            # Recurring prices are explicit once changed; preserve the original in the frozen snapshot.
            if (service.scope_json or {}).get('recurring_amount'):
                service.scope_json = {**service.scope_json,'recurring_amount':value}
        for key,value in changes['stages'].items():
            stage = await session.get(Obligation,int(key),with_for_update=True)
            stage.due_date,stage.amount_due = date.fromisoformat(value['due_date']),Decimal(value['amount_due'])
            stage.due_event,stage.due_offset_days,stage.due_day_type = None,None,None
        for index,data in enumerate(changes['new_stages']):
            session.add(Obligation(contract_id=contract.id,source_key=f'addendum:{row.id}:{index}',
                stage_name=data['stage_name'],due_date=date.fromisoformat(data['due_date']),amount_due=Decimal(data['amount_due']),
                amount_paid=0,currency=contract.currency,period_start=date.fromisoformat(data['period_start']),
                period_end=date.fromisoformat(data['period_end']),status=ObligationStatus.PENDING))
        contract.terms_json = {**(contract.terms_json or {}),'applied_addendum_id':row.id}
        await session.flush()
        obligations = (await session.scalars(select(Obligation).join(Contract).where(Contract.project_id==project.id,
            Contract.status==ContractStatus.SIGNED).with_for_update(of=Obligation))).all()
        today = business_today()
        project.payment_status = PaymentStatus(balance_status(obligations,today))
        for o in obligations:
            o.status = (ObligationStatus.PAID if o.amount_paid>=o.amount_due else ObligationStatus.OVERDUE
                if o.due_date and o.due_date<today else ObligationStatus.PARTIAL if o.amount_paid else ObligationStatus.PENDING)
        row.status,row.applied_at,row.error_code = 'applied',datetime.now(timezone.utc),None
        self.audit(session,None,'addendum_applied',row.id,f'approved_by={row.approved_by};effective={row.effective_date}')

    async def cancel_preview(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_cancel_preview',owner=True) as (session,actor):
            row,_,_ = await self.record(session,actor,key)
            if row.status == 'applied':
                raise AddendumError('Действующее соглашение меняется следующим допсоглашением.')
            return Screen('Отменить это допсоглашение? Применённые изменения отменяются новым соглашением.',(
                ('Да, отменить',f'add:cancel:{key}'),('Вернуться',f'add:view:{key}')))

    async def retry(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_archive_retry',owner=True) as (session,actor):
            row,_,_ = await self.record(session,actor,key)
            jobs = (await session.scalars(select(DocumentArchiveJob).where(
                DocumentArchiveJob.job_key.like(f'addendum:{row.id}:%'),DocumentArchiveJob.status=='failed')
                .with_for_update())).all()
            for job in jobs:
                job.status,job.attempts,job.error_code,job.next_attempt_at = 'pending',0,None,None
            self.audit(session,actor,'addendum_archive_retry_requested',row.id,'owner_request')

    async def cancel(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'addendum_cancel',owner=True) as (session,actor):
            row,_,_ = await self.record(session,actor,key)
            if row.status == 'applied':
                raise AddendumError('Действующее допсоглашение не отменяется переключателем. Подготовьте следующее изменение.')
            row.status = 'cancelled'
            self.audit(session,actor,'addendum_cancelled',row.id,'owner_confirmed')

    async def activate_due(self):
        # IDs only; every amendment is re-read and locked with its project in its own transaction.
        async with self.sessions() as session:
            keys = list((await session.scalars(select(Addendum.id).where(Addendum.status=='scheduled',
                Addendum.effective_date<=business_today()).order_by(Addendum.id).limit(100))).all())
        for key in keys:
            try:
                async with self.sessions.begin() as session:
                    identity = (await session.execute(select(Addendum.contract_id,Contract.project_id).join(Contract).where(Addendum.id==key))).one()
                    project = await session.get(Project,identity.project_id,with_for_update=True)
                    contract = await session.get(Contract,identity.contract_id,with_for_update=True)
                    row = await session.get(Addendum,key,with_for_update=True)
                    if row.status!='scheduled' or row.effective_date>business_today():
                        continue
                    try:
                        await self.apply(session,row,contract,project)
                    except AddendumError:
                        row.status,row.error_code = 'blocked','baseline_or_accounting_changed'
                        add_audit(session,actor=None,actor_telegram_id=None,target_entity='addenda',target_id=row.id,
                            action='addendum_activation_blocked',reason=row.error_code,result='blocked')
            except Exception as error:
                logger.error('Addendum activation id=%s error=%s',key,type(error).__name__)
                try:
                    async with self.sessions.begin() as session:
                        add_audit(session,actor=None,actor_telegram_id=None,target_entity='addenda',target_id=key,
                            action='addendum_activation_failed',reason='operation_failed;retry_next_tick',result='failed')
                except Exception:
                    logger.error('Addendum failure audit unavailable id=%s',key)
