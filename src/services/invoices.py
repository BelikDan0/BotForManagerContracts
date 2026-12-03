"""Owner-approved invoice issuance; staff can receive scoped, unchanged files."""
import asyncio
import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
import shutil
from uuid import uuid4

from sqlalchemy import select

from src.integrations.bank_simulation import Receipt, business_today
from src.integrations.document_workflow import checked_path, file_hash
from src.integrations.invoices import (
    InvoiceInputError, build_invoice_snapshot, generate_invoice_files, invoice_lines,
    payment_purpose, snapshot_signature, tax_values,
)
from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType,
    AgencyLegalEntity, Contract, ContractStatus, DemoBankOperation, DocumentArchiveJob, Obligation,
    Project, UserRole)
from src.services.access import active_user_for_update, visible_projects
from src.services.audit import add_audit
from src.services.workspace import Screen


logger = logging.getLogger(__name__)


class InvoiceService:
    PAGE_SIZE = 8
    audit_prefix = "invoice"

    def __init__(self, sessions, settings, root):
        self.sessions, self.settings, self.root = sessions, settings, Path(root).resolve()

    @asynccontextmanager
    async def tx(self, telegram_id, private, action, *, owner=False):
        try:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                if not private or actor is None or actor.role not in (UserRole.OWNER, UserRole.PM, UserRole.SALES) or (owner and actor.role != UserRole.OWNER):
                    raise InvoiceInputError('Действие недоступно. Формирование документов подтверждает собственник; просмотр — в личном чате сотрудника.')
                yield session, actor
                self.audit(session, actor, action)
        except Exception as error:
            async with self.sessions.begin() as session:
                actor = await active_user_for_update(session, telegram_id)
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity='accounting_documents',
                    target_id=None, action=action, reason='validation_or_access' if isinstance(error, InvoiceInputError) else 'operation_failed',
                    result='denied' if isinstance(error, InvoiceInputError) else 'failed')
            raise

    def audit(self, session, actor, action, target=None, reason='private_staff'):
        add_audit(session, actor=actor, actor_telegram_id=actor.telegram_id, target_entity='accounting_documents',
                  target_id=target, action=action, reason=reason, result='success')

    async def contract(self, session, actor, contract_id):
        row = (await session.execute(select(Contract, Project).select_from(Contract).join(Project).where(
            Contract.id == contract_id, Project.id.in_(visible_projects(actor).with_only_columns(Project.id))
        ).with_for_update(of=(Project, Contract)))).first()
        if row is None:
            raise InvoiceInputError('Договор не найден среди доступных вам данных.')
        return row

    async def stage(self, session, actor, obligation_id):
        contract_id = await session.scalar(select(Obligation.contract_id).join(Contract).join(Project).where(
            Obligation.id == obligation_id, Project.id.in_(visible_projects(actor).with_only_columns(Project.id))))
        if contract_id is None:
            raise InvoiceInputError('Этап не найден среди доступных вам данных.')
        contract, project = await self.contract(session, actor, contract_id)
        stage = await session.get(Obligation, obligation_id, with_for_update=True)
        return contract, project, stage

    async def existing(self, session, obligation_id):
        return await session.scalar(select(AccountingDocument).where(
            AccountingDocument.obligation_id == obligation_id,
            AccountingDocument.document_type == AccountingDocumentType.INVOICE).with_for_update())

    async def current_snapshot(self, session, contract, project, stage, tax):
        if contract.status != ContractStatus.SIGNED:
            raise InvoiceInputError('Счёт создаётся по подписанному договору.')
        executor = await session.get(AgencyLegalEntity, contract.executor_legal_entity_id) if contract.executor_legal_entity_id else None
        if executor is None:
            raise InvoiceInputError('У договора не сохранено юридическое лицо исполнителя. Сначала проверьте реквизиты.')
        return build_invoice_snapshot(contract=contract, obligation=stage, customer=project, executor=executor,
                                      tax=tax, issued_date=business_today())

    async def list(self, telegram_id, contract_id, *, private=True, page=0):
        if not isinstance(page, int) or not 0 <= page <= 10000:
            raise InvoiceInputError('Некорректная страница.')
        async with self.tx(telegram_id, private, 'invoice_list') as (session, actor):
            contract, project = await self.contract(session, actor, contract_id)
            stages = list((await session.scalars(select(Obligation).where(Obligation.contract_id == contract.id)
                .order_by(Obligation.due_date.asc().nullslast(), Obligation.id).offset(page*self.PAGE_SIZE).limit(self.PAGE_SIZE+1))).all())
            documents = list((await session.scalars(select(AccountingDocument).where(
                AccountingDocument.contract_id == contract.id, AccountingDocument.document_type == AccountingDocumentType.INVOICE
            ).order_by(AccountingDocument.id.desc()))).all())
            by_stage = {d.obligation_id: d for d in documents if d.obligation_id}
            lines = [f'Счета · договор № {contract.contract_number}\n{project.legal_entity_name}',
                     'Выставление счёта не создаёт начисление и не отмечает оплату. Сумма берётся из остатка выбранного этапа.']
            buttons = []
            for stage in stages[:self.PAGE_SIZE]:
                lines.append(f'{stage.stage_name} · ID {stage.id}\nНачислено {stage.amount_due:.2f} ₽; оплачено {stage.amount_paid:.2f} ₽; остаток {max(Decimal(0), stage.amount_due-stage.amount_paid):.2f} ₽')
                document = by_stage.get(stage.id)
                if document:
                    buttons.append((f'Получить счёт № {document.number}'[:60], f'bill:view:{document.id}'))
                elif actor.role == UserRole.OWNER and contract.status == ContractStatus.SIGNED and stage.amount_due > stage.amount_paid:
                    buttons.append((f'Создать счёт: {stage.stage_name}'[:60], f'bill:new:{stage.id}'))
            if not stages:
                lines.append('График не сохранён. Проверьте /contract_finance.')
            legacy = [d for d in documents if not d.obligation_id]
            for document in legacy[:5]:
                buttons.append((f'Ранее зарегистрирован: № {document.number or document.id}'[:60], f'bill:view:{document.id}'))
            if actor.role != UserRole.OWNER:
                lines.append('Новый счёт подтверждает собственник. Здесь можно получить уже выставленные счета.')
            if page: buttons.append(('Назад', f'bill:list:{contract.id}:{page-1}'))
            if len(stages)>self.PAGE_SIZE: buttons.append(('Далее', f'bill:list:{contract.id}:{page+1}'))
            buttons.append(('К договору', f'desk:contract:{contract.id}'))
            return Screen('\n\n'.join(lines), tuple(buttons))

    async def preview(self, telegram_id, obligation_id, tax=None, *, private=True):
        async with self.tx(telegram_id, private, 'invoice_preview', owner=True) as (session, actor):
            contract, project, stage = await self.stage(session, actor, obligation_id)
            document = await self.existing(session, stage.id)
            if document:
                return Screen('Счёт для этого этапа уже существует. Повтор не создаёт новый документ.', (('Открыть счёт', f'bill:view:{document.id}'),))
            if tax is None:
                # Validate requisites and amount, but never infer tax treatment from them.
                await self.current_snapshot(session, contract, project, stage, 'none')
                return Screen(f'Счёт по этапу «{stage.stage_name}».\nВыберите режим НДС по реквизитам исполнителя. Ставка не определяется автоматически.', (
                    ('Без НДС', f'bill:tax:{stage.id}:none'), ('Указать НДС, включённый в сумму', f'bill:rate:{stage.id}'),
                    ('К счетам договора', f'bill:list:{contract.id}:0')))
            snapshot = await self.current_snapshot(session, contract, project, stage, tax)
            signature = snapshot_signature(snapshot)
            snapshot['number'] = 'будет присвоен после подтверждения'
            return Screen('Проверьте счёт перед выставлением:\n\n'+'\n'.join(filter(None, invoice_lines(snapshot)))+
                          '\n\nБудут сохранены Word/PDF. После подтверждения сумма и реквизиты файла не меняются.', (
                ('Подтвердить и создать Word/PDF', f'bill:issue:{stage.id}:{tax}:{signature}'),
                ('Изменить НДС', f'bill:new:{stage.id}'), ('К счетам договора', f'bill:list:{contract.id}:0')))

    async def issue(self, telegram_id, obligation_id, tax, signature, *, private=True):
        directory = None
        try:
            async with self.tx(telegram_id, private, 'invoice_issue', owner=True) as (session, actor):
                contract, project, stage = await self.stage(session, actor, obligation_id)
                existing = await self.existing(session, stage.id)
                if existing:
                    return existing.id
                snapshot = await self.current_snapshot(session, contract, project, stage, tax)
                if signature != snapshot_signature(snapshot):
                    raise InvoiceInputError('Данные, оплата или дата изменились после просмотра. Откройте создание счёта заново.')
                period = stage.period_start or stage.due_date or business_today()
                document = AccountingDocument(contract_id=contract.id, obligation_id=stage.id,
                    document_type=AccountingDocumentType.INVOICE, period_start=period, amount=Decimal(snapshot['amount']),
                    status=AccountingDocumentStatus.PLANNED, created_by=actor.id)
                session.add(document); await session.flush()
                number = f'СЧ-{business_today().year}-{document.id:06d}'
                if await session.scalar(select(AccountingDocument.id).where(AccountingDocument.number == number)):
                    raise InvoiceInputError('Номер счёта уже используется. Требуется проверка нумерации.')
                snapshot = {**snapshot, 'number': number, 'confirmed_by': actor.id}
                directory = self.root/'invoices'/uuid4().hex
                word, pdf = await asyncio.to_thread(generate_invoice_files, snapshot, directory,
                    libreoffice_path=getattr(self.settings, 'libreoffice_path', None))
                word_hash, pdf_hash = await asyncio.to_thread(lambda: (file_hash(word), file_hash(pdf)))
                document.number, document.snapshot_json = number, snapshot
                document.file_docx_path, document.file_path = str(word), str(pdf)
                document.file_docx_sha256, document.file_pdf_sha256 = word_hash, pdf_hash
                document.issued_at, document.status = business_today(), AccountingDocumentStatus.ISSUED
                for kind, path, checksum in [('invoice_docx', word, word_hash), ('invoice_pdf', pdf, pdf_hash)]:
                    session.add(DocumentArchiveJob(job_key=f'invoice:{document.id}:{kind}', kind=kind,
                        contract_id=contract.id, file_path=str(path), file_sha256=checksum, status='pending', attempts=0))
                self.audit(session, actor, 'invoice_confirmed', document.id, f'obligation={stage.id};owner_confirmed')
                key = document.id
            return key
        except Exception:
            if directory:
                # A lost COMMIT reply is ambiguous: delete only after confirming
                # that the database did not commit a reference to these files.
                try:
                    async with self.sessions() as session:
                        saved = await session.scalar(select(AccountingDocument.id).where(
                            AccountingDocument.file_docx_path == str(directory / 'invoice.docx')))
                    if saved is None:
                        await asyncio.to_thread(shutil.rmtree, directory, True)
                except Exception as cleanup_error:
                    logger.warning('Invoice temporary files retained; database verification failed error=%s', type(cleanup_error).__name__)
            raise

    async def record(self, session, actor, invoice_id):
        contract_id = await session.scalar(select(AccountingDocument.contract_id).join(Contract).join(Project).where(
            AccountingDocument.id == invoice_id, AccountingDocument.document_type == AccountingDocumentType.INVOICE,
            Project.id.in_(visible_projects(actor).with_only_columns(Project.id))))
        if contract_id is None:
            raise InvoiceInputError('Счёт не найден среди доступных вам данных.')
        contract, project = await self.contract(session, actor, contract_id)
        document = await session.get(AccountingDocument, invoice_id, with_for_update=True)
        return document, contract, project

    async def view(self, telegram_id, invoice_id, *, private=True):
        async with self.tx(telegram_id, private, 'invoice_view') as (session, actor):
            document, contract, project = await self.record(session, actor, invoice_id)
            snapshot = document.snapshot_json or {}
            stage = await session.get(Obligation, document.obligation_id) if document.obligation_id else None
            lines = [f'Счёт № {document.number or "не указан"} · ID {document.id}', f'{project.legal_entity_name}\nДоговор № {contract.contract_number}',
                     f'Сумма счёта: {document.amount:.2f} ₽\nДата: {document.issued_at or "не указана"}\nСтатус документа: { {"planned": "Запланирован", "prepared": "Подготовлен", "issued": "Выставлен", "signed": "Подписан", "cancelled": "Аннулирован"}[document.status.value]}']
            if stage:
                lines.append(f'Этап: {stage.stage_name}\nОплачено по этапу: {stage.amount_paid:.2f} ₽\nОсталось по этапу: {max(Decimal(0), stage.amount_due-stage.amount_paid):.2f} ₽')
            if snapshot:
                lines.extend([snapshot['tax']['label'], 'Назначение: '+payment_purpose(snapshot)])
            buttons = []
            if document.file_docx_path: buttons.append(('Получить Word', f'bill:file:{document.id}:docx'))
            if document.file_path: buttons.append(('Получить PDF', f'bill:file:{document.id}:pdf'))
            if not document.file_path:
                lines.append('Счёт ранее зарегистрирован без локального файла. Генерация заново не выполняется автоматически.')
            jobs = list((await session.scalars(select(DocumentArchiveJob).where(
                DocumentArchiveJob.job_key.in_((f'invoice:{document.id}:invoice_docx', f'invoice:{document.id}:invoice_pdf'))))).all())
            for job in jobs:
                lines.append(f'Drive · {"Word" if job.kind == "invoice_docx" else "PDF"}: { {"pending": "В очереди", "running": "Выгружается", "retry": "Ожидает повтора", "synced": "Сохранён", "failed": "Ошибка"}[job.status]}' + (f' · {job.error_code}' if job.error_code else ''))
            if not getattr(self.settings, 'google_drive_sync_enabled', True) or not getattr(self.settings, 'google_drive_folder_id', ''):
                lines.append('Выгрузка на Drive выключена или не настроена. Файлы доступны локально.')
            if actor.role == UserRole.OWNER and any(j.status == 'failed' for j in jobs):
                buttons.append(('Повторить выгрузку счёта на Drive', f'bill:retry:{document.id}'))
            if actor.role == UserRole.OWNER and snapshot and stage and getattr(self.settings, 'bank_simulation_enabled', False):
                buttons.append(('Симулировать оплату этого счёта', f'bill:pay:{document.id}:{uuid4().hex}'))
            buttons.extend([('Обновить', f'bill:view:{document.id}'), ('К счетам договора', f'bill:list:{contract.id}:0')])
            return Screen('\n\n'.join(lines), tuple(buttons))

    def check_file_access(self, actor, document):
        pass  # The scoped invoice is available to assigned staff.

    async def file(self, telegram_id, invoice_id, extension, *, private=True):
        if extension not in {'docx', 'pdf'}: raise InvoiceInputError('Недопустимый формат.')
        async with self.tx(telegram_id, private, f'{self.audit_prefix}_download') as (session, actor):
            document, _, _ = await self.record(session, actor, invoice_id)
            self.check_file_access(actor, document)
            if document.status not in {AccountingDocumentStatus.PREPARED, AccountingDocumentStatus.ISSUED, AccountingDocumentStatus.SIGNED}:
                raise InvoiceInputError('Файл этого документа недоступен для выдачи.')
            stored = document.file_docx_path if extension == 'docx' else document.file_path
            checksum = document.file_docx_sha256 if extension == 'docx' else document.file_pdf_sha256
            if not stored or not checksum:
                raise InvoiceInputError('Проверенный локальный файл этого документа не зарегистрирован.')
            path = checked_path(self.root, stored)
            def read():
                if file_hash(path) != checksum: raise InvoiceInputError('Файл изменился после выставления. Выдача остановлена.')
                return path.read_bytes()
            content = await asyncio.to_thread(read)
            self.audit(session, actor, f'{self.audit_prefix}_file_received', document.id, extension)
            return content

    async def retry(self, telegram_id, invoice_id, *, private=True):
        async with self.tx(telegram_id, private, 'invoice_archive_retry', owner=True) as (session, actor):
            document, _, _ = await self.record(session, actor, invoice_id)
            for job in (await session.scalars(select(DocumentArchiveJob).where(
                DocumentArchiveJob.job_key.in_((f'invoice:{document.id}:invoice_docx', f'invoice:{document.id}:invoice_pdf')),
                DocumentArchiveJob.status == 'failed').with_for_update())).all():
                job.status, job.attempts, job.error_code, job.next_attempt_at = 'pending', 0, None, None

    async def test_receipt(self, telegram_id, invoice_id, token, *, private=True):
        if len(token)!=32 or any(c not in '0123456789abcdef' for c in token): raise InvoiceInputError('Некорректная кнопка.')
        async with self.tx(telegram_id, private, 'invoice_test_receipt', owner=True) as (session, actor):
            if not getattr(self.settings, 'bank_simulation_enabled', False): raise InvoiceInputError('Симулятор банка выключен.')
            document, contract, project = await self.record(session, actor, invoice_id)
            if document.status != AccountingDocumentStatus.ISSUED or not document.snapshot_json or contract.status != ContractStatus.SIGNED:
                raise InvoiceInputError('Нужен выставленный счёт по подписанному договору.')
            operation_id = f'demo:custom:invoice-{document.id}-{token}'
            old = await session.scalar(select(DemoBankOperation).where(DemoBankOperation.operation_id == operation_id))
            if old:
                return Receipt(old.operation_id, old.payer_name, old.payer_inn, old.amount, old.payment_date, old.purpose, old.currency)
            stage = await session.get(Obligation, document.obligation_id, with_for_update=True)
            amount = min(document.amount, stage.amount_due-stage.amount_paid)
            if amount<=0: raise InvoiceInputError('Этап уже оплачен.')
            return Receipt(operation_id, project.legal_entity_name, project.inn, amount, business_today(), payment_purpose(document.snapshot_json))
