"""Offline behavioral tests; no credentials or Google SDK installation needed."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.integrations.google_sheets_adapter import GoogleSheetsAdapter, SyncError, TABS


COLUMNS = {tab: ("id", "value") for tab in TABS}


class FakeSheet:
    def __init__(self, title="Проекты", values=None):
        self.title = title
        self.id = 10
        self.row_count = 10
        self.col_count = 4
        self.values = values or []

    async def row_values(self, row):
        return self.values[row - 1] if len(self.values) >= row else []

    async def col_values(self, col):
        values = [row[col - 1] if len(row) >= col else "" for row in self.values]
        while values and values[-1] == "":
            values.pop()
        return values


class FakeBook:
    def __init__(self, sheet):
        self.sheets = [sheet]
        self.calls = []
        self.timeout_after_commit = False

    async def worksheets(self):
        return self.sheets

    async def add_worksheet(self, *, title, rows, cols):
        sheet = FakeSheet(title)
        sheet.id = len(self.sheets) + 10
        sheet.row_count, sheet.col_count = rows, cols
        self.sheets.append(sheet)
        return sheet

    async def batch_update(self, body):
        self.calls.append(deepcopy(body))
        for request in body["requests"]:
            if "updateSheetProperties" in request:
                properties = request["updateSheetProperties"]["properties"]
                sheet = next(sheet for sheet in self.sheets if sheet.id == properties["sheetId"])
                sheet.row_count = properties["gridProperties"]["rowCount"]
                sheet.col_count = properties["gridProperties"]["columnCount"]
                continue
            update = request["updateCells"]
            area = update["range"]
            sheet = next(sheet for sheet in self.sheets if sheet.id == area["sheetId"])
            values = deepcopy(sheet.values)
            while len(values) < area["endRowIndex"]:
                values.append([])
            for index in range(area["startRowIndex"], area["endRowIndex"]):
                while len(values[index]) < area["endColumnIndex"]:
                    values[index].append("")
                incoming = index - area["startRowIndex"]
                cells = update["rows"][incoming]["values"] if incoming < len(update["rows"]) else []
                for col in range(area["endColumnIndex"]):
                    cell = cells[col] if col < len(cells) else {}
                    literal = cell.get("userEnteredValue", {})
                    values[index][col] = next(iter(literal.values()), "")
                while values[index] and values[index][-1] == "":
                    values[index].pop()
            while values and not values[-1]:
                values.pop()
            sheet.values = values
        if self.timeout_after_commit:
            self.timeout_after_commit = False
            raise TimeoutError("PRIVATE_API_PAYLOAD")


class GoogleSheetsAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sheet = FakeSheet(values=[["id", "value"], ["1", "old"]])
        self.book = FakeBook(self.sheet)
        self.client = SimpleNamespace(open_by_key=AsyncMock(return_value=self.book))
        self.adapter = GoogleSheetsAdapter(
            "registry", credentials_path="/unused/test-key.json", columns=COLUMNS,
        )
        self.adapter._manager = SimpleNamespace(authorize=AsyncMock(return_value=self.client))

    async def test_rebuild_removes_stale_rows_and_manual_extra_columns(self):
        self.sheet.values = [["id", "value", "manual"], ["9", "stale"], ["8", "obsolete"]]
        await self.adapter.rebuild_tab("Проекты", [{"id": 1, "value": "fresh"}])
        self.assertEqual(self.sheet.values, [["id", "value"], ["1", "fresh"]])
        self.assertEqual(len(self.book.calls), 1)
        self.assertEqual(len(self.book.calls[0]["requests"]), 2)

    async def test_empty_rebuild_leaves_only_headers(self):
        await self.adapter.rebuild_tab("Проекты", [])
        self.assertEqual(self.sheet.values, [["id", "value"]])

    async def test_rebuild_is_idempotent(self):
        rows = [{"id": 5, "value": "fresh"}]
        await self.adapter.rebuild_tab("Проекты", rows)
        first = deepcopy(self.sheet.values)
        await self.adapter.rebuild_tab("Проекты", rows)
        self.assertEqual(self.sheet.values, first)

    async def test_upsert_updates_adds_and_is_idempotent(self):
        rows = [{"id": 1, "value": "updated"}, {"id": 2, "value": "new"}]
        await self.adapter.upsert_rows("Проекты", rows)
        await self.adapter.upsert_rows("Проекты", rows)
        self.assertEqual(self.sheet.values, [["id", "value"], ["1", "updated"], ["2", "new"]])

    async def test_upsert_finds_reordered_rows_by_id(self):
        self.sheet.values = [["id", "value"], ["2", "untouched"], ["1", "old"]]
        await self.adapter.upsert_row("Проекты", {"id": 1, "value": None})
        self.assertEqual(self.sheet.values, [["id", "value"], ["2", "untouched"], ["1"]])

    async def test_lost_response_after_commit_does_not_duplicate_on_retry(self):
        self.book.timeout_after_commit = True
        with self.assertRaises(SyncError) as caught:
            await self.adapter.upsert_row("Проекты", {"id": 2, "value": "new"})
        self.assertTrue(caught.exception.retryable)
        await self.adapter.upsert_row("Проекты", {"id": 2, "value": "new"})
        self.assertEqual(self.sheet.values, [["id", "value"], ["1", "old"], ["2", "new"]])

    async def test_upsert_initializes_missing_tab(self):
        await self.adapter.upsert_row("Договоры", {"id": 7, "value": "new"})
        self.assertEqual(self.book.sheets[1].title, "Договоры")
        self.assertEqual(self.book.sheets[1].values, [["id", "value"], ["7", "new"]])

    async def test_rebuild_all_updates_exactly_seven_tabs(self):
        await self.adapter.rebuild_all({tab: [{"id": 1, "value": tab}] for tab in TABS})
        self.assertEqual({sheet.title for sheet in self.book.sheets}, set(TABS))
        self.assertEqual(len(self.book.calls), len(TABS))

    async def test_mock_without_credentials_never_initializes_sdk(self):
        with patch.dict(os.environ, {}, clear=True):
            adapter = GoogleSheetsAdapter(columns=COLUMNS)
        adapter._build_manager = Mock(side_effect=AssertionError("must not call Google"))
        with self.assertLogs("src.integrations.google_sheets_adapter", level="INFO") as logs:
            await adapter.rebuild_tab("Проекты", [])
            await adapter.upsert_row("Проекты", {"id": 1, "value": "secret"})
        adapter._build_manager.assert_not_called()
        self.assertIn("Mock: Обновлена вкладка 'Проекты'", " ".join(logs.output))
        self.assertNotIn("secret", " ".join(logs.output))

    async def test_explicit_mock_overrides_configured_credentials(self):
        adapter = GoogleSheetsAdapter(credentials_path="/unused/key", mock=True, columns=COLUMNS)
        self.assertTrue(adapter.mock)
        await adapter.rebuild_all({tab: [] for tab in TABS})

    async def test_from_settings_uses_resolved_existing_configuration(self):
        settings = SimpleNamespace(
            google_sheets_spreadsheet_id="existing-registry",
            google_credentials_path="/project/secrets/key.json", google_sheets_mock=True,
        )
        adapter = GoogleSheetsAdapter.from_settings(settings)
        self.assertEqual(adapter.spreadsheet_id, "existing-registry")
        self.assertEqual(str(adapter.credentials_path), settings.google_credentials_path)
        self.assertTrue(adapter.mock)

    async def test_duplicates_and_header_damage_require_rebuild(self):
        for values in (
            [["id", "value"], ["1", "a"], ["1", "b"]],
            [["manual", "value"], ["1", "a"]],
            [[], ["1", "a"]],
        ):
            self.sheet.values = values
            with self.assertRaises(SyncError) as caught:
                await self.adapter.upsert_row("Проекты", {"id": 1, "value": "new"})
            self.assertFalse(caught.exception.retryable)
        self.assertEqual(self.book.calls, [])

    async def test_invalid_dto_is_rejected_before_any_api_call(self):
        for rows in (
            [{"id": 1}], [{"id": None, "value": "x"}],
            [{"id": True, "value": "x"}],
            [{"id": 1, "value": "x"}, {"id": "1", "value": "y"}],
        ):
            with self.assertRaises(ValueError):
                await self.adapter.rebuild_tab("Проекты", rows)
        self.adapter._manager.authorize.assert_not_called()

    async def test_all_dtos_validated_before_rebuild_all(self):
        data = {tab: [] for tab in TABS}
        data[TABS[-1]] = [{"id": 1}]
        with self.assertRaises(ValueError):
            await self.adapter.rebuild_all(data)
        self.adapter._manager.authorize.assert_not_called()

    async def test_api_quota_and_permanent_errors_are_classified_without_payload(self):
        for status, reasons, retryable in (
            (429, [], True), (503, [], True), (403, [], False),
            (403, [{"reason": "rateLimitExceeded"}], True), (400, [], False),
        ):
            error = RuntimeError("PRIVATE_API_PAYLOAD")
            error.response = SimpleNamespace(
                status_code=status, headers={"Retry-After": "30"},
                json=lambda: {"error": {"errors": reasons}},
            )
            self.client.open_by_key.side_effect = error
            with self.assertLogs("src.integrations.google_sheets_adapter", level="ERROR") as logs:
                with self.assertRaises(SyncError) as caught:
                    await self.adapter.rebuild_tab("Проекты", [])
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertEqual(caught.exception.status_code, status)
            self.assertEqual(caught.exception.retry_after, "30")
            self.assertNotIn("PRIVATE_API_PAYLOAD", str(caught.exception) + str(logs.output))

    async def test_cancelled_operation_propagates_cancellation(self):
        import asyncio
        self.client.open_by_key.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.adapter.rebuild_tab("Проекты", [])

    async def test_dataclass_money_and_formula_are_literal_values(self):
        @dataclass
        class DTO:
            id: int
            value: object

        await self.adapter.rebuild_tab("Проекты", [DTO(1, Decimal("123456.78")), DTO(2, "=SUM(A1:A2)")])
        self.assertEqual(self.sheet.values[1][1], 123456.78)
        self.assertEqual(self.sheet.values[2][1], "=SUM(A1:A2)")
        update = self.book.calls[0]["requests"][1]["updateCells"]
        self.assertEqual(update["rows"][2]["values"][1], {"userEnteredValue": {"stringValue": "=SUM(A1:A2)"}})
        self.assertEqual(GoogleSheetsAdapter._cell(date(2026, 11, 14)), {
            "userEnteredValue": {"numberValue": 46340},
            "userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd.mm.yyyy"}},
        })

    async def test_grid_expands_for_new_rows(self):
        self.sheet.row_count = 2
        await self.adapter.upsert_rows("Проекты", [{"id": 2, "value": "x"}, {"id": 3, "value": "y"}])
        self.assertEqual(self.sheet.row_count, 4)

    async def test_unrepresentable_amount_is_rejected_before_any_google_write(self):
        with self.assertRaisesRegex(ValueError, "точность"):
            await self.adapter.rebuild_tab("Проекты", [{"id": 1, "value": Decimal("1234567890123456.78")}])
        self.assertEqual(self.book.calls, [])

    async def test_native_date_and_money_formats_are_in_the_write_mask(self):
        await self.adapter.rebuild_tab("Проекты", [
            {"id": "001", "value": Decimal("95000.10")},
            {"id": "002", "value": date(2026, 11, 14)},
        ])
        update = self.book.calls[0]["requests"][1]["updateCells"]
        self.assertIn("userEnteredFormat.numberFormat", update["fields"])
        self.assertEqual(update["rows"][1]["values"][0]["userEnteredValue"], {"stringValue": "001"})
        self.assertEqual(update["rows"][1]["values"][1]["userEnteredValue"], {"numberValue": 95000.10})
        self.assertEqual(update["rows"][2]["values"][1]["userEnteredFormat"]["numberFormat"]["type"], "DATE")

    async def test_overviews_use_one_batch_for_both_sheets_and_no_plain_append(self):
        from src.integrations.clients_overview import CLIENT_HEADERS, ARCHIVE_HEADERS
        from tests.test_clients_overview import record
        clients, archive = FakeSheet("Клиенты"), FakeSheet("Архив")
        clients.id, archive.id = 11, 12
        clients.values = [[], [], [], [], list(CLIENT_HEADERS)]
        archive.values = [[], [], [], [], list(ARCHIVE_HEADERS)]
        clients.get_values = AsyncMock(return_value=clients.values)
        archive.get_values = AsyncMock(return_value=archive.values)
        self.book.sheets = [clients, archive]
        self.book.batch_update = AsyncMock()
        with patch("src.integrations.google_sheets_adapter.category_layout_requests", return_value=[]):
            await self.adapter.sync_overviews({"Клиенты": [record()], "Архив": []})
        self.book.batch_update.assert_awaited_once()
        requests = self.book.batch_update.call_args.args[0]["requests"]
        touched = {request["updateSheetProperties"]["properties"]["sheetId"] for request in requests if "updateSheetProperties" in request}
        self.assertEqual(touched, {11, 12})
        clients.get_values.assert_awaited_once_with(value_render_option="FORMULA")

    async def test_overview_works_without_the_synchronous_get_all_values_method(self):
        from src.integrations.clients_overview import CLIENT_HEADERS, ARCHIVE_HEADERS
        from tests.test_clients_overview import record
        class V3Sheet:
            # Deliberately no __getattr__ or get_all_values: this reproduces the
            # actual v3 wrapper boundary rather than a permissive mock.
            __slots__ = ("id", "title", "row_count", "col_count", "get_values")
            def __init__(self, id, title, headers):
                self.id, self.title = id, title
                self.row_count, self.col_count = 100, 20
                self.get_values = AsyncMock(return_value=[[], [], [], [], list(headers)])
        clients, archive = V3Sheet(11, "Клиенты", CLIENT_HEADERS), V3Sheet(12, "Архив", ARCHIVE_HEADERS)
        self.book.sheets = [clients, archive]
        self.book.batch_update = AsyncMock()
        with patch("src.integrations.google_sheets_adapter.category_layout_requests", return_value=[]):
            await self.adapter.sync_overviews({"Клиенты": [record()], "Архив": []})
        self.book.batch_update.assert_awaited_once()
        for sheet in (clients, archive):
            sheet.get_values.assert_awaited_once_with(value_render_option="FORMULA")

    async def test_attribute_diagnostics_exclude_exception_payload(self):
        error = AttributeError("PRIVATE_CELL_CONTENT", name="get_values")
        self.adapter._worksheet = AsyncMock(side_effect=error)
        with self.assertLogs("src.integrations.google_sheets_adapter", level="ERROR") as logs:
            with self.assertRaises(SyncError):
                await self.adapter.sync_overviews({"Клиенты": [], "Архив": []})
        self.assertIn("attribute=get_values", str(logs.output))
        self.assertNotIn("PRIVATE_CELL_CONTENT", str(logs.output))

    async def test_overview_projection_can_be_disabled(self):
        from src.integrations.google_sheets_adapter import TABS
        self.adapter.overview_enabled = False
        self.adapter.rebuild_tab = AsyncMock()
        self.adapter.sync_overviews = AsyncMock()
        await self.adapter.rebuild_all({**{tab: [] for tab in TABS}, "Клиенты": [], "Архив": []})
        self.adapter.sync_overviews.assert_not_awaited()
        self.assertEqual(self.adapter.rebuild_tab.await_count, len(TABS))

    async def test_invalid_overview_source_is_rejected_before_entity_writes(self):
        from src.integrations.google_sheets_adapter import TABS
        self.adapter.rebuild_tab = AsyncMock()
        with self.assertRaises(ValueError):
            await self.adapter.rebuild_all({**{tab: [] for tab in TABS}, "Клиенты": [{"id": "service:1"}], "Архив": []})
        self.adapter.rebuild_tab.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
