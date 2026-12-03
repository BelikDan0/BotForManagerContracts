"""Direct + AI form: separate setup, recurring and one-off prices."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

from src.integrations.contract_terms import ContractInputError
from src.integrations.contract_templates import money_in_russian
from src.integrations.seo_parties import seo_party_values

DIRECT_PAYMENT_REFERENCE = "По пункту 5.2 шаблона Direct"
DIRECT_PAYMENT_TERMS = (
    "Оплата производится авансом путем безналичного перечисления денежных средств на расчетный счет Исполнителя: "
    "100% стоимости соответствующего Этапа (для Этапа 1 — ежемесячно, за соответствующий отчетный период) "
    "не позднее 5 (пяти) банковских дней с даты выставления счета (либо с даты начала Этапа/отчетного периода "
    "при отсутствии счета/при выставлении счета в мессенджере/по электронной почте). "
    "Обязательство Заказчика по оплате считается исполненным с момента зачисления денежных средств на расчетный счет Исполнителя."
)
DIRECT_NOTICE = (
    "Direct + ИИ: первый период Директа — 50 000 ₽, последующие — по 25 000 ₽; ИИ-модуль — 70 000 ₽ разово. "
    "По образцу первоначальный итог — 120 000 ₽; это не ежемесячная плата. "
    "Директ: период 30 дней и автопродление; ИИ: 14 дней. Аванс 100% по каждому этапу в течение 5 банковских дней "
    "(п. 5.2), ИИ оплачивается по отдельному счёту. Рекламный бюджет не включён."
)
DIRECT_DETAILS_EXAMPLE = (
    "Город: укажите город\nРегион: укажите географию показов\nСайт: укажите адрес сайта\n"
    "Адрес объекта: укажите адрес объекта продвижения\n"
    "Представитель заказчика: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Представитель исполнителя: директора ФИО в родительном падеже, действующего на основании Устава\n"
    "Первый период Директа: 50000.00\nСледующие периоды Директа: 25000.00\nИИ-модуль: 70000.00"
)
DIRECT_LABELS = {"Город": "city", "Регион": "region", "Сайт": "site", "Адрес объекта": "object_address",
                 "Представитель заказчика": "customer_representative", "Представитель исполнителя": "executor_representative",
                 "Первый период Директа": "setup_amount", "Следующие периоды Директа": "recurring_amount", "ИИ-модуль": "ai_amount"}
PRICE_FIELDS = ("setup_amount", "recurring_amount", "ai_amount")


def price(value) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", value):
        raise ContractInputError("Цены Direct: укажите положительные суммы цифрами, не более двух знаков после запятой.")
    try:
        amount = Decimal(value.replace(',', '.'))
        if not Decimal('0') < amount < Decimal('10000000000000000'):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ContractInputError("Недопустимая цена этапа Direct.") from None
    return amount


@dataclass(frozen=True)
class DirectDetails:
    city: str
    region: str
    site: str
    object_address: str
    customer_representative: str
    executor_representative: str
    setup_amount: str
    recurring_amount: str
    ai_amount: str

    def __post_init__(self):
        for field in DIRECT_LABELS.values():
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip() or len(value) > 2000 or any(c in value for c in ('\n', '\r', '{{', '}}')):
                raise ContractInputError("Заполните девять полей Direct без переносов строк и шаблонных скобок.")
            if 'укажите' in value.casefold() or 'ФИО в родительном падеже' in value:
                raise ContractInputError("Замените подсказки Direct фактическими данными.")
            object.__setattr__(self, field, value.strip())
        city = re.sub(r'^(?:г\.\s*|город\s+)+', '', self.city, flags=re.I).strip()
        if not city:
            raise ContractInputError("Укажите город заключения договора Direct.")
        object.__setattr__(self, 'city', city)
        site = self.site if '://' in self.site else 'https://' + self.site
        try:
            url = urlsplit(site)
            valid = url.scheme in {'http', 'https'} and url.hostname and '.' in url.hostname and not url.username and not url.password and not url.fragment and not any(c.isspace() for c in site)
            url.port
        except ValueError:
            valid = False
        if not valid:
            raise ContractInputError("Укажите корректный адрес сайта Direct (http:// или https://).")
        object.__setattr__(self, 'site', site)
        for field in PRICE_FIELDS:
            object.__setattr__(self, field, format(price(getattr(self, field)), '.2f'))
        # Keep the combined initial amount within the renderer/database range too.
        money_in_russian(self.initial_total)

    @property
    def initial_total(self):
        return price(self.setup_amount) + price(self.ai_amount)

    def validate_total(self, terms):
        if terms.amount != self.initial_total:
            raise ContractInputError("Сумма в условиях Direct должна равняться первому периоду Директа + ИИ-модулю: " + format(self.initial_total, '.2f') + ". Последующие периоды в первоначальный итог не входят.")

    def values(self):
        values = {'direct.city': self.city, 'direct.region': self.region, 'direct.site': self.site,
                  'direct.object_address': self.object_address}
        values.update({'direct.' + field + '_full': money_in_russian(price(getattr(self, field))) for field in PRICE_FIELDS})
        values['contract.amount_full'] = money_in_russian(self.initial_total)
        return values

    def party_values(self, customer, executor):
        return seo_party_values(customer, executor, self, namespace='direct')

    def pricing_snapshot(self):
        return {'currency': 'RUB', 'setup_amount': self.setup_amount, 'recurring_amount': self.recurring_amount,
                'ai_amount': self.ai_amount, 'initial_total': format(self.initial_total, '.2f'),
                'direct_period_days': 30, 'ai_duration_days': 14, 'ai_one_time': True,
                'ai_separate_invoice': True, 'advertising_budget_included': False}


def parse_direct_details(text: str) -> DirectDetails:
    if len(text) > 16000:
        raise ContractInputError("Данные Direct: максимум 16000 символов.")
    data = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(':')
        key = DIRECT_LABELS.get(label.strip())
        if not sep or key is None or key in data:
            raise ContractInputError("Используйте девять полей Direct по образцу, без повторений.")
        data[key] = value.strip()
    if set(data) != set(DIRECT_LABELS.values()):
        raise ContractInputError("Заполните город, регион, сайт, адрес объекта, представителей и три цены Direct.")
    return DirectDetails(**data)
