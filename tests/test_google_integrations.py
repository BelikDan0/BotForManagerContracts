import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.integrations.google_drive import FOLDER_MIME, GoogleDriveService
from src.integrations.google_sheets import ContractRow, GoogleSheetsService
from src.integrations.google_status import check_google_connections


class GoogleIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(
            google_drive_folder_id="root", google_sheets_spreadsheet_id="registry",
        )
        self.row = ContractRow(
            "Тестовый бренд", "ООО Тест", "SEO", Decimal("1234.50"),
            date(2026, 11, 13), "01-11/26", "Активен", "0123456789",
        )

    def test_append_uses_fourth_row_and_actual_column_order(self):
        client = Mock()
        sheet = client.open_by_key.return_value.get_worksheet.return_value
        sheet.row_values.return_value = [
            "", "Клиент", "ИНН компании", "Юрлицо", "Услуги", "Сумма в мес, ₽",
            "Дата договора", "Номер договора", "Статус", "Примечание",
        ]
        GoogleSheetsService(self.settings, client=client).append_contract(self.row)
        sheet.row_values.assert_called_once_with(4)
        sheet.append_row.assert_called_once_with(
            ["", "Тестовый бренд", "0123456789", "ООО Тест", "SEO", "1234.50",
             "13.11.2026", "01-11/26", "Активен", ""],
            value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A4",
        )

    def test_bad_headers_do_not_write(self):
        client = Mock()
        sheet = client.open_by_key.return_value.get_worksheet.return_value
        sheet.row_values.return_value = ["Клиент"]
        with self.assertRaises(ValueError):
            GoogleSheetsService(self.settings, client=client).append_contract(self.row)
        sheet.append_row.assert_not_called()

    def test_existing_hierarchy_is_reused_and_missing_folder_created(self):
        client = Mock()
        files = client.files.return_value
        files.get.return_value.execute.return_value = {"id": "root", "mimeType": FOLDER_MIME}
        files.list.return_value.execute.side_effect = [
            {"files": [{"id": "direction"}]}, {"files": [{"id": "brand"}]},
            {"files": [{"id": "legal"}]}, {"files": []},
        ]
        files.create.return_value.execute.return_value = {"id": "contract"}
        result = GoogleDriveService(self.settings, client=client).ensure_contract_folder(
            direction="Traffic Jet", brand="Бренд", legal_entity="ООО Тест", contract="01-11/26",
        )
        self.assertEqual(result, "contract")
        files.create.assert_called_once_with(
            body={"name": "01-11/26", "mimeType": FOLDER_MIME, "parents": ["legal"]},
            fields="id", supportsAllDrives=True,
        )

    def test_drive_query_escapes_names(self):
        client = Mock()
        client.files.return_value.list.return_value.execute.return_value = {"files": [{"id": "found"}]}
        service = GoogleDriveService(self.settings, client=client)
        service._ensure_folder("parent", "O'Brien\\test")
        query = client.files.return_value.list.call_args.kwargs["q"]
        self.assertIn("O\\'Brien\\\\test", query)

    def test_google_errors_propagate(self):
        client = Mock()
        client.open_by_key.side_effect = RuntimeError("Unavailable")
        with self.assertRaises(RuntimeError):
            GoogleSheetsService(self.settings, client=client).append_contract(self.row)

    def test_drive_diagnostics_do_not_write(self):
        client = Mock()
        files = client.files.return_value
        files.get.return_value.execute.return_value = {
            "mimeType": FOLDER_MIME, "driveId": "shared",
            "capabilities": {"canAddChildren": True},
        }
        info = GoogleDriveService(self.settings, client=client).check_connection()
        self.assertEqual(info, {"can_add_children": True, "shared_drive": True})
        files.create.assert_not_called()

    def test_diagnostics_check_sheets_even_when_drive_fails(self):
        with patch("src.integrations.google_status.GoogleDriveService") as drive, patch(
            "src.integrations.google_status.GoogleSheetsService"
        ) as sheets:
            drive.return_value.check_connection.side_effect = RuntimeError("SECRET_PRIVATE_KEY")
            with self.assertLogs("src.integrations.google_status", level="INFO") as logs:
                results = check_google_connections(self.settings)
            sheets.return_value.check_connection.assert_called_once()
            self.assertEqual([item.code for item in results], ["connection_failed", "ok"])
            self.assertNotIn("SECRET_PRIVATE_KEY", str(results) + str(logs.output))

    def test_missing_credentials_shows_resolved_path_without_exception_contents(self):
        from pathlib import Path
        self.settings.google_credentials_path = Path("/synthetic/project/secrets/google-service-account.json")
        with patch("src.integrations.google_status.GoogleDriveService") as drive, patch(
            "src.integrations.google_status.GoogleSheetsService"
        ) as sheets:
            drive.return_value.check_connection.side_effect = FileNotFoundError("SECRET_EXCEPTION_CONTENT")
            sheets.return_value.check_connection.side_effect = FileNotFoundError("SECRET_EXCEPTION_CONTENT")
            with self.assertLogs("src.integrations.google_status", level="INFO") as logs:
                results = check_google_connections(self.settings)
        self.assertEqual([result.code for result in results], ["credentials_missing", "credentials_missing"])
        for result in results:
            self.assertIn(str(self.settings.google_credentials_path), result.message)
            self.assertIn("перезапустите бота", result.message)
        self.assertNotIn("SECRET_EXCEPTION_CONTENT", str(results) + str(logs.output))
        self.assertNotIn(str(self.settings.google_credentials_path), str(logs.output))

    def test_sheets_diagnostics_validate_header_without_writing(self):
        client = Mock()
        sheet = client.open_by_key.return_value.get_worksheet.return_value
        sheet.title = "Клиенты"
        sheet.row_values.return_value = [
            "Клиент", "Юрлицо", "Услуги", "Сумма в мес", "Дата договора", "Номер", "Статус", "ИНН",
        ]
        result = GoogleSheetsService(self.settings, client=client).check_connection()
        self.assertEqual(result, {"worksheet": "Клиенты", "header_row": 4})
        sheet.append_row.assert_not_called()

    def test_header_failure_reports_missing_columns_and_stage(self):
        client = Mock()
        sheet = client.open_by_key.return_value.get_worksheet.return_value
        sheet.row_values.return_value = ["Клиент", "Юрлицо", "PRIVATE_CELL_VALUE"]
        with patch("src.integrations.google_status.GoogleDriveService") as drive, patch(
            "src.integrations.google_sheets.GoogleSheetsService.authorize", return_value=client,
        ):
            drive.return_value.check_connection.return_value = {"can_add_children": True, "shared_drive": True}
            with self.assertLogs(level="INFO") as logs:
                result = check_google_connections(self.settings)[1]
        self.assertEqual(result.code, "invalid_headers")
        self.assertIn("Не найдены:", result.message)
        self.assertIn("ИНН", result.message)
        self.assertIn("stage=headers_read", str(logs.output))
        self.assertNotIn("PRIVATE_CELL_VALUE", result.message + str(logs.output))

    def test_configured_worksheet_and_whitespace_in_headers(self):
        self.settings.google_sheets_worksheet_name = "Клиенты"
        client = Mock()
        sheet = client.open_by_key.return_value.worksheet.return_value
        sheet.title = "Клиенты"
        sheet.row_values.return_value = [
            "Клиент", "Юрлицо", "Услуги", "Сумма\u00a0в мес, ₽", "Дата\nдоговора", "Номер договора", "Статус", "ИНН компании",
        ]
        GoogleSheetsService(self.settings, client=client).check_connection()
        client.open_by_key.return_value.worksheet.assert_called_once_with("Клиенты")
        client.open_by_key.return_value.get_worksheet.assert_not_called()


if __name__ == "__main__":
    unittest.main()
