"""Closing forms are idempotent, scoped, and independent of payments (isolated DB)."""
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
    from sqlalchemy import func,select
    from tests import test_sheets_sync_postgres as fixtures
    from src.integrations.bank_simulation import business_today
    from src.integrations.closing_documents import ClosingInputError,render_closing_docx
    from src.integrations.invoices import InvoiceInputError
    from src.models import (AccountingDocument,AccountingDocumentStatus,AgencyLegalEntity,ClosingCase,
        Contract,DocumentArchiveJob,Obligation,Project,User,UserRole)
    from src.services.closing_documents import ClosingService


@unittest.skipUnless(URL,'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class ClosingPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.settings=SimpleNamespace(act_template_path=None,upd_template_path=None,libreoffice_path=None,
            google_drive_sync_enabled=False,google_drive_folder_id='')
        self.service=ClosingService(self.sessions,self.settings,self.root)
        def generate(snapshot,directory,**kwargs):
            word=render_closing_docx(snapshot,Path(directory)/(snapshot['kind']+'.docx'))
            pdf=word.with_suffix('.pdf');pdf.write_bytes(b'%PDF-SYNTHETIC-TRANSACTION-FIXTURE')
            return word,pdf
        patcher=patch('src.services.closing_documents.generate_closing_files',side_effect=generate)
        self.renderer=patcher.start();self.addCleanup(patcher.stop)
        async with self.sessions.begin() as session:
            today=business_today();start=today-timedelta(days=30);end=today-timedelta(days=1)
            executor=AgencyLegalEntity(name='Synthetic executor',inn='0123456780',address='Synthetic address 2',signer_name='Synthetic signer 2')
            sales=User(telegram_id=901,full_name='Synthetic sales',role=UserRole.SALES)
            session.add_all([executor,sales,User(telegram_id=902,full_name='Synthetic PM',role=UserRole.PM),
                User(telegram_id=903,full_name='Synthetic disabled',role=UserRole.DISABLED)])
            await session.flush()
            contract=await session.get(Contract,self.contract_id)
            contract.start_date,contract.end_date,contract.executor_legal_entity_id=start,end,executor.id
            contract.subject,contract.total_amount='Synthetic service',Decimal('60000')
            project=await session.get(Project,self.project_id)
            project.address,project.signer_name,project.assigned_sales_id='Synthetic address 1','Synthetic signer 1',sales.id
            session.add_all([Obligation(contract_id=contract.id,stage_name='Synthetic advance',amount_due=Decimal('30000'),
                amount_paid=Decimal('20000'),currency='RUB',due_date=start,period_start=start,period_end=end),
                Obligation(contract_id=contract.id,stage_name='Synthetic balance',amount_due=Decimal('30000'),amount_paid=0,
                    currency='RUB',due_date=end,period_start=start,period_end=end)])
        async with self.sessions() as session:
            contract=await session.get(Contract,self.contract_id)
            self.period=(await self.service.periods(session,contract))[0]

    async def cleanup_database(self):await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def preview(self,kind='act',tax='none'):
        screen=await self.service.preview(100,self.contract_id,self.period.key,kind,'period_closed',business_today().isoformat(),tax)
        callback=next(a for _,a in screen.buttons if a.startswith('closing:issue:'))
        _,_,key,revision=callback.split(':')
        return int(key),int(revision)

    async def create(self,kind='act'):
        key,revision=await self.preview(kind)
        return await self.service.issue(100,key,revision)

    async def test_create_act_full_amount_without_marking_payment_or_signature(self):
        document_id=await self.create()
        async with self.sessions() as session:
            document=await session.get(AccountingDocument,document_id)
            self.assertEqual(document.amount,Decimal('60000'))
            self.assertEqual(document.status,AccountingDocumentStatus.PREPARED)
            self.assertEqual(await session.scalar(select(func.sum(Obligation.amount_paid))),Decimal('20000'))
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)),2)
            self.assertEqual((await session.get(Contract,self.contract_id)).registry_status.value,'active')
        snapshot=await self.repo.snapshot()
        self.assertEqual(len(snapshot['Закрывающие документы']),1)
        self.assertEqual(snapshot['Закрывающие документы'][0]['basis_event'],'period_closed')

    async def test_replay_and_alternative_type_do_not_create_second_closure(self):
        key,revision=await self.preview('act')
        first=await self.service.issue(100,key,revision)
        self.assertEqual(await self.service.issue(100,key,revision),first)
        screen=await self.service.preview(100,self.contract_id,self.period.key,'upd','period_closed',business_today().isoformat(),'none')
        self.assertTrue(any(action==f'closing:view:{first}' for _,action in screen.buttons))
        self.assertEqual(self.renderer.call_count,1)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(AccountingDocument)),1)

    async def test_changed_preview_revision_cannot_be_confirmed_from_old_button(self):
        key,old_revision=await self.preview('act','none')
        _,new_revision=await self.preview('act','inc20_00')
        self.assertGreater(new_revision,old_revision)
        with self.assertRaises(ClosingInputError):await self.service.issue(100,key,old_revision)
        self.renderer.assert_not_called()

    async def test_requisites_change_invalidates_preview(self):
        key,revision=await self.preview()
        async with self.sessions.begin() as session:
            project=await session.get(Project,self.project_id);project.address='Synthetic changed address'
        with self.assertRaises(ClosingInputError):await self.service.issue(100,key,revision)
        self.renderer.assert_not_called()

    async def test_pdf_failure_rolls_back_and_preserves_draft(self):
        key,revision=await self.preview()
        self.renderer.side_effect=RuntimeError('Synthetic PDF failure')
        with self.assertRaises(RuntimeError):await self.service.issue(100,key,revision)
        async with self.sessions() as session:
            self.assertIsNone((await session.get(ClosingCase,key)).document_id)
            self.assertEqual(await session.scalar(select(func.count()).select_from(AccountingDocument)),0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob)),0)

    async def test_upd_two_stays_prepared_and_download_scoped(self):
        document_id=await self.create('upd')
        async with self.sessions() as session:
            document=await session.get(AccountingDocument,document_id)
            self.assertEqual(document.snapshot_json['upd_status'],'2')
            self.assertEqual(document.status,AccountingDocumentStatus.PREPARED)
        self.assertTrue((await self.service.file(901,document_id,'docx')).startswith(b'PK'))
        async with self.sessions.begin() as session:
            project=await session.get(Project,self.project_id);project.assigned_sales_id=None
        with self.assertRaises(InvoiceInputError):await self.service.file(901,document_id,'docx')
        self.assertTrue((await self.service.file(902,document_id,'pdf')).startswith(b'%PDF-'))

    async def test_owner_confirmation_and_private_chat_required(self):
        for uid in (901,902,903,999):
            with self.assertRaises(InvoiceInputError):
                await self.service.preview(uid,self.contract_id,self.period.key,'act','period_closed',business_today().isoformat(),'none')
        with self.assertRaises(InvoiceInputError):
            await self.service.preview(100,self.contract_id,self.period.key,'act','period_closed',business_today().isoformat(),'none',private=False)

    async def test_modification_of_stored_file_blocks_receipt(self):
        key=await self.create()
        async with self.sessions() as session:
            path=Path((await session.get(AccountingDocument,key)).file_path)
        path.write_bytes(b'%PDF-CHANGED')
        with self.assertRaises(InvoiceInputError):await self.service.file(100,key,'pdf')
