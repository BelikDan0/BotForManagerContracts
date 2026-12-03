"""Explicit money decisions. No bank transfers, guessed allocations or float arithmetic."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

ZERO = Decimal('0.00')
LIMIT = Decimal('9999999999999999.99')


class SettlementError(ValueError):
    pass


def amount(value, *, zero=False):
    try:
        if isinstance(value, (float, bool)):
            raise ValueError
        result = Decimal(str(value).strip().replace(' ', '').replace(',', '.'))
        if not result.is_finite() or result < 0 or result > LIMIT or (not zero and not result) or result != result.quantize(Decimal('.01')):
            raise ValueError
        return result.quantize(Decimal('.01'))
    except (ValueError, InvalidOperation, TypeError):
        raise SettlementError('Укажите положительную сумму в рублях, не более двух знаков после запятой. Для остатка допускается 0.') from None


def signature(data):
    return sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()[:24]


def parse_input(text, kind, *, today=None):
    if kind not in ('allocation','refund') or not isinstance(text,str) or not 1<=len(text)<=12000:
        raise SettlementError('Анкета должна быть одним сообщением до 12000 символов.')
    data = {'lines':{},'reason':''}
    seen = set()
    try:
        for line in text.splitlines():
            if not line.strip():
                continue
            key,value = [p.strip() for p in line.split('=',1)]
            key = key.lower()
            if key in seen or not value:
                raise SettlementError('Пустое или повторное поле анкеты.')
            seen.add(key)
            match = re.fullmatch(r'(сч[её]т|зач[её]т) ([1-9][0-9]{0,9})',key)
            if match and match[1] in (('счёт','счет') if kind=='allocation' else ('зачёт','зачет')):
                if int(match[2])>=2**31:
                    raise SettlementError('ID счёта или зачёта выходит за допустимый диапазон.')
                identity = str(int(match[2]))
                if identity in data['lines']:
                    raise SettlementError('Один счёт или зачёт указан дважды.')
                data['lines'][identity] = str(amount(value))
            elif key == 'основание':
                if not 3<=len(value)<=1000:
                    raise SettlementError('Основание: от 3 до 1000 символов.')
                data['reason'] = value
            elif kind=='allocation' and key=='остаток':
                data['excess'] = str(amount(value,zero=True))
            elif kind=='refund' and key=='переплата':
                data['excess'] = str(amount(value,zero=True))
            elif kind=='refund' and key=='операция':
                if not re.fullmatch(r'[A-Za-z0-9:_./-]{1,180}',value):
                    raise SettlementError('ID операции возврата: до 180 латинских букв, цифр и символов : _ . / -.')
                data['operation_id'] = value
            elif kind=='refund' and key=='дата':
                try:
                    day = datetime.strptime(value,'%d.%m.%Y').date()
                except ValueError:
                    raise SettlementError('Дата возврата: ДД.ММ.ГГГГ.') from None
                if day>(today or date.today()) or day.year<2000:
                    raise SettlementError('Дата возврата должна быть с 2000 года и не позже сегодняшней.')
                data['date'] = day.isoformat()
            else:
                raise SettlementError('Неизвестное поле. Используйте строки из подсказки выбранной операции.')
    except SettlementError:
        raise
    except ValueError:
        raise SettlementError('Отправьте всю анкету одним сообщением: поле = значение, каждая строка отдельно.') from None
    if len(data['lines'])>30:
        raise SettlementError('За одно решение — не более 30 счетов или зачётов.')
    if not data['reason']:
        raise SettlementError('Укажите «основание = причина решения собственника».')
    if kind=='allocation':
        if not data['lines'] or 'excess' not in data:
            raise SettlementError('Укажите счета и суммы, «остаток = сумма без распределения» (0 при полном распределении) и основание.')
    else:
        if not data.get('operation_id') or not data.get('date'):
            raise SettlementError('Укажите ID уже выполненной банковской операции возврата, дату и основание.')
        data.setdefault('excess','0.00')
        if not data['lines'] and Decimal(data['excess'])<=0:
            raise SettlementError('Укажите суммы возврата по зачётам либо «переплата = сумма возврата нераспределённых денег».')
    return data


def validate_allocation(data, available, targets):
    total = sum((Decimal(v) for v in data['lines'].values()),ZERO)
    if total+Decimal(data['excess']) != available:
        raise SettlementError(f'Сумма по счетам плюс остаток должна равняться доступной сумме поступления: {available:.2f} ₽.')
    for key,value in data['lines'].items():
        if key not in targets:
            raise SettlementError(f'Счёт ID {key} недоступен для зачёта. Используйте ID выставленного счёта из выбранного договора.')
        if Decimal(value)>targets[key]:
            raise SettlementError(f'По счёту ID {key} доступно к оплате только {targets[key]:.2f} ₽. Остаток изменился — проверьте суммы.')
    return total


def validate_refund(data, available_excess, allocations, payment_date, payment_amount, already_refunded):
    if payment_date is None or date.fromisoformat(data['date'])<payment_date:
        raise SettlementError('Дата возврата не может быть раньше даты исходного поступления.')
    if Decimal(data['excess'])>available_excess:
        raise SettlementError(f'Нераспределённых денег для возврата доступно: {available_excess:.2f} ₽.')
    for key,value in data['lines'].items():
        if key not in allocations:
            raise SettlementError(f'Зачёт ID {key} не относится к этому поступлению.')
        if Decimal(value)>allocations[key]:
            raise SettlementError(f'По зачёту ID {key} осталось для возврата {allocations[key]:.2f} ₽.')
    total = sum((Decimal(v) for v in data['lines'].values()),ZERO)+Decimal(data['excess'])
    if total<=0 or total>payment_amount-already_refunded:
        raise SettlementError('Возврат должен быть положительным и не превышать ещё не возвращённую сумму исходного поступления.')
    return total


def legacy_allocations(payment_amount, details):
    """Only reconstruct explicit, balanced historical facts; never infer a distribution."""
    try:
        rows = details['allocations']
        if not isinstance(rows,list):
            raise ValueError
        found = set(); result=[]
        for row in rows:
            key = row['obligation_id']
            if type(key) is not int or key<=0 or key in found:
                raise ValueError
            found.add(key)
            result.append((key,amount(row['amount'])))
        excess = amount(details['excess'],zero=True)
        if sum((v for _,v in result),ZERO)+excess != payment_amount:
            raise ValueError
        return result
    except (KeyError,ValueError,TypeError):
        raise SettlementError('У старого поступления нет полного проверенного распределения. Возврат заблокирован до сверки истории учёта.') from None
