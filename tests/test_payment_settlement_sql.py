"""Compile new scoped queries and cycle keys with the production dialect."""
import importlib.util
from types import SimpleNamespace
import unittest

HAS_SQL=bool(importlib.util.find_spec('sqlalchemy'))


@unittest.skipUnless(HAS_SQL,'SQLAlchemy is required to compile PostgreSQL queries')
class SettlementSQLTests(unittest.TestCase):
    def test_split_payment_query_keeps_sales_scope_outside_both_history_sources(self):
        from sqlalchemy.dialects.postgresql import dialect
        from src.integrations.assistant_query import AssistantQuery
        from src.models import Project,User,UserRole
        from src.services.access import visible_projects
        from src.services.assistant_repository import project_filters,contract_filters,range_filters
        from src.services.payment_search import scoped_payment_statement
        actor=User(id=42,telegram_id=123,full_name='Synthetic',role=UserRole.SALES,is_active=True)
        query=AssistantQuery('payments',company="X%' OR 1=1 --")
        scope=Project.id.in_(visible_projects(actor).with_only_columns(Project.id))
        statement=scoped_payment_statement([scope,*project_filters(query)],contract_filters(query),query,range_filters)
        compiled=statement.compile(dialect=dialect())
        sql=str(compiled)
        self.assertIn('UNION ALL',sql)
        self.assertIn('payment_allocations',sql)
        self.assertIn('payment_refund_lines',sql)
        self.assertIn('projects.assigned_sales_id',sql)
        self.assertIn(42,compiled.params.values())
        self.assertNotIn("OR 1=1",sql)
        # The outer result selects per-contract parts, not the gross original receipt.
        projection=sql.split('FROM',1)[0]
        self.assertNotIn('invoices_and_payments.amount',projection)
        self.assertIn('contract_receipt_parts.net',projection)

    def test_refunded_amount_is_correlated_to_the_exact_allocation(self):
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import dialect
        from src.models import PaymentAllocation
        from src.services.payment_ledger import allocation_net
        sql=str(select(PaymentAllocation.id,allocation_net()).compile(dialect=dialect()))
        self.assertIn('payment_refund_lines.allocation_id = payment_allocations.id',sql)

    def test_reminder_cycle_is_part_of_the_persistent_unique_key(self):
        from sqlalchemy import UniqueConstraint
        from src.models import ReminderDelivery
        key=next(c for c in ReminderDelivery.__table__.constraints if isinstance(c,UniqueConstraint) and c.name=='uq_reminder_delivery')
        self.assertEqual(set(key.columns.keys()),{'obligation_id','due_date','stage','user_id','cycle'})
