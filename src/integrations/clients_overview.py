"""Build an atomic Sheets update for the existing Clients/Archive layouts.

Only rows tagged with DB_KEY belong to the bot. Untagged historical rows and
unrecognized columns are preserved; sheet values never flow back into the DB.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import Any, Callable, Mapping

from .clients_categories import CATEGORY_KEY, category_sections, blank_rows, record_category
from .registry_presentation import DOCUMENT_STATES

DB_KEY = "__db_row_id"
SECTION_KEY = "__db_section__"
OVERVIEW_TABS = ("Клиенты", "Архив")
EXTRA_HEADERS = ("Состояние документа", "ID проекта", "ID договора", "ID услуги")
CLIENT_HEADERS = (
    "#", "Клиент", "Юрлицо", "Услуги", "Сумма в мес, ₽", "Дата договора", "Номер договора",
    "Статус", "Ответсвенный менеджер", "Ответственный сотрудник", "Асана",
    "рабочая группа в ТГ/Макс", "Адрес точки", "Собственник / руководитель", "ИНН компании",
)
ARCHIVE_HEADERS = (
    "#", "Клиент", "Направление", "Юрлицо", "Услуги", "Сумма в мес, ₽", "Дата начала",
    "Договор до", "Последняя оплата", "Статус", "Ответственный", "Асана", "Адрес точки",
    "Собственник / руководитель", "ИНН компании",
)
FIELDS = {
    "Клиент": "client", "Юрлицо": "legal_entity_name", "Услуги": "service_name",
    "Сумма в мес, ₽": "amount", "Сумма в мес": "amount", "Дата договора": "agreement_date",
    "Номер договора": "contract_number", "Статус": "status", "Ответсвенный менеджер": "manager",
    "Ответственный менеджер": "manager", "Ответственный сотрудник": "specialist",
    "Асана": "asana_url", "рабочая группа в ТГ/Макс": "work_group_url", "Адрес точки": "address",
    "Собственник / руководитель": "signer_name", "ИНН компании": "inn", "Направление": "direction",
    "Дата начала": "start_date", "Договор до": "end_date", "Последняя оплата": "last_payment_date",
    "Ответственный": "responsible",
    "Состояние документа": "document_status", "ID проекта": "project_id",
    "ID договора": "contract_id", "ID услуги": "service_id",
}
MONTHS = dict(zip(("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
                   "сентябрь", "октябрь", "ноябрь", "декабрь"), range(1, 13)))
DOC_LABELS = {"planned": "Запланирован", "prepared": "Подготовлен", "issued": "Выставлен",
              "signed": "Подписан", "cancelled": "Отменён"}


def normalize(value: Any) -> str:
    return " ".join(str(value or "").split())


def validate_overview_rows(rows: list[Mapping[str, Any]]) -> None:
    """Validate the complete source before any sheet write."""
    seen = set()
    required = set(FIELDS.values()) | {"id", "documents"}
    for row in rows:
        if not isinstance(row, Mapping) or required - row.keys():
            raise ValueError("Неполные данные строки сводки")
        key = row["id"]
        if not isinstance(key, str) or not re.fullmatch(r"(?:service|contract):[1-9][0-9]*", key) or key in seen:
            raise ValueError("Некорректный или повторный внутренний ID сводки")
        if row["status"] not in {"Активен", "На паузе", "Архив"}:
            raise ValueError("Некорректный статус сводки")
        if row["document_status"] not in DOCUMENT_STATES.values():
            raise ValueError("Некорректное состояние документа")
        for field in ("project_id", "contract_id", "service_id"):
            value = row[field]
            if value is None and field == "service_id":
                continue
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2 ** 31:
                raise ValueError("Некорректный ID объекта сводки")
        record_category(row)
        if not isinstance(row["documents"], list):
            raise ValueError("Некорректные документы сводки")
        if not isinstance(row["amount"], Decimal) or not row["amount"].is_finite() or row["amount"] < 0:
            raise ValueError("Сумма сводки должна быть конечным неотрицательным Decimal")
        for document in row["documents"]:
            if (not isinstance(document, Mapping)
                    or {"period_start", "document_type", "status"} - document.keys()
                    or document["document_type"] not in {"invoice", "act", "upd"}
                    or document["status"] not in DOC_LABELS):
                raise ValueError("Неполные или неизвестные данные документа сводки")
            date.fromisoformat(document["period_start"])
        seen.add(key)


def validate_overview_data(data: Mapping[str, list[Mapping[str, Any]]]) -> None:
    if set(data) != set(OVERVIEW_TABS):
        raise ValueError("Нужны обе сводки: Клиенты и Архив")
    validate_overview_rows([*data["Клиенты"], *data["Архив"]])
    if any(row["status"] == "Архив" for row in data["Клиенты"]) or any(row["status"] != "Архив" for row in data["Архив"]):
        raise ValueError("Статус строки не соответствует целевому листу сводки")


@dataclass(frozen=True)
class OverviewSheet:
    id: int
    title: str
    row_count: int
    col_count: int
    values: list[list[Any]]


class _Plan:
    def __init__(self, sheet: OverviewSheet, cell: Callable[[Any], dict[str, Any]]) -> None:
        self.sheet, self.cell = sheet, cell
        self.requests: list[dict[str, Any]] = []
        self.values = [list(row) for row in sheet.values]
        self.archive = sheet.title == "Архив"
        headers = ARCHIVE_HEADERS if self.archive else CLIENT_HEADERS
        self.header = next((i for i, row in enumerate(self.values[:20])
                            if {"Клиент", "Юрлицо", "ИНН компании"} <= {normalize(value) for value in row}), None)
        if self.header is None:
            if any(any(value not in (None, "") for value in row) for row in self.values):
                raise ValueError("Не найдена шапка сводки в первых 20 строках")
            self.header = 4
            self.set_row(self.header, list(headers))
        raw = self.values[self.header]
        names = [normalize(value) for value in raw]
        duplicates = {name for name, count in Counter(names).items() if count > 1 and name in FIELDS | {DB_KEY: None}}
        if duplicates:
            raise ValueError("Повторяющиеся столбцы сводки")
        self.columns = {name: i for i, name in enumerate(names) if name}
        required = {"Клиент", "Юрлицо", "Услуги", "ИНН компании", "Статус"}
        if not self.archive:
            required.add("Номер договора")
        if required - self.columns.keys():
            raise ValueError("Шапка сводки не содержит обязательных столбцов")
        self.start = self.header + (1 if self.archive else 2)
        self.key_col = self.columns.get(DB_KEY)
        if self.key_col is None:
            self.key_col = max(len(row) for row in self.values)
            self.set_cell(self.header, self.key_col, DB_KEY)
        self.columns[DB_KEY] = self.key_col
        # Append metadata without shifting month columns, notes or service keys.
        for name in EXTRA_HEADERS:
            if name not in self.columns:
                col = max(len(row) for row in self.values)
                self.set_cell(self.header, col, name)
                self.columns[name] = col
        self.month_columns = self._month_columns()
        self.owned: dict[str, int] = {}
        self.section = None
        self.legacy: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        self.pairs: dict[tuple[str, str], list[int]] = defaultdict(list)
        self.last = self.start - 1
        self.format_row = None
        for index in range(self.start, len(self.values)):
            row = self.values[index]
            key = self.get(index, self.key_col)
            if key == SECTION_KEY:
                self.section = index
            elif str(key).startswith(CATEGORY_KEY):
                if str(key)[len(CATEGORY_KEY):] not in {"geo", "crm", "other"}:
                    raise ValueError("Повреждён маркер категории")
            elif key:
                if not re.fullmatch(r"(?:service|contract):[1-9][0-9]*", str(key)) or key in self.owned:
                    raise ValueError("Повторный или повреждённый внутренний ID сводки")
                self.owned[key] = index
            elif "Номер договора" in self.columns:
                pair = (normalize(self.get(index, self.columns["ИНН компании"])),
                        normalize(self.get(index, self.columns["Номер договора"])))
                if all(pair):
                    self.pairs[pair].append(index)
                    self.legacy[(*pair, normalize(self.get(index, self.columns["Услуги"])).casefold())].append(index)
            if self.get(index, self.columns["Юрлицо"]):
                self.format_row = index
            # Empty numbered template rows can contain formulas down to row 1000.
            # They must not push new data to row 1001.
            business_cols = [self.columns[name] for name in ("Клиент", "Юрлицо", "Услуги", "ИНН компании")]
            if any(value not in (None, "") and not str(value).startswith("=") for value in row) or any(
                self.get(index, col) for col in business_cols
            ):
                self.last = index
        self.next = max(self.start, self.last + 1)
        self.used = set(self.owned.values())

    def get(self, row: int, col: int) -> Any:
        return self.values[row][col] if row < len(self.values) and col < len(self.values[row]) else ""

    def set_cell(self, row: int, col: int, value: Any) -> None:
        while len(self.values) <= row:
            self.values.append([])
        while len(self.values[row]) <= col:
            self.values[row].append("")
        self.values[row][col] = value
        self.requests.append({"updateCells": {
            "range": {"sheetId": self.sheet.id, "startRowIndex": row, "endRowIndex": row + 1,
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "rows": [{"values": [self.cell(value)]}],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }})

    def set_row(self, row: int, values: list[Any]) -> None:
        for col, value in enumerate(values):
            self.set_cell(row, col, value)

    def _month_columns(self) -> dict[int, tuple[int, int | None, str]]:
        result = {}
        current = None
        for col, value in enumerate(self.values[self.header]):
            name = normalize(value).casefold()
            match = re.fullmatch(r"([а-яё]+)(?:\s+(20[0-9]{2}))?", name)
            if match and match[1] in MONTHS:
                current = (MONTHS[match[1]], int(match[2]) if match[2] else None)
            elif name:
                current = None
            kind = normalize(self.get(self.header + 1, col)).casefold()
            if current and kind in {"счет", "счёт", "акт", "упд", "акт/упд"}:
                result[col] = (*current, "invoice" if kind in {"счет", "счёт"} else "closing")
        return result

    def legacy_candidate(self, record: Mapping[str, Any], pair_counts: Counter) -> int | None:
        if "Номер договора" in self.columns:
            pair = (normalize(record["inn"]), normalize(record["contract_number"]))
            candidates = [i for i in self.legacy.get((*pair, normalize(record["service_name"]).casefold()), []) if i not in self.used]
            if not candidates and pair_counts[pair] == 1:
                candidates = [i for i in self.pairs.get(pair, []) if i not in self.used]
            if len(candidates) > 1:
                raise ValueError("Неоднозначные старые строки: требуется сверка перед привязкой ID")
            if candidates:
                return candidates[0]
        return None

    def add(self, record: Mapping[str, Any], pair_counts: Counter) -> None:
        index = self.owned.get(record["id"])
        if index is None:
            index = self.legacy_candidate(record, pair_counts)
        new_row = index is None
        groups = category_sections(self)
        if groups:
            group = groups.get(record_category(record))
            if group is None:
                raise ValueError("Не подготовлен раздел категории")
            if index is None:
                free = blank_rows(self, group)
                if not free:
                    raise ValueError("В разделе нет подготовленных свободных строк")
                index = free[0]
            elif not group.contains(index):
                raise ValueError("Строка находится вне категории: требуется подготовка структуры")
        if new_row:
            if index is None:
                index = self._append_row()
            self._format_new_row(index)
        self.used.add(index)
        self.owned[record["id"]] = index
        self._write_record(index, record)

    def _append_row(self) -> int:
        """Compatibility for an ungrouped Archive or direct low-level callers."""
        if self.section is None:
            self.section = self.next
            self.next += 1
            self.set_cell(self.section, 0, "Данные бота · источник PostgreSQL")
            self.set_cell(self.section, self.key_col, SECTION_KEY)
            self.requests.append({"repeatCell": {
                    "range": {"sheetId": self.sheet.id, "startRowIndex": self.section, "endRowIndex": self.section + 1,
                              "startColumnIndex": 0, "endColumnIndex": min(15, self.key_col)},
                    "cell": {"userEnteredFormat": {"backgroundColor": {"red": 0.1, "green": 0.13, "blue": 0.18},
                                                     "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}}}},
                    "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat",
            }})
        index = self.next
        self.next += 1
        return index

    def _format_new_row(self, index: int) -> None:
        if self.format_row is not None:
            self.requests.append({"copyPaste": {
                    "source": {"sheetId": self.sheet.id, "startRowIndex": self.format_row, "endRowIndex": self.format_row + 1,
                               "startColumnIndex": 0, "endColumnIndex": min(15, self.key_col)},
                    "destination": {"sheetId": self.sheet.id, "startRowIndex": index, "endRowIndex": index + 1,
                                    "startColumnIndex": 0, "endColumnIndex": min(15, self.key_col)},
                    "pasteType": "PASTE_FORMAT",
            }})

    def _write_record(self, index: int, record: Mapping[str, Any]) -> None:
        for name, col in self.columns.items():
            if name in FIELDS:
                value = record[FIELDS[name]]
                self.set_cell(index, col, value)
                if name in {"Статус", "Состояние документа"}:
                    note = ("Рабочая активность из БД; подписание указано отдельно. "
                            if name == "Статус" else "Состояние файла: черновик или подписанный документ. ")
                    self.requests.append({"updateCells": {
                        "range": {"sheetId": self.sheet.id, "startRowIndex": index, "endRowIndex": index + 1,
                                  "startColumnIndex": col, "endColumnIndex": col + 1},
                        "rows": [{"values": [{"note": note + "Изменения выполняются через бота; ручная правка не изменяет БД."}]}],
                        "fields": "note",
                    }})
            if name in {"Статус", "Ответсвенный менеджер", "Ответственный менеджер", "Ответственный сотрудник", "Ответственный"}:
                # The projection is read-only; dropdown edits never update DB.
                # Changing a dropdown cannot assign staff or change DB status.
                self.requests.append({"setDataValidation": {"range": {
                    "sheetId": self.sheet.id, "startRowIndex": index, "endRowIndex": index + 1,
                    "startColumnIndex": col, "endColumnIndex": col + 1,
                }}})
        for col, (month, year, kind) in self.month_columns.items():
            descriptions = []
            for document in record["documents"]:
                period = date.fromisoformat(document["period_start"])
                if period.month != month or (year is not None and period.year != year):
                    continue
                if (document["document_type"] == "invoice") != (kind == "invoice"):
                    continue
                label = DOC_LABELS[document["status"]]
                descriptions.append(f"{period:%m.%Y}: {document['document_type']} №{document.get('number') or '—'} — {label}")
            self.set_cell(index, col, "; ".join(descriptions))
        status_colors = {"Активен": (0.78, 0.94, 0.79), "На паузе": (1, 0.94, 0.7),
                         "Архив": (0.88, 0.88, 0.88)}
        red, green, blue = status_colors[record["status"]]
        self.requests.append({"repeatCell": {
            "range": {"sheetId": self.sheet.id, "startRowIndex": index, "endRowIndex": index + 1,
                      "startColumnIndex": self.columns["Статус"], "endColumnIndex": self.columns["Статус"] + 1},
            "cell": {"userEnteredFormat": {"backgroundColor": {"red": red, "green": green, "blue": blue}}},
            "fields": "userEnteredFormat.backgroundColor",
        }})
        self.set_cell(index, self.key_col, record["id"])

    def clear_stale(self, expected: set[str]) -> None:
        for key, index in self.owned.items():
            if key in expected:
                continue
            for col in set(self.month_columns) | {col for name, col in self.columns.items() if name in FIELDS}:
                self.set_cell(index, col, None)
            if "#" in self.columns:
                self.set_cell(index, self.columns["#"], None)
            self.set_cell(index, self.key_col, None)

    def finish(self) -> list[dict[str, Any]]:
        groups = category_sections(self)
        if groups:
            if self.section is not None and not any(
                self.get(index, self.columns["Клиент"]) or self.get(index, self.columns["Юрлицо"])
                for index in range(self.section + 1, len(self.values))
            ):
                self.set_cell(self.section, 0, None)
                self.set_cell(self.section, self.key_col, None)
                self.requests.append({"repeatCell": {
                    "range": {"sheetId": self.sheet.id, "startRowIndex": self.section, "endRowIndex": self.section + 1,
                              "startColumnIndex": 0, "endColumnIndex": min(15, self.key_col)},
                    "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 1, "blue": 1},
                                                     "textFormat": {"bold": False, "foregroundColor": {"red": 0, "green": 0, "blue": 0}}}},
                    "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat",
                }})
            for section in category_sections(self).values():
                raw = str(self.get(section.header, 0))
                formula_prefix = re.match(r'^\s*=\s*"((?:[^"]|"")*?договоров\s*:\s*)"', raw, re.I)
                literal_prefix = re.match(r'^(.*?договоров\s*:\s*)\d+\s*$', raw, re.I)
                match = formula_prefix or literal_prefix
                if match:
                    prefix = match[1].replace('""', '"') if formula_prefix else match[1]
                    count = sum(bool(self.get(i, self.columns["Клиент"]) and self.get(i, self.columns["Юрлицо"]))
                                for i in range(section.header + 1, min(section.end, len(self.values))))
                    self.set_cell(section.header, 0, prefix + str(count))
        # Regenerate display numbers, including old broken formulas, on every
        # sync. They are never used as database IDs or written as formulas.
        populated = [i for i in range(self.start, len(self.values))
                     if self.get(i, self.columns["Клиент"]) and self.get(i, self.columns["Юрлицо"])]
        if "#" in self.columns:
            col = self.columns["#"]
            for number, index in enumerate(populated, start=1):
                self.set_cell(index, col, number)
            for index in range(self.start, len(self.values)):
                if not self.get(index, self.columns["Клиент"]) and not self.get(index, self.columns["Юрлицо"]):
                    value = str(self.get(index, col))
                    if value.startswith(("=IF(", "=ЕСЛИ(")) or value.isdigit() or value in {"#ERROR!", "#NAME?"}:
                        self.set_cell(index, col, None)
        rows = max(self.sheet.row_count, len(self.values), self.next)
        cols = max(self.sheet.col_count, max(len(row) for row in self.values))
        counter = str(self.get(1, 0))
        label = "В архиве" if self.archive else "Активных клиентов"
        if label in counter:
            clients = {normalize(self.get(i, self.columns["Клиент"])).casefold() for i in populated
                       if self.archive or self.get(i, self.columns["Статус"]) == "Активен"}
            self.set_cell(1, 0, f"{label}: {len(clients)}")
        return [{"updateSheetProperties": {
            "properties": {"sheetId": self.sheet.id, "gridProperties": {"rowCount": rows, "columnCount": cols}},
            "fields": "gridProperties.rowCount,gridProperties.columnCount",
        }}, *self.requests, {"updateDimensionProperties": {
            "range": {"sheetId": self.sheet.id, "dimension": "COLUMNS", "startIndex": self.key_col, "endIndex": self.key_col + 1},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser",
        }}]


def overview_requests(sheets: list[OverviewSheet], data: Mapping[str, list[Mapping[str, Any]]],
                      cell: Callable[[Any], dict[str, Any]]) -> list[dict[str, Any]]:
    """Both sheets are written in one batch, including moves to/from Archive."""
    combined = [*data["Клиенты"], *data["Архив"]]
    validate_overview_data(data)
    plans = [_Plan(sheet, cell) for sheet in sheets]
    all_pairs = Counter((normalize(row["inn"]), normalize(row["contract_number"])) for row in combined)
    owned_keys = {key for plan in plans for key in plan.owned}
    for record in combined:
        if record["id"] in owned_keys:
            continue
        target = "Архив" if record in data["Архив"] else "Клиенты"
        for plan in plans:
            if plan.sheet.title != target:
                index = plan.legacy_candidate(record, all_pairs)
                if index is not None:
                    # Bootstrap a uniquely identifiable legacy row before a
                    # first-ever archive move. No sheet value becomes DB data.
                    plan.owned[record["id"]] = index
                    plan.used.add(index)
                    owned_keys.add(record["id"])
    requests = []
    for plan in plans:
        records = data[plan.sheet.title]
        pair_counts = Counter((normalize(row["inn"]), normalize(row["contract_number"])) for row in records)
        for record in records:
            plan.add(record, pair_counts)
        plan.clear_stale({row["id"] for row in records})
        requests.extend(plan.finish())
    return requests
