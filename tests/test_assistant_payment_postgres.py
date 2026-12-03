"""Financial search from actual scoped schedules, in a disposable test schema."""
from datetime import timedelta
from decimal import Decimal
import os
from pathlib import Path
import unittest

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from tests import test_sheets_sync_postgres as fixtures
    from src.integrations.assistant_query import AssistantQuery
    from src.integrations.bank_simulation import business_today
    from src.models import (AccountingDocument, AccountingDocumentStatus, AccountingDocumentType,
        Contract, ContractStatus, DocType, Obligation, PaymentStatus, Project, User, UserRole)
    from src.services.assistant_repository import AssistantRepository


@unittest.skipUnless(URL,'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class AssistantPaymentPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        self.search=AssistantRepository(self.sessions,storage_root=Path('/tmp/synthetic'),read_document=lambda _: '')
        async with self.sessions.begin() as session:
            first=await session.get(Contract,self.contract_id);first.total_amount=Decimal('60000')
            project=await session.get(Project,self.project_id)
            project.payment_status=PaymentStatus.DEBT
            sales=User(telegram_id=901,full_name='Synthetic sales',role=UserRole.SALES)
            session.add(sales);await session.flush();project.assigned_sales_id=sales.id
            self.partial=Contract(project_id=project.id,contract_number='SYN-PARTIAL',version=1,
                doc_type=DocType.CONTRACT,status=ContractStatus.SIGNED,total_amount=60000,created_by=self.owner_id)
            self.unpaid=Contract(project_id=project.id,contract_number='SYN-UNPAID',version=1,
                doc_type=DocType.CONTRACT,status=ContractStatus.SIGNED,total_amount=60000,created_by=self.owner_id)
            no_plan=Contract(project_id=project.id,contract_number='SYN-NOPLAN',version=1,
                doc_type=DocType.CONTRACT,status=ContractStatus.SIGNED,total_amount=60000,created_by=self.owner_id)
            draft=Contract(project_id=project.id,contract_number='SYN-DRAFT',version=1,
                doc_type=DocType.CONTRACT,status=ContractStatus.DRAFT,total_amount=60000,created_by=self.owner_id)
            session.add_all([self.partial,self.unpaid,no_plan,draft]);await session.flush()
            today=business_today()
            def stage(contract_id,name,due,paid,days):
                return Obligation(contract_id=contract_id,stage_name=name,amount_due=Decimal(due),amount_paid=Decimal(paid),
                                  currency='RUB',due_date=today+timedelta(days=days))
            session.add_all([stage(first.id,'Synthetic paid','60000','60000',-2),
                stage(self.partial.id,'Synthetic advance','30000','30000',-2),
                stage(self.partial.id,'Synthetic balance','30000','0',-1),
                stage(self.unpaid.id,'Synthetic expected','60000','0',2),
                stage(draft.id,'Synthetic draft','60000','60000',-2)])
            foreign=Project(brand_id=project.brand_id,legal_entity_name='Synthetic foreign company',inn='0123456790')
            session.add(foreign);await session.flush()
            foreign_contract=Contract(project_id=foreign.id,contract_number='SYN-FOREIGN',version=1,doc_type=DocType.CONTRACT,
                                      status=ContractStatus.SIGNED,total_amount=60000,created_by=self.owner_id)
            session.add(foreign_contract);await session.flush()
            session.add(stage(foreign_contract.id,'Synthetic paid foreign','60000','60000',-2))

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def test_paid_contract_not_confused_with_global_project_debt(self):
        result=await self.search.search(901,AssistantQuery('contracts',payment_state='paid'))
        self.assertIn('SYNTHETIC-1',result.text)
        for excluded in ('SYN-PARTIAL','SYN-UNPAID','SYN-NOPLAN','SYN-DRAFT','SYN-FOREIGN'):
            self.assertNotIn(excluded,result.text)
        self.assertIn('60000.00',result.text)
        self.assertIn('остаток: 0.00',result.text)

    async def test_partial_unpaid_and_debt_are_distinct(self):
        partial=await self.search.search(901,AssistantQuery('contracts',payment_state='partial'))
        self.assertIn('SYN-PARTIAL',partial.text);self.assertNotIn('SYN-UNPAID',partial.text)
        unpaid=await self.search.search(901,AssistantQuery('contracts',payment_state='unpaid'))
        self.assertIn('SYN-UNPAID',unpaid.text);self.assertNotIn('SYN-PARTIAL',unpaid.text)
        debt=await self.search.search(901,AssistantQuery('contracts',payment_state='debt'))
        self.assertIn('SYN-PARTIAL',debt.text);self.assertNotIn('SYN-UNPAID',debt.text)

    async def test_invoice_paid_after_issue_baseline(self):
        from sqlalchemy import select
        async with self.sessions.begin() as session:
            stage=await session.scalar(select(Obligation).where(Obligation.contract_id==self.unpaid.id))
            stage.amount_paid=Decimal('20000')
            invoice=AccountingDocument(contract_id=self.unpaid.id,obligation_id=stage.id,
                document_type=AccountingDocumentType.INVOICE,period_start=business_today(),amount=Decimal('40000'),
                status=AccountingDocumentStatus.ISSUED,number='SYN-INVOICE',snapshot_json={'amount_paid_at_issue':'20000.00'})
            session.add(invoice);await session.flush();stage_id=stage.id
        unpaid=await self.search.search(901,AssistantQuery('invoices',payment_state='unpaid'))
        self.assertIn('SYN-INVOICE',unpaid.text);self.assertIn('Учтено оплаты: 0.00',unpaid.text)
        async with self.sessions.begin() as session:
            stage=await session.get(Obligation,stage_id);stage.amount_paid=Decimal('30000')
        partial=await self.search.search(901,AssistantQuery('invoices',payment_state='partial'))
        self.assertIn('SYN-INVOICE',partial.text);self.assertIn('Учтено оплаты: 10000.00',partial.text)
        async with self.sessions.begin() as session:
            stage=await session.get(Obligation,stage_id);stage.amount_paid=Decimal('60000')
        paid=await self.search.search(901,AssistantQuery('invoices',payment_state='paid'))
        self.assertIn('SYN-INVOICE',paid.text);self.assertIn('остаток: 0.00',paid.text)
