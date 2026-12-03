"""Signed closing copies and a final owner decision, independent of Asana."""
import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select

from src.integrations.closing_documents import ClosingInputError
from src.integrations.contract_completion import completion_check, completion_token
from src.integrations.document_workflow import (checked_path, compare_document, extract_document_text, file_hash, signed_day)
from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, Addendum, ClosingSubmission,
    Contract, ContractCompletion, ContractStatus, DocumentArchiveJob, Obligation, RegistryContractStatus, WorkStatus)
from src.services.audit import add_audit
from src.services.workspace import Screen


class ContractCompletionMixin:
    async def upload_context(self,telegram_id,document_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_upload_start',owner=True) as (session,actor):
            document,contract,_=await self.record(session,actor,document_id)
            await self.ensure_open(session,contract)
            if document.status not in (AccountingDocumentStatus.PREPARED,AccountingDocumentStatus.ISSUED):
                raise ClosingInputError('Загрузка доступна для подготовленного, ещё не подписанного документа.')
            return document.number

    async def ensure_open(self,session,contract):
        if await session.get(ContractCompletion,contract.id):
            raise ClosingInputError('Договор уже завершён. Изменение закрывающих документов заблокировано.')
        if contract.status!=ContractStatus.SIGNED:
            raise ClosingInputError('Сначала зарегистрируйте подписанный договор.')

    async def upload_signed(self,telegram_id,document_id,content,suffix,day,*,private=True):
        path=None
        try:
            async with self.tx(telegram_id,private,'closing_signed_upload',owner=True) as (session,actor):
                document,contract,_=await self.record(session,actor,document_id)
                await self.ensure_open(session,contract)
                if document.status not in (AccountingDocumentStatus.PREPARED,AccountingDocumentStatus.ISSUED):
                    raise ClosingInputError('Документ уже подписан или недоступен для загрузки.')
                signed_date=signed_day(day)
                if signed_date<date.fromisoformat(document.snapshot_json['document_date']):
                    raise ClosingInputError('Дата подписания не может быть раньше даты документа.')
                suffix=suffix.lower()
                if suffix not in ('.pdf','.docx') or not 0<len(content)<=10*1024*1024:
                    raise ClosingInputError('Пришлите PDF или DOCX до 10 МБ.')
                digest=sha256(content).hexdigest()
                existing=await session.scalar(select(ClosingSubmission).where(ClosingSubmission.file_sha256==digest))
                if existing:
                    if existing.document_id!=document.id:raise ClosingInputError('Этот экземпляр уже привязан к другому документу. Проверьте выбранный файл.')
                    self.audit(session,actor,'closing_signed_duplicate',document.id,f'submission={existing.id}')
                    return existing.id
                directory=self.root/'closing_signed'/str(document.id)
                await asyncio.to_thread(directory.mkdir,parents=True,exist_ok=True)
                path=directory/(uuid4().hex+suffix)
                await asyncio.to_thread(path.write_bytes,content)
                text=await asyncio.to_thread(extract_document_text,path)
                reference=checked_path(self.root,document.file_docx_path or document.file_path)
                expected=document.file_docx_sha256 if reference.suffix.lower()=='.docx' else document.file_pdf_sha256
                if not expected or await asyncio.to_thread(file_hash,reference)!=expected:
                    raise ClosingInputError('Исходный файл изменён. Регистрация заблокирована до сверки.')
                reference_text=await asyncio.to_thread(extract_document_text,reference)
                snapshot=document.snapshot_json or {}
                comparison=await asyncio.to_thread(compare_document,text,reference_text,number=document.number,
                    customer_inn=snapshot.get('customer',{}).get('inn'),executor_inn=snapshot.get('executor',{}).get('inn'),amount=document.amount)
                if digest in (document.file_docx_sha256,document.file_pdf_sha256):
                    comparison['warnings'].append('Файл совпадает с исходным неподписанным документом. Проверьте наличие подписей вручную.')
                submission=ClosingSubmission(document_id=document.id,file_path=str(path),file_sha256=digest,
                    signed_date=signed_date,status='pending',comparison_json=comparison,uploaded_by=actor.id)
                session.add(submission);await session.flush()
                self.audit(session,actor,'closing_signed_uploaded',document.id,f'submission={submission.id}')
                key=submission.id
            return key
        except Exception:
            if path:
                # An uncertain COMMIT must not remove a file already referenced by the DB.
                try:
                    async with self.sessions() as session:
                        saved=await session.scalar(select(ClosingSubmission.id).where(ClosingSubmission.file_path==str(path)))
                    if saved is None:await asyncio.to_thread(path.unlink,missing_ok=True)
                except Exception:pass
            raise

    async def signed_record(self,session,actor,submission_id):
        document_id=await session.scalar(select(ClosingSubmission.document_id).where(ClosingSubmission.id==submission_id))
        if document_id is None:raise ClosingInputError('Экземпляр не найден.')
        document,contract,project=await self.record(session,actor,document_id)
        submission=await session.get(ClosingSubmission,submission_id,with_for_update=True)
        return submission,document,contract,project

    async def signed_view(self,telegram_id,submission_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_signed_view',owner=True) as (session,actor):
            submission,document,contract,_=await self.signed_record(session,actor,submission_id)
            comparison=submission.comparison_json
            lines=[f'Подписанный экземпляр № {submission.id} · {document.number}',
                f'Договор № {contract.contract_number} · дата подписания {submission.signed_date:%d.%m.%Y}',
                'Статус: '+{'pending':'Ожидает решения собственника','accepted':'Подписи подтверждены собственником','rejected':'Отклонён'}[submission.status],
                'Автоматическая сверка текста не проверяет подписи. Откройте файл, сверьте стороны, номер, период, сумму, условия и подписи обеих сторон.']
            if comparison.get('matched'):lines.append('Найдено: '+', '.join(comparison['matched']))
            lines+=comparison.get('warnings',[])
            job=await session.scalar(select(DocumentArchiveJob).where(DocumentArchiveJob.job_key==f'closing-signed:{submission.id}'))
            buttons=[('Получить загруженный экземпляр',f'closing:signedfile:{submission.id}')]
            if submission.status=='pending':
                buttons.extend([('Подтверждаю соответствие и подписи сторон',f'closing:accept:{submission.id}'),
                    ('Отклонить экземпляр',f'closing:reject:{submission.id}')])
            if job:
                lines.append(f'Drive: {job.status}'+(f' · {job.error_code}' if job.error_code else ''))
                if job.status=='failed':buttons.append(('Повторить выгрузку на Drive',f'closing:signedretry:{submission.id}'))
            buttons.extend([('К документу',f'closing:view:{document.id}'),('Проверить завершение договора',f'closing:finish:{contract.id}')])
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def signed_file(self,telegram_id,submission_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_signed_download',owner=True) as (session,actor):
            submission,document,_,_=await self.signed_record(session,actor,submission_id)
            path=checked_path(self.root,submission.file_path)
            if await asyncio.to_thread(file_hash,path)!=submission.file_sha256:raise ClosingInputError('Контрольная сумма файла изменилась. Выдача заблокирована.')
            content=await asyncio.to_thread(path.read_bytes)
            self.audit(session,actor,'closing_signed_file_received',document.id,f'submission={submission.id};explicit_owner_request')
            return content,path.suffix

    async def review_signed(self,telegram_id,submission_id,accept,*,private=True):
        async with self.tx(telegram_id,private,'closing_signed_review',owner=True) as (session,actor):
            if type(accept) is not bool:raise ClosingInputError('Выберите подтверждение или отклонение экземпляра.')
            submission,document,contract,_=await self.signed_record(session,actor,submission_id)
            decision='accepted' if accept else 'rejected'
            if submission.status==decision:return
            if submission.status!='pending':raise ClosingInputError('Решение по этому экземпляру уже принято.')
            await self.ensure_open(session,contract)
            if document.status==AccountingDocumentStatus.SIGNED:
                raise ClosingInputError('Другой подписанный экземпляр уже принят. Этот файл не заменяет его.')
            if document.status not in (AccountingDocumentStatus.PREPARED,AccountingDocumentStatus.ISSUED):
                raise ClosingInputError('Документ недоступен для регистрации подписи.')
            if accept:
                path=checked_path(self.root,submission.file_path)
                if await asyncio.to_thread(file_hash,path)!=submission.file_sha256:raise ClosingInputError('Контрольная сумма файла изменилась. Регистрация заблокирована.')
                document.status=AccountingDocumentStatus.SIGNED
                session.add(DocumentArchiveJob(job_key=f'closing-signed:{submission.id}',contract_id=contract.id,
                    kind='closing_signed',file_path=str(path),file_sha256=submission.file_sha256,status='pending',attempts=0))
            submission.status,submission.reviewed_by,submission.reviewed_at=decision,actor.id,datetime.now(timezone.utc)
            self.audit(session,actor,'closing_signature_confirmed' if accept else 'closing_signature_rejected',document.id,
                f'submission={submission.id};owner_manual_review')

    async def retry_signed(self,telegram_id,submission_id,*,private=True):
        async with self.tx(telegram_id,private,'closing_signed_archive_retry',owner=True) as (session,actor):
            submission,document,_,_=await self.signed_record(session,actor,submission_id)
            job=await session.scalar(select(DocumentArchiveJob).where(DocumentArchiveJob.job_key==f'closing-signed:{submission.id}').with_for_update())
            if job and job.status=='failed':job.status,job.attempts,job.error_code,job.next_attempt_at='pending',0,None,None
            self.audit(session,actor,'closing_signed_archive_retry_requested',document.id,f'submission={submission.id}')

    async def completion_state(self,session,contract):
        obligations=list((await session.scalars(select(Obligation).where(Obligation.contract_id==contract.id).order_by(Obligation.id).with_for_update())).all())
        documents=list((await session.scalars(select(AccountingDocument).where(AccountingDocument.contract_id==contract.id,
            AccountingDocument.document_type.in_((AccountingDocumentType.ACT,AccountingDocumentType.UPD))).order_by(AccountingDocument.id).with_for_update())).all())
        submissions=list((await session.scalars(select(ClosingSubmission).where(ClosingSubmission.document_id.in_([d.id for d in documents])).with_for_update())).all())
        issues,evidence=completion_check(contract,obligations,documents,submissions)
        pending = await session.scalar(select(Addendum.id).where(Addendum.contract_id == contract.id,
            Addendum.status.in_(("preview","draft","scheduled","blocked"))).limit(1))
        if pending:
            issues.append("Есть незавершённое допсоглашение. Примените или отмените его перед завершением договора.")
        for item in evidence['documents']:
            submission=next(s for s in submissions if s.id==item['submission_id'])
            try:
                path=checked_path(self.root,submission.file_path)
                if await asyncio.to_thread(file_hash,path)!=submission.file_sha256:raise ValueError('checksum')
            except (ValueError,OSError):issues.append(f'Подписанный экземпляр № {submission.id}: файл недоступен или изменён.')
        return issues,evidence

    async def completion_view(self,telegram_id,contract_id,*,private=True):
        async with self.tx(telegram_id,private,'contract_completion_view') as (session,actor):
            contract,_=await self.contract(session,actor,contract_id)
            completed=await session.get(ContractCompletion,contract.id)
            buttons=[('Акты и УПД',f'closing:list:{contract.id}:0'),('К договору',f'desk:contract:{contract.id}')]
            if completed:
                rows = (await session.scalars(select(Obligation).where(Obligation.contract_id==contract.id))).all()
                remaining = sum((max(Decimal(0),o.amount_due-o.amount_paid) for o in rows),Decimal(0))
                warning = (f'\nСейчас остаток по графику: {remaining:.2f} ₽. После завершения изменился финансовый учёт '
                    '(например, зарегистрирован возврат). Требуется разбор собственником; архив и прежнее решение сохранены.' if remaining else '')
                return Screen(f"Договор № {contract.contract_number} завершён.\nРешение собственника: {completed.closed_at.astimezone(ZoneInfo('Europe/Moscow')):%d.%m.%Y}.\n"
                    'Подписанные документы зарегистрированы, остаток по графику на момент завершения — 0 ₽.'+warning,tuple(buttons))
            issues,evidence=await self.completion_state(session,contract)
            lines=[f'Завершение договора № {contract.contract_number}']
            if issues:lines.extend(issues)
            else:
                lines.append('Все сохранённые периоды закрыты подписанными актами/УПД. Остаток по графику — 0 ₽. '
                    'Подтвердите, что весь объём договора выполнен и новых периодов не требуется. Договор перейдёт в архив.')
                if actor.role.value=='owner':buttons.insert(0,('Подтверждаю полное завершение',f'closing:complete:{contract.id}:{completion_token(evidence)}'))
            return Screen('\n\n'.join(lines),tuple(buttons))

    async def complete(self,telegram_id,contract_id,token,*,private=True):
        async with self.tx(telegram_id,private,'contract_completion_confirm',owner=True) as (session,actor):
            contract,project=await self.contract(session,actor,contract_id)
            if await session.get(ContractCompletion,contract.id):return
            issues,evidence=await self.completion_state(session,contract)
            if issues:raise ClosingInputError('Завершение заблокировано: '+' '.join(issues))
            if token!=completion_token(evidence):raise ClosingInputError('Данные изменились. Откройте проверку завершения заново.')
            session.add(ContractCompletion(contract_id=contract.id,evidence_json=evidence,closed_by=actor.id))
            contract.registry_status=RegistryContractStatus.ARCHIVED
            # Project lock is held, so simultaneous completions see a stable list.
            await session.flush()
            other=await session.scalar(select(Contract.id).where(Contract.project_id==project.id,
                Contract.status!=ContractStatus.SUPERSEDED,
                ~Contract.id.in_(select(ContractCompletion.contract_id))).limit(1))
            if other is None:project.work_status=WorkStatus.COMPLETED
            add_audit(session,actor=actor,actor_telegram_id=telegram_id,target_entity='contracts',target_id=contract.id,
                action='contract_completed',reason='owner_confirmed;all_periods_signed;balance_zero',result='success')
