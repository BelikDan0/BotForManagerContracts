"""Website development form: four milestones and two equal payments."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re
from urllib.parse import urlsplit

from src.integrations.contract_terms import ContractInputError
from src.integrations.contract_templates import money_in_russian
from src.integrations.seo_parties import seo_party_values

SITE_PAYMENT_REFERENCE = 'По пункту 4.2 шаблона Site'
SITE_PAYMENT_TERMS = ('50% аванса в течение 3 рабочих дней с подписания договора; оставшиеся 50% '
                      'в течение 3 рабочих дней с подписания Акта сдачи-приемки работ.')
SITE_NOTICE = ('Site: разработка сайта, стоимость образца — 95 000 ₽ разово. '
               'Аванс 50% и остаток 50% после приёмки (по 47 500 ₽ в образце), каждый — за 3 рабочих дня. '
               'Четыре этапа с отдельными датами; гарантия 30 дней после Акта. '
               'Домен, хостинг, платные плагины, изображения и шрифты оплачиваются отдельно.')
SITE_DETAILS_EXAMPLE = (
    'Город: укажите город\nСайт: укажите адрес сайта\nСфера деятельности: укажите сферу деятельности\n'
    'Email заявок: укажите email для формы обратной связи\n'
    'Представитель заказчика: директора ФИО в родительном падеже, действующего на основании Устава\n'
    'Представитель исполнителя: директора ФИО в родительном падеже, действующего на основании Устава\n'
    'Суд: укажите наименование суда в винительном падеже\n'
    'Налогообложение: НДС не облагается в связи с применением Исполнителем упрощенной системы налогообложения\n'
    'Этап 1 до: 06.12.2026\nЭтап 2 до: 15.12.2026\nЭтап 3 до: 29.12.2026'
)
SITE_LABELS = {'Город': 'city', 'Сайт': 'site', 'Сфера деятельности': 'activity', 'Email заявок': 'application_email',
               'Представитель заказчика': 'customer_representative', 'Представитель исполнителя': 'executor_representative',
               'Суд': 'court', 'Налогообложение': 'tax_statement', 'Этап 1 до': 'stage_1_end',
               'Этап 2 до': 'stage_2_end', 'Этап 3 до': 'stage_3_end'}
DATE_FIELDS = ('stage_1_end', 'stage_2_end', 'stage_3_end')


def _date(value):
    try:
        if not re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', value):
            raise ValueError
        return datetime.strptime(value, '%d.%m.%Y').date()
    except ValueError:
        raise ContractInputError('Даты этапов Site: используйте ДД.ММ.ГГГГ.') from None


def numeric_money(amount):
    return format(amount, ',.2f').replace(',', ' ').replace('.', ',') + ' ₽'


def site_payment_values(terms):
    if terms.amount % Decimal('0.02') != 0:
        raise ContractInputError('Site: сумма должна делиться на две равные части без половины копейки (50% + 50%).')
    half = terms.amount / 2
    return {'contract.amount_full': money_in_russian(terms.amount), 'contract.amount_numeric': numeric_money(terms.amount),
            'site.advance_full': money_in_russian(half), 'site.balance_full': money_in_russian(half),
            'site.advance_numeric': numeric_money(half), 'site.balance_numeric': numeric_money(half)}


@dataclass(frozen=True)
class SiteDetails:
    city: str
    site: str
    activity: str
    application_email: str
    customer_representative: str
    executor_representative: str
    court: str
    tax_statement: str
    stage_1_end: str
    stage_2_end: str
    stage_3_end: str

    def __post_init__(self):
        for field in SITE_LABELS.values():
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip() or len(value) > 2000 or any(c in value for c in ('\n', '\r', '{{', '}}')):
                raise ContractInputError('Заполните поля Site без переносов строк и шаблонных скобок.')
            if 'укажите' in value.casefold() or 'ФИО в родительном падеже' in value:
                raise ContractInputError('Замените подсказки Site фактическими данными.')
            object.__setattr__(self, field, value.strip())
        city = re.sub(r'^(?:г\.\s*|город\s+)+', '', self.city, flags=re.I).strip()
        if not city:
            raise ContractInputError('Укажите город заключения договора Site.')
        object.__setattr__(self, 'city', city)
        site = self.site if '://' in self.site else 'https://' + self.site
        try:
            url = urlsplit(site)
            valid = url.scheme in {'http', 'https'} and url.hostname and '.' in url.hostname and not url.username and not url.password and not url.fragment and not any(c.isspace() for c in site)
            url.port
        except ValueError:
            valid = False
        if not valid:
            raise ContractInputError('Укажите корректный адрес сайта (http:// или https://).')
        object.__setattr__(self, 'site', site)
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', self.application_email):
            raise ContractInputError('Проверьте Email заявок Site.')
        dates = [_date(getattr(self, field)) for field in DATE_FIELDS]
        if dates != sorted(dates):
            raise ContractInputError('Даты этапов Site должны идти по порядку: 1 → 2 → 3 → 4.')
        object.__setattr__(self, 'court', re.sub(r'\bгорода Краснодар\b', 'города Краснодара', self.court))

    def validate_terms(self, terms):
        if not terms.start_date <= _date(self.stage_1_end) <= _date(self.stage_3_end) <= terms.end_date:
            raise ContractInputError('Сроки этапов Site должны лежать между Началом и Окончанием в условиях; Окончание — срок этапа 4.')
        site_payment_values(terms)

    def values(self, terms):
        self.validate_terms(terms)
        values = {'site.' + field: getattr(self, field) for field in ('city', 'site', 'activity', 'application_email', 'court', 'tax_statement', *DATE_FIELDS)}
        values['site.tax_statement'] = self.tax_statement.rstrip('.')
        return values | site_payment_values(terms)

    def party_values(self, customer, executor):
        return seo_party_values(customer, executor, self, namespace='site')

    def payment_snapshot(self, terms):
        self.validate_terms(terms)
        half = format(terms.amount / 2, '.2f')
        return {'currency': 'RUB', 'total_amount': format(terms.amount, '.2f'), 'advance_amount': half,
                'balance_amount': half, 'advance_percent': 50, 'balance_percent': 50,
                'advance_trigger': 'agreement_signed', 'balance_trigger': 'acceptance_act_signed',
                'payment_due_workdays': 3, 'stage_1_end': _date(self.stage_1_end).isoformat(),
                'stage_2_end': _date(self.stage_2_end).isoformat(), 'stage_3_end': _date(self.stage_3_end).isoformat(),
                'stage_4_end': terms.end_date.isoformat(), 'recurring': False}


def parse_site_details(text):
    if len(text) > 18000:
        raise ContractInputError('Данные Site: максимум 18000 символов.')
    data = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(':')
        key = SITE_LABELS.get(label.strip())
        if not sep or key is None or key in data:
            raise ContractInputError('Используйте поля Site по образцу, без повторений.')
        data[key] = value.strip()
    if set(data) != set(SITE_LABELS.values()):
        raise ContractInputError('Заполните все поля Site: город, сайт, сферу, email, представителей, суд, налогообложение и даты трёх этапов.')
    return SiteDetails(**data)
