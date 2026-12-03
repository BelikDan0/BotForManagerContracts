"""Service-specific template policies. Agency direction is a separate field."""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import re

from src.integrations.contract_terms import ContractInputError, ContractTerms, TERMS_EXAMPLE

TEMPLATE_ROOT = Path(__file__).resolve().parents[2] / "templates"
TEMPLATE_NAMES = {"geo": "GEO — геомаркетинг", "seo": "SEO", "crm": "CRM", "direct": "Direct", "site": "Site"}
GEO_PAYMENT_REFERENCE = "По пункту 5.2 шаблона GEO"
GEO_PAYMENT_TERMS = (
    "Оплата производится ежемесячно авансом путем безналичного перечисления денежных средств на расчетный счет Исполнителя: "
    "100% стоимости соответствующего отчетного периода не позднее 7 (семи) банковских дней с даты выставления счета "
    "(либо с даты начала отчетного периода при отсутствии счета/при выставлении счета в мессенджере/по электронной почте). "
    "Обязательство Заказчика по оплате считается исполненным с момента зачисления денежных средств на расчетный счет Исполнителя."
)
GEO_NOTICE = (
    "GEO: период — 30 календарных дней; ежемесячный аванс 100% по п. 5.2 (7 банковских дней). "
    "Начало и окончание в анкете — плановые даты периода; фактическое начало определяется оплатой и доступами по п. 3.1. "
    "Пункт 10.1 — один период; приложение №1 применяется с первого периода. "
    "Гарантия по п. 6.3 требует трех непрерывных периодов и продления договора."
)
GEO_DETAILS_EXAMPLE = (
    "Город: укажите город\n"
    "Представитель заказчика: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Представитель исполнителя: генерального директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Запросы: первый запрос; второй запрос; третий запрос; четвертый запрос; пятый запрос"
)
GEO_LABELS = {
    "Город": "city", "Представитель заказчика": "customer_representative",
    "Представитель исполнителя": "executor_representative", "Запросы": "queries",
}
GEO_CARD_FIELDS = ("legal_entity_name", "inn", "ogrn", "kpp", "address", "phone", "email",
                   "bank_name", "account", "correspondent_account", "bik", "signer_name", "signer_position")


def missing_geo_card_fields(card: dict) -> list[str]:
    data = dict(card)
    data.update(data.pop("bank_details", {}) or {})
    return [field for field in GEO_CARD_FIELDS if not data.get(field)]


def template_path(kind: str) -> Path:
    if kind not in TEMPLATE_NAMES:
        raise ContractInputError("Неизвестный тип договора.")
    path = TEMPLATE_ROOT / f"{kind}.docx"
    if not path.is_file():
        raise ContractInputError(f"Шаблон {TEMPLATE_NAMES[kind]} ещё не подключён: нужен пример этого договора.")
    return path


def detect_template_profile(path: Path | None) -> str | None:
    """Recognize service fields even in a renamed/configured DOCX template."""
    if path is None:
        return None
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile, BadZipFile
    from src.integrations.docx_template import PLACEHOLDER
    from src.integrations.template_import import NS, paragraph_text

    profiles = set()
    try:
        with ZipFile(path) as archive:
            for name in archive.namelist():
                if name != "word/document.xml" and not re.fullmatch(r"word/(?:header|footer)\d+\.xml", name):
                    continue
                root = ET.fromstring(archive.read(name))
                for paragraph in root.findall(".//w:p", NS):
                    for key in PLACEHOLDER.findall(paragraph_text(paragraph)):
                        prefix = key.partition(".")[0]
                        if prefix in TEMPLATE_NAMES:
                            profiles.add(prefix)
    except (OSError, BadZipFile, ET.ParseError):
        raise ContractInputError("Не удалось прочитать поля DOCX-шаблона.") from None
    if len(profiles) > 1:
        raise ContractInputError("В шаблоне смешаны поля разных типов договоров. Проверьте файл шаблона.")
    return next(iter(profiles), None)


