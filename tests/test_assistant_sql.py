"""Compile every assistant search with the production SQL dialect, without DB."""
import importlib.util
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from pathlib import Path

HAS_SQLALCHEMY = bool(importlib.util.find_spec("sqlalchemy"))


@unittest.skipUnless(HAS_SQLALCHEMY, "SQLAlchemy must be installed")
class AssistantSQLTests(unittest.IsolatedAsyncioTestCase):
    async def test_overview_queries_compile_with_explicit_joins_and_staff_aliases(self):
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import dialect
        from src.models import Contract
        from src.services.clients_snapshot import clients_snapshot
        session = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
            scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        )
        result = await clients_snapshot(session, select(Contract.id))
        self.assertEqual(result, {"Клиенты": [], "Архив": []})
        statements = [call.args[0].compile(dialect=dialect()) for call in session.execute.call_args_list + session.scalars.call_args_list]
        sql = str(statements[0])
        self.assertIn("overview_manager", sql)
        self.assertIn("overview_specialist", sql)
        self.assertIn("LEFT OUTER JOIN contract_services", sql)

    async def test_every_search_keeps_sales_scope_and_literal_filters(self):
        from sqlalchemy.dialects.postgresql import dialect
        from src.integrations.assistant_query import AssistantQuery
        from src.models import Project, User, UserRole
        from src.services.access import visible_projects
        from src.services.assistant_repository import AssistantRepository

        actor = User(id=42, telegram_id=100, full_name="Synthetic", role=UserRole.SALES, is_active=True)
        scope = Project.id.in_(visible_projects(actor).with_only_columns(Project.id))
        repository = AssistantRepository(None, storage_root=Path("/tmp/synthetic"), read_document=lambda _: "")
        for intent in ("requisites", "projects", "contracts", "schedule", "payments", "invoices", "services", "documents", "conditions"):
            session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
            query = AssistantQuery(intent, company="X%' OR 1=1 --", direction="Traffic Jet", service="SEO",
                                   topic="оплата" if intent == "conditions" else None)
            await repository._search(session, query, scope)
            statement = session.execute.call_args.args[0].compile(dialect=dialect())
            sql = str(statement)
            self.assertIn("projects.assigned_sales_id", sql)
            self.assertIn(42, statement.params.values())
            self.assertNotIn("OR 1=1", sql)
            self.assertIn("FOR UPDATE OF projects", sql)

    async def test_financial_queries_compile_and_preserve_sales_scope(self):
        from sqlalchemy.dialects.postgresql import dialect
        from src.integrations.assistant_query import AssistantQuery
        from src.models import Project, User, UserRole
        from src.services.access import visible_projects
        from src.services.assistant_repository import AssistantRepository
        actor=User(id=42,telegram_id=100,full_name='Synthetic',role=UserRole.SALES,is_active=True)
        scope=Project.id.in_(visible_projects(actor).with_only_columns(Project.id))
        repository=AssistantRepository(None,storage_root=Path('/tmp/synthetic'),read_document=lambda _: '')
        for intent in ('contracts','invoices'):
            for state in ('paid','partial','unpaid','outstanding','debt'):
                session=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
                await repository._search(session,AssistantQuery(intent,payment_state=state),scope)
                compiled=session.execute.call_args.args[0].compile(dialect=dialect())
                sql=str(compiled)
                self.assertIn('projects.assigned_sales_id',sql)
                self.assertIn('obligations',sql)
                self.assertIn('FOR UPDATE OF projects',sql)
                self.assertIn(42,compiled.params.values())


if __name__ == "__main__":
    unittest.main()
