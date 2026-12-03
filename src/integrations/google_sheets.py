"""Synchronous Sheets adapter; use asyncio.to_thread in async code.

Only explicit append operations write data. Access checks/audit belong to caller.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import logging
from typing import TYPE_CHECKING, Any

from .google_sheets_adapter import GoogleSheetsAdapter, SyncError  # noqa: F401

if TYPE_CHECKING:
    from src.config import AppSettings

HEADER_ROW = 4
HEADER_ALIASES = {
    "Сумма в мес, ₽": "Сумма в мес",
    "Номер договора": "Номер",
    "ИНН компании": "ИНН",
}
REQUIRED_HEADERS = {"Клиент", "Юрлицо", "Услуги", "Сумма в мес", "Дата договора", "Номер", "Статус", "ИНН"}
logger = logging.getLogger(__name__)


class SheetsHeaderError(ValueError):
    def __init__(self, *, missing: set[str], duplicates: set[str]):
        self.missing = missing
        self.duplicates = duplicates
        parts = ["Таблица открыта, но шапка выбранного листа на строке 4 не подходит."]
        if missing:
            parts.append("Не найдены: " + ", ".join(sorted(missing)) + ".")
        if duplicates:
            parts.append("Повторяются: " + ", ".join(sorted(duplicates)) + ".")
        parts.append("Проверьте вкладку: по умолчанию используется первая. Другую задайте в GOOGLE_SHEETS_WORKSHEET_NAME.")
        super().__init__(" ".join(parts))


@dataclass(frozen=True)
class ContractRow:
    client: str
    legal_entity: str
    services: str
    monthly_amount: Decimal
    agreement_date: date
    number: str
    status: str
    inn: str

    def values(self) -> dict[str, str]:
        if not isinstance(self.monthly_amount, Decimal) or not self.monthly_amount.is_finite() or self.monthly_amount < 0:
            raise ValueError("Сумма должна быть конечным неотрицательным Decimal")
        if not isinstance(self.inn, str) or not self.inn.isascii() or not self.inn.isdigit() or len(self.inn) not in (10, 12):
            raise ValueError("ИНН должен быть строкой из 10 или 12 цифр")
        values = {
            "Клиент": self.client, "Юрлицо": self.legal_entity,
            "Услуги": self.services, "Сумма в мес": format(self.monthly_amount, ".2f"),
            "Дата договора": self.agreement_date.strftime("%d.%m.%Y"),
            "Номер": self.number, "Статус": self.status, "ИНН": self.inn,
        }
        if any(not isinstance(value, str) or not value.strip() for value in values.values()):
            raise ValueError("Заполните все обязательные реквизиты договора")
        return values


class GoogleSheetsService:
    def __init__(self, settings: AppSettings, *, worksheet_name: str | None = None, client: Any = None):
        if not settings.google_sheets_spreadsheet_id.strip():
            raise ValueError("Задайте GOOGLE_SHEETS_SPREADSHEET_ID")
        self.settings = settings
        self.worksheet_name = worksheet_name or getattr(settings, "google_sheets_worksheet_name", None)
        self._client = client

    def authorize(self) -> Any:
        if self._client is None:
            import gspread
            self._client = gspread.service_account(
                filename=str(self.settings.google_credentials_path),
                scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )
            self._client.set_timeout(20)
        return self._client

    def check_connection(self) -> dict[str, Any]:
        """Read worksheet metadata and validate row 4 without writing."""
        sheet, _ = self._worksheet_and_headers()
        return {"worksheet": sheet.title, "header_row": HEADER_ROW}

    def _worksheet_and_headers(self):
        logger.info("Google Sheets stage=authorize")
        book = self.authorize().open_by_key(self.settings.google_sheets_spreadsheet_id)
        logger.info("Google Sheets stage=spreadsheet_opened worksheet_selection=%s",
                    "name" if self.worksheet_name else "first")
        sheet = book.worksheet(self.worksheet_name) if self.worksheet_name else book.get_worksheet(0)
        logger.info("Google Sheets stage=worksheet_opened header_row=%s", HEADER_ROW)
        # Collapse NBSP, newlines and repeated spaces in headings.
        raw_headers = [" ".join(value.split()) for value in sheet.row_values(HEADER_ROW)]
        headers = [HEADER_ALIASES.get(value, value) for value in raw_headers]
        missing = REQUIRED_HEADERS - set(headers)
        duplicates = {header for header in REQUIRED_HEADERS if headers.count(header) > 1}
        logger.info(
            "Google Sheets stage=headers_read row=%s columns=%s recognized=%s missing=%s duplicates=%s",
            HEADER_ROW, len(headers), sorted(REQUIRED_HEADERS & set(headers)),
            sorted(missing), sorted(duplicates),
        )
        if missing or duplicates:
            raise SheetsHeaderError(missing=missing, duplicates=duplicates)
        return sheet, headers

    def append_contract(self, contract: ContractRow) -> dict[str, Any]:
        """Append using row 4 headers, preserving INN/number as literal text.

        Returns API update metadata. Do not blindly retry after a network timeout:
        the append may already have committed.
        """
        values = contract.values()
        sheet, headers = self._worksheet_and_headers()
        row = [values.get(header, "") for header in headers]
        # RAW prevents formula execution and conversion of INN/contract numbers.
        return sheet.append_row(
            row, value_input_option="RAW", insert_data_option="INSERT_ROWS",
            table_range=f"A{HEADER_ROW}",
        )
