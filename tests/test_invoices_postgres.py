"""Invoice transactions/RBAC/links in a disposable migrated PostgreSQL schema."""
from datetime import timedelta
from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import func, select
    from tests import test_sheets_sync_postgres as fixtures
    from src.integrations.bank_simulation import business_today
    from src.integrations.invoices import InvoiceInputError, render_invoice_docx
    from src.models import (AccountingDocument, AgencyLegalEntity, AuditLog, Contract, DocumentArchiveJob,
        InvoiceAndPayment, Obligation, Project, User, UserRole)
    from src.services.bank_simulation import BankSimulationService
    from src.services.invoices import InvoiceService


@unittest.skipUnless(URL, 'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class InvoicePostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        temp=TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        settings=SimpleNamespace(libreoffice_path=None, google_drive_sync_enabled=False, google_drive_folder_id='',bank_simulation_enabled=True)
        self.service=InvoiceService(self.sessions,settings,self.root)
        self.bank=BankSimulationService(self.sessions,enabled=True)
        def generate(snapshot,directory,**kwargs):
            word=render_invoice_docx(snapshot,Path(directory)/'invoice.docx')
            pdf=word.with_suffix('.pdf'); pdf.write_bytes(b'%PDF-SYNTHETIC-TRANSACTION-FIXTURE')
            return word,pdf
        self.renderer=patch('src.services.invoices.generate_invoice_files',side_effect=generate)
        self.render_mock=self.renderer.start(); self.addCleanup(self.renderer.stop)
        async with self.sessions.begin() as session:
            executor=AgencyLegalEntity(name='Synthetic executor',inn='0123456780',signer_name='Synthetic signer',
                bank_details=dict(bank_name='Synthetic bank',account='00123456789012345678',
                    correspondent_account='00123456789012345679',bik='001234567'))
            sales=User(telegram_id=901,full_name='Synthetic sales',role=UserRole.SALES)
            session.add_all([executor,sales,User(telegram_id=902,full_name='Synthetic PM',role=UserRole.PM),
                User(telegram_id=903,full_name='Synthetic disabled',role=UserRole.DISABLED)])
            await session.flush()
            contract=await session.get(Contract,self.contract_id); contract.executor_legal_entity_id=executor.id
            project=await session.get(Project,self.project_id); project.assigned_sales_id=sales.id
            stages=[Obligation(contract_id=self.contract_id,stage_name=f'Synthetic stage {i}',
                amount_due=Decimal('30000'),amount_paid=0,currency='RUB',due_date=business_today()+timedelta(days=i),
                period_start=business_today().replace(day=1)) for i in (1,2)]
            session.add_all(stages); await session.flush()
            self.first,self.second=stages[0].id,stages[1].id

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def create(self,stage=None):
        stage=stage or self.first
        preview=await self.service.preview(100,stage,'none')
        callback=next(action for _,action in preview.buttons if action.startswith('bill:issue:'))
        _,_,key,tax,signature=callback.split(':')
        return await self.service.issue(100,int(key),tax,signature)

    async def test_invoice_issued_once_and_two_stages_in_one_month(self):
        key=await self.create()
        self.assertEqual(await self.service.issue(100,self.first,'none','old-signature'),key)
        other=await self.create(self.second)
        self.assertNotEqual(key,other)
        self.assertEqual(self.render_mock.call_count,2)
        async with self.sessions() as session:
            rows=(await session.scalars(select(AccountingDocument))).all()
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0].period_start,rows[1].period_start)
            self.assertEqual(await session.scalar(select(func.sum(Obligation.amount_paid))),0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)),4)
        snapshot=await self.repo.snapshot()
        self.assertEqual(len(snapshot['Счета']),2)
        self.assertTrue(all(row['status'].value=='issued' for row in snapshot['Счета']))

    async def test_stale_payment_preview_cannot_be_issued(self):
        screen=await self.service.preview(100,self.first,'none')
        callback=next(a for _,a in screen.buttons if a.startswith('bill:issue:'))
        signature=callback.split(':')[-1]
        async with self.sessions.begin() as session:
            stage=await session.get(Obligation,self.first);stage.amount_paid=Decimal('10000')
        with self.assertRaises(InvoiceInputError):
            await self.service.issue(100,self.first,'none',signature)
        self.render_mock.assert_not_called()

    async def test_generation_failure_rolls_back_and_can_retry(self):
        self.render_mock.side_effect=RuntimeError('Synthetic PDF failure')
        with self.assertRaises(RuntimeError): await self.create()
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(AccountingDocument)),0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)),0)
            self.assertGreater(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.result=='failed')),0)
        self.assertEqual(list(self.root.rglob('invoice.docx')),[])

    async def test_files_are_scoped_and_revoked_assignment_takes_effect(self):
        key=await self.create()
        content=await self.service.file(901,key,'docx')
        self.assertTrue(content.startswith(b'PK'))
        self.assertTrue((await self.service.file(902,key,'pdf')).startswith(b'%PDF-'))
        async with self.sessions.begin() as session:
            project=await session.get(Project,self.project_id);project.assigned_sales_id=None
        with self.assertRaises(InvoiceInputError): await self.service.file(901,key,'pdf')
        for uid in (903,999):
            with self.assertRaises(InvoiceInputError): await self.service.view(uid,key)

    async def test_owner_confirmation_required(self):
        for uid in (901,902,903,999):
            with self.assertRaises(InvoiceInputError): await self.service.preview(uid,self.first,'none')
            with self.assertRaises(InvoiceInputError): await self.service.issue(uid,self.first,'none','forged')
        with self.assertRaises(InvoiceInputError): await self.service.preview(100,self.first,'none',private=False)

    async def test_file_modification_stops_download(self):
        key=await self.create()
        async with self.sessions() as session:
            row=await session.get(AccountingDocument,key);path=Path(row.file_path)
        path.write_bytes(b'%PDF-CHANGED')
        with self.assertRaises(InvoiceInputError): await self.service.file(100,key,'pdf')

    async def test_invoice_payment_targets_its_stage_not_oldest_debt(self):
        key=await self.create(self.second)
        receipt=await self.service.test_receipt(100,key,'a'*32)
        await self.bank.receive(100,receipt)
        self.assertEqual((await self.service.test_receipt(100,key,'a'*32)).operation_id,receipt.operation_id)
        await self.bank.sync(100)
        await self.bank.sync(100,replay=True)
        async with self.sessions() as session:
            first=await session.get(Obligation,self.first); second=await session.get(Obligation,self.second)
            invoice=await session.get(AccountingDocument,key)
            payment=await session.scalar(select(InvoiceAndPayment))
            self.assertEqual(first.amount_paid,0)
            self.assertEqual(second.amount_paid,Decimal('30000'))
            self.assertEqual(payment.invoice_number,invoice.number)
            self.assertEqual(payment.distribution_json['invoice_id'],key)
            self.assertEqual(await session.scalar(select(func.count()).select_from(InvoiceAndPayment)),1)
