"""Bank acceptance tests: disposable migrated schema, TEST_DATABASE_URL only."""
import asyncio
from datetime import timedelta
from decimal import Decimal
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

URL = os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import func, select
    from tests import test_sheets_sync_postgres as sheets_tests
    from src.integrations.bank_simulation import Receipt, business_today
    from src.models import (BankPollState, DemoBankAccount, DemoBankOperation, AuditLog, Contract, ContractStatus, InvoiceAndPayment, Obligation,
                            PaymentNotification, PaymentRecordStatus, PaymentStatus, Project, User, UserRole)
    from src.services.bank_simulation import BankSimulationService
    from src.services.bank_polling import BankStatementWorker
    from src.services.payment_notifications import PaymentNotificationWorker


@unittest.skipUnless(URL, 'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class BankPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await sheets_tests.SheetsPostgresTests.asyncSetUp(self)
        self.bank = BankSimulationService(self.sessions, enabled=True)
        self.bank.poller = BankStatementWorker(self.sessions, self.bank)
        async with self.sessions.begin() as session:
            sales = User(telegram_id=901, full_name='Synthetic responsible', role=UserRole.SALES)
            session.add(sales)
            await session.flush()
            project = await session.get(Project, self.project_id)
            project.assigned_sales_id = sales.id
            session.add(Obligation(contract_id=self.contract_id, stage_name='Synthetic advance',
                due_date=business_today() - timedelta(days=1), amount_due=Decimal('30000'), amount_paid=0, currency='RUB'))
            session.add(Obligation(contract_id=self.contract_id, stage_name='Synthetic final',
                due_date=business_today() + timedelta(days=10), amount_due=Decimal('30000'), amount_paid=0, currency='RUB'))

    async def cleanup_database(self):
        await sheets_tests.SheetsPostgresTests.cleanup_database(self)

    def receipt(self, key=None, amount='20000', inn='0123456789', purpose='Оплата по договору № SYNTHETIC-1'):
        return Receipt('demo:custom:' + (key or uuid4().hex), 'Synthetic payer', inn, Decimal(amount), business_today(), purpose)

    async def paid(self):
        async with self.sessions() as session:
            return await session.scalar(select(func.sum(Obligation.amount_paid)))

    async def test_partial_full_excess_and_export(self):
        await self.bank.receive(100, self.receipt(amount='20000'))
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('20000'))
        await self.bank.receive(100, self.receipt(amount='41000'))
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('60000'))
        snapshot = await self.repo.snapshot()
        self.assertEqual(sum(r['amount_remaining'] for r in snapshot['График оплат']), 0)
        self.assertEqual(sum(r['amount_overdue'] for r in snapshot['График оплат']), 0)
        self.assertEqual(snapshot['Поступления'][-1]['excess_amount'], '1000.00')
        async with self.sessions() as session:
            self.assertEqual((await session.get(Project, self.project_id)).payment_status, PaymentStatus.OK)
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentNotification)), 4)

    async def test_same_event_parallel_and_replay(self):
        receipt = self.receipt('same-event')
        await asyncio.gather(*(self.bank.receive(100, receipt) for _ in range(4)))
        self.assertEqual(await self.paid(), 0)
        await self.bank.sync(100)
        await self.bank.sync(100, replay=True)
        self.assertEqual(await self.paid(), Decimal('20000'))
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)), 1)
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'bank_duplicate_ignored')), 0)
        with self.assertRaises(ValueError):
            await self.bank.receive(100, self.receipt('same-event', amount='999'))
        self.assertEqual(await self.paid(), Decimal('20000'))

    async def test_button_replay_after_balance_changed(self):
        token = uuid4().hex
        await self.bank.simulate(100, self.contract_id, 'partial', token)
        await self.bank.sync(100)
        await self.bank.simulate(100, self.contract_id, 'partial', token)
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('30000'))
        await self.bank.simulate(100, self.contract_id, 'full', uuid4().hex)
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('60000'))
        await self.bank.simulate(100, self.contract_id, 'over', uuid4().hex)
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('60000'))

    async def test_unknown_legacy_confirm_requires_explicit_invoice_decision(self):
        await self.bank.receive(100, self.receipt(inn='0000000000'))
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), 0)
        async with self.sessions() as session:
            payment = await session.scalar(select(InvoiceAndPayment))
            self.assertEqual(payment.status, PaymentRecordStatus.MANUAL_REVIEW)
            key = payment.id
        screen = await self.bank.resolve(100, key, self.contract_id)
        await self.bank.resolve(100, key, self.contract_id)
        self.assertTrue(any(action==f'settle:view:{key}' for _,action in screen.buttons))
        self.assertEqual(await self.paid(), Decimal('0'))

    async def test_ambiguous_contract_requires_owner_and_reject(self):
        async with self.sessions.begin() as session:
            session.add(Contract(project_id=self.project_id, contract_number='SYNTHETIC-1', version=2,
                doc_type='contract', status=ContractStatus.SIGNED, total_amount=60000, created_by=self.owner_id))
        await self.bank.receive(100, self.receipt())
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), 0)
        async with self.sessions() as session:
            key = await session.scalar(select(InvoiceAndPayment.id))
        await self.bank.resolve(100, key, reject=True)
        await self.bank.resolve(100, key, self.contract_id)
        self.assertEqual(await self.paid(), 0)
        self.assertFalse((await self.bank.reviews(100)).buttons)

    async def test_no_payment_recalculates_debt_without_receipt(self):
        await self.bank.check(100, self.contract_id)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Project, self.project_id)).payment_status, PaymentStatus.DEBT)
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)), 0)
        snapshot = await self.repo.snapshot()
        self.assertEqual(sum(r['amount_overdue'] for r in snapshot['График оплат']), Decimal('30000'))

    async def test_permissions_and_group_denied(self):
        async with self.sessions.begin() as session:
            session.add_all([User(telegram_id=902, full_name='Synthetic PM', role=UserRole.PM),
                User(telegram_id=903, full_name='Synthetic disabled', role=UserRole.DISABLED)])
        for uid in [901, 902, 903, 999]:
            with self.assertRaises(PermissionError):
                await self.bank.receive(uid, self.receipt())
            with self.assertRaises(PermissionError):
                await self.bank.menu(uid, self.contract_id)
        with self.assertRaises(PermissionError):
            await self.bank.receive(100, self.receipt(), private=False)
        with self.assertRaises(PermissionError):
            await BankSimulationService(self.sessions, enabled=False).menu(100)
        self.assertEqual(await self.paid(), 0)

    async def test_notification_retry_does_not_recredit_and_revocation(self):
        await self.bank.receive(100, self.receipt())
        await self.bank.sync(100)
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError('Synthetic Telegram outage')
        worker = PaymentNotificationWorker(self.sessions, bot)
        await worker.run_once()
        self.assertEqual(await self.paid(), Decimal('20000'))
        async with self.sessions.begin() as session:
            for job in (await session.scalars(select(PaymentNotification))).all():
                job.next_attempt_at = None
            user = await session.scalar(select(User).where(User.telegram_id == 901))
            user.is_active = False
        bot.send_message.side_effect = None
        await worker.run_once()
        await worker.run_once()
        async with self.sessions() as session:
            statuses = (await session.scalars(select(PaymentNotification.status))).all()
            self.assertCountEqual(statuses, ['sent', 'cancelled'])
        self.assertEqual(await self.paid(), Decimal('20000'))

    async def test_notification_failure_rolls_back_accounting_but_retains_bank_event(self):
        await self.bank.receive(100, self.receipt())
        with patch.object(self.bank, 'notify', side_effect=RuntimeError('Synthetic outbox failure')):
            await self.bank.sync(100)
        self.assertEqual(await self.paid(), 0)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)), 0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DemoBankOperation)), 1)
            state = await session.get(BankPollState, 1)
            self.assertEqual(state.cursor, '0')
            self.assertEqual(state.error_code, 'bank_processing_failed')
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result == 'failed')), 0)
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('20000'))

    async def test_bank_posting_is_separate_and_poll_pause_is_persistent(self):
        await self.bank.control(100, 'pause')
        await self.bank.receive(100, self.receipt())
        self.assertEqual(await self.paid(), 0)
        await BankStatementWorker(self.sessions, self.bank).run_once()
        self.assertEqual(await self.paid(), 0)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(DemoBankOperation)), 1)
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)), 0)
        # A manual bank check works even when the recurring poll is paused.
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('20000'))
        async with self.sessions() as session:
            self.assertEqual((await session.get(BankPollState, 1)).last_balance, Decimal('20000'))
            self.assertFalse((await session.get(DemoBankAccount, 1)).auto_poll)
            confirmed = await session.scalar(select(AuditLog).where(AuditLog.action == 'bank_payment_confirmed'))
            self.assertIsNone(confirmed.actor_telegram_id)

    async def test_bank_outage_catch_up_without_cursor_advance(self):
        await self.bank.sync(100)
        async with self.sessions() as session:
            previous_success = (await session.get(BankPollState, 1)).last_success_at
        await self.bank.control(100, 'offline')
        await self.bank.receive(100, self.receipt())
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), 0)
        async with self.sessions() as session:
            state = await session.get(BankPollState, 1)
            self.assertEqual(state.cursor, '0')
            self.assertEqual(state.error_code, 'bank_unavailable')
            self.assertEqual(state.last_success_at, previous_success)
            self.assertEqual(state.last_balance, 0)
        await self.bank.control(100, 'online')
        await self.bank.sync(100)
        self.assertEqual(await self.paid(), Decimal('20000'))
        await self.bank.sync(100, replay=True)
        self.assertEqual(await self.paid(), Decimal('20000'))

    async def test_statement_pages_resume_and_unknown_money_affects_bank_balance(self):
        self.bank.poller = BankStatementWorker(self.sessions, self.bank, page_size=1)
        await self.bank.receive(100, self.receipt(amount='20000'))
        await self.bank.receive(100, self.receipt(amount='500', inn='0000000000'))
        self.assertTrue(await self.bank.poller.run_once(force=True))
        self.assertEqual(await self.paid(), Decimal('20000'))
        # Simulate process restart: a new worker resumes the saved cursor.
        self.assertFalse(await BankStatementWorker(self.sessions, self.bank, page_size=1).run_once(force=True))
        async with self.sessions() as session:
            self.assertEqual((await session.get(BankPollState, 1)).last_balance, Decimal('20500'))
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)), 2)
        await self.bank.sync(100, replay=True)
        self.assertEqual(await self.paid(), Decimal('20000'))
