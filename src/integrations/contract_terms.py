"""Deterministic validation and source excerpts; never invent contract terms."""
from dataclasses import dataclass, asdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re


class ContractInputError(ValueError):
    """A safe error that may be displayed to the user."""


FIELDS = ("Номер", "Дата", "Начало", "Окончание", "Услуги", "Сумма", "Оплата", "Порядок оплаты")
TERMS_EXAMPLE = (
    "Номер: 26-11/01\nДата: 13.11.2026\nНачало: 01.12.2026\n"
    "Окончание: 31.12.2026\nУслуги: SEO\nСумма: 60000.00\n"
    "Оплата: ежемесячно\nПорядок оплаты: Аванс 100% до 5-го числа месяца"
)


@dataclass(frozen=True)
class ContractTerms:
    number: str
    agreement_date: date
    start_date: date
    end_date: date
    services: str
    amount: Decimal
    billing_type: str
    payment_terms: str

    def __post_init__(self):
        if not self.number or len(self.number) > 100:
            raise ContractInputError("Заполните номер договора (до 100 символов).")
        if (not isinstance(self.amount, Decimal) or not self.amount.is_finite()
                or not Decimal("0") < self.amount < Decimal("10000000000000000")):
            raise ContractInputError("Нужна положительная конечная сумма Decimal.")
        if self.amount != self.amount.quantize(Decimal("0.01")):
            raise ContractInputError("Сумма: не более двух знаков после запятой.")
        if self.end_date < self.start_date:
            raise ContractInputError("Окончание не может быть раньше начала.")
        if self.billing_type not in ("monthly", "one_time") or not self.services.strip() or not self.payment_terms.strip():
            raise ContractInputError("Заполните услуги, периодичность и порядок оплаты.")

    def serialize(self) -> dict[str, str]:
        return {key: str(value) for key, value in asdict(self).items()}

    @classmethod
    def from_dict(cls, data: dict) -> "ContractTerms":
        return cls(
            number=data["number"], agreement_date=date.fromisoformat(data["agreement_date"]),
            start_date=date.fromisoformat(data["start_date"]), end_date=date.fromisoformat(data["end_date"]),
            services=data["services"], amount=Decimal(data["amount"]),
            billing_type=data["billing_type"], payment_terms=data["payment_terms"],
        )


def parse_contract_terms(text: str) -> ContractTerms:
    if len(text) > 6000:
        raise ContractInputError("Условия слишком длинные; максимум 6000 символов.")
    values = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or key not in FIELDS or key in values:
            raise ContractInputError("Используйте поля из образца, по одному на строку, без повторений.")
        values[key] = value
    missing = [key for key in FIELDS if not values.get(key)]
    if missing:
        raise ContractInputError("Заполните: " + ", ".join(missing))
    if len(values["Номер"]) > 100 or not re.fullmatch(r"[\wА-Яа-яЁё./-]+", values["Номер"]):
        raise ContractInputError("Номер: до 100 символов, буквы, цифры, точка, дефис и косая черта.")
    dates = []
    for key in ("Дата", "Начало", "Окончание"):
        try:
            dates.append(datetime.strptime(values[key], "%d.%m.%Y").date())
        except ValueError:
            raise ContractInputError(f"{key}: нужна дата ДД.ММ.ГГГГ.") from None
    if dates[2] < dates[1]:
        raise ContractInputError("Окончание не может быть раньше начала.")
    try:
        amount = Decimal(values["Сумма"].replace(" ", "").replace("\u00a0", "").replace(",", "."))
        if not amount.is_finite() or amount <= 0 or amount >= Decimal("10000000000000000") or amount != amount.quantize(Decimal("0.01")):
            raise InvalidOperation
    except InvalidOperation:
        raise ContractInputError("Сумма: положительное число, не более двух знаков после запятой.") from None
    billing = {"ежемесячно": "monthly", "разово": "one_time"}.get(values["Оплата"].casefold())
    if billing is None:
        raise ContractInputError("Оплата: укажите «ежемесячно» или «разово».")
    if len(values["Услуги"]) > 2000 or len(values["Порядок оплаты"]) > 2000:
        raise ContractInputError("Услуги и порядок оплаты: не более 2000 символов каждый.")
    return ContractTerms(values["Номер"], *dates, values["Услуги"], amount, billing, values["Порядок оплаты"])


@dataclass(frozen=True)
class SourceExcerpt:
    reference: str
    text: str


def find_contract_excerpts(text: str, query: str) -> list[SourceExcerpt]:
    """Literal excerpts from this upload only; not a version-aware legal answer."""
    if not 2 <= len(query.strip()) <= 300:
        raise ContractInputError("Запрос должен содержать от 2 до 300 символов.")
    synonyms = {
        "оплат": ("оплат", "аванс", "стоимост", "цен"),
        "растор": ("растор", "прекращ", "отказ"),
        "срок": ("срок", "действи", "продлен"),
        "штраф": ("штраф", "пен", "неустой"),
    }
    clause_query = re.fullmatch(r"(?:пункт\s+)?(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\.?", query.strip())
    words = [clause_query[1]] if clause_query else re.findall(r"[а-яёa-z0-9]{3,}", query.casefold())
    for root, related in synonyms.items():
        if any(root in word for word in words):
            words.extend(related)
    words = list(set(words) - {"как", "что", "какой", "какие", "когда", "договор", "договора"})
    if not words:
        raise ContractInputError("Укажите тему: оплата, сроки, расторжение, штрафы или номер пункта.")
    # Only recognize clauses at line starts; a decimal amount inside a sentence
    # must never be labelled as a clause number.
    chunks = re.split(r"\n\s*\n|(?=^[ \t]*\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?\s)", text, flags=re.MULTILINE)
    ranked = []
    for index, chunk in enumerate(chunks):
        chunk = chunk.strip()
        if not chunk:
            continue
        match = re.match(r"(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\.?(?=\s|$)", chunk)
        score = (int(bool(match and match[1] == clause_query[1])) if clause_query
                 else sum(word in chunk.casefold() for word in words))
        if score:
            reference = "пункт " + match[1] if match else f"фрагмент {index + 1} (номер пункта не распознан)"
            # Bound Telegram messages; explicitly mark any truncation.
            position = min((chunk.casefold().find(word) for word in words if word in chunk.casefold()), default=0)
            start = max(0, position - 300) if len(chunk) > 1800 else 0
            excerpt = ("[Начало фрагмента пропущено]\n" if start else "") + chunk[start:start + 1800]
            if len(chunk) > start + 1800:
                excerpt += "\n[Фрагмент сокращён]"
            ranked.append((score, index, SourceExcerpt(reference, excerpt)))
    return [item[2] for item in sorted(ranked, key=lambda item: (-item[0], item[1]))[:3]]
