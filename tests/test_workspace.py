"""Workspace screens and SQL isolation, without Telegram/network or a live DB."""
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
import importlib.util
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

HAS_SQL = bool(importlib.util.find_spec("sqlalchemy"))
if HAS_SQL:
    from sqlalchemy.dialects import postgresql
    from src.models import Brand, Contract, ContractStatus, Project, RegistryContractStatus, User, UserRole, WorkStatus, PaymentStatus
    from src.services.workspace import WorkspaceService


@unittest.skipUnless(HAS_SQL, "SQLAlchemy is required")
class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor = User(id=9, telegram_id=42, full_name="Synthetic sales", role=UserRole.SALES, is_active=True)
        self.project = Project(id=1, brand_id=1, legal_entity_name="Synthetic company", inn="0012345673",
                               work_status=WorkStatus.ACTIVE, payment_status=PaymentStatus.WAITING, assigned_sales_id=9)
        self.contract = Contract(id=2, project_id=1, contract_number="SYN-2", version=1,
                                 status=ContractStatus.DRAFT, registry_status=RegistryContractStatus.ACTIVE,
                                 total_amount=Decimal("95000.00"), currency="RUB")
        self.session = SimpleNamespace(execute=AsyncMock(), scalars=AsyncMock(), scalar=AsyncMock(),
                                       get=AsyncMock(), add=Mock())
        self.session.scalar.return_value = None

        @asynccontextmanager
        async def begin():
            yield self.session
        self.service = WorkspaceService(SimpleNamespace(begin=begin))
        self.actor_patch = patch("src.services.workspace.active_user_for_update", new=AsyncMock(side_effect=lambda *_: self.actor))
        self.actor_patch.start()
        self.addCleanup(self.actor_patch.stop)

    def sql(self, query):
        compiled = query.compile(dialect=postgresql.dialect())
        return str(compiled), compiled.params

    async def test_sales_clients_are_scoped_and_paginated(self):
        rows = [(self.project, f"Synthetic {i}") for i in range(9)]
        self.session.execute.return_value = SimpleNamespace(all=lambda: rows)
        screen = await self.service.clients(42, private=True)
        self.assertIn(("Далее →", "clients:1"), screen.buttons)
        self.assertNotIn("Synthetic 8", screen.text)
        sql, params = self.sql(self.session.execute.call_args.args[0])
        self.assertIn("projects.assigned_sales_id", sql)
        self.assertIn(9, params.values())
        self.assertEqual(sum(action.startswith("project:") for _, action in screen.buttons), 8)

    async def test_search_treats_wildcards_as_literal_and_remains_scoped(self):
        self.session.execute.return_value = SimpleNamespace(all=lambda: [])
        await self.service.clients(42, private=True, search="a%_b")
        sql, params = self.sql(self.session.execute.call_args.args[0])
        self.assertIn("projects.assigned_sales_id", sql)
        self.assertIn("%a\\%\\_b%", params.values())

    async def test_foreign_contract_gives_generic_denial_without_loading_its_services(self):
        self.session.execute.return_value = SimpleNamespace(first=lambda: None)
        screen = await self.service.contract(42, 999, private=True)
        self.assertIn("не найден среди доступных", screen.text)
        self.assertEqual(self.session.execute.await_count, 1)
        sql, params = self.sql(self.session.execute.call_args.args[0])
        self.assertIn("projects.assigned_sales_id", sql)
        self.assertIn(9, params.values())

    async def test_sales_contract_card_has_downloads_and_no_owner_actions(self):
        self.session.execute.side_effect = [SimpleNamespace(first=lambda: (self.contract, self.project, "Synthetic brand")),
                                           SimpleNamespace(all=lambda: [])]
        screen = await self.service.contract(42, 2, private=True)
        actions = [action for _, action in screen.buttons]
        self.assertIn("file:2:docx", actions)
        self.assertIn("file:2:pdf", actions)
        self.assertIn("schedule:2:0", actions)
        self.assertFalse(any(action.startswith(("statuses:", "managers:", "specialists:")) for action in actions))
        self.assertIn("Статус работы: Активен", screen.text)
        self.assertIn("Состояние документа: Черновик", screen.text)

    async def test_signed_contract_does_not_offer_unrestricted_file_download(self):
        self.contract.status = ContractStatus.SIGNED
        self.session.execute.side_effect = [SimpleNamespace(first=lambda: (self.contract, self.project, "Synthetic brand")),
                                           SimpleNamespace(all=lambda: [])]
        screen = await self.service.contract(42, 2, private=True)
        self.assertFalse(any(action.startswith("file:") for _, action in screen.buttons))

    async def test_nonowners_cannot_open_assignment_or_status_choices(self):
        for role in (UserRole.SALES, UserRole.PM, UserRole.DISABLED):
            self.actor.role = role
            for screen in (await self.service.staff(42, 1, private=True),
                           await self.service.statuses(42, 2, private=True)):
                self.assertIn("Доступ запрещён", screen.text)
        self.session.execute.assert_not_awaited()
        self.session.get.assert_not_awaited()

    async def test_unknown_users_and_groups_cannot_read_clients(self):
        for actor, private in ((None, True), (self.actor, False)):
            self.actor = actor
            screen = await self.service.clients(42, private=private)
            self.assertIn("Доступ запрещён", screen.text)
        self.session.execute.assert_not_awaited()

    async def test_schedule_keeps_partial_payment_and_unknown_event_date(self):
        self.session.execute.return_value = SimpleNamespace(first=lambda: (self.contract, self.project, "Synthetic brand"))
        payment = SimpleNamespace(stage_name="Advance", due_date=None, due_event="agreement_signed",
                                  due_offset_days=3, due_day_type="working", amount_due=Decimal("47500.00"),
                                  amount_paid=Decimal("20000.00"), currency="RUB")
        self.session.scalars.return_value = SimpleNamespace(all=lambda: [payment])
        screen = await self.service.schedule(42, 2, private=True)
        self.assertIn("Остаток: 27 500.00 RUB", screen.text)
        self.assertIn("подписание договора", screen.text)
        self.assertIn("План по черновику", screen.text)
        sql, _ = self.sql(self.session.scalars.call_args.args[0])
        self.assertIn("projects.assigned_sales_id", sql)

    async def test_owner_assignment_requires_named_confirmation(self):
        self.actor.role = UserRole.OWNER
        self.session.get.return_value = self.project
        self.session.scalar.return_value = User(id=10, telegram_id=101, full_name="Synthetic manager", role=UserRole.SALES, is_active=True)
        screen = await self.service.staff(42, 1, private=True, selected=101)
        self.assertIn("Synthetic manager", screen.text)
        self.assertIn("Synthetic company", screen.text)
        self.assertIn(("Подтвердить назначение", "manager_apply:1:101"), screen.buttons)

    async def test_read_error_is_sanitized_and_audited_separately(self):
        self.session.execute.side_effect = RuntimeError("PRIVATE_DATABASE_PAYLOAD")
        with self.assertRaisesRegex(RuntimeError, "временно недоступно") as caught:
            await self.service.clients(42, private=True)
        self.assertNotIn("PRIVATE_DATABASE_PAYLOAD", str(caught.exception))
        self.assertTrue(any(call.args[0].result == "failed" for call in self.session.add.call_args_list))
