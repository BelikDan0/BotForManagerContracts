"""Prepare closing forms; signatures and completion require separate owner decisions."""
import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
import shutil
from uuid import uuid4

from sqlalchemy import select

from src.config import ENV_FILE
from src.integrations.closing_documents import (ClosingInputError, EVENTS, KINDS, build_closing_snapshot,
    closing_date, closing_lines, closing_periods, closing_signature, generate_closing_files, template_identity)
from src.integrations.document_workflow import file_hash
from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType,
    AgencyLegalEntity, ClosingCase, ClosingSubmission, Contract, ContractService, ContractStatus, DocumentArchiveJob,
    Obligation, Project, ServiceOffering, UserRole)
from src.services.access import visible_projects
from src.services.invoices import InvoiceService
from src.services.contract_completion import ContractCompletionMixin
from src.services.workspace import Screen

CLOSING_TYPES=(AccountingDocumentType.ACT,AccountingDocumentType.UPD)


class ClosingService(ContractCompletionMixin, InvoiceService):
    audit_prefix = "closing"
    def check_file_access(self,actor,document):
        if document.status==AccountingDocumentStatus.SIGNED and actor.role!=UserRole.OWNER:
            raise ClosingInputError('Подписанный закрывающий документ выдаёт собственник. Отдельный процесс разрешений пока не подключён.')

    def template(self,kind):
        value=getattr(self.settings,'act_template_path' if kind=='act' else 'upd_template_path',None)
        if not value:return None
        path=Path(value)
        return path if path.is_absolute() else ENV_FILE.parent/path

    @staticmethod
    def title(document):
        if document.document_type==AccountingDocumentType.UPD and (document.snapshot_json or {}).get('upd_status')!='2':
            return 'УПД'
        return KINDS[document.document_type.value]

    async def periods(self,session,contract):
        rows=list((await session.scalars(select(Obligation).where(Obligation.contract_id==contract.id)
            .order_by(Obligation.id).with_for_update())).all())
        return closing_periods(contract,rows)

    async def group(self,session,actor,contract_id,key):
        contract,project=await self.contract(session,actor,contract_id)
        if contract.status!=ContractStatus.SIGNED:
            raise ClosingInputError('Закрывающие документы формируются по подписанному договору.')
        await self.ensure_open(session,contract)
        group=next((g for g in await self.periods(session,contract) if g.key==key),None)
        if group is None:raise ClosingInputError('Расчётный период изменился или не найден. Откройте список заново.')
        return contract,project,group

    async def existing_period(self,session,contract_id,start):
        # Include legacy imports to avoid a second document for an already closed fact.
        return await session.scalar(select(AccountingDocument).where(AccountingDocument.contract_id==contract_id,
            AccountingDocument.document_type.in_(CLOSING_TYPES),AccountingDocument.period_start==start)
            .order_by(AccountingDocument.id).with_for_update())

    async def list(self,telegram_id,contract_id,*,private=True,page=0):
        if not isinstance(page,int) or not 0<=page<=10000:raise ClosingInputError('Некорректная страница.')
        async with self.tx(telegram_id,private,'closing_list') as (session,actor):
            contract,project=await self.contract(session,actor,contract_id)
            documents=list((await session.scalars(select(AccountingDocument).where(
                AccountingDocument.contract_id==contract.id,AccountingDocument.document_type.in_(CLOSING_TYPES))
                .order_by(AccountingDocument.id))).all())
            groups=await self.periods(session,contract)
            lines=[f'Акты и УПД · договор № {contract.contract_number}\n{project.legal_entity_name}',
                   'Создание подтверждает собственник после проверки выполненных услуг. Оплата и подписи — отдельные события.']
            buttons=[]
            for group in groups[page*self.PAGE_SIZE:(page+1)*self.PAGE_SIZE]:
                label=f'{group.start:%d.%m.%Y} — {group.end:%d.%m.%Y}'
                lines.append(f'{label} · стоимость услуг {group.amount:.2f} ₽')
                existing=next((d for d in documents if d.period_start==group.start),None)
                if existing:buttons.append((f'{self.title(existing)} № {existing.number or existing.id}'[:60],f'closing:view:{existing.id}'))
                elif actor.role==UserRole.OWNER and contract.status==ContractStatus.SIGNED:
                    buttons.append((f'Создать акт / УПД: {label}'[:60],f'closing:new:{contract.id}:{group.key}'))
            starts={g.start for g in groups}
            for document in [d for d in documents if d.period_start not in starts][:5]:
                buttons.append((f'Ранее зарегистрирован: {document.number or document.id}'[:60],f'closing:view:{document.id}'))
            if not groups:lines.append('Нет сохранённых расчётных периодов. Проверьте график договора.')
            if actor.role!=UserRole.OWNER:lines.append('Сотруднику доступны сформированные документы своего проекта; подготовку подтверждает собственник.')
            if page:buttons.append(('Назад',f'closing:list:{contract.id}:{page-1}'))
            if len(groups)>(page+1)*self.PAGE_SIZE:buttons.append(('Далее',f'closing:list:{contract.id}:{page+1}'))
            buttons.append(('Проверить завершение договора',f'closing:finish:{contract.id}'))
            buttons.append(('К договору',f'desk:contract:{contract.id}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def wizard_context(self,telegram_id,contract_id,key,*,private=True):
        async with self.tx(telegram_id,private,'closing_start',owner=True) as (session,actor):
            contract,_,group=await self.group(session,actor,contract_id,key)
            existing=await self.existing_period(session,contract.id,group.start)
            return {'contract_number':contract.contract_number,'start':group.start.isoformat(),'end':group.end.isoformat(),
                    'amount':str(group.amount),'existing':existing.id if existing else None}

    async def snapshot(self,session,contract,project,group,kind,event,document_date,tax):
        executor=await session.get(AgencyLegalEntity,contract.executor_legal_entity_id) if contract.executor_legal_entity_id else None
        services=(await session.execute(select(ContractService.amount,ServiceOffering.name).join(
            ServiceOffering,ServiceOffering.id==ContractService.service_offering_id).where(
            ContractService.contract_id==contract.id).order_by(ContractService.id))).all()
        template=self.template(kind)
        identity=await asyncio.to_thread(template_identity,template,kind)
        return build_closing_snapshot(contract=contract,customer=project,executor=executor,period=group,
            kind=kind,event=event,document_date=document_date,tax=tax,
            services=[{'amount':str(amount),'name':name} for amount,name in services],template=identity)

    def preview_screen(self,case):
        snapshot=case.snapshot_json
        return Screen('Проверьте закрывающий документ:\n\n'+'\n'.join(closing_lines(snapshot))+
            '\n\nПодтверждение ниже означает: весь указанный объём услуг выполнен, реквизиты и сумма проверены. '
            'Создадутся неподписанные Word/PDF; оплаты, долги и рабочий статус не изменятся.',(
            ('Объём выполнен — создать Word/PDF',f'closing:issue:{case.id}:{case.revision}'),
            ('Изменить данные',f'closing:new:{case.contract_id}:{case.scope_key}'),
            ('К закрывающим документам',f'closing:list:{case.contract_id}:0')))

    async def preview(self,telegram_id,contract_id,key,kind,event,document_date,tax,*,private=True):
        async with self.tx(telegram_id,private,'closing_preview',owner=True) as (session,actor):
            contract,project,group=await self.group(session,actor,contract_id,key)
            existing=await self.existing_period(session,contract.id,group.start)
            if existing:return Screen('За этот расчётный период уже зарегистрирован акт или УПД. Второй документ не создаётся.',(('Открыть документ',f'closing:view:{existing.id}'),))
            snapshot=await self.snapshot(session,contract,project,group,kind,event,document_date,tax)
            case=await session.scalar(select(ClosingCase).where(ClosingCase.contract_id==contract.id,ClosingCase.scope_key==key).with_for_update())
            if case is None:
                case=ClosingCase(contract_id=contract.id,scope_key=key,revision=1,snapshot_json=snapshot,created_by=actor.id)
                session.add(case);await session.flush()
            elif closing_signature(case.snapshot_json)!=closing_signature(snapshot):
                case.snapshot_json,case.revision=snapshot,case.revision+1
            return self.preview_screen(case)

    async def case_record(self,session,actor,key):
        contract_id=await session.scalar(select(ClosingCase.contract_id).join(Contract).join(Project).where(
            ClosingCase.id==key,Project.id.in_(visible_projects(actor).with_only_columns(Project.id))))
        if contract_id is None:raise ClosingInputError('Подготовка документа не найдена среди доступных вам данных.')
        contract,project=await self.contract(session,actor,contract_id)
        case=await session.get(ClosingCase,key,with_for_update=True)
        return case,contract,project

    async def issue(self,telegram_id,case_id,revision,*,private=True):
        directory=None
        try:
            async with self.tx(telegram_id,private,'closing_prepare',owner=True) as (session,actor):
                case,contract,project=await self.case_record(session,actor,case_id)
                if case.document_id:return case.document_id
                if case.revision!=revision:raise ClosingInputError('Подготовка изменена. Откройте новое подтверждение документа.')
                _,_,group=await self.group(session,actor,contract.id,case.scope_key)
                existing=await self.existing_period(session,contract.id,group.start)
                if existing:
                    case.document_id=existing.id
                    return existing.id
                old=case.snapshot_json
                current=await self.snapshot(session,contract,project,group,old['kind'],old['event'],old['document_date'],old['tax']['code'])
                if closing_signature(current)!=closing_signature(old):
                    raise ClosingInputError('Условия, реквизиты, график или шаблон изменились. Подготовьте документ заново.')
                kind=current['kind']
                document=AccountingDocument(contract_id=contract.id,document_type=AccountingDocumentType(kind),
                    period_start=group.start,amount=Decimal(current['amount']),status=AccountingDocumentStatus.PLANNED,
                    created_by=actor.id)
                session.add(document);await session.flush()
                prefix='АКТ' if kind=='act' else 'УПД'
                number=f'{prefix}-{date.fromisoformat(current["document_date"]).year}-{document.id:06d}'
                if await session.scalar(select(AccountingDocument.id).where(AccountingDocument.number==number)):
                    raise ClosingInputError('Номер документа уже используется. Требуется проверка нумерации.')
                snapshot={**current,'number':number,'confirmed_by':actor.id}
                directory=self.root/'closing'/uuid4().hex
                word,pdf=await asyncio.to_thread(generate_closing_files,snapshot,directory,template=self.template(kind),
                    libreoffice_path=getattr(self.settings,'libreoffice_path',None))
                if await asyncio.to_thread(template_identity,self.template(kind),kind)!=current['template_identity']:
                    raise ClosingInputError('Шаблон изменился во время формирования. Подготовьте документ заново.')
                word_hash,pdf_hash=await asyncio.to_thread(lambda:(file_hash(word),file_hash(pdf)))
                document.number,document.snapshot_json=number,snapshot
                document.file_docx_path,document.file_path=str(word),str(pdf)
                document.file_docx_sha256,document.file_pdf_sha256=word_hash,pdf_hash
                document.issued_at,document.status=date.fromisoformat(current['document_date']),AccountingDocumentStatus.PREPARED
                case.document_id=document.id
                for extension,path,checksum in [('docx',word,word_hash),('pdf',pdf,pdf_hash)]:
                    job_kind=f'closing_{extension}'
                    session.add(DocumentArchiveJob(job_key=f'closing:{document.id}:{job_kind}',contract_id=contract.id,
                        kind=job_kind,file_path=str(path),file_sha256=checksum,status='pending',attempts=0))
                self.audit(session,actor,'closing_work_confirmed',document.id,f'case={case.id};event={current["event"]};revision={case.revision}')
                key=document.id
            return key
        except Exception:
            if directory:
                try:
                    async with self.sessions() as session:
                        saved=await session.scalar(select(AccountingDocument.id).where(AccountingDocument.file_docx_path.in_(
                            (str(directory/'act.docx'),str(directory/'upd.docx')))))
                    if saved is None:await asyncio.to_thread(shutil.rmtree,directory,True)
                except Exception:pass  # Retain files after an ambiguous database commit.
            raise

    async def record(self,session,actor,document_id):
        contract_id=await session.scalar(select(AccountingDocument.contract_id).join(Contract).join(Project).where(
            AccountingDocument.id==document_id,AccountingDocument.document_type.in_(CLOSING_TYPES),
            Project.id.in_(visible_projects(actor).with_only_columns(Project.id))))
        if contract_id is None:raise ClosingInputError('Закрывающий документ не найден среди доступных вам данных.')
        contract,project=await self.contract(session,actor,contract_id)
        return await session.get(AccountingDocument,document_id,with_for_update=True),contract,project

    async def view(self,telegram_id,document_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_view') as (session,actor):
            document,contract,project=await self.record(session,actor,document_id)
            snapshot=document.snapshot_json or {}
            labels={'planned':'Запланирован','prepared':'Подготовлен, не подписан','issued':'Выдан','signed':'Подписан','cancelled':'Аннулирован'}
            lines=[f'{self.title(document)} № {document.number or document.id} · ID {document.id}',
                f'Дата документа: {snapshot.get("document_date") or document.issued_at or "не указана"} · Основание: {EVENTS.get(snapshot.get("event"), "не указано")}',
                f'{project.legal_entity_name}\nДоговор № {contract.contract_number}',f'Статус: {labels[document.status.value]}',
                f'Стоимость услуг: {document.amount:.2f} ₽\nРасчётный период: {document.period_start} — {snapshot.get("period_end","не указан")}',
                'Документ не отмечает оплату и не переводит проект в архив. Подписи сторон проверяются отдельно.']
            if snapshot.get('early_completion'):lines.append('Подтверждено досрочное выполнение всего объёма периода.')
            if snapshot.get('tax'):lines.append(snapshot['tax']['label'])
            if snapshot.get('template_identity','').startswith('builtin-upd'):lines.append('Использована демонстрационная форма УПД статуса 2. Не счёт-фактура и не ЭДО.')
            buttons=[]
            if actor.role==UserRole.OWNER:
                if document.status in (AccountingDocumentStatus.PREPARED,AccountingDocumentStatus.ISSUED):
                    buttons.append(('Загрузить подписанный акт / УПД',f'closing:upload:{document.id}'))
                submissions=list((await session.scalars(select(ClosingSubmission).where(
                    ClosingSubmission.document_id==document.id).order_by(ClosingSubmission.id.desc()).limit(10))).all())
                for submission in submissions:
                    buttons.append((f'Экземпляр № {submission.id}: '+{'pending':'проверить','accepted':'подтверждён','rejected':'отклонён'}[submission.status],
                        f'closing:signed:{submission.id}'))
            buttons.append(('Проверить завершение договора',f'closing:finish:{contract.id}'))
            if document.file_docx_path:buttons.append(('Получить Word',f'closing:file:{document.id}:docx'))
            if document.file_path:buttons.append(('Получить PDF',f'closing:file:{document.id}:pdf'))
            if not document.file_path:lines.append('Ранее зарегистрированная запись без локального файла; повторная генерация автоматически не выполняется.')
            jobs=list((await session.scalars(select(DocumentArchiveJob).where(DocumentArchiveJob.job_key.in_(
                (f'closing:{document.id}:closing_docx',f'closing:{document.id}:closing_pdf'))))).all())
            statuses={'pending':'В очереди','running':'Выгружается','retry':'Ожидает повтора','synced':'Сохранён','failed':'Ошибка'}
            for job in jobs:lines.append(f'Drive · {"Word" if job.kind=="closing_docx" else "PDF"}: {statuses[job.status]}'+(f' · {job.error_code}' if job.error_code else ''))
            if not getattr(self.settings,'google_drive_sync_enabled',True) or not getattr(self.settings,'google_drive_folder_id',''):
                lines.append('Выгрузка на Drive выключена или не настроена; файлы доступны локально.')
            if actor.role==UserRole.OWNER and any(j.status=='failed' for j in jobs):buttons.append(('Повторить выгрузку на Drive',f'closing:retry:{document.id}'))
            buttons.extend([('Обновить',f'closing:view:{document.id}'),('К закрывающим документам',f'closing:list:{contract.id}:0')])
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def retry(self,telegram_id,document_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_archive_retry',owner=True) as (session,actor):
            document,_,_=await self.record(session,actor,document_id)
            for job in (await session.scalars(select(DocumentArchiveJob).where(DocumentArchiveJob.job_key.in_(
                (f'closing:{document.id}:closing_docx',f'closing:{document.id}:closing_pdf')),
                DocumentArchiveJob.status=='failed').with_for_update())).all():
                job.status,job.attempts,job.error_code,job.next_attempt_at='pending',0,None,None
