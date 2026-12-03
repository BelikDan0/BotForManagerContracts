"""Durable reminder planning and delivery, with authorization at send time."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert

from src.integrations.reminders import STAGES, balance_status, local_day, reminder_stage, MOSCOW
from src.integrations.document_workflow import checked_path
from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, BankPollState,
    Contract, ContractCompletion, ContractStatus, Obligation, ObligationStatus, PaymentStatus,
    Project, RegistryContractStatus, ReminderDelivery, User, UserRole, WorkStatus)
from src.services.audit import add_audit
from src.services.invoices import InvoiceService
from src.services.workspace import Screen

logger = logging.getLogger(__name__)


class ReminderWorker:
    def __init__(self, sessions, bot, *, bank=None, hour=9, root=None):
        self.sessions, self.bot, self.bank, self.hour = sessions, bot, bank, hour
        self.root = Path(root).resolve() if root else None

    @staticmethod
    def audit(session, key, action, reason, result='success'):
        add_audit(session, actor=None, actor_telegram_id=None, target_entity='reminder_deliveries',
                  target_id=key, action=action, reason=reason, result=result)

    async def invoice(self, session, obligation_id):
        return await session.scalar(select(AccountingDocument).where(
            AccountingDocument.obligation_id == obligation_id,
            AccountingDocument.document_type == AccountingDocumentType.INVOICE,
            AccountingDocument.status.in_((AccountingDocumentStatus.PREPARED, AccountingDocumentStatus.ISSUED))))

    async def recipients(self, session, project):
        manager = await session.get(User, project.assigned_sales_id) if project.assigned_sales_id else None
        if manager and manager.is_active and manager.role == UserRole.SALES:
            return [manager]
        return list((await session.scalars(select(User).where(User.role == UserRole.OWNER, User.is_active.is_(True)))).all())

    async def plan(self, now=None):
        now = now or datetime.now(timezone.utc)
        today = local_day(now, self.hour)
        if today is None:
            return 0
        # The bank owns its own sessions and transaction locks.
        if self.bank:
            await self.bank.run_once()
        count = 0
        async with self.sessions.begin() as session:
            if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 3)')):
                return 0
            if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 4)')):
                return 0
            projects = list((await session.scalars(select(Project).order_by(Project.id).with_for_update())).all())
            for project in projects:
                rows = (await session.execute(select(Obligation, Contract).join(Contract).where(
                    Contract.project_id == project.id, Contract.status == ContractStatus.SIGNED)
                    .order_by(Obligation.id).with_for_update(of=Obligation))).all()
                new_status = PaymentStatus(balance_status([o for o, _ in rows], today))
                if rows and project.payment_status != new_status:
                    project.payment_status = new_status
                    self.audit(session, None, 'reminder_debt_recalculated', f'project={project.id}')
                for obligation, contract in rows:
                    status = (ObligationStatus.PAID if obligation.amount_paid >= obligation.amount_due else
                              ObligationStatus.OVERDUE if obligation.due_date and obligation.due_date < today else
                              ObligationStatus.PARTIAL if obligation.amount_paid else ObligationStatus.PENDING)
                    if obligation.status != status:
                        obligation.status = status
                        self.audit(session, None, 'reminder_obligation_status', f'obligation={obligation.id};status={status.value}')
                    stage = reminder_stage(obligation.due_date, today)
                    if not stage or obligation.amount_paid >= obligation.amount_due or not await self.active(session, contract, project):
                        continue
                    invoice = await self.invoice(session, obligation.id)
                    kind = 'invoice' if stage == 'before' and invoice else stage
                    recipients = [(u, kind) for u in await self.recipients(session, project)]
                    if stage == 'before' and not invoice:
                        owners = (await session.scalars(select(User).where(User.role == UserRole.OWNER, User.is_active.is_(True)))).all()
                        recipients += [(u, 'invoice_missing') for u in owners]
                    for user, kind in recipients:
                        key = await session.scalar(insert(ReminderDelivery).values(obligation_id=obligation.id,
                            due_date=obligation.due_date, stage=kind, user_id=user.id, cycle=obligation.reminder_cycle, status='pending', attempts=0)
                            .on_conflict_do_nothing(constraint='uq_reminder_delivery').returning(ReminderDelivery.id))
                        if key:
                            count += 1
                            self.audit(session, key, 'reminder_queued', f'obligation={obligation.id};stage={kind};cycle={obligation.reminder_cycle}')
        return count

    async def active(self, session, contract, project):
        return (contract.status == ContractStatus.SIGNED and contract.registry_status == RegistryContractStatus.ACTIVE
                and project.work_status == WorkStatus.ACTIVE and not await session.get(ContractCompletion, contract.id))

    async def deliver_once(self, now=None):
        from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
        now = now or datetime.now(timezone.utc)
        today = local_day(now, self.hour)
        if today is None:
            return False
        async with self.sessions.begin() as session:
            # Use the same financial lock before recipients and obligations.
            if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 3)')):
                return False
            # Follow user -> project -> contract -> obligation order used by accounting.
            if not await session.scalar(text('SELECT pg_try_advisory_xact_lock(752052, 5)')):
                return False
            job = await session.scalar(select(ReminderDelivery).where(ReminderDelivery.status == 'pending',
                or_(ReminderDelivery.next_attempt_at.is_(None), ReminderDelivery.next_attempt_at <= now))
                .order_by(ReminderDelivery.id).limit(1).with_for_update())
            if job is None:
                return False
            user = await session.get(User, job.user_id, with_for_update=True)
            identity = await session.scalar(select(Contract.project_id).join(Obligation).where(Obligation.id == job.obligation_id))
            project = await session.get(Project, identity, with_for_update=True)
            contract_id = await session.scalar(select(Obligation.contract_id).where(Obligation.id == job.obligation_id))
            contract = await session.get(Contract, contract_id, with_for_update=True)
            obligation = await session.get(Obligation, job.obligation_id, with_for_update=True)
            recipients = await self.recipients(session, project)
            allowed = user and user.is_active and (user.role == UserRole.OWNER if job.stage == 'invoice_missing' else user.id in {u.id for u in recipients})
            current = reminder_stage(obligation.due_date, today)
            invoice = await self.invoice(session, obligation.id)
            valid = (allowed and await self.active(session, contract, project) and obligation.amount_due > obligation.amount_paid
                     and obligation.due_date == job.due_date and obligation.reminder_cycle == job.cycle and (
                         current == job.stage and (job.stage != 'before' or not invoice)
                         or job.stage == 'invoice' and current == 'before' and invoice is not None
                         or job.stage == 'invoice_missing' and current == 'before' and not invoice))
            if not valid:
                job.status = 'cancelled'
                self.audit(session, job.id, 'reminder_cancelled', 'balance_date_status_or_access_changed', 'cancelled')
                return True
            title = 'Нужно подготовить счёт: требуется подтверждение собственника' if job.stage == 'invoice_missing' else STAGES[job.stage]
            body = (f'{title}\nДоговор № {contract.contract_number} · ID {contract.id}\n{project.legal_entity_name}\n'
                    f'{obligation.stage_name} · срок {obligation.due_date:%d.%m.%Y}\n'
                    f'Остаток: {obligation.amount_due-obligation.amount_paid:.2f} {obligation.currency}')
            if job.stage == 'before' and not invoice:
                body += '\nСчёт ещё не сформирован. Собственнику направлена задача проверить реквизиты и НДС.'
            from src.services.bank_reconciliation import reconciliation_lines
            if contract.executor_legal_entity_id:
                body += '\n'+'\n'.join(await reconciliation_lines(session,contract.executor_legal_entity_id))
            else:
                body += '\nУ договора не сохранено юрлицо исполнителя: файловую сверку связать нельзя.'
            body += '\nОстаток рассчитан по учёту БД.'
            buttons = [('Открыть договор', f'desk:contract:{contract.id}')]
            if invoice:
                buttons.insert(0, ('Открыть счёт', f'bill:view:{invoice.id}'))
            elif user.role == UserRole.OWNER:
                buttons.insert(0, ('Подготовить счёт', f'bill:new:{obligation.id}'))
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=c)] for t, c in buttons])
            job.attempts += 1
            try:
                if job.stage == 'invoice' and invoice and invoice.file_path and invoice.file_pdf_sha256 and self.root:
                    path = checked_path(self.root, invoice.file_path)
                    def read():
                        content = path.read_bytes()
                        from hashlib import sha256
                        if sha256(content).hexdigest() != invoice.file_pdf_sha256:
                            raise ValueError('Invoice checksum mismatch')
                        return content
                    content = await asyncio.to_thread(read)
                    await self.bot.send_document(user.telegram_id, BufferedInputFile(content, filename=f'invoice-{invoice.id}.pdf'), caption=body[:1024], parse_mode=None, reply_markup=keyboard)
                else:
                    await self.bot.send_message(user.telegram_id, body, parse_mode=None, reply_markup=keyboard)
                job.status, job.sent_at, job.error_code = 'sent', now, None
            except Exception as error:
                job.error_code = 'delivery_failed'
                job.status = 'failed' if job.attempts >= 8 else 'pending'
                retry = getattr(error, 'retry_after', 0)
                delay = max(min(3600, 5 * 2 ** job.attempts), retry if isinstance(retry, (int, float)) else 0)
                job.next_attempt_at = now + timedelta(seconds=delay)
                logger.warning('Reminder id=%s error=%s', job.id, type(error).__name__)
            self.audit(session, job.id, 'reminder_delivery', job.error_code or 'telegram_accepted', job.status)
        return True

    async def tick(self):
        try:
            await self.plan()
            for _ in range(100):
                if not await self.deliver_once():
                    break
        except Exception as error:
            logger.error('Reminder tick error=%s', type(error).__name__)
            try:
                async with self.sessions.begin() as session:
                    self.audit(session,None,'reminder_tick_failed','operation_failed;retry_next_tick','failed')
            except Exception:
                logger.error('Reminder failure audit unavailable')


class ReminderService(InvoiceService):
    async def view(self, telegram_id, contract_id, *, private=True):
        async with self.tx(telegram_id, private, 'reminders_view') as (session, actor):
            contract, _ = await self.contract(session, actor, contract_id)
            jobs = (await session.execute(select(ReminderDelivery, Obligation.stage_name).join(Obligation).where(
                Obligation.contract_id == contract.id,
                True if actor.role == UserRole.OWNER else ReminderDelivery.user_id == actor.id)
                .order_by(ReminderDelivery.id.desc()).limit(20))).all()
            enabled = getattr(self.settings,'reminders_enabled',True)
            hour = getattr(self.settings,'reminders_hour_msk',9)
            lines = [f'Напоминания: {"включены" if enabled else "выключены"}. Начало отправок: {hour:02d}:00 МСК.',
                     'Автоматические напоминания: −3 дня, день оплаты, +1 день (долг), +3 дня.',
                     'Проверка по МСК; полная оплата прекращает отправку. Пауза и архив приостанавливают напоминания.']
            buttons = [('К договору', f'desk:contract:{contract.id}')]
            for job, name in jobs:
                if actor.role == UserRole.OWNER and job.status == 'failed':
                    buttons.insert(0,(f'Повторить доставку № {job.id}',f'remind:retry:{job.id}'))
                lines.append(f'{name} · {job.due_date:%d.%m.%Y} · цикл {job.cycle} · {STAGES.get(job.stage,"Подготовка счёта")} · '
                    + {'pending':'в очереди','sent':'отправлено','cancelled':'отменено','failed':'ошибка доставки'}[job.status])
            if not jobs:
                lines.append('Отправок пока нет.')
            return Screen('\n\n'.join(lines), tuple(buttons))

    async def retry(self, telegram_id, key, *, private=True):
        async with self.tx(telegram_id,private,'reminder_retry',owner=True) as (session,actor):
            contract_id = await session.scalar(select(Obligation.contract_id).join(ReminderDelivery).where(ReminderDelivery.id==key))
            if contract_id is None:
                from src.integrations.invoices import InvoiceInputError
                raise InvoiceInputError('Напоминание недоступно.')
            contract,_ = await self.contract(session,actor,contract_id)
            job = await session.get(ReminderDelivery,key,with_for_update=True)
            if job.status == 'failed':
                job.status,job.attempts,job.next_attempt_at,job.error_code = 'pending',0,None,None
                add_audit(session,actor=actor,actor_telegram_id=telegram_id,target_entity='reminder_deliveries',
                    target_id=job.id,action='reminder_retry_requested',reason='owner_request;revalidate_before_send',result='success')
            return contract.id
