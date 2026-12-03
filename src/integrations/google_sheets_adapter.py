"""TASK-5.2: one-way export of confirmed database DTOs to Google Sheets.

No database access is performed here. Confirmation, permissions, audit and retry
queueing belong to the calling service. Each exported tab belongs to the adapter.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
import logging
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .clients_overview import OVERVIEW_TABS, OverviewSheet, overview_requests, validate_overview_data
from .clients_categories import category_layout_requests

if TYPE_CHECKING:
    from src.config import AppSettings

logger = logging.getLogger(__name__)

# Fields correspond to database DTOs, not user-editable display names.
DEFAULT_COLUMNS: dict[str, tuple[str, ...]] = {
    "Проекты": ("id", "brand_id", "legal_entity_name", "inn", "work_status", "payment_status"),
    "Договоры": ("id", "project_id", "contract_number", "version", "status", "total_amount", "currency", "registry_status", "signed_date", "signed_submission_id", "completed_at"),
    "Услуги": ("id", "contract_id", "service_offering_id", "amount", "currency", "billing_type", "service_name", "direction"),
    "График оплат": ("id", "contract_id", "stage_name", "due_date", "amount_due", "amount_paid", "currency", "status",
                     "period_start", "period_end", "due_event", "due_offset_days", "due_day_type", "amount_remaining", "amount_overdue"),
    "Счета": ("id", "contract_id", "period_start", "number", "amount", "status"),
    "Поступления": ("id", "obligation_id", "bank_operation_id", "payer_name", "payer_inn", "amount", "currency", "payment_date", "status", "purpose", "excess_amount", "contract_id", "invoice_number", "refunded_amount", "net_received"),
    "Импорт выписок": ("id", "agency_id", "account_suffix", "format", "period_start", "period_end", "applied_at", "approved_by"),
    "Операции выписок": ("id", "import_id", "operation_id", "direction", "booking_date", "amount", "status", "payment_id", "refund_id"),
    "Распределение оплат": ("id", "payment_id", "invoice_id", "obligation_id", "contract_id", "amount", "refunded_amount", "net_amount", "decision_id"),
    "Возвраты": ("id", "payment_id", "operation_id", "refund_date", "amount", "excess_amount", "reason", "approved_by"),
    "Части возвратов": ("id", "refund_id", "allocation_id", "amount", "contract_id", "invoice_id"),
    "Допсоглашения": ("id", "contract_id", "sequence", "number", "status", "effective_date", "signed_date", "approved_by", "applied_at"),
    "Закрывающие документы": ("id", "contract_id", "document_type", "period_start", "number", "amount", "status", "period_end", "basis_event", "upd_status", "signed_date", "signed_submission_id"),
}
TABS = tuple(DEFAULT_COLUMNS)
RowDTO = Mapping[str, Any] | object


class SyncError(RuntimeError):
    """Sanitized failure for a retry worker; the original payload is not logged."""

    def __init__(
        self, message: str, *, tab: str, operation: str, retryable: bool,
        status_code: int | None = None, retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.tab = tab
        self.operation = operation
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after = retry_after


class GoogleSheetsAdapter:
    """Export complete rows identified by immutable database IDs in column A.

    Supports dictionaries, dataclasses and Pydantic DTOs. Headers are on row 1.
    Rebuild clears all old values in the chosen tab, including manual edits;
    upsert replaces only the supplied rows. Neither operation writes to the DB.

    One instance serializes its calls. Multiple workers must share a distributed
    lock for this spreadsheet. Do not manually reorder rows during an export.
    After an ambiguous network failure, retry with fresh confirmed DTOs from DB.
    Manual changes to IDs/headers require a full rebuild rather than a retry.
    """

    def __init__(
        self, spreadsheet_id: str | None = None, *,
        credentials_path: str | Path | None = None,
        columns: Mapping[str, Sequence[str]] | None = None,
        mock: bool = False, request_timeout: float = 20.0,
        overview_enabled: bool = True,
    ) -> None:
        schema = DEFAULT_COLUMNS if columns is None else columns
        if set(schema) != set(TABS):
            raise ValueError("columns должен описывать ровно семь вкладок реестра")
        self.columns = {tab: tuple(fields) for tab, fields in schema.items()}
        for tab, fields in self.columns.items():
            if (not fields or fields[0] != "id"
                    or any(not isinstance(field, str) or not field.strip() for field in fields)
                    or len(fields) != len(set(fields))):
                raise ValueError(f"Некорректные столбцы вкладки '{tab}': первым должен быть id")
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise ValueError("request_timeout должен быть положительным")
        path = credentials_path or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        self.mock = mock or not path
        self.spreadsheet_id = (spreadsheet_id or os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID", "")).strip()
        self.credentials_path = Path(path).expanduser().resolve() if path else None
        self.request_timeout = request_timeout
        self.overview_enabled = overview_enabled
        self._manager: Any = None
        self._lock = asyncio.Lock()
        self._transport_errors: tuple[type[Exception], ...] = (TimeoutError, ConnectionError)
        if not self.mock and not self.spreadsheet_id:
            raise ValueError("Задайте GOOGLE_SHEETS_SPREADSHEET_ID")

    @classmethod
    def from_settings(
        cls, settings: AppSettings, *,
        columns: Mapping[str, Sequence[str]] | None = None,
        mock: bool | None = None,
    ) -> GoogleSheetsAdapter:
        """Reuse the bot's .env configuration and project-relative key path."""
        configured = getattr(settings, "model_fields_set", {"google_application_credentials"})
        path = settings.google_credentials_path
        if "google_application_credentials" not in configured and not path.is_file():
            path = None
        return cls(
            settings.google_sheets_spreadsheet_id,
            credentials_path=path,
            columns=columns,
            mock=settings.google_sheets_mock if mock is None else mock,
            overview_enabled=getattr(settings, "google_sheets_overview_enabled", True),
        )

    def _build_manager(self) -> Any:
        """Load optional SDKs lazily so mock mode works without Google packages."""
        from google.auth.exceptions import TransportError
        from google.oauth2.service_account import Credentials
        from gspread_asyncio import ClientManager
        from requests.exceptions import RequestException

        class WorkerClientManager(ClientManager):
            async def before_gspread_call(self, method: Any, args: Any, kwargs: Any) -> None:
                # The library's default DEBUG log includes cell payloads.
                pass

            async def handle_gspread_error(self, e: Exception, method: Any, args: Any, kwargs: Any) -> None:
                raise e  # Disable infinite retries of 429/5xx.

            async def handle_requests_error(self, e: Exception, method: Any, args: Any, kwargs: Any) -> None:
                raise e

        def credentials() -> Credentials:
            return Credentials.from_service_account_file(
                str(self.credentials_path),
                scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )

        self._transport_errors += (RequestException, TransportError)
        return WorkerClientManager(credentials, gspread_timeout=self.request_timeout)

    @staticmethod
    def _mapping(dto: RowDTO) -> Mapping[str, Any]:
        if isinstance(dto, Mapping):
            return dto
        if is_dataclass(dto) and not isinstance(dto, type):
            return asdict(dto)
        if callable(getattr(dto, "model_dump", None)):
            return dto.model_dump(mode="python")
        raise TypeError("Ожидается словарь, dataclass или Pydantic DTO")

    @staticmethod
    def _cell(value: Any) -> dict[str, Any]:
        """Use native amounts/dates and literal strings; primary IDs stay text."""
        if value is None:
            return {}
        if isinstance(value, Enum):
            return GoogleSheetsAdapter._cell(value.value)
        if isinstance(value, bool):
            return {"userEnteredValue": {"boolValue": value}}
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("NaN/Infinity нельзя экспортировать")
            return {"userEnteredValue": {"numberValue": value}}
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("Decimal должен быть конечным")
            number = float(value)
            # Sheets numbers have limited precision. Never silently lose cents;
            # authoritative money remains Decimal in PostgreSQL.
            if (not math.isfinite(number) or len(value.normalize().as_tuple().digits) > 15
                    or Decimal(str(number)) != value):
                raise ValueError("Сумма превышает точность числовой ячейки Google Таблиц")
            return {"userEnteredValue": {"numberValue": number},
                    "userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"}}}
        if isinstance(value, (date, datetime)):
            if isinstance(value, datetime):
                if value.tzinfo is not None:
                    value = value.astimezone(timezone.utc).replace(tzinfo=None)
                serial = (value - datetime(1899, 12, 30)).total_seconds() / 86400
                kind, pattern = "DATE_TIME", "dd.mm.yyyy hh:mm:ss"
            else:
                serial = (value - date(1899, 12, 30)).days
                kind, pattern = "DATE", "dd.mm.yyyy"
            return {"userEnteredValue": {"numberValue": serial},
                    "userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}}
        if isinstance(value, int) and abs(value) < 10 ** 15:
            return {"userEnteredValue": {"numberValue": value}}
        if isinstance(value, (str, int, UUID)):
            text = str(value)
        else:
            raise TypeError(f"Неподдерживаемый тип ячейки: {type(value).__name__}")
        # Explicit stringValue never executes formulas from DTOs.
        return {"userEnteredValue": {"stringValue": text}}

    def _prepare(self, tab: str, rows: Iterable[RowDTO]) -> dict[str, list[dict[str, Any]]]:
        if tab not in self.columns:
            raise ValueError(f"Неизвестная вкладка: {tab}")
        result = {}
        for dto in rows:
            row = self._mapping(dto)
            entity_id = row.get("id")
            if (isinstance(entity_id, bool) or not isinstance(entity_id, (str, int, UUID))
                    or not str(entity_id).strip()):
                raise ValueError("Каждая сущность должна иметь непустой постоянный id")
            key = str(entity_id)
            if key in result:
                raise ValueError(f"Повторный id во входном пакете вкладки '{tab}'")
            missing = set(self.columns[tab]) - row.keys()
            if missing:
                raise ValueError(f"DTO вкладки '{tab}' не содержит поля: {sorted(missing)}")
            result[key] = [self._cell(key if field == "id" else row[field]) for field in self.columns[tab]]
        return result

    @asynccontextmanager
    async def _operation(self, tab: str, operation: str) -> AsyncIterator[None]:
        async with self._lock:
            try:
                yield
            except asyncio.CancelledError:
                raise
            except SyncError:
                logger.error("Sheets: operation=%s tab=%s conflict", operation, tab)
                raise
            except Exception as exc:
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                retry_after = getattr(response, "headers", {}).get("Retry-After")
                quota_error = False
                if status == 403:
                    try:
                        reasons = {item.get("reason") for item in response.json()["error"].get("errors", [])}
                        quota_error = bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})
                    except (ValueError, TypeError, KeyError, AttributeError):
                        pass
                retryable = (
                    status in {408, 429} or (isinstance(status, int) and status >= 500)
                    or quota_error or isinstance(exc, self._transport_errors)
                )
                logger.error("Sheets: operation=%s tab=%s error=%s status=%s retryable=%s",
                             operation, tab, type(exc).__name__, status, retryable)
                if isinstance(exc, AttributeError):
                    # AttributeError.name contains the identifier, whereas str(exc)
                    # can contain object reprs/payloads. Never log the latter.
                    attribute = getattr(exc, "name", None)
                    if not isinstance(attribute, str) or not attribute.isidentifier() or len(attribute) > 100:
                        attribute = "unknown"
                    traceback = exc.__traceback__
                    while traceback is not None and traceback.tb_next is not None:
                        traceback = traceback.tb_next
                    location = Path(traceback.tb_frame.f_code.co_filename).name if traceback else "unknown"
                    line = traceback.tb_lineno if traceback else 0
                    logger.error("Sheets: attribute=%s location=%s:%s", attribute, location, line)
                raise SyncError(
                    f"Ошибка синхронизации вкладки '{tab}'", tab=tab, operation=operation,
                    retryable=retryable, status_code=status, retry_after=retry_after,
                ) from None

    async def _worksheet(self, tab: str, *, minimum_cols: int | None = None) -> tuple[Any, Any]:
        if self._manager is None:
            self._manager = self._build_manager()
        client = await self._manager.authorize()
        book = await client.open_by_key(self.spreadsheet_id)
        # Refresh metadata instead of reusing stale grid dimensions after resize.
        sheets = await book.worksheets()
        sheet = next((sheet for sheet in sheets if sheet.title == tab), None)
        if sheet is None:
            sheet = await book.add_worksheet(title=tab, rows=100, cols=minimum_cols or len(self.columns[tab]))
        return book, sheet

    @staticmethod
    def _grid_request(sheet: Any, rows: int, cols: int) -> dict[str, Any]:
        return {"updateSheetProperties": {
            "properties": {"sheetId": sheet.id, "gridProperties": {
                "rowCount": max(sheet.row_count, rows),
                "columnCount": max(sheet.col_count, cols),
            }},
            "fields": "gridProperties.rowCount,gridProperties.columnCount",
        }}

    @staticmethod
    def _values_request(sheet_id: int, start: int, end: int, cols: int,
                        rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
        return {"updateCells": {
            "range": {"sheetId": sheet_id, "startRowIndex": start, "endRowIndex": end,
                      "startColumnIndex": 0, "endColumnIndex": cols},
            "rows": [{"values": row} for row in rows],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }}

    async def rebuild_tab(self, tab: str, rows: Iterable[RowDTO]) -> None:
        """Atomically replace tab values and remove obsolete/manual rows."""
        prepared = self._prepare(tab, rows)
        async with self._operation(tab, "rebuild"):
            if self.mock:
                logger.info("Mock: Обновлена вкладка '%s'", tab)
                return
            book, sheet = await self._worksheet(tab)
            matrix = [[self._cell(field) for field in self.columns[tab]], *prepared.values()]
            row_count = max(sheet.row_count, len(matrix))
            col_count = max(sheet.col_count, len(self.columns[tab]))
            # updateCells clears unspecified cells in range in the same atomic
            # request; unlike clear()+update(), failure cannot leave an empty tab.
            await book.batch_update({"requests": [
                self._grid_request(sheet, row_count, col_count),
                self._values_request(sheet.id, 0, row_count, col_count, matrix),
            ]})
            logger.info("Sheets: Пересобрана вкладка '%s', строк=%d", tab, len(prepared))

    async def upsert_rows(self, tab: str, rows: Iterable[RowDTO]) -> None:
        """Replace complete rows by ID; add missing IDs without append calls."""
        prepared = self._prepare(tab, rows)
        if not prepared:
            return
        async with self._operation(tab, "upsert"):
            if self.mock:
                logger.info("Mock: Обновлена вкладка '%s'", tab)
                return
            book, sheet = await self._worksheet(tab)
            header = await sheet.row_values(1)
            ids = await sheet.col_values(1)
            if (header and header != list(self.columns[tab])) or (not header and any(ids)):
                raise SyncError("Шапка изменена; требуется пересборка из БД", tab=tab,
                                operation="upsert", retryable=False)
            positions = {}
            for index, key in enumerate(ids[1:], start=1):
                if not key:
                    continue
                if key in positions:
                    raise SyncError("Повторяющиеся ID; требуется пересборка из БД", tab=tab,
                                    operation="upsert", retryable=False)
                positions[key] = index
            requests = []
            if not header:
                requests.append(self._values_request(sheet.id, 0, 1, len(self.columns[tab]),
                                                     [[self._cell(field) for field in self.columns[tab]]]))
            next_row = max(1, len(ids))
            for key, cells in prepared.items():
                index = positions.get(key)
                if index is None:
                    index = next_row
                    next_row += 1
                requests.append(self._values_request(sheet.id, index, index + 1, len(cells), [cells]))
            requests.insert(0, self._grid_request(sheet, next_row, len(self.columns[tab])))
            await book.batch_update({"requests": requests})
            logger.info("Sheets: Обновлена вкладка '%s', строк=%d", tab, len(prepared))

    async def upsert_row(self, tab: str, row: RowDTO) -> None:
        """Update or insert one complete database DTO."""
        await self.upsert_rows(tab, [row])

    async def rebuild_all(self, data: Mapping[str, Iterable[RowDTO]]) -> None:
        """Rebuild entity tabs and update optional Clients/Archive projections."""
        extra = set(data) - set(TABS)
        if set(TABS) - set(data) or extra not in (set(), set(OVERVIEW_TABS)):
            raise ValueError("Нужны все семь вкладок, включая пустые списки")
        snapshots = {tab: list(data[tab]) for tab in TABS}
        for tab in TABS:
            self._prepare(tab, snapshots[tab])
        overview = {tab: [self._mapping(row) for row in data[tab]] for tab in OVERVIEW_TABS} if extra else None
        if overview is not None and self.overview_enabled:
            validate_overview_data(overview)
        for tab in TABS:
            await self.rebuild_tab(tab, snapshots[tab])
        if overview is not None and self.overview_enabled:
            await self.sync_overviews(overview)

    async def sync_overviews(self, data: Mapping[str, list[Mapping[str, Any]]]) -> None:
        """Preserve unowned legacy rows and atomically move owned rows to Archive."""
        validate_overview_data(data)
        async with self._operation("Клиенты / Архив", "overview"):
            if self.mock:
                logger.info("Mock: Обновлены сводки 'Клиенты' и 'Архив'")
                return
            book, sheets = await self._read_overviews()
            for attempt in range(6):
                structural = category_layout_requests(sheets, data, self._cell)
                if not structural:
                    break
                logger.info("Sheets: operation=overview stage=layout pass=%s", attempt + 1)
                await book.batch_update({"requests": structural})
                # Google has adjusted formulas, merged headings and row indices.
                # Never write the pre-insertion snapshot back over those changes.
                book, sheets = await self._read_overviews()
            else:
                raise ValueError("Не удалось стабилизировать разделы; проверьте параллельное редактирование листа")
            logger.info("Sheets: operation=overview stage=plan")
            requests = overview_requests(sheets, data, self._cell)
            logger.info("Sheets: operation=overview stage=write")
            await book.batch_update({"requests": requests})
            logger.info("Sheets: Обновлены сводки 'Клиенты' и 'Архив'")

    async def _read_overviews(self) -> tuple[Any, list[OverviewSheet]]:
        sheets = []
        for title in OVERVIEW_TABS:
            logger.info("Sheets: operation=overview stage=open tab=%s", title)
            book, sheet = await self._worksheet(title, minimum_cols=16)
            logger.info("Sheets: operation=overview stage=read tab=%s", title)
            values = await sheet.get_values(value_render_option="FORMULA")
            sheets.append(OverviewSheet(sheet.id, title, sheet.row_count, sheet.col_count, values))
        return book, sheets
