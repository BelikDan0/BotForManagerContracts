"""Deterministic service/payment plans from owner-confirmed commercial terms."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from src.integrations.contract_terms import ContractInputError, ContractTerms

EVENT_LABELS = {
    "agreement_signed": "подписание договора",
    "acceptance_act_signed": "подписание акта приёмки",
    "invoice_or_period_start": "выставление счёта либо начало периода по условиям договора",
    "ai_invoice_issued": "отдельный счёт на ИИ-модуль",
}
DAY_LABELS = {"working": "рабочих дней", "banking": "банковских дней", "calendar": "календарных дней"}


@dataclass(frozen=True)
class ServicePlan:
    name: str
    amount: Decimal
    billing_type: str
    scope: Mapping[str, Any]


@dataclass(frozen=True)
class PaymentPlan:
    key: str
    name: str
    amount: Decimal
    period_start: date
    period_end: date
    due_date: date | None = None
    due_event: str | None = None
    offset_days: int | None = None
    day_type: str | None = None

    def serialize(self) -> dict[str, Any]:
        """JSON-safe immutable snapshot; money is never converted to float."""
        result = asdict(self)
        for name in ("period_start", "period_end", "due_date"):
            result[name] = result[name].isoformat() if result[name] else None
        result["amount"] = format(self.amount, ".2f")
        return result


@dataclass(frozen=True)
class FinancialPlan:
    services: tuple[ServicePlan, ...]
    payments: tuple[PaymentPlan, ...]

    def summary(self) -> str:
        lines = ["В БД будут сохранены услуги и график оплат:"]
        for payment in self.payments:
            if payment.due_date:
                due = payment.due_date.strftime("%d.%m.%Y")
            else:
                due = (f"{EVENT_LABELS[payment.due_event]} + {payment.offset_days} "
                       f"{DAY_LABELS[payment.day_type]}; календарная дата пока неизвестна")
            lines.append(f"• {payment.name}: {payment.amount:.2f} ₽ — {due}.")
        lines.append("Сохранение плана не означает подписание договора, выставление счёта или получение денег.")
        return "\n".join(lines)


def needs_explicit_schedule(profile: str | None, terms: ContractTerms) -> bool:
    """Long CRM/custom terms have no unambiguous period/calendar rule."""
    return profile not in {"site", "direct", "geo", "seo", "crm"} or (
        profile == "crm" and (terms.end_date - terms.start_date).days >= 31
    )


def _money(value: Any) -> Decimal:
    try:
        if not isinstance(value, str):
            raise ValueError
        amount = Decimal(value.replace(" ", "").replace(",", "."))
        if not amount.is_finite() or not 0 < amount < Decimal("1e16") or amount != amount.quantize(Decimal("0.01")):
            raise ValueError
        return amount
    except (ValueError, InvalidOperation):
        raise ContractInputError("Платёж: нужна положительная сумма с точностью до копейки.") from None


def validate_explicit_schedule(rows: list[dict[str, Any]], terms: ContractTerms) -> tuple[PaymentPlan, ...]:
    """One-time totals and each explicitly defined monthly period must balance."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= 60:
        raise ContractInputError("Укажите от 1 до 60 платежей.")
    payments = []
    periods: dict[tuple[date, date], Decimal] = {}
    for index, row in enumerate(rows, start=1):
        try:
            if not isinstance(row, dict) or set(row) != {"name", "amount", "due_date", "period_start", "period_end"}:
                raise ValueError
            name = row["name"]
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:
                raise ValueError
            due, start, end = (date.fromisoformat(row[field]) for field in ("due_date", "period_start", "period_end"))
            if not terms.start_date <= start <= end <= terms.end_date:
                raise ValueError
            if terms.billing_type == "one_time" and (start != terms.start_date or end != terms.end_date):
                raise ValueError
        except (TypeError, ValueError, KeyError):
            raise ContractInputError("Проверьте название платежа и даты периода: период должен лежать в сроках договора.") from None
        amount = _money(row["amount"])
        periods[(start, end)] = periods.get((start, end), Decimal("0")) + amount
        payments.append(PaymentPlan(f"manual_{index}", name.strip(), amount, start, end, due_date=due))
    if any(total != terms.amount for total in periods.values()):
        raise ContractInputError("Сумма платежей должна равняться стоимости договора, а при ежемесячной оплате — стоимости каждого указанного периода.")
    ordered = sorted(periods)
    if ordered[0][0] != terms.start_date or ordered[-1][1] != terms.end_date or any(
        following[0] != previous[1] + timedelta(days=1) for previous, following in zip(ordered, ordered[1:])
    ):
        raise ContractInputError("Расчётные периоды должны покрывать срок договора без пропусков и пересечений.")
    return tuple(payments)


