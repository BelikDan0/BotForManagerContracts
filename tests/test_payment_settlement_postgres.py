"""Transactional acceptance: real PostgreSQL, disposable schema, no application DB fallback."""
import asyncio
from datetime import timedelta
from decimal import Decimal
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import func, select
    from tests import test_sheets_sync_postgres as fixtures
    from src.integrations.assistant_query import AssistantQuery
    from src.integrations.bank_simulation import Receipt, business_today
    from src.integrations.payment_settlement import SettlementError
    from src.models import (AccountingDocument,AccountingDocumentStatus,AccountingDocumentType,AuditLog,Brand,Contract,
        ContractCompletion,ContractStatus,DocType,InvoiceAndPayment,Obligation,PaymentAllocation,PaymentDecision,
        PaymentNotification,PaymentRecordStatus,PaymentRefund,PaymentRefundLine,PaymentStatus,Project,ReminderDelivery,User,UserRole)
    from src.services.assistant_repository import AssistantRepository
    from src.services.bank_simulation import BankSimulationService
    from src.services.payment_notifications import PaymentNotificationWorker
    from src.services.payment_settlement import PaymentSettlementService
    from src.services.reminders import ReminderWorker


@unittest.skipUnless(URL,'TEST_DATABASE_URL is required; tests use an isolated migrated schema')
class PaymentSettlementPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        self.bank=BankSimulationService(self.sessions,enabled=True)
        self.service=PaymentSettlementService(self.sessions,self.bank)
        self.today=business_today()
        async with self.sessions.begin() as session:
            user=User(telegram_id=901,full_name='Synthetic sales A',role=UserRole.SALES)
            other=User(telegram_id=902,full_name='Synthetic sales B',role=UserRole.SALES)
            session.add_all([user,other,User(telegram_id=903,full_name='Synthetic PM',role=UserRole.PM),
                User(telegram_id=904,full_name='Synthetic disabled',role=UserRole.DISABLED)])
            await session.flush()
            project=await session.get(Project,self.project_id); project.assigned_sales_id=user.id
            foreign=Project(brand_id=project.brand_id,legal_entity_name='Synthetic foreign company',inn='9876543210',assigned_sales_id=other.id)
            session.add(foreign);await session.flush(); self.foreign_project=foreign.id
            contract=Contract(project_id=foreign.id,contract_number='SYNTHETIC-FOREIGN',doc_type=DocType.CONTRACT,
                status=ContractStatus.SIGNED,total_amount=Decimal('10000'),created_by=self.owner_id)
            session.add(contract);await session.flush();self.foreign_contract=contract.id
            first=Obligation(contract_id=self.contract_id,stage_name='Synthetic first',amount_due=Decimal('30000'),amount_paid=0,
                due_date=self.today-timedelta(days=3),currency='RUB')
            second=Obligation(contract_id=contract.id,stage_name='Synthetic second',amount_due=Decimal('10000'),amount_paid=0,
                due_date=self.today-timedelta(days=3),currency='RUB')
            session.add_all([first,second]);await session.flush();self.first,self.second=first.id,second.id
            one=AccountingDocument(contract_id=self.contract_id,obligation_id=first.id,document_type=AccountingDocumentType.INVOICE,
                period_start=self.today,amount=Decimal('30000'),status=AccountingDocumentStatus.ISSUED,number='SYN-INVOICE-A',
                snapshot_json={'amount_paid_at_issue':'0.00'})
            two=AccountingDocument(contract_id=contract.id,obligation_id=second.id,document_type=AccountingDocumentType.INVOICE,
                period_start=self.today,amount=Decimal('10000'),status=AccountingDocumentStatus.ISSUED,number='SYN-INVOICE-B',
                snapshot_json={'amount_paid_at_issue':'0.00'})
            session.add_all([one,two]);await session.flush(); self.invoice_a,self.invoice_b=one.id,two.id
        receipt=Receipt('demo:custom:split-test','Synthetic payer','0123456789',Decimal('45000'),self.today,
            'Оплата по счетам SYN-INVOICE-A и SYN-INVOICE-B')
        await self.bank.receive(100,receipt);await self.bank.sync(100)
        async with self.sessions() as session:
            self.payment_id=await session.scalar(select(InvoiceAndPayment.id).where(InvoiceAndPayment.bank_operation_id==receipt.operation_id))

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    def split_text(self):
        return f'счёт {self.invoice_a} = 30000\nсчёт {self.invoice_b} = 10000\nостаток = 5000\nоснование = Получено письмо с разбивкой и подтверждением оплаты за другое юрлицо'

    async def preview(self,text=None,*,kind='allocation',request=None):
        screen=await self.service.preview(100,self.payment_id,kind,text or self.split_text(),request or uuid4().hex)
        callback=next(c for _,c in screen.buttons if c.startswith('settle:confirm:'))
        _,_,key,token=callback.split(':')
        return int(key),token

    async def split(self):
        key,token=await self.preview();await self.service.confirm(100,key,token)
        return key,token

    async def allocations(self):
        async with self.sessions() as session:
            return list((await session.scalars(select(PaymentAllocation).where(PaymentAllocation.payment_id==self.payment_id).order_by(PaymentAllocation.id))).all())

    async def paid(self):
        async with self.sessions() as session:
            return [await session.scalar(select(Obligation.amount_paid).where(Obligation.id==key)) for key in (self.first,self.second)]

    async def refund_preview(self,allocation_id=None,value='5000',*,excess='0',operation='SYN-REFUND-1'):
        text=f'операция = {operation}\nдата = {self.today:%d.%m.%Y}\nпереплата = {excess}\nоснование = Возврат выполнен вне бота, реквизиты получателя и выписка проверены'
        if allocation_id:
            text+=f'\nзачёт {allocation_id} = {value}'
        return await self.preview(text,kind='refund')

    async def test_no_guessing_then_exact_split_and_replay(self):
        self.assertEqual(await self.paid(),[0,0])
        key,token=await self.preview()
        self.assertEqual(await self.paid(),[0,0])
        await asyncio.gather(*(self.service.confirm(100,key,token) for _ in range(3)))
        self.assertEqual(await self.paid(),[Decimal('30000'),Decimal('10000')])
        async with self.sessions() as session:
            p=await session.get(InvoiceAndPayment,self.payment_id)
            self.assertEqual(p.distribution_json['excess'],'5000.00')
            self.assertIsNone(p.distribution_json['contract_id'])
            self.assertEqual(len(await self.allocations()),2)
        await self.bank.sync(100,replay=True)
        self.assertEqual(await self.paid(),[Decimal('30000'),Decimal('10000')])

    async def test_owner_private_unknown_disabled_and_staff_denials_are_audited(self):
        for uid in (901,902,903,904,999):
            with self.assertRaises(PermissionError):await self.service.preview(uid,self.payment_id,'allocation',self.split_text(),uuid4().hex)
            with self.assertRaises(PermissionError):await self.service.view(uid,self.payment_id)
        with self.assertRaises(PermissionError):
            await self.service.preview(100,self.payment_id,'allocation',self.split_text(),uuid4().hex,private=False)
        self.assertEqual(await self.paid(),[0,0])
        async with self.sessions() as session:
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result=='denied')),0)

    async def test_stale_preview_cannot_consume_changed_invoice_balance(self):
        key,token=await self.preview()
        async with self.sessions.begin() as session:
            (await session.get(Obligation,self.first)).amount_paid=Decimal('1')
        with self.assertRaises(SettlementError):await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[Decimal('1'),0])

    async def test_amounts_must_include_explicit_leftover_and_invoice_cannot_be_overpaid(self):
        for text in [self.split_text().replace('остаток = 5000','остаток = 0'),
                     self.split_text().replace('= 30000','= 30001').replace('остаток = 5000','остаток = 4999')]:
            with self.assertRaises(SettlementError):await self.preview(text)
        self.assertEqual(await self.paid(),[0,0])

    async def test_partial_refund_preserves_gross_receipt_and_rearms_reminders(self):
        await self.split();allocation=(await self.allocations())[0]
        async with self.sessions.begin() as session:
            session.add(ReminderDelivery(obligation_id=self.first,due_date=self.today-timedelta(days=3),stage='late',
                user_id=self.owner_id,status='sent',attempts=1,cycle=0))
        key,token=await self.refund_preview(allocation.id,'5000')
        await self.service.confirm(100,key,token);await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[Decimal('25000'),Decimal('10000')])
        async with self.sessions() as session:
            p=await session.get(InvoiceAndPayment,self.payment_id)
            self.assertEqual(p.amount,Decimal('45000'))
            self.assertEqual(p.status,PaymentRecordStatus.CONFIRMED)
            self.assertEqual(p.distribution_json['refunded'],'5000.00')
            self.assertEqual((await session.get(Obligation,self.first)).reminder_cycle,1)
            self.assertEqual((await session.get(Project,self.project_id)).payment_status,PaymentStatus.DEBT)
            self.assertEqual((await session.get(Project,self.project_id)).work_status.value,'в работе')
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentRefund)),1)
        from datetime import datetime,time,timezone
        worker=ReminderWorker(self.sessions,AsyncMock(),hour=0)
        await worker.plan(datetime.combine(self.today,time(12),tzinfo=timezone.utc))
        async with self.sessions() as session:
            self.assertGreater(await session.scalar(select(func.count()).select_from(ReminderDelivery).where(
                ReminderDelivery.obligation_id==self.first,ReminderDelivery.cycle==1)),0)

    async def test_returning_only_excess_does_not_reopen_paid_stages(self):
        await self.split();key,token=await self.refund_preview(excess='5000')
        await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[Decimal('30000'),Decimal('10000')])
        async with self.sessions() as session:
            self.assertEqual((await session.get(Obligation,self.first)).reminder_cycle,0)
            self.assertEqual((await session.get(InvoiceAndPayment,self.payment_id)).distribution_json['excess'],'0.00')

    async def test_full_refund_and_bank_replay_do_not_credit_again(self):
        await self.split();rows=await self.allocations()
        text=f'операция = SYN-FULL-REFUND\nдата = {self.today:%d.%m.%Y}\nпереплата = 5000\nоснование = Полный возврат выполнен'
        text+=''.join(f'\nзачёт {a.id} = {a.amount}' for a in rows)
        key,token=await self.preview(text,kind='refund');await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[0,0])
        async with self.sessions() as session:
            p=await session.get(InvoiceAndPayment,self.payment_id)
            self.assertEqual(p.status,PaymentRecordStatus.REFUNDED)
            self.assertEqual(p.amount,Decimal('45000'))
        await self.bank.sync(100,replay=True)
        self.assertEqual(await self.paid(),[0,0])

    async def test_refund_bank_id_is_unique_and_cannot_equal_original_receipt_id(self):
        await self.split();a=(await self.allocations())[0]
        with self.assertRaises(SettlementError):
            await self.refund_preview(a.id,operation='demo:custom:split-test')
        key,token=await self.refund_preview(a.id);await self.service.confirm(100,key,token)
        with self.assertRaises(SettlementError):await self.refund_preview(a.id)
        self.assertEqual(await self.paid(),[Decimal('25000'),Decimal('10000')])

    async def test_two_previews_cannot_return_the_same_available_money_twice(self):
        await self.split();a=(await self.allocations())[0]
        first=await self.refund_preview(a.id,'20000',operation='SYN-REF-1')
        second=await self.refund_preview(a.id,'20000',operation='SYN-REF-2')
        await self.service.confirm(100,*first)
        with self.assertRaises(SettlementError):await self.service.confirm(100,*second)
        self.assertEqual(await self.paid(),[Decimal('10000'),Decimal('10000')])

    async def test_outbox_failure_rolls_back_the_whole_money_decision(self):
        key,token=await self.preview()
        with patch.object(self.service,'notify',side_effect=RuntimeError('Synthetic outbox failure')):
            with self.assertRaises(RuntimeError):await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[0,0])
        async with self.sessions() as session:
            self.assertEqual((await session.get(PaymentDecision,key)).status,'preview')
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentAllocation)),0)
        await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[Decimal('30000'),Decimal('10000')])

    async def test_sales_search_and_notifications_never_contain_foreign_part_or_total(self):
        await self.split()
        repo=AssistantRepository(self.sessions,storage_root=Path('/tmp/synthetic'),read_document=lambda _: '')
        answer=await repo.search(901,AssistantQuery('payments'))
        self.assertIn('30000.00',answer.text)
        self.assertNotIn('45000',answer.text)
        self.assertNotIn('10000',answer.text)
        self.assertNotIn('foreign',answer.text)
        async with self.sessions() as session:
            user=await session.scalar(select(User).where(User.telegram_id==901))
            body='\n'.join((await session.scalars(select(PaymentNotification.body).where(
                PaymentNotification.user_id==user.id,PaymentNotification.kind.like('settlement:%')))).all())
            self.assertIn('30000.00',body);self.assertNotIn('foreign',body);self.assertNotIn('45000',body)
            project=await session.get(Project,self.project_id)
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).assigned_sales_id=None
        answer=await repo.search(901,AssistantQuery('payments'))
        self.assertNotIn('30000',answer.text)

    async def test_legacy_allocation_restore_never_recredits_and_refund_is_possible(self):
        async with self.sessions.begin() as session:
            p=await session.get(InvoiceAndPayment,self.payment_id)
            p.status=PaymentRecordStatus.CONFIRMED;p.ledger_version=0;p.obligation_id=self.first
            p.distribution_json={'purpose':'Legacy synthetic receipt','contract_id':self.contract_id,
                'allocations':[{'obligation_id':self.first,'amount':'30000.00'}],'excess':'15000.00'}
            (await session.get(Obligation,self.first)).amount_paid=Decimal('30000')
        await self.service.view(100,self.payment_id);await self.service.view(100,self.payment_id)
        self.assertEqual(await self.paid(),[Decimal('30000'),0])
        self.assertEqual(len(await self.allocations()),1)
        key,token=await self.refund_preview((await self.allocations())[0].id,'5000')
        await self.service.confirm(100,key,token)
        self.assertEqual(await self.paid(),[Decimal('25000'),0])

    async def test_refund_after_completion_preserves_historical_evidence_and_archive_decision(self):
        await self.split()
        async with self.sessions.begin() as session:
            session.add(ContractCompletion(contract_id=self.contract_id,evidence_json={'synthetic':'historical'},closed_by=self.owner_id))
        key,token=await self.refund_preview((await self.allocations())[0].id,'5000')
        await self.service.confirm(100,key,token)
        async with self.sessions() as session:
            self.assertEqual((await session.get(ContractCompletion,self.contract_id)).evidence_json,{'synthetic':'historical'})
            self.assertEqual((await session.get(Project,self.project_id)).payment_status,PaymentStatus.DEBT)

    async def test_exports_keep_receipt_refund_and_each_invoice_part_separate(self):
        await self.split();key,token=await self.refund_preview((await self.allocations())[0].id,'5000')
        await self.service.confirm(100,key,token)
        snapshot=await self.repo.snapshot()
        self.assertEqual(len(snapshot['Распределение оплат']),2)
        self.assertEqual(len(snapshot['Возвраты']),1)
        self.assertEqual(len(snapshot['Части возвратов']),1)
        self.assertEqual(snapshot['Поступления'][0]['amount'],Decimal('45000'))
        self.assertEqual(snapshot['Поступления'][0]['refunded_amount'],Decimal('5000'))
        self.assertEqual(sum(r['net_amount'] for r in snapshot['Распределение оплат']),Decimal('35000'))
