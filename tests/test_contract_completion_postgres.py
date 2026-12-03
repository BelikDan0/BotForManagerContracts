"""Transaction, permissions and replay tests in a disposable PostgreSQL schema."""
import asyncio
from datetime import timedelta
from pathlib import Path
import os
import unittest
from unittest.mock import patch

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from sqlalchemy import select,func
    from tests import test_closing_postgres as fixtures
    from src.integrations.bank_simulation import business_today
    from src.integrations.invoices import InvoiceInputError
    from src.models import (AccountingDocument,AccountingDocumentStatus,ClosingSubmission,ContractCompletion,
        Contract,DocumentArchiveJob,Obligation,Project,AuditLog,WorkStatus)


@unittest.skipUnless(URL,'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class CompletionPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.ClosingPostgresTests.asyncSetUp(self)
        patcher=patch('src.services.contract_completion.extract_document_text',return_value='Synthetic closing document text')
        patcher.start();self.addCleanup(patcher.stop)

    async def cleanup_database(self):await fixtures.ClosingPostgresTests.cleanup_database(self)
    async def preview(self,*args,**kwargs):return await fixtures.ClosingPostgresTests.preview(self,*args,**kwargs)
    async def create(self,*args,**kwargs):return await fixtures.ClosingPostgresTests.create(self,*args,**kwargs)

    async def upload(self,document_id,payload=b'%PDF-SYNTHETIC-SIGNED-COPY'):
        return await self.service.upload_signed(100,document_id,payload,'.pdf',business_today().strftime('%d.%m.%Y'))

    async def pay_all(self):
        async with self.sessions.begin() as session:
            for row in (await session.scalars(select(Obligation).where(Obligation.contract_id==self.contract_id))).all():
                row.amount_paid=row.amount_due

    async def ready(self):
        document=await self.create();submission=await self.upload(document)
        await self.service.review_signed(100,submission,True);await self.pay_all()
        return document,submission

    async def token(self):
        screen=await self.service.completion_view(100,self.contract_id)
        return next(action for _,action in screen.buttons if action.startswith('closing:complete:')).split(':')[-1]

    async def test_upload_requires_separate_owner_decision(self):
        document=await self.create();submission=await self.upload(document)
        async with self.sessions() as session:
            self.assertEqual((await session.get(AccountingDocument,document)).status,AccountingDocumentStatus.PREPARED)
            self.assertEqual((await session.get(ClosingSubmission,submission)).status,'pending')
            self.assertIsNone(await session.get(ContractCompletion,self.contract_id))
        await self.service.review_signed(100,submission,True)
        await self.service.review_signed(100,submission,True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(AccountingDocument,document)).status,AccountingDocumentStatus.SIGNED)
            self.assertEqual(await session.scalar(select(func.count()).select_from(DocumentArchiveJob).where(
                DocumentArchiveJob.kind=='closing_signed')),1)

    async def test_duplicate_upload_and_reject_then_new_copy(self):
        document=await self.create();first=await self.upload(document)
        self.assertEqual(await self.upload(document),first)
        await self.service.review_signed(100,first,False)
        with self.assertRaises(InvoiceInputError):await self.service.review_signed(100,first,True)
        second=await self.upload(document,b'%PDF-SYNTHETIC-SIGNED-SECOND-COPY')
        await self.service.review_signed(100,second,True)
        with self.assertRaises(InvoiceInputError):await self.service.upload_context(100,document)

    async def test_second_pending_copy_cannot_replace_accepted_copy(self):
        document=await self.create();first=await self.upload(document)
        second=await self.upload(document,b'%PDF-OTHER-SYNTHETIC-COPY')
        await self.service.review_signed(100,first,True)
        with self.assertRaises(InvoiceInputError):await self.service.review_signed(100,second,True)

    async def test_closed_contract_is_idempotent_and_archived(self):
        await self.ready();token=await self.token()
        await self.service.complete(100,self.contract_id,token)
        await self.service.complete(100,self.contract_id,token)
        async with self.sessions() as session:
            completion=await session.get(ContractCompletion,self.contract_id)
            self.assertIsNotNone(completion)
            self.assertEqual(len(completion.evidence_json['documents']),1)
            self.assertEqual((await session.get(Contract,self.contract_id)).registry_status.value,'archived')
            self.assertEqual((await session.get(Project,self.project_id)).work_status,WorkStatus.COMPLETED)
            self.assertEqual(await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='contract_completed')),1)
        snapshot=await self.repo.snapshot()
        self.assertIsNotNone(snapshot['Договоры'][0]['completed_at'])
        self.assertIsNotNone(snapshot['Закрывающие документы'][0]['signed_submission_id'])

    async def test_debt_blocks_even_with_accepted_signatures(self):
        document=await self.create();submission=await self.upload(document)
        await self.service.review_signed(100,submission,True)
        with self.assertRaises(InvoiceInputError):await self.service.complete(100,self.contract_id,'forged')
        self.assertIn('40000.00', (await self.service.completion_view(100,self.contract_id)).text)

    async def test_paid_without_accepted_copy_cannot_complete(self):
        await self.create();await self.pay_all()
        with self.assertRaises(InvoiceInputError):await self.service.complete(100,self.contract_id,'forged')

    async def test_stale_confirmation_after_money_change(self):
        await self.ready();token=await self.token()
        async with self.sessions.begin() as session:
            row=await session.scalar(select(Obligation).where(Obligation.contract_id==self.contract_id))
            row.amount_paid+=1
        with self.assertRaises(InvoiceInputError):await self.service.complete(100,self.contract_id,token)

    async def test_corrupted_signed_copy_blocks_download_and_completion(self):
        _,key=await self.ready();token=await self.token()
        async with self.sessions() as session:path=Path((await session.get(ClosingSubmission,key)).file_path)
        path.write_bytes(b'tampered')
        with self.assertRaises(InvoiceInputError):await self.service.signed_file(100,key)
        with self.assertRaises(InvoiceInputError):await self.service.complete(100,self.contract_id,token)

    async def test_mutations_and_signed_files_owner_only_in_private(self):
        document,key=await self.ready()
        for uid in (901,902,903,999):
            with self.assertRaises(InvoiceInputError):await self.service.upload_context(uid,document)
            with self.assertRaises(InvoiceInputError):await self.service.review_signed(uid,key,True)
            with self.assertRaises(InvoiceInputError):await self.service.signed_file(uid,key)
            with self.assertRaises(InvoiceInputError):await self.service.complete(uid,self.contract_id,'forged')
        with self.assertRaises(InvoiceInputError):await self.service.complete(100,self.contract_id,await self.token(),private=False)

    async def test_accept_reject_never_mutates_payments(self):
        document=await self.create();key=await self.upload(document)
        await self.service.review_signed(100,key,True)
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.sum(Obligation.amount_paid))),20000)

    async def test_future_signature_date_is_rejected(self):
        document=await self.create()
        with self.assertRaises(ValueError):await self.service.upload_signed(100,document,b'%PDF-X','.pdf',
            (business_today()+timedelta(days=1)).strftime('%d.%m.%Y'))

    async def test_signed_file_download_is_audited(self):
        _,key=await self.ready()
        content,suffix=await self.service.signed_file(100,key)
        self.assertEqual(suffix,'.pdf');self.assertTrue(content.startswith(b'%PDF'))
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action=='closing_signed_file_received')),1)

    async def test_parallel_completion_still_one_record(self):
        await self.ready();token=await self.token()
        await asyncio.gather(self.service.complete(100,self.contract_id,token),self.service.complete(100,self.contract_id,token))
        async with self.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(ContractCompletion)),1)

    async def test_access_revoked_before_read_blocks_old_buttons(self):
        await self.ready()
        await self.service.completion_view(901,self.contract_id)
        async with self.sessions.begin() as session:
            (await session.get(Project,self.project_id)).assigned_sales_id=None
        with self.assertRaises(InvoiceInputError):await self.service.completion_view(901,self.contract_id)

    async def test_another_draft_keeps_project_active(self):
        await self.ready()
        async with self.sessions.begin() as session:
            contract=await session.get(Contract,self.contract_id)
            other=Contract(project_id=self.project_id,contract_number='SYNTHETIC-SECOND-DRAFT',version=1,
                doc_type=contract.doc_type,status=type(contract.status).DRAFT,total_amount=100,currency='RUB',created_by=contract.created_by)
            session.add(other)
        await self.service.complete(100,self.contract_id,await self.token())
        async with self.sessions() as session:
            self.assertEqual((await session.get(Project,self.project_id)).work_status,WorkStatus.ACTIVE)
