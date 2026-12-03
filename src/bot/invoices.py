"""Invoice navigation, owner confirmation and file receipt."""
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.telegram_transport import answer_callback
from src.integrations.contract_terms import ContractInputError
from src.integrations.invoices import InvoiceInputError, tax_code
from src.integrations.project_inputs import positive_id

logger = logging.getLogger(__name__)


class InvoiceTax(StatesGroup):
    rate = State()


async def show(message, screen):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=action)] for label, action in screen.buttons]) if screen.buttons else None
    for offset in range(0, len(screen.text), 3500):
        await message.answer(screen.text[offset:offset+3500], parse_mode=None,
            reply_markup=keyboard if offset+3500>=len(screen.text) else None)


def invoice_router(service, bank):
    router = Router(name='invoices')

    async def execute(message, operation):
        try:
            await operation()
        except (InvoiceInputError, ContractInputError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error('Invoice operation failed error=%s', type(error).__name__)
            await message.answer('Не удалось выполнить действие со счётом. Проверьте миграции БД и доступ к файлам. Повтор создания не дублирует выставленный счёт.')

    @router.message(Command('invoices', 'invoice'))
    async def command(message: Message):
        async def operation():
            parts = (message.text or '').split()
            if len(parts)!=2: raise InvoiceInputError('Список: /invoices ID_договора. Получить счёт: /invoice ID_счёта. Также есть кнопка в карточке договора.')
            private = message.chat.type=='private' and message.chat.id==message.from_user.id
            key = positive_id(parts[1])
            result = await (service.list(message.from_user.id, key, private=private) if parts[0].split('@')[0]=='/invoices' else service.view(message.from_user.id, key, private=private))
            await show(message, result)
        await execute(message, operation)

    @router.message(InvoiceTax.rate, F.text, ~F.text.startswith('/'))
    async def rate(message: Message, state: FSMContext):
        async def operation():
            private = message.chat.type=='private' and message.chat.id==message.from_user.id
            data = await state.get_data()
            key = positive_id(str(data.get('invoice_obligation', '')))
            result = await service.preview(message.from_user.id, key, tax_code(message.text), private=private)
            await state.set_state(None)
            await show(message, result)
        await execute(message, operation)

    @router.callback_query(F.data.startswith('bill:'))
    async def callback(query: CallbackQuery, state: FSMContext):
        await answer_callback(query)
        if not isinstance(query.message, Message): return
        async def operation():
            parts = (query.data or '').split(':')[1:]
            private = query.message.chat.type=='private' and query.message.chat.id==query.from_user.id
            uid = query.from_user.id
            action = parts[0]
            if action=='list' and len(parts)==3:
                await state.set_state(None)
                await show(query.message, await service.list(uid, positive_id(parts[1]), page=int(parts[2]), private=private))
            elif action=='view' and len(parts)==2:
                await state.set_state(None)
                await show(query.message, await service.view(uid, positive_id(parts[1]), private=private))
            elif action=='new' and len(parts)==2:
                await state.set_state(None)
                await show(query.message, await service.preview(uid, positive_id(parts[1]), private=private))
            elif action=='tax' and len(parts)==3:
                await show(query.message, await service.preview(uid, positive_id(parts[1]), parts[2], private=private))
            elif action=='rate' and len(parts)==2:
                key = positive_id(parts[1])
                screen = await service.preview(uid, key, private=private)
                # Don't start collecting input if an invoice appeared meanwhile.
                if any(label=='Открыть счёт' for label, _ in screen.buttons):
                    await show(query.message, screen); return
                await state.set_state(InvoiceTax.rate)
                await state.update_data(invoice_obligation=key)
                await query.message.answer('Введите ставку НДС в процентах. НДС будет выделен из суммы счёта, сумма этапа не увеличивается. Для отмены вернитесь к счетам договора.', parse_mode=None)
            elif action=='issue' and len(parts)==4:
                await query.message.answer('Формирую Word и PDF счёта…')
                key = await service.issue(uid, positive_id(parts[1]), parts[2], parts[3], private=private)
                await show(query.message, await service.view(uid, key, private=private))
            elif action=='file' and len(parts)==3:
                key = positive_id(parts[1]); extension=parts[2]
                content = await service.file(uid, key, extension, private=private)
                await query.message.answer_document(BufferedInputFile(content, filename=f'invoice-{key}.{extension}'))
            elif action=='retry' and len(parts)==2:
                key=positive_id(parts[1]); await service.retry(uid, key, private=private)
                await show(query.message, await service.view(uid, key, private=private))
            elif action=='pay' and len(parts)==3:
                receipt = await service.test_receipt(uid, positive_id(parts[1]), parts[2], private=private)
                await query.message.answer(await bank.receive(uid, receipt, private=private), parse_mode=None)
                await show(query.message, await service.view(uid, positive_id(parts[1]), private=private))
            else:
                raise InvoiceInputError('Кнопка устарела. Откройте счета из карточки договора.')
        await execute(query.message, operation)
    return router
