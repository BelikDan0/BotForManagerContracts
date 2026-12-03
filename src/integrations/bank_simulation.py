"""Deterministic money rules shared by the demo bank and payment accounting."""
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
import re

ZERO = Decimal('0.00')


def business_today():
    return datetime.now(ZoneInfo('Europe/Moscow')).date()


def money(value) -> Decimal:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result <= 0 or result > Decimal('9999999999999999.99') or result != result.quantize(Decimal('.01')):
            raise ValueError
        return result.quantize(Decimal('.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('Сумма должна быть положительной, максимум два знака после запятой.') from None


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    payer_name: str
    payer_inn: str | None
    amount: Decimal
    payment_date: date
    purpose: str
    currency: str = 'RUB'

    def validate(self, *, allow_unknown_party=False):
        money(self.amount)
        if not re.fullmatch(r'[A-Za-z0-9:_-]{1,180}', self.operation_id):
            raise ValueError('ID операции: 1–180 латинских букв, цифр, символов : _ -.')
        if (not allow_unknown_party and not self.payer_name.strip()) or len(self.payer_name) > 255:
            raise ValueError('Укажите плательщика (до 255 символов).')
        if not (allow_unknown_party and self.payer_inn is None) and not re.fullmatch(r'\d{10}|\d{12}', self.payer_inn or '', re.ASCII):
            raise ValueError('ИНН должен содержать 10 или 12 цифр.')
        if (not allow_unknown_party and not self.purpose.strip()) or len(self.purpose) > 1000:
            raise ValueError('Укажите назначение платежа (до 1000 символов).')
        if self.currency != 'RUB' or not isinstance(self.payment_date, date) or self.payment_date > business_today():
            raise ValueError('Демо поддерживает RUB и дату поступления не позже сегодняшней.')


def mentions_contract(purpose: str, number: str) -> bool:
    # Prevent contract 12 from matching 123 or 12/1.
    return bool(number and re.search(r'(?<![\w/.-])' + re.escape(number.casefold()) + r'(?![\w/.-])', purpose.casefold()))


def allocate(amount: Decimal, obligations):
    """Oldest due dates first, event-based obligations last; retain excess separately."""
    remaining = money(amount)
    allocations = []
    for item in sorted(obligations, key=lambda x: (x.due_date or date.max, x.id)):
        outstanding = max(ZERO, item.amount_due - item.amount_paid)
        part = min(outstanding, remaining)
        if part:
            allocations.append((item.id, part))
            remaining -= part
        if remaining == ZERO:
            break
    return allocations, remaining


def balances(obligations, today: date):
    paid = sum((o.amount_paid for o in obligations), ZERO)
    outstanding = sum((max(ZERO, o.amount_due - o.amount_paid) for o in obligations), ZERO)
    debt = sum((max(ZERO, o.amount_due - o.amount_paid) for o in obligations if o.due_date and o.due_date < today), ZERO)
    return paid, outstanding, debt