def terms_example(kind: str | None) -> str:
    # Different service contracts can share a project, but not the same number.
    # These are editable examples, not an automatic numbering sequence.
    example = TERMS_EXAMPLE
    if kind in TEMPLATE_NAMES:
        example = example.replace("Номер: 26-11/01", "Номер: 26-11/01-" + kind.upper())
    if kind == "geo":
        return example.replace("31.12.2026", "30.12.2026").replace("Услуги: SEO", "Услуги: Геомаркетинг").replace(
            "Порядок оплаты: Аванс 100% до 5-го числа месяца", "Порядок оплаты: " + GEO_PAYMENT_REFERENCE,
        )
    if kind == "seo":
        return example.replace("31.12.2026", "30.12.2026").replace("Сумма: 60000.00", "Сумма: 55000.00").replace("Аванс 100% до 5-го числа месяца", SEO_PAYMENT_REFERENCE)
    if kind == "crm":
        from src.integrations.crm_templates import CRM_PAYMENT_REFERENCE
        return example.replace("Услуги: SEO", "Услуги: CRM-маркетинг").replace("Сумма: 60000.00", "Сумма: 55000.00").replace("Аванс 100% до 5-го числа месяца", CRM_PAYMENT_REFERENCE)
    if kind == "direct":
        from src.integrations.direct_templates import DIRECT_PAYMENT_REFERENCE
        return example.replace("31.12.2026", "30.12.2026").replace("Услуги: SEO", "Услуги: Direct + ИИ-модуль").replace("Сумма: 60000.00", "Сумма: 120000.00").replace("Аванс 100% до 5-го числа месяца", DIRECT_PAYMENT_REFERENCE)
    if kind == "site":
        from src.integrations.site_templates import SITE_PAYMENT_REFERENCE
        return example.replace("31.12.2026", "05.01.2027").replace("Услуги: SEO", "Услуги: Разработка сайта").replace("Сумма: 60000.00", "Сумма: 95000.00").replace("Оплата: ежемесячно", "Оплата: разово").replace("Аванс 100% до 5-го числа месяца", SITE_PAYMENT_REFERENCE)
    return example


def validate_template_terms(kind: str | None, terms: ContractTerms) -> None:
    if kind is None:
        return
    template_path(kind)
    if kind == "site":
        from src.integrations.site_templates import SITE_PAYMENT_REFERENCE, site_payment_values
        if terms.services.casefold().strip() not in {"site", "сайт", "разработка сайта", "создание сайта"}:
            raise ContractInputError("Для Site-формы укажите услуги Разработка сайта.")
        if terms.billing_type != "one_time":
            raise ContractInputError("Разработка сайта оплачивается разово в два этапа: 50% + 50%.")
        if terms.payment_terms.casefold() != SITE_PAYMENT_REFERENCE.casefold():
            raise ContractInputError("Укажите: Порядок оплаты: " + SITE_PAYMENT_REFERENCE)
        site_payment_values(terms)
    if kind == "direct":
        from src.integrations.direct_templates import DIRECT_PAYMENT_REFERENCE
        if terms.services.casefold().strip() not in {"direct", "директ", "яндекс директ", "direct + ии-модуль", "яндекс директ + ии-модуль"}:
            raise ContractInputError("Для Direct-формы укажите услуги Direct + ИИ-модуль.")
        if terms.billing_type != "monthly" or terms.end_date - terms.start_date != timedelta(days=29):
            raise ContractInputError("Direct: период Директа 30 дней (окончание через 29 дней после начала), оплата — ежемесячно. ИИ — отдельная разовая услуга на 14 дней.")
        if terms.payment_terms.casefold() != DIRECT_PAYMENT_REFERENCE.casefold():
            raise ContractInputError("Укажите: Порядок оплаты: " + DIRECT_PAYMENT_REFERENCE)
    if kind == "crm":
        from src.integrations.crm_templates import CRM_PAYMENT_REFERENCE
        if terms.services.casefold().strip() not in {"crm", "црм", "crm-маркетинг", "crm маркетинг"}:
            raise ContractInputError("Для CRM-формы укажите услуги CRM-маркетинг.")
        if terms.billing_type != "monthly":
            raise ContractInputError("CRM-образец предусматривает ежемесячную стоимость услуг.")
        if terms.payment_terms.casefold() != CRM_PAYMENT_REFERENCE.casefold():
            raise ContractInputError("Укажите: Порядок оплаты: " + CRM_PAYMENT_REFERENCE)
    if kind == "seo":
        if terms.services.casefold().strip() not in {"seo", "сео", "seo-продвижение", "seo-продвижение сайта"}:
            raise ContractInputError("Для SEO-формы укажите услуги SEO.")
        if terms.billing_type != "monthly" or terms.end_date - terms.start_date != timedelta(days=29):
            raise ContractInputError("SEO: ежемесячная оплата, период 30 дней (окончание через 29 дней после начала).")
        if terms.payment_terms.casefold() != SEO_PAYMENT_REFERENCE.casefold():
            raise ContractInputError("Укажите: Порядок оплаты: " + SEO_PAYMENT_REFERENCE)
    if kind == "geo":
        if terms.services.casefold().strip() not in {"geo", "гео", "геомаркетинг"}:
            raise ContractInputError("Шаблон GEO предназначен для геомаркетинга. Для SEO/CRM/Direct/Site выберите отдельную форму.")
        if terms.billing_type != "monthly" or terms.end_date - terms.start_date != timedelta(days=29):
            raise ContractInputError("В исходном GEO период 30 дней и ежемесячная оплата. Укажите окончание через 29 дней после начала, оплату — ежемесячно.")
        if terms.payment_terms.casefold() != GEO_PAYMENT_REFERENCE.casefold():
            raise ContractInputError("Чтобы сохранить п. 5.2 исходника, укажите: Порядок оплаты: " + GEO_PAYMENT_REFERENCE)


