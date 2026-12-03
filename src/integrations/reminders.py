"""Calendar stages are evaluated in Moscow; money and debt use current balances."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')
STAGES = {'invoice': 'Счёт к предстоящей оплате', 'before': 'За 3 дня до оплаты', 'due': 'Сегодня срок оплаты',
          'debt': 'Возникла задолженность', 'late': 'Напоминание о задолженности'}


def reminder_stage(due_date, today):
    if due_date is None:
        return None
    days = (today - due_date).days
    if days < -3:
        return None
    if days < 0:
        return 'before'
    if days == 0:
        return 'due'
    if days < 3:
        return 'debt'
    return 'late'


def local_day(now, hour=9):
    if now.tzinfo is None:
        raise ValueError('Timezone-aware datetime required')
    local = now.astimezone(MOSCOW)
    return local.date() if local.hour >= hour else None


def balance_status(obligations, today):
    remaining = debt = Decimal('0')
    for row in obligations:
        balance = max(Decimal('0'), row.amount_due - row.amount_paid)
        remaining += balance
        if row.due_date and row.due_date < today:
            debt += balance
    return 'задолженность' if debt else 'ожидает' if remaining else 'ок'
