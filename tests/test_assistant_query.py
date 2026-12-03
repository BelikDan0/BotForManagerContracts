"""Natural language parsing boundary and authorization before/after model calls."""
from datetime import date
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.integrations.assistant_query import AssistantQuery, AssistantQueryError, AssistantQueryInterpreter
from src.services.assistant import AssistantAnswer, AssistantService


class AssistantQueryTests(unittest.TestCase):
    def test_supported_filters_keep_money_ids_and_leading_zeros(self):
        query = AssistantQuery.parse(json.dumps({
            "intent": "contracts", "company": " Ромашка ", "inn": "0123456789",
            "project_id": 12, "contract_id": 31, "amount_min": "12345678901234.50",
            "amount_max": "12345678901235.00", "date_from": "2026-11-01", "date_to": "2026-11-30",
        }))
        self.assertEqual(query.company, "Ромашка")
        self.assertEqual(query.inn, "0123456789")
        self.assertEqual(query.amount_min, Decimal("12345678901234.50"))
        self.assertEqual(query.date_to, date(2026, 11, 30))

    def test_unknown_fields_sql_and_mutations_are_rejected(self):
        for payload in (
            {"intent": "requisites", "sql": "SELECT * FROM projects"},
            {"intent": "delete", "project_id": 1},
            {"intent": "projects", "role": "owner"},
            {"intent": "projects", "assigned_sales_id": 5},
        ):
            with self.subTest(payload=payload), self.assertRaises(AssistantQueryError):
                AssistantQuery.parse(json.dumps(payload))

    def test_bad_types_money_ranges_dates_fields_and_statuses_are_rejected(self):
        for extra in (
            {"project_id": True}, {"project_id": "12"}, {"contract_id": -1},
            {"inn": 1234567890}, {"inn": "123"}, {"amount_min": "NaN"},
            {"amount_min": "1e100000"}, {"amount_min": 12.50}, {"amount_min": "12.345"},
            {"amount_min": "-1"}, {"amount_min": "10", "amount_max": "5"},
            {"date_from": "2026-02-30"}, {"date_from": "2026-12-01", "date_to": "2026-01-01"},
            {"fields": ["password"]}, {"fields": "inn"}, {"direction": "guessed"},
            {"work_status": "invented"}, {"payment_status": "invented"},
            {"status": "signed"}, {"contract_status": "invented"},
        ):
            with self.subTest(extra=extra), self.assertRaises(AssistantQueryError):
                AssistantQuery.parse(json.dumps({"intent": "requisites", **extra}))

    def test_statuses_are_specific_to_the_requested_entity(self):
        self.assertEqual(AssistantQuery.parse('{"intent":"contracts","status":"signed"}').status, "signed")
        self.assertEqual(AssistantQuery.parse('{"intent":"invoices","status":"issued"}').status, "issued")
        with self.assertRaises(AssistantQueryError):
            AssistantQuery.parse('{"intent":"payments","status":"manual_review"}')

    def test_conditions_require_a_topic_and_fields_are_deduplicated(self):
        with self.assertRaises(AssistantQueryError):
            AssistantQuery.parse('{"intent":"conditions"}')
        query = AssistantQuery.parse('```json\n{"intent":"requisites","fields":["inn","inn"]}\n```')
        self.assertEqual(query.fields, ("inn",))

    def test_malformed_or_oversized_response_is_safe(self):
        for payload in ('{"intent":', 'null', '[]', '"projects"', 'x' * 8001):
            with self.assertRaises(AssistantQueryError):
                AssistantQuery.parse(payload)


class AssistantServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(
            authorize=AsyncMock(return_value=True),
            search=AsyncMock(return_value=AssistantAnswer("Данные из БД", project_id=1)),
            failure=AsyncMock(),
        )
        self.interpreter = SimpleNamespace(interpret=AsyncMock(return_value=AssistantQuery("projects")))
        self.service = AssistantService(self.repo, self.interpreter)

    async def test_unknown_disabled_or_group_access_never_reaches_model(self):
        self.repo.authorize.return_value = False
        answer = await self.service.ask(42, "Найди чужую компанию", private=False)
        self.assertIn("Доступ запрещён", answer.text)
        self.interpreter.interpret.assert_not_awaited()
        self.repo.search.assert_not_awaited()

    async def test_search_rechecks_repository_after_model_and_uses_db_answer(self):
        answer = await self.service.ask(42, "Покажи проекты", private=True, project_id=12)
        self.repo.authorize.assert_awaited_once_with(42, private=True)
        self.repo.search.assert_awaited_once_with(42, self.interpreter.interpret.return_value)
        self.assertEqual(answer.text, "Данные из БД")
        self.assertEqual(self.interpreter.interpret.call_args.kwargs["project_id"], 12)

    async def test_revoked_access_during_model_call_returns_no_previous_data(self):
        self.repo.search.return_value = AssistantAnswer("Доступ запрещён.")
        answer = await self.service.ask(42, "Дай реквизиты", private=True)
        self.assertEqual(answer.text, "Доступ запрещён.")
        self.assertIsNone(answer.project_id)

    async def test_model_failure_is_audited_and_not_replaced_by_guessed_result(self):
        self.interpreter.interpret.side_effect = AssistantQueryError("Модель недоступна")
        with self.assertRaises(AssistantQueryError):
            await self.service.ask(42, "Реквизиты Ромашки", private=True)
        self.repo.failure.assert_awaited_once_with(42)
        self.repo.search.assert_not_awaited()

    async def test_database_failure_is_audited(self):
        self.repo.search.side_effect = RuntimeError("DB unavailable")
        with self.assertRaises(RuntimeError):
            await self.service.ask(42, "Покажи проекты", private=True)
        self.repo.failure.assert_awaited_once_with(42)

    async def test_oversized_question_does_not_call_model(self):
        await self.service.ask(42, "x" * 1501, private=True)
        self.interpreter.interpret.assert_not_awaited()


class InterpreterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content='{"intent":"requisites","company":"Ромашка","fields":["inn"]}'),
        )]))
        self.settings = SimpleNamespace(model="configured-model", json_mode=True, max_output_tokens=2048)
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.interpreter = AssistantQueryInterpreter(self.client, self.settings)

    async def test_uses_configured_model_and_sends_only_question_and_id_context(self):
        query = await self.interpreter.interpret("Дай ИНН Ромашки", today=date(2026, 11, 14), project_id=12)
        self.assertEqual(query.company, "Ромашка")
        kwargs = self.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "configured-model")
        self.assertEqual(kwargs["messages"][1], {"role": "user", "content": "Дай ИНН Ромашки"})
        self.assertIn("2026-11-14", kwargs["messages"][0]["content"])
        self.assertIn("ID=12", kwargs["messages"][0]["content"])

    async def test_provider_payload_is_not_exposed(self):
        self.create.side_effect = RuntimeError("PRIVATE_API_KEY")
        with self.assertRaises(AssistantQueryError) as caught:
            await self.interpreter.interpret("Найди проекты", today=date.today())
        self.assertNotIn("PRIVATE_API_KEY", str(caught.exception))

    async def test_truncated_model_output_is_not_executed(self):
        self.create.return_value.choices[0].finish_reason = "length"
        with self.assertRaises(AssistantQueryError):
            await self.interpreter.interpret("Найди проекты", today=date.today())


if __name__ == "__main__":
    unittest.main()