@dataclass(frozen=True)
class GeoDetails:
    city: str
    customer_representative: str
    executor_representative: str
    queries: str

    def __post_init__(self):
        if isinstance(self.city, str):
            city = re.sub(r"^(?:г\.\s*|город\s+)+", "", self.city.strip(), flags=re.I).strip()
            object.__setattr__(self, "city", city)
        for value, limit in ((self.city, 120), (self.customer_representative, 700), (self.executor_representative, 700)):
            if not isinstance(value, str) or not value.strip() or len(value) > limit or any(c in value for c in ("\n", "{{", "}}")):
                raise ContractInputError("Заполните город и полные фразы представителей без переносов строк и шаблонных скобок.")
        if self.city.casefold().strip() == "укажите город" or any("ФИО в родительном падеже" in value for value in (self.customer_representative, self.executor_representative)):
            raise ContractInputError("Замените подсказки образца своим городом и реальными фразами представителей из документов.")
        if not isinstance(self.queries, str):
            raise ContractInputError("Запросы должны быть строкой через точку с запятой.")
        queries = [value.strip() for value in self.queries.split(";") if value.strip()]
        if not 5 <= len(queries) <= 20 or any(len(value) > 200 or "\n" in value for value in queries):
            raise ContractInputError("Для GEO нужны 5–20 целевых запросов через точку с запятой, до 200 символов каждый.")
        if len({value.casefold() for value in queries}) != len(queries):
            raise ContractInputError("Целевые запросы не должны повторяться.")
        if any("{{" in value or "}}" in value for value in queries):
            raise ContractInputError("Целевые запросы не должны содержать шаблонные скобки.")
        if queries == ["первый запрос", "второй запрос", "третий запрос", "четвертый запрос", "пятый запрос"]:
            raise ContractInputError("Замените примеры запросов реальными целевыми запросами клиента.")

    def values(self) -> dict[str, str]:
        queries = [value.strip() for value in self.queries.split(";") if value.strip()]
        return {
            "geo.city": self.city, "geo.customer_representative": self.customer_representative,
            "geo.executor_representative": self.executor_representative,
            "geo.target_queries": "\n".join(f"{i}. {value}" for i, value in enumerate(queries, 1)),
        }


