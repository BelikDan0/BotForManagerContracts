"""Offline behavior of the original two-sheet projection, including retries."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import unittest

from src.integrations.clients_overview import (
    ARCHIVE_HEADERS, CLIENT_HEADERS, DB_KEY, FIELDS, OverviewSheet, overview_requests,
)
from src.integrations.google_sheets_adapter import GoogleSheetsAdapter


def record(**overrides):
    data = {field: None for field in FIELDS.values()}
    data.update(id="service:1", client="Synthetic brand", legal_entity_name="Synthetic company",
                inn="0123456789", service_name="Разработка сайта (разово)", amount=Decimal("95000.00"),
                agreement_date=date(2026, 11, 14), contract_number="SYNTHETIC-SITE-1", status="Активен",
                document_status="Черновик", project_id=1, contract_id=1, service_id=1,
                manager="Не назначен", specialist="Не назначен", responsible="Не назначен", documents=[])
    data.update(overrides)
    return data


def sheets(header=4):
    rows = [[] for _ in range(1000)]
    rows[0] = ["Клиенты"]
    rows[1] = ['="Активных клиентов: "&SUMPRODUCT(($B$6:$B$36<>"")/COUNTIF($B$6:$B$36,$B$6:$B$36&""))']
    rows[header] = [*CLIENT_HEADERS, "январь", "", "февраль", ""]
    rows[header + 1] = ["Старый раздел", *[""] * 14, "счет", "акт/упд", "счет", "акт/упд"]
    rows[header + 2] = ['=IF(B7="","",1)', "Legacy brand", "Legacy company", "SEO", "55000", "01.01.2026",
                        "LEGACY-1", "Активен", "Old manager", "Old specialist", "", "", "", "", "1123456789"]
    for index in range(header + 3, len(rows)):
        rows[index] = [f'=IF(B{index + 1}="","",ROW())']
    archive = [[] for _ in range(1000)]
    archive[0] = ["Архив клиентов"]
    archive[1] = ['="В архиве: "&COUNTA($B$6:$B$28)']
    archive[4] = list(ARCHIVE_HEADERS)
    for index in range(5, len(archive)):
        archive[index] = [f'=IF(B{index + 1}="","",ROW())']
    return [OverviewSheet(1, "Клиенты", 1000, 21, rows), OverviewSheet(2, "Архив", 1000, 16, archive)]


def apply(sources, requests):
    values = {sheet.id: deepcopy(sheet.values) for sheet in sources}
    grids = {sheet.id: (sheet.row_count, sheet.col_count) for sheet in sources}
    for request in requests:
        if "insertDimension" in request:
            area = request["insertDimension"]["range"]
            key, index = area["sheetId"], area["startIndex"]
            count = area["endIndex"] - index
            values[key][index:index] = [[] for _ in range(count)]
            grids[key] = (grids[key][0] + count, grids[key][1])
        if "appendDimension" in request:
            part = request["appendDimension"]
            key = part["sheetId"]
            grids[key] = (grids[key][0] + part["length"], grids[key][1])
        if "cutPaste" in request:
            part = request["cutPaste"]
            source, dest = part["source"], part["destination"]
            grid = values[source["sheetId"]]
            index = source["startRowIndex"]
            moved = deepcopy(grid[index])
            grid[index] = []
            target = values[dest["sheetId"]]
            while len(target) <= dest["rowIndex"]:
                target.append([])
            target[dest["rowIndex"]] = moved
        if "updateSheetProperties" in request:
            props = request["updateSheetProperties"]["properties"]
            grids[props["sheetId"]] = (props["gridProperties"]["rowCount"], props["gridProperties"]["columnCount"])
        if "updateCells" not in request:
            continue
        update = request["updateCells"]
        area = update["range"]
        grid = values[area["sheetId"]]
        row, col = area["startRowIndex"], area["startColumnIndex"]
        while len(grid) <= row:
            grid.append([])
        while len(grid[row]) <= col:
            grid[row].append("")
        if "userEnteredValue" not in update["fields"]:
            continue
        value = update["rows"][0]["values"][0].get("userEnteredValue", {})
        grid[row][col] = next(iter(value.values()), "")
    return [OverviewSheet(sheet.id, sheet.title, *grids[sheet.id], values[sheet.id]) for sheet in sources]


def owned(sheet, key="service:1"):
    for row in sheet.values:
        if key in row:
            return row
    return None


class ClientsOverviewTests(unittest.TestCase):
    def test_repairs_existing_number_formulas_and_keeps_visible_ids_on_retry(self):
        original = sheets()
        first = apply(original, overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        headers = first[0].values[4]
        row_index = next(i for i, row in enumerate(first[0].values) if "service:1" in row)
        first[0].values[row_index][0] = '=IF(B10="","",COUNTA(B6:B10))'
        data = {"Клиенты": [record()], "Архив": []}
        requests = overview_requests(first, data, GoogleSheetsAdapter._cell)
        result = apply(first, requests)
        row = owned(result[0])
        self.assertEqual(row[0], 2)
        self.assertIsInstance(row[0], int)
        self.assertEqual([row[headers.index(name)] for name in ("ID проекта", "ID договора", "ID услуги")], [1, 1, 1])
        self.assertFalse(any(str(values[0]).startswith("=IF(") for values in result[0].values if values))
        self.assertFalse(any("formulaValue" in str(request) for request in requests))
        again = apply(result, overview_requests(result, data, GoogleSheetsAdapter._cell))
        self.assertEqual(owned(again[0]), row)

    def test_native_money_dates_and_separate_document_state_survive_status_changes(self):
        original = sheets()
        data = {"Клиенты": [record(status="На паузе")], "Архив": []}
        first = apply(original, overview_requests(original, data, GoogleSheetsAdapter._cell))
        data["Клиенты"] = [record(status="Активен")]
        requests = overview_requests(first, data, GoogleSheetsAdapter._cell)
        active = apply(first, requests)
        row = owned(active[0])
        self.assertEqual(row[7], "Активен")
        self.assertEqual(row[active[0].values[4].index("Состояние документа")], "Черновик")
        self.assertEqual(row[4], 95000.0)
        self.assertEqual(row[5], (date(2026, 11, 14) - date(1899, 12, 30)).days)
        self.assertEqual(row[14], "0123456789")
        formatted = [r["updateCells"] for r in requests if "updateCells" in r
                     and r["updateCells"]["range"]["sheetId"] == 1
                     and r["updateCells"]["range"]["startColumnIndex"] in {4, 5}]
        self.assertTrue(all("userEnteredFormat.numberFormat" in r["fields"] for r in formatted))
        formats = [r["rows"][0]["values"][0]["userEnteredFormat"]["numberFormat"]["type"] for r in formatted]
        self.assertEqual(formats, ["NUMBER", "DATE"])

    def test_adds_near_data_preserving_legacy_rows_formulas_and_headers(self):
        original = sheets()
        result = apply(original, overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertEqual(result[0].values[6][1:len(original[0].values[6])], original[0].values[6][1:])
        self.assertEqual(result[0].values[4][:15], list(CLIENT_HEADERS))
        index = next(i for i, row in enumerate(result[0].values) if "service:1" in row)
        self.assertLess(index, 12)
        self.assertEqual(result[0].values[index][7], "Активен")
        self.assertEqual(result[0].values[index][result[0].values[4].index("Состояние документа")], "Черновик")
        self.assertEqual(result[0].values[index][8], "Не назначен")
        self.assertEqual(result[0].values[1][0], "Активных клиентов: 2")
        self.assertIn(DB_KEY, result[0].values[4])

    def test_retry_updates_same_row_and_assignments_instead_of_duplicating(self):
        original = sheets()
        data = {"Клиенты": [record()], "Архив": []}
        first = apply(original, overview_requests(original, data, GoogleSheetsAdapter._cell))
        data["Клиенты"] = [record(manager="Synthetic manager", specialist="Synthetic specialist", status="На паузе")]
        second = apply(first, overview_requests(first, data, GoogleSheetsAdapter._cell))
        self.assertEqual(sum("service:1" in row for row in second[0].values), 1)
        self.assertEqual(owned(second[0])[7:10], ["На паузе", "Synthetic manager", "Synthetic specialist"])

    def test_archive_and_reopen_moves_owned_row_in_one_batch(self):
        original = sheets()
        first = apply(original, overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        requests = overview_requests(first, {"Клиенты": [], "Архив": [record(status="Архив")]}, GoogleSheetsAdapter._cell)
        touched = {request["updateCells"]["range"]["sheetId"] for request in requests if "updateCells" in request}
        self.assertEqual(touched, {1, 2})
        archived = apply(first, requests)
        self.assertIsNone(owned(archived[0]))
        self.assertEqual(owned(archived[1])[9], "Архив")
        active = apply(archived, overview_requests(archived, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertIsNotNone(owned(active[0]))
        self.assertIsNone(owned(active[1]))

    def test_first_sync_can_archive_a_uniquely_identifiable_legacy_client(self):
        original = sheets()
        source = record(inn="1123456789", contract_number="LEGACY-1", service_name="SEO", status="Архив")
        result = apply(original, overview_requests(original, {"Клиенты": [], "Архив": [source]}, GoogleSheetsAdapter._cell))
        self.assertEqual(result[0].values[6][1:4], ["", "", ""])
        self.assertIsNotNone(owned(result[1]))

    def test_adopts_unique_legacy_contract_by_inn_and_number_only_once(self):
        original = sheets()
        source = record(id="service:22", client="Legacy brand", legal_entity_name="Legacy company",
                        inn="1123456789", contract_number="LEGACY-1", service_name="SEO")
        result = apply(original, overview_requests(original, {"Клиенты": [source], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertIn("service:22", result[0].values[6])
        self.assertEqual(result[0].values[6][0], 1)
        self.assertEqual(sum("Legacy company" in row for row in result[0].values), 1)

    def test_ambiguous_legacy_rows_and_duplicate_owned_ids_are_rejected(self):
        original = sheets()
        original[0].values[7] = list(original[0].values[6])
        source = record(inn="1123456789", contract_number="LEGACY-1", service_name="SEO")
        with self.assertRaises(ValueError):
            overview_requests(original, {"Клиенты": [source], "Архив": []}, GoogleSheetsAdapter._cell)
        original = sheets()
        original[0].values[4].append(DB_KEY)
        original[0].values[6] += [""] * 4 + ["service:1"]
        original[0].values[7] = list(original[0].values[6])
        with self.assertRaises(ValueError):
            overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell)

    def test_deleted_db_row_clears_only_owned_values(self):
        original = sheets()
        first = apply(original, overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        result = apply(first, overview_requests(first, {"Клиенты": [], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertIsNone(owned(result[0]))
        self.assertEqual(result[0].values[6][1:len(original[0].values[6])], original[0].values[6][1:])

    def test_month_cells_are_from_actual_db_document_states_not_payment_guess(self):
        original = sheets()
        source = record(documents=[
            {"period_start": "2027-01-01", "document_type": "invoice", "status": "issued", "number": "INV-1"},
            {"period_start": "2027-01-01", "document_type": "act", "status": "prepared", "number": None},
        ])
        result = apply(original, overview_requests(original, {"Клиенты": [source], "Архив": []}, GoogleSheetsAdapter._cell))
        row = owned(result[0])
        self.assertIn("01.2027: invoice №INV-1 — Выставлен", row[15])
        self.assertIn("Подготовлен", row[16])
        self.assertNotIn("Подписан", row[16])

    def test_unknown_columns_and_formula_like_names_are_preserved_as_literal(self):
        original = sheets()
        original[0].values[4].append("Заметки")
        original[0].values[6] += [""] * 4 + ["Keep this note"]
        source = record(legal_entity_name="=PRIVATE_FORMULA()")
        requests = overview_requests(original, {"Клиенты": [source], "Архив": []}, GoogleSheetsAdapter._cell)
        result = apply(original, requests)
        self.assertEqual(result[0].values[6][19], "Keep this note")
        cell = next(request["updateCells"]["rows"][0]["values"][0] for request in requests
                    if "updateCells" in request and request["updateCells"]["rows"][0]["values"][0].get("userEnteredValue", {}).get("stringValue") == "=PRIVATE_FORMULA()")
        self.assertNotIn("formulaValue", cell["userEnteredValue"])

    def test_supports_header_on_fourth_row_and_initially_empty_sheets(self):
        original = sheets(header=3)
        result = apply(original, overview_requests(original, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertIn(DB_KEY, result[0].values[3])
        empty = [OverviewSheet(1, "Клиенты", 100, 16, []), OverviewSheet(2, "Архив", 100, 16, [])]
        result = apply(empty, overview_requests(empty, {"Клиенты": [record()], "Архив": []}, GoogleSheetsAdapter._cell))
        self.assertEqual(result[0].values[4][:15], list(CLIENT_HEADERS))
        self.assertIsNotNone(owned(result[0]))


if __name__ == "__main__":
    unittest.main()
