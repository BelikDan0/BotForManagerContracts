"""Calendar persistence, ownership and accounting safety in a disposable schema."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

URL = os.environ.get('TEST_DATABASE_URL')
if URL:
    from docx import Document
    from sqlalchemy import func, select
    from tests import test_sheets_sync_postgres as fixtures
    from src.integrations.addenda import AddendumError, render_addendum_docx, signature
    from src.integrations.bank_simulation import business_today
    from src.integrations.invoices import InvoiceInputError
    from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType, Addendum,
        AgencyLegalEntity, AuditLog, BillingType, Contract, ContractService, Direction, DocumentArchiveJob,
        Obligation, PaymentStatus, Project, RegistryContractStatus, ReminderDelivery, ServiceOffering, User, UserRole)
    from src.services.addenda import AddendumService
    from src.services.reminders import ReminderWorker


@unittest.skipUnless(URL,'TEST_DATABASE_URL is required; never use application tables')
class ReminderPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        self.bot = SimpleNamespace(send_message=AsyncMock(),send_document=AsyncMock())
        self.worker = ReminderWorker(self.sessions,self.bot)
        self.now = datetime(2026,12,10,7,tzinfo=timezone.utc)
        async with self.sessions.begin() as session:
            user = User(telegram_id=901,full_name='Synthetic manager',role=UserRole.SALES)
            session.add(user); await session.flush()
            (await session.get(Project,self.project_id)).assigned_sales_id = user.id
            row = Obligation(contract_id=self.contract_id,stage_name='Synthetic advance',due_date=self.now.date(),
                amount_due=Decimal('30000'),amount_paid=Decimal('20000'),currency='RUB')
            session.add(row); await session.flush()
            self.obligation_id = row.id

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def test_repeat_and_restart_send_once(self):
        self.assertEqual(await self.worker.plan(self.now),1)
        self.assertEqual(await self.worker.plan(self.now),0)
        restarted = ReminderWorker(self.sessions,self.bot)
        self.assertTrue(await restarted.deliver_once(self.now))
        self.assertFalse(await restarted.deliver_once(self.now))
        self.bot.send_message.assert_awaited_once()
        self.assertIn('10000.00',self.bot.send_message.await_args.args[1])

    async def test_payment_after_queue_stops_delivery(self):
        await self.worker.plan(self.now)
        async with self.sessions.begin() as session:
            (await session.get(Obligation,self.obligation_id)).amount_paid = Decimal('30000')
        await self.worker.deliver_once(self.now)
        self.bot.send_message.assert_not_awaited()
        async with self.sessions() as session:
            self.assertEqual((await session.scalar(select(ReminderDelivery))).status,'cancelled')

    async def test_transfer_after_queue_does_not_leak_to_old_manager(self):
        await self.worker.plan(self.now)
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).assigned_sales_id = None
        await self.worker.deliver_once(self.now)
        self.bot.send_message.assert_not_awaited()
        await self.worker.plan(self.now)
        await self.worker.deliver_once(self.now)
        self.assertEqual(self.bot.send_message.await_args.args[0],100)

    async def test_disabled_manager_and_paused_contract_cancel_queued_job(self):
        await self.worker.plan(self.now)
        async with self.sessions.begin() as session:
            user = await session.scalar(select(User).where(User.telegram_id==901))
            user.is_active = False
            (await session.get(Contract,self.contract_id)).registry_status = RegistryContractStatus.PAUSED
        await self.worker.deliver_once(self.now)
        self.bot.send_message.assert_not_awaited()

    async def test_retry_does_not_repost_payment_and_debt_does_not_change_work_status(self):
        now = self.now+timedelta(days=1)
        await self.worker.plan(now)
        self.bot.send_message.side_effect = RuntimeError('synthetic secret must not be stored')
        await self.worker.deliver_once(now)
        self.bot.send_message.side_effect = None
        await self.worker.deliver_once(now+timedelta(minutes=1))
        async with self.sessions() as session:
            project = await session.get(Project,self.project_id)
            self.assertEqual(project.payment_status,PaymentStatus.DEBT)
            self.assertEqual(project.work_status.value,'в работе')
            job = await session.scalar(select(ReminderDelivery))
            self.assertEqual(job.status,'sent')
            self.assertEqual(job.attempts,2)
            self.assertEqual((await session.get(Obligation,self.obligation_id)).amount_paid,Decimal('20000'))

    async def test_ready_invoice_after_missing_notice_has_own_delivery(self):
        now = self.now-timedelta(days=3)
        await self.worker.plan(now)
        while await self.worker.deliver_once(now):
            pass
        self.bot.send_message.reset_mock()
        async with self.sessions.begin() as session:
            session.add(AccountingDocument(contract_id=self.contract_id,obligation_id=self.obligation_id,
                document_type=AccountingDocumentType.INVOICE,period_start=self.now.date(),amount=Decimal('10000'),
                status=AccountingDocumentStatus.ISSUED,number='SYNTHETIC-INVOICE'))
        self.assertEqual(await self.worker.plan(now),1)
        await self.worker.deliver_once(now)
        self.assertIn('Счёт к предстоящей оплате',self.bot.send_message.await_args.args[1])


@unittest.skipUnless(URL,'TEST_DATABASE_URL is required; isolated schema only')
class AddendumPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup); self.root = Path(temp.name)
        self.today = business_today()
        self.settings = SimpleNamespace(libreoffice_path=None,google_drive_sync_enabled=False)
        self.service = AddendumService(self.sessions,self.settings,self.root)
        def generate(snapshot,directory,**kwargs):
            word = render_addendum_docx(snapshot,Path(directory)/'addendum.docx')
            pdf = word.with_suffix('.pdf'); pdf.write_bytes(b'%PDF-SYNTHETIC-TEST-ONLY')
            return word,pdf
        patcher = patch('src.services.addenda.generate_addendum_files',side_effect=generate)
        self.renderer = patcher.start(); self.addCleanup(patcher.stop)
        source = Document(); source.add_paragraph('3.1 Стоимость 60000 рублей.'); source.add_paragraph('3.2 Оплата до 5 числа.')
        source.save(self.root/'source.docx')
        async with self.sessions.begin() as session:
            executor = AgencyLegalEntity(name='Synthetic executor',inn='0123456780',signer_name='Synthetic signer')
            offering = ServiceOffering(name='Synthetic service',direction=Direction.TRAFFIC_JET,default_billing_type=BillingType.ONE_TIME)
            manager = User(telegram_id=901,full_name='Synthetic manager',role=UserRole.SALES)
            session.add_all([executor,offering,manager,User(telegram_id=902,full_name='Synthetic PM',role=UserRole.PM),
                User(telegram_id=903,full_name='Synthetic disabled',role=UserRole.DISABLED)])
            await session.flush()
            contract = await session.get(Contract,self.contract_id)
            contract.executor_legal_entity_id,contract.total_amount = executor.id,Decimal('60000')
            contract.agreement_date,contract.start_date,contract.end_date = self.today-timedelta(days=5),self.today,self.today+timedelta(days=60)
            contract.subject,contract.terms_json = 'Synthetic service',{'billing_type':'one_time','direction':'Traffic Jet'}
            contract.file_docx_path = str(self.root/'source.docx')
            (await session.get(Project,self.project_id)).assigned_sales_id = manager.id
            service = ContractService(contract_id=contract.id,service_offering_id=offering.id,amount=Decimal('60000'),currency='RUB',billing_type=BillingType.ONE_TIME)
            obligation = Obligation(contract_id=contract.id,stage_name='Synthetic stage',due_date=self.today+timedelta(days=10),
                period_start=self.today,period_end=self.today+timedelta(days=60),amount_due=Decimal('60000'),amount_paid=0,currency='RUB')
            session.add_all([service,obligation]); await session.flush()
            self.service_id,self.obligation_id = service.id,obligation.id

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    def text(self,*,future=False,price=True):
        day = self.today+timedelta(days=1) if future else self.today
        text = f'дата = {self.today:%d.%m.%Y}\nвступает = {day:%d.%m.%Y}\nпункт 3.1 = Стоимость 70000 рублей.'
        if price:
            text += f'\nсумма = 70000\nуслуга {self.service_id} = 70000\nэтап {self.obligation_id} = {self.today+timedelta(days=10):%d.%m.%Y} | 70000'
        return text

    async def preview(self,**kwargs):
        return await self.service.preview(100,self.contract_id,self.text(**kwargs),uuid4().hex)

    async def issue(self,**kwargs):
        key = await self.preview(**kwargs)
        async with self.sessions() as session:
            token = signature((await session.get(Addendum,key)).snapshot_json)
        await self.service.issue(100,key,token)
        return key,token

    async def signed(self,key):
        async with self.sessions() as session:
            row = await session.get(Addendum,key)
            payload = Path(row.file_docx_path).read_bytes()
        await self.service.upload(100,key,payload,'.docx',self.today.strftime('%d.%m.%Y'))
        async with self.sessions() as session:
            row = await session.get(Addendum,key)
            return signature({'snapshot':row.snapshot_json,'signed':row.signed_sha256,'date':str(row.signed_date)})

    async def test_owner_confirmation_replay_and_no_mutation_before_signatures(self):
        key,token = await self.issue()
        self.assertEqual(await self.service.issue(100,key,token),key)
        self.assertEqual(self.renderer.call_count,1)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Contract,self.contract_id)).total_amount,Decimal('60000'))
            self.assertEqual((await session.get(Addendum,key)).status,'draft')
        signed = await self.signed(key)
        await self.service.accept(100,key,signed)
        await self.service.accept(100,key,signed)
        async with self.sessions() as session:
            contract = await session.get(Contract,self.contract_id)
            self.assertEqual(contract.total_amount,Decimal('70000'))
            self.assertEqual(contract.version,1)
            self.assertEqual((await session.get(Obligation,self.obligation_id)).amount_due,Decimal('70000'))
            row = await session.get(Addendum,key)
            self.assertEqual(row.snapshot_json['before']['contract']['total_amount'],'60000.00')
            self.assertEqual(row.status,'applied')
        self.assertEqual(len((await self.repo.snapshot())['Допсоглашения']),1)

    async def test_staff_disabled_unknown_private_and_foreign_scope(self):
        for uid in (901,902,903,999):
            with self.assertRaises(InvoiceInputError):
                await self.service.preview(uid,self.contract_id,self.text(),uuid4().hex)
        with self.assertRaises(InvoiceInputError):
            await self.service.preview(100,self.contract_id,self.text(),uuid4().hex,private=False)
        key,_ = await self.issue()
        await self.service.view(901,key)
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).assigned_sales_id = None
        with self.assertRaises(InvoiceInputError):
            await self.service.view(901,key)
        async with self.sessions() as session:
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result=='denied')),0)

    async def test_payment_or_invoice_before_confirmation_protects_history(self):
        key,token = await self.issue()
        async with self.sessions.begin() as session:
            (await session.get(Obligation,self.obligation_id)).amount_paid = Decimal('1')
        with self.assertRaises(AddendumError):
            await self.signed(key)

    async def test_changed_requisites_invalidate_saved_preview(self):
        key = await self.preview()
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).address = 'Synthetic changed address'
            token = signature((await session.get(Addendum,key)).snapshot_json)
        with self.assertRaises(AddendumError):
            await self.service.issue(100,key,token)
        self.renderer.assert_not_called()

    async def test_delayed_activation_and_blocked_baseline(self):
        key,_ = await self.issue(future=True,price=False)
        token = await self.signed(key)
        await self.service.accept(100,key,token)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Addendum,key)).status,'scheduled')
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).address = 'Synthetic changed after approval'
        with patch('src.services.addenda.business_today',return_value=self.today+timedelta(days=1)):
            await self.service.activate_due()
        async with self.sessions() as session:
            self.assertEqual((await session.get(Addendum,key)).status,'blocked')
            self.assertEqual((await session.get(Contract,self.contract_id)).total_amount,Decimal('60000'))

    async def test_pdf_failure_rolls_back_document_and_archive_queue(self):
        key = await self.preview()
        async with self.sessions() as session:
            token = signature((await session.get(Addendum,key)).snapshot_json)
        self.renderer.side_effect = RuntimeError('Synthetic PDF failure')
        with self.assertRaises(RuntimeError):
            await self.service.issue(100,key,token)
        async with self.sessions() as session:
            self.assertEqual((await session.get(Addendum,key)).status,'preview')
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)),0)

    async def test_event_stage_changes_to_explicit_date_only_after_owner_accepts(self):
        async with self.sessions.begin() as session:
            stage = await session.get(Obligation,self.obligation_id)
            stage.due_date,stage.due_event,stage.due_offset_days,stage.due_day_type = None,'agreement_signed',3,'working'
        key,_ = await self.issue()
        screen = await self.service.view(100,key)
        self.assertIn('Привязка этого этапа к событию будет снята',screen.text)
        async with self.sessions() as session:
            self.assertIsNone((await session.get(Obligation,self.obligation_id)).due_date)
        token = await self.signed(key)
        await self.service.accept(100,key,token)
        async with self.sessions() as session:
            stage = await session.get(Obligation,self.obligation_id)
            self.assertEqual(stage.due_date,self.today+timedelta(days=10))
            self.assertIsNone(stage.due_event)
            self.assertEqual(stage.amount_due,Decimal('70000'))

    async def test_invoiced_event_stage_stays_protected(self):
        async with self.sessions.begin() as session:
            stage = await session.get(Obligation,self.obligation_id)
            stage.due_date,stage.due_event = None,'agreement_signed'
            session.add(AccountingDocument(contract_id=self.contract_id,obligation_id=stage.id,
                document_type=AccountingDocumentType.INVOICE,period_start=self.today,amount=stage.amount_due,
                status=AccountingDocumentStatus.ISSUED,number='SYNTHETIC-PROTECTED-EVENT'))
        with self.assertRaises(AddendumError):
            await self.preview()