def parse_geo_details(text: str) -> GeoDetails:
    if len(text) > 6000:
        raise ContractInputError("Данные GEO: максимум 6000 символов.")
    data = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(":")
        key = GEO_LABELS.get(label.strip())
        if not sep or key is None or key in data:
            raise ContractInputError("Используйте четыре поля образца GEO, по одному на строку, без повторений.")
        data[key] = value.strip()
    if set(data) != set(GEO_LABELS.values()):
        raise ContractInputError("Заполните город, представителей обеих сторон и целевые запросы.")
    return GeoDetails(**data)


SEO_PAYMENT_REFERENCE = "По пункту 5.2 шаблона SEO"
SEO_NOTICE = (
    "SEO: пакет «БАЗОВЫЙ» для двух сайтов, общая стоимость за период 30 календарных дней. "
    "Аванс 100% в течение 5 банковских дней по п. 5.2; начало зависит от оплаты и доступов (п. 3.1). "
    "Автопродление по п. 11.1. Каждая сторона может быть ИП или юридическим лицом."
)
SEO_DETAILS_EXAMPLE = (
    "Город: укажите город\n"
    "Регион: укажите регион продвижения\n"
    "Представитель исполнителя: генерального директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Представитель заказчика: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Сайты: https://first.example; https://second.example\n"
    "Запросы: укажите согласованные запросы через точку с запятой"
)
SEO_LABELS = {"Город": "city", "Регион": "region", "Представитель исполнителя": "executor_representative",
              "Обозначение заказчика": "customer_reference", "Представитель заказчика": "customer_representative",
              "Сайты": "sites", "Запросы": "queries"}


def missing_seo_card_fields(card: dict, *, customer: bool, profile: str = "seo") -> list[str]:
    fields = missing_geo_card_fields(card)
    return [field for field in fields if (field != "kpp" or len(card.get("inn") or "") != 12)
            and not (profile.casefold() == "direct" and field in {"phone", "email"})]


def validate_seo_card(card: dict, *, customer: bool, label: str = "SEO") -> None:
    missing = missing_seo_card_fields(card, customer=customer, profile=label)
    if missing:
        raise ContractInputError("Заполните поля " + label + ": " + ", ".join(missing))
    inn, ogrn = card.get("inn") or "", card.get("ogrn") or ""
    if not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        raise ContractInputError("ИНН стороны должен содержать 10 цифр для юрлица или 12 для ИП.")
    if not re.fullmatch(r"[0-9]{15}" if len(inn) == 12 else r"[0-9]{13}", ogrn):
        raise ContractInputError("Проверьте реквизиты стороны: для ИП нужен ОГРНИП 15 цифр, для юрлица — ОГРН 13 цифр.")


@dataclass(frozen=True)
class SeoDetails:
    city: str
    region: str
    executor_representative: str
    customer_reference: str
    sites: str
    queries: str
    customer_representative: str = ""

    def __post_init__(self):
        from urllib.parse import urlsplit
        for field in SEO_LABELS.values():
            value = getattr(self, field)
            if not isinstance(value, str) or (not value.strip() and field != "customer_representative") or any(c in value for c in ("\n", "\r", "{{", "}}")) or len(value) > (20000 if field == "queries" else 2000):
                raise ContractInputError("Заполните все поля SEO без переносов строк и шаблонных скобок.")
        object.__setattr__(self, "city", re.sub(r"^(?:г\.\s*|город\s+)+", "", self.city.strip(), flags=re.I).strip())
        if not self.city or "укажите" in self.city.casefold() or "укажите" in self.region.casefold() or any("ФИО в родительном падеже" in value for value in (self.executor_representative, self.customer_representative)):
            raise ContractInputError("Замените подсказки SEO фактическими данными.")
        if self.customer_reference not in {"именуемый", "именуемая", "именуемое"}:
            raise ContractInputError("Обозначение заказчика: именуемый, именуемая или именуемое.")
        sites = [v.strip() for v in self.sites.split(";")]
        if len(sites) != 2 or sites[0].casefold().rstrip("/") == sites[1].casefold().rstrip("/"):
            raise ContractInputError("Исходная SEO-форма рассчитана на два разных сайта через точку с запятой.")
        for site in sites:
            try:
                url = urlsplit(site)
                valid = url.scheme in {"https", "http"} and url.hostname and "." in url.hostname and not url.username and not url.password and not url.fragment and not any(c.isspace() for c in site)
                url.port
            except ValueError:
                valid = False
            if not valid or site in {"https://first.example", "https://second.example"}:
                raise ContractInputError("Укажите два фактических адреса сайтов с http:// или https://.")
        queries = [v.strip() for v in self.queries.split(";")]
        if not 1 <= len(queries) <= 200 or any(not v or len(v) > 200 or "укажите согласованные" in v.casefold() for v in queries) or len({v.casefold() for v in queries}) != len(queries):
            raise ContractInputError("Нужны 1–200 разных целевых запросов через точку с запятой, до 200 символов каждый.")

    def values(self) -> dict[str, str]:
        sites = [v.strip() for v in self.sites.split(";")]
        return {"seo.city": self.city, "seo.region": self.region,
                "seo.executor_representative": self.executor_representative,
                "seo.customer_reference": self.customer_reference,
                "seo.site_1": sites[0], "seo.site_2": sites[1],
                "seo.target_queries": "\n".join("• " + v.strip() for v in self.queries.split(";"))}


