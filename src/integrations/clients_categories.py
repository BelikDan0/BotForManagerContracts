"""Deterministic category placement and retry-safe structural Sheets updates."""
from collections import Counter
from dataclasses import dataclass
import re
from typing import Any, Callable, Mapping

CATEGORY_KEY = "__db_category:"
CATEGORIES = ("geo", "crm", "other")
TITLES = {"geo": "Геомаркетинг", "crm": "CRM", "other": "SEO, Директ, сайты и прочие услуги"}


def service_category(name: str, profile: str | None = None) -> str:
    """Use canonical catalog/template identifiers, never agency or company names."""
    name = " ".join(name.casefold().split()).split(" (")[0]
    if name in {"geo", "гео", "геомаркетинг"}:
        return "geo"
    if name in {"crm", "црм", "crm-маркетинг", "crm маркетинг"}:
        return "crm"
    if profile in {"geo", "crm"}:
        return profile
    return "other"


def record_category(record: Mapping[str, Any]) -> str:
    category = record.get("category")
    if category is not None:
        if category not in CATEGORIES:
            raise ValueError("Неизвестная категория услуги")
        return category
    return service_category(str(record["service_name"]))


def _heading_category(label: str) -> str | None:
    label = label.casefold()
    matches = set()
    if re.search(r"геомаркет|\bgeo\b|\bгео\b", label):
        matches.add("geo")
    if re.search(r"\bcrm\b|\bцрм\b", label):
        matches.add("crm")
    if re.search(r"\bseo\b|\bсео\b|директ|\bdirect\b|сайт|\bsite\b|остальное|прочие", label):
        matches.add("other")
    if len(matches) > 1:
        raise ValueError("Заголовок объединяет разные категории; требуется однозначная разметка разделов")
    return next(iter(matches), None)


@dataclass(frozen=True)
class CategorySection:
    category: str | None
    header: int
    end: int

    def contains(self, index: int) -> bool:
        return self.header < index < self.end


def sections(plan: Any) -> list[CategorySection]:
    """Read labels in ordinary or formula-based black section headers."""
    if plan.archive:
        return []
    headings = []
    for index in range(plan.header + 1, len(plan.values)):
        key = str(plan.get(index, plan.key_col))
        if key.startswith(("service:", "contract:")):
            continue
        if any(plan.get(index, plan.columns[name]) for name in ("Клиент", "Юрлицо", "Услуги", "ИНН компании")):
            continue
        label = str(plan.get(index, 0))
        if key.startswith(CATEGORY_KEY):
            category = key[len(CATEGORY_KEY):]
            if category not in CATEGORIES:
                raise ValueError("Повреждён служебный маркер категории")
        else:
            category = _heading_category(label)
        if category is not None or key == "__db_section__" or "договоров" in label.casefold():
            headings.append((category, index))
    known = [category for category, _ in headings if category]
    if len(known) != len(set(known)):
        raise ValueError("Несколько разделов одной категории: требуется явное разделение направлений")
    return [CategorySection(category, index, headings[pos + 1][1] if pos + 1 < len(headings)
                            else max(plan.sheet.row_count, len(plan.values)))
            for pos, (category, index) in enumerate(headings)]


def category_sections(plan: Any) -> dict[str, CategorySection]:
    return {section.category: section for section in sections(plan) if section.category}


def blank_rows(plan: Any, section: CategorySection) -> list[int]:
    result = []
    for index in range(section.header + 1, section.end):
        if index in plan.used:
            continue
        row = plan.values[index] if index < len(plan.values) else []
        occupied = False
        for col, value in enumerate(row):
            if value in (None, ""):
                continue
            if col == plan.columns.get("#") and (
                str(value).startswith("=IF(") or str(value).isdigit()
            ):
                continue
            occupied = True
            break
        if not occupied:
            result.append(index)
    return result


def category_layout_requests(sheets: list[Any], data: Mapping[str, list[Mapping[str, Any]]],
                             cell: Callable) -> list[dict[str, Any]]:
    """One preparation phase; caller rereads after each committed phase.

    Metadata -> missing sections -> capacity -> moves. Native row insertion
    adjusts formulas and merged headers; no stale snapshot is written afterward.
    Blank insertions and ID-preserving cut/paste are safe to retry after timeout.
    """
    from .clients_overview import _Plan, validate_overview_data

    validate_overview_data(data)
    if not data["Клиенты"]:
        return []
    client = next(sheet for sheet in sheets if sheet.title == "Клиенты")
    plan = _Plan(client, cell)
    if plan.requests:
        return plan.finish()  # Persist a missing header/ID column before moving.
    groups = category_sections(plan)
    wanted = {record_category(row) for row in data["Клиенты"]}
    missing = wanted - groups.keys()
    if missing:
        for category in CATEGORIES:
            if category not in missing:
                continue
            index = plan.next
            plan.next += 1
            plan.set_cell(index, 0, f"{TITLES[category]} · договоров: 0")
            plan.set_cell(index, plan.key_col, CATEGORY_KEY + category)
            plan.requests.append({"repeatCell": {
                "range": {"sheetId": client.id, "startRowIndex": index, "endRowIndex": index + 1,
                          "startColumnIndex": 0, "endColumnIndex": min(15, plan.key_col)},
                "cell": {"userEnteredFormat": {"backgroundColor": {"red": 0.1, "green": 0.13, "blue": 0.18},
                                                 "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}}}},
                "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat",
            }})
        return plan.finish()

    archive = _Plan(next(sheet for sheet in sheets if sheet.title == "Архив"), cell)
    pairs = Counter((str(row["inn"]).strip(), str(row["contract_number"]).strip()) for row in data["Клиенты"])
    positions = []
    for record in data["Клиенты"]:
        index = plan.owned.get(record["id"])
        if index is None and record["id"] not in archive.owned:
            index = plan.legacy_candidate(record, pairs)
        if index is not None:
            plan.used.add(index)
        positions.append((record, index))
    needed = Counter(record_category(record) for record, index in positions
                     if index is None or not groups[record_category(record)].contains(index))
    free = {category: blank_rows(plan, group) for category, group in groups.items()}
    insertions = [(groups[category].end, count - len(free[category]))
                  for category, count in needed.items() if count > len(free[category])]
    if insertions:
        requests = []
        row_count = client.row_count
        for index, count in sorted(insertions, reverse=True):
            if index == row_count:
                requests.append({"appendDimension": {"sheetId": client.id, "dimension": "ROWS", "length": count}})
            else:
                if index + count > row_count:
                    padding = index + count - row_count
                    requests.append({"appendDimension": {"sheetId": client.id, "dimension": "ROWS", "length": padding}})
                    row_count += padding
                requests.append({"insertDimension": {
                    "range": {"sheetId": client.id, "dimension": "ROWS", "startIndex": index, "endIndex": index + count},
                    "inheritFromBefore": True,
                }})
            row_count += count
        return requests

    for record, index in positions:
        category = record_category(record)
        if index is not None and groups[category].contains(index):
            continue
        destination = free[category].pop(0)
        if index is None:
            continue  # Reserve a slot; the final data batch writes the new row.
        if record["id"] not in plan.owned:
            plan.set_cell(index, plan.key_col, record["id"])
        plan.requests.append({"cutPaste": {
            "source": {"sheetId": client.id, "startRowIndex": index, "endRowIndex": index + 1,
                       "startColumnIndex": 0, "endColumnIndex": max(client.col_count, plan.key_col + 1)},
            "destination": {"sheetId": client.id, "rowIndex": destination, "columnIndex": 0},
            "pasteType": "PASTE_NORMAL",
        }})
    return plan.requests
