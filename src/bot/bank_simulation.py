"""Demo bank commands and idempotent scenario buttons."""
from datetime import date
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.telegram_transport import answer_callback
from src.integrations.bank_simulation import Receipt, money, business_today
from src.services.workspace import Screen

logger = logging.getLogger(__name__)
HELP = ('Формат (поля через |):\n/bank_receipt ID | Плательщик | ИНН | Сумма | YYYY-MM-DD | Назначение\n'
        'Пример: /bank_receipt test-001 | ООО Тест | 0123456789 | 500.00 | '
        f'{business_today()} | Оплата по договору № ТЕСТ-1\n'
        'Одинаковый ID не зачисляется повторно. Сумма в RUB.')


def positive(value):
    if not value.isascii() or not value.isdigit() or not 0 < int(value) < 2**31:
        raise ValueError('Нужен положительный числовой ID.')
    return int(value)


async def show(message, result):
    if not isinstance(result, Screen):
        result = Screen(result, ())
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=action)] for label, action in result.buttons
    ]) if result.buttons else None
    for offset in range(0, len(result.text), 3500):
        await message.answer(result.text[offset:offset + 3500], parse_mode=None,
                             reply_markup=keyboard if offset + 3500 >= len(result.text) else None)


def bank_simulation_router(service):
    router = Router(name='bank_simulation')

    async def execute(message, operation):
        try:
            await show(message, await operation())
        except (ValueError, PermissionError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error('Bank simulation failed error=%s', type(error).__name__)
            await message.answer('Не удалось завершить операцию. Проверьте миграции и БД. '
                                 'Повторите ту же кнопку или ID операции: защита от дублей сохранена.')

    @router.message(Command('bank', 'bank_review', 'bank_payment', 'bank_confirm', 'bank_reject', 'bank_receipt', 'bank_account', 'bank_sync', 'bank_statement'))
    async def command(message: Message):
        async def operation():
            private = message.chat.type == 'private' and message.chat.id == message.from_user.id
            parts = (message.text or '').split(maxsplit=1)
            command = parts[0].split('@')[0]
            args = parts[1].split() if len(parts) > 1 else []
            uid = message.from_user.id
            if command == '/bank_account':
                return await service.account(uid, private=private)
            if command == '/bank_sync':
                return await service.sync(uid, private=private)
            if command == '/bank_statement':
                return await service.statement(uid, private=private)
            if command == '/bank':
                return await service.menu(uid, positive(args[0]) if args else None, private=private)
            if command == '/bank_review':
                return await service.reviews(uid, private=private)
            if command == '/bank_receipt':
                if len(parts) == 1:
                    # Authorization also applies to command help.
                    await service.menu(uid, private=private)
                    return HELP
                fields = [p.strip() for p in parts[1].split('|')]
                if len(fields) != 6:
                    raise ValueError(HELP)
                operation_id, name, inn, amount, day, purpose = fields
                receipt = Receipt('demo:custom:' + operation_id, name, inn, money(amount.replace(',', '.')),
                                  date.fromisoformat(day), purpose)
                return await service.receive(uid, receipt, private=private)
            if command == '/bank_confirm' and len(args) == 2:
                return await service.resolve(uid, positive(args[0]), positive(args[1]), private=private)
            if command == '/bank_reject' and len(args) == 1:
                return await service.resolve(uid, positive(args[0]), reject=True, private=private)
            if command == '/bank_payment' and len(args) == 1:
                return await service.payment(uid, positive(args[0]), private=private)
            raise ValueError('Формат: /bank_confirm ID_платежа ID_договора; /bank_reject ID; /bank_payment ID.')
        await execute(message, operation)

    @router.callback_query(F.data.startswith('bank:'))
    async def callback(query: CallbackQuery):
        await answer_callback(query)
        if not isinstance(query.message, Message):
            return
        async def operation():
            private = query.message.chat.type == 'private' and query.message.chat.id == query.from_user.id
            parts = (query.data or '').split(':')
            uid = query.from_user.id
            if len(parts) == 3 and parts[1] == 'menu':
                return await service.menu(uid, positive(parts[2]), private=private)
            if len(parts) == 5 and parts[1] == 'sim':
                result = await service.simulate(uid, positive(parts[2]), parts[3], parts[4], private=private)
                return Screen(result, (('Счёт и состояние опроса', 'bank:account'), ('Прочитать выписку сейчас', 'bank:sync'), ('Открыть баланс / новые поступления', f'bank:menu:{parts[2]}'), ('Спорные платежи', 'bank:reviews')))
            if len(parts) == 3 and parts[1] in {'payment', 'repeat'}:
                return await service.payment(uid, positive(parts[2]), private=private, repeat=parts[1] == 'repeat')
            if len(parts) == 3 and parts[1] == 'check':
                return Screen(await service.check(uid, positive(parts[2]), private=private), (('Открыть баланс', f'bank:menu:{parts[2]}'),))
            if len(parts) == 4 and parts[1] == 'approve':
                return await service.resolve(uid, positive(parts[2]), positive(parts[3]), private=private)
            if len(parts) == 3 and parts[1] == 'reject':
                return await service.resolve(uid, positive(parts[2]), reject=True, private=private)
            if parts == ['bank', 'account']:
                return await service.account(uid, private=private)
            if parts == ['bank', 'statement']:
                return await service.statement(uid, private=private)
            if parts == ['bank', 'sync']:
                return await service.sync(uid, private=private)
            if parts == ['bank', 'replay']:
                return await service.sync(uid, private=private, replay=True)
            if len(parts) == 3 and parts[1] == 'control':
                return await service.control(uid, parts[2], private=private)
            if parts == ['bank', 'reviews']:
                return await service.reviews(uid, private=private)
            raise ValueError('Кнопка устарела. Откройте /bank.')
        await execute(query.message, operation)
    return router