def parse_explicit_schedule(text: str, terms: ContractTerms) -> list[dict[str, str]]:
    """Parse five pipe-separated fields per payment without language-model guesses."""
    if len(text) > 16000:
        raise ContractInputError("График слишком длинный.")
    rows = []
    try:
        for line in text.splitlines():
            if not line.strip():
                continue
            name, amount, due, start, end = (part.strip() for part in line.split("|"))
            rows.append({"name": name, "amount": amount,
                         "due_date": datetime.strptime(due, "%d.%m.%Y").date().isoformat(),
                         "period_start": datetime.strptime(start, "%d.%m.%Y").date().isoformat(),
                         "period_end": datetime.strptime(end, "%d.%m.%Y").date().isoformat()})
    except ValueError:
        raise ContractInputError("Формат: Название | Сумма | Дата платежа | Начало периода | Конец периода. Даты — ДД.ММ.ГГГГ.") from None
    validate_explicit_schedule(rows, terms)
    return rows


def build_financial_plan(
    terms: ContractTerms, profile: str | None, *, details: Mapping[str, Any] | None = None,
    explicit_schedule: list[dict[str, Any]] | None = None,
) -> FinancialPlan:
    """Create only the agreed period; never infer signing dates or auto-renewals."""
    details = details or {}
    if profile in {"site", "direct", "geo", "seo", "crm"} and terms.billing_type != ("one_time" if profile == "site" else "monthly"):
        raise ContractInputError("Периодичность оплаты не соответствует выбранному шаблону.")
    scope = {"period_start": terms.start_date.isoformat(), "period_end": terms.end_date.isoformat(),
             "source": "owner_confirmed_contract", "automatic_renewal_accrual": False}

    def relative(key: str, name: str, amount: Decimal, event: str, days: int, day_type: str) -> PaymentPlan:
        return PaymentPlan(key, name, amount, terms.start_date, terms.end_date,
                           due_event=event, offset_days=days, day_type=day_type)

    names = {"site": "Разработка сайта", "geo": "Геомаркетинг", "seo": "SEO", "crm": "CRM-маркетинг"}
    if profile == "direct":
        first, recurring, ai = (_money(details.get(field)) for field in ("setup_amount", "recurring_amount", "ai_amount"))
        if first + ai != terms.amount:
            raise ContractInputError("Direct: первый период и ИИ-модуль должны в сумме совпадать со стоимостью договора.")
        services = (
            ServicePlan("Яндекс Директ", first, "monthly", scope | {"recurring_amount": format(recurring, ".2f")}),
            ServicePlan("ИИ-модуль", ai, "one_time", scope | {"duration_days": 14, "separate_invoice": True}),
        )
        payments = (relative("direct_initial", "Директ — первый период", first, "invoice_or_period_start", 5, "banking"),
                    relative("ai_initial", "ИИ-модуль — разовая оплата", ai, "ai_invoice_issued", 5, "banking"))
    else:
        name = names.get(profile, terms.services)
        if len(name) > 255:
            name = f"Услуги по договору {terms.number}"
            scope = scope | {"service_description": terms.services}
        services = (ServicePlan(name, terms.amount, terms.billing_type, scope),)
        if profile == "site":
            if terms.amount % Decimal("0.02"):
                raise ContractInputError("Site: сумма должна делиться на две равные части до копейки.")
            payments = (relative("site_advance", "Аванс 50%", terms.amount / 2, "agreement_signed", 3, "working"),
                        relative("site_balance", "Остаток 50%", terms.amount / 2, "acceptance_act_signed", 3, "working"))
        elif needs_explicit_schedule(profile, terms):
            if explicit_schedule is None:
                raise ContractInputError("Нужен подтверждённый график с суммами, датами платежей и расчётными периодами.")
            payments = validate_explicit_schedule(explicit_schedule, terms)
        elif profile == "crm":
            payments = (relative("crm_initial", "CRM — согласованный период", terms.amount, "agreement_signed", 3, "working"),)
        else:
            payments = (relative(f"{profile}_initial", f"{names[profile]} — согласованный период", terms.amount,
                                 "invoice_or_period_start", 7 if profile == "geo" else 5, "banking"),)
    if explicit_schedule is not None and not needs_explicit_schedule(profile, terms):
        raise ContractInputError("Для этого шаблона срок определяется его условиями; произвольные даты не подменяют договор.")
    return FinancialPlan(services, payments)
