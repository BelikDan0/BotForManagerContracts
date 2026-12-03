from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Mapping

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

from src.models import AccountingDocumentType, BillingType, Direction, RegistryContractStatus


MONTHS = {
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4,
    "май": 5, "июнь": 6, "июль": 7, "август": 8,
    "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}
CONTRACT_NUMBER = re.compile(r"^\d{2}-\d{2}/\d{2}$")


class RegistryValidationError(ValueError):
    pass


@dataclass(frozen=True)
class RegistryDocumentValue:
    period_start: date
    document_type: AccountingDocumentType
    source_value: str


@dataclass(frozen=True)
class RegistryRow:
    source_key: str
    sheet_name: str
    row_number: int
    brand_name: str
    legal_entity_name: str
    inn: str
    service_name: str
    direction: Direction
    billing_type: BillingType
    amount: Decimal
    agreement_date: date
    end_date: date | None
    last_payment_date: date | None
    contract_number: str
    status: RegistryContractStatus
    account_manager_name: str | None
    specialist_name: str | None
    asana_url: str | None
    work_group_url: str | None
    address: str | None
    signer_name: str | None
    documents: tuple[RegistryDocumentValue, ...] = field(default_factory=tuple)


def _text(value: object) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return None if result in {"", "—", "-", "None"} else result


def _date(value: object, *, epoch: datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        converted = from_excel(value, epoch=epoch)
        return converted.date() if isinstance(converted, datetime) else converted
    if isinstance(value, str):
        for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value.strip(), fmt).date()
            except ValueError:
                pass
    raise RegistryValidationError(f"Некорректная дата договора: {value!r}")


def _amount(value: object) -> Decimal:
    try:
        result = Decimal(str(value).replace(" ", "").replace(",", "."))
    except (InvalidOperation, AttributeError):
        raise RegistryValidationError(f"Некорректная сумма: {value!r}") from None
    if result < 0:
        raise RegistryValidationError("Сумма не может быть отрицательной")
    return result.quantize(Decimal("0.01"))


def _status(value: object, sheet_name: str) -> RegistryContractStatus:
    normalized = (_text(value) or "").casefold()
    if sheet_name.casefold() == "архив" or normalized in {"архив", "закрыт", "завершен", "неактивен"}:
        return RegistryContractStatus.ARCHIVED
    if normalized in {"пауза", "на паузе", "приостановлен"}:
        return RegistryContractStatus.PAUSED
    if normalized in {"активен", "активный", "в работе"}:
        return RegistryContractStatus.ACTIVE
    raise RegistryValidationError(f"Неизвестный статус: {value!r}")


def _link(cell) -> str | None:
    if cell.hyperlink and cell.hyperlink.target:
        return cell.hyperlink.target.strip()
    return _text(cell.value)


def read_client_registry(
    path: str | Path,
    *,
    service_directions: Mapping[str, Direction],
    one_time_services: frozenset[str] = frozenset({"сайт"}),
) -> list[RegistryRow]:
    """Read the current two-row registry layout without persisting source data."""
    workbook = load_workbook(filename=Path(path), read_only=False, data_only=True)
    direction_map = {key.strip().casefold(): value for key, value in service_directions.items()}
    one_time = {value.casefold() for value in one_time_services}
    rows: list[RegistryRow] = []
    seen_contracts: set[tuple[str, str]] = set()

    for worksheet in workbook.worksheets:
        header_row = next(
            (row for row in range(1, min(worksheet.max_row, 20) + 1)
             if _text(worksheet.cell(row, 2).value) == "Клиент"),
            None,
        )
        if header_row is None:
            continue
        headers = {_text(worksheet.cell(header_row, col).value): col for col in range(1, worksheet.max_column + 1)}
        required = {
            "Клиент", "Юрлицо", "Услуги", "Сумма в мес, ₽", "ИНН компании", "Статус",
        }
        missing = required - headers.keys()
        if missing:
            raise RegistryValidationError(f"Лист {worksheet.title}: отсутствуют колонки {sorted(missing)}")

        is_archive = worksheet.title.casefold() == "архив"
        date_header = "Дата начала" if is_archive else "Дата договора"
        contract_header = None if is_archive else next(
            (name for name in headers if name and name.strip() == "Номер договора"), None
        )
        if date_header not in headers or (not is_archive and contract_header is None):
            if is_archive:
                continue
            raise RegistryValidationError(f"Лист {worksheet.title}: нет даты или номера договора")

        monthly_columns: list[tuple[int, int, AccountingDocumentType]] = []
        current_month: int | None = None
        for col in range(1, worksheet.max_column + 1):
            month_name = (_text(worksheet.cell(header_row, col).value) or "").casefold()
            if month_name in MONTHS:
                current_month = MONTHS[month_name]
            elif month_name:
                current_month = None
            kind = (_text(worksheet.cell(header_row + 1, col).value) or "").casefold()
            if current_month and kind:
                if kind == "счет":
                    monthly_columns.append((col, current_month, AccountingDocumentType.INVOICE))
                elif kind in {"акт", "акт/упд", "упд"}:
                    monthly_columns.append((col, current_month,
                                            AccountingDocumentType.UPD if "упд" in kind else AccountingDocumentType.ACT))

        for row_number in range(header_row + 2, worksheet.max_row + 1):
            brand_name = _text(worksheet.cell(row_number, headers["Клиент"]).value)
            legal_name = _text(worksheet.cell(row_number, headers["Юрлицо"]).value)
            service_name = _text(worksheet.cell(row_number, headers["Услуги"]).value)
            inn = _text(worksheet.cell(row_number, headers["ИНН компании"]).value)
            if not any((brand_name, legal_name, service_name, inn)):
                continue
            if not all((brand_name, legal_name, service_name, inn)):
                raise RegistryValidationError(f"Лист {worksheet.title}, строка {row_number}: неполные ключевые данные")
            normalized_service = service_name.casefold()
            if normalized_service not in direction_map:
                raise RegistryValidationError(
                    f"Лист {worksheet.title}, строка {row_number}: для услуги {service_name!r} не задано направление"
                )
            if not inn.isdigit() or len(inn) not in (10, 12):
                raise RegistryValidationError(f"Лист {worksheet.title}, строка {row_number}: некорректный ИНН")

            contract_number = (
                _text(worksheet.cell(row_number, headers[contract_header]).value) if contract_header else None
            )
            if not contract_number:
                if is_archive:
                    contract_number = f"archive-{inn}-{row_number}"
                else:
                    raise RegistryValidationError(f"Лист {worksheet.title}, строка {row_number}: нет номера договора")
            if not is_archive and not CONTRACT_NUMBER.fullmatch(contract_number):
                raise RegistryValidationError(
                    f"Лист {worksheet.title}, строка {row_number}: неверный формат номера договора"
                )
            identity = (inn, contract_number)
            if identity in seen_contracts:
                raise RegistryValidationError(f"Дублируется договор {contract_number} для ИНН {inn}")
            seen_contracts.add(identity)

            agreement_date = _date(worksheet.cell(row_number, headers[date_header]).value, epoch=workbook.epoch)
            end_date_value = worksheet.cell(row_number, headers["Договор до"]).value if "Договор до" in headers else None
            last_payment_value = (
                worksheet.cell(row_number, headers["Последняя оплата"]).value
                if "Последняя оплата" in headers else None
            )
            documents = []
            for col, month, document_type in monthly_columns:
                value = _text(worksheet.cell(row_number, col).value)
                if value:
                    year = agreement_date.year + (1 if month < agreement_date.month else 0)
                    documents.append(RegistryDocumentValue(date(year, month, 1), document_type, value))

            status_header = "Статус"
            rows.append(RegistryRow(
                source_key=f"clients_registry:{inn}:{contract_number}",
                sheet_name=worksheet.title,
                row_number=row_number,
                brand_name=brand_name,
                legal_entity_name=legal_name,
                inn=inn,
                service_name=service_name,
                direction=direction_map[normalized_service],
                billing_type=BillingType.ONE_TIME if normalized_service in one_time else BillingType.MONTHLY,
                amount=_amount(worksheet.cell(row_number, headers["Сумма в мес, ₽"]).value),
                agreement_date=agreement_date,
                end_date=_date(end_date_value, epoch=workbook.epoch) if end_date_value else None,
                last_payment_date=_date(last_payment_value, epoch=workbook.epoch) if last_payment_value else None,
                contract_number=contract_number,
                status=_status(worksheet.cell(row_number, headers[status_header]).value, worksheet.title),
                account_manager_name=_text(worksheet.cell(
                    row_number,
                    headers.get("Ответсвенный менеджер", headers.get("Ответственный менеджер", headers.get("Ответственный", 1))),
                ).value),
                specialist_name=_text(worksheet.cell(row_number, headers.get("Ответственный сотрудник", 1)).value),
                asana_url=_link(worksheet.cell(row_number, headers.get("Асана", 1))),
                work_group_url=_link(worksheet.cell(row_number, headers.get("рабочая группа в ТГ/Макс", 1))),
                address=_text(worksheet.cell(row_number, headers.get("Адрес точки", 1)).value),
                signer_name=_text(worksheet.cell(row_number, headers.get("Собственник / руководитель", 1)).value),
                documents=tuple(documents),
            ))
    return rows