def parse_seo_details(text: str) -> SeoDetails:
    if len(text) > 24000:
        raise ContractInputError("Данные SEO: максимум 24000 символов.")
    data = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(":")
        key = SEO_LABELS.get(label.strip())
        if not sep or key is None or key in data:
            raise ContractInputError("Используйте поля образца SEO, без повторений.")
        data[key] = value.strip()
    required = set(SEO_LABELS.values()) - {"customer_reference", "customer_representative"}
    if not required.issubset(data):
        raise ContractInputError("Заполните город, регион, представителя исполнителя, сайты и запросы SEO.")
    data.setdefault("customer_reference", "именуемое")
    return SeoDetails(**data)


ONES = ("", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
TEENS = ("десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать")
TENS = ("", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто")
HUNDREDS = ("", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот")
SCALES = (("", "", ""), ("тысяча", "тысячи", "тысяч"), ("миллион", "миллиона", "миллионов"),
          ("миллиард", "миллиарда", "миллиардов"), ("триллион", "триллиона", "триллионов"), ("квадриллион", "квадриллиона", "квадриллионов"))


def _plural(number: int, forms: tuple[str, str, str]) -> str:
    return forms[2] if 11 <= number % 100 <= 14 else forms[0] if number % 10 == 1 else forms[1] if number % 10 in (2, 3, 4) else forms[2]


def money_in_russian(amount: Decimal) -> str:
    if not amount.is_finite() or not Decimal("0") < amount < Decimal("10000000000000000") or amount != amount.quantize(Decimal("0.01")):
        raise ContractInputError("Недопустимая сумма договора.")
    rubles, kopecks = divmod(int(amount * 100), 100)
    number, scale, groups = rubles, 0, []
    while number:
        number, group = divmod(number, 1000)
        if group:
            words = [HUNDREDS[group // 100]]
            last = group % 100
            if 10 <= last <= 19:
                words.append(TEENS[last - 10])
            else:
                unit = last % 10
                words.extend([TENS[last // 10], ("одна" if unit == 1 else "две" if unit == 2 else ONES[unit]) if scale == 1 else ONES[unit]])
            words.append(_plural(group, SCALES[scale]))
            groups.insert(0, " ".join(word for word in words if word))
        scale += 1
    words = " ".join(groups) or "ноль"
    numeric = f"{rubles:,}".replace(",", " ")
    return f"{numeric} ({words}) {_plural(rubles, ('рубль', 'рубля', 'рублей'))} {kopecks:02d} {_plural(kopecks, ('копейка', 'копейки', 'копеек'))}"


def russian_date(value) -> str:
    months = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
    return f"«{value.day:02d}» {months[value.month - 1]} {value.year} г."
