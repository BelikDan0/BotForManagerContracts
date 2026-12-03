"""Owner-only, review-before-apply dialogs for money decisions."""
import logging
from uuid import uuid4
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from src.bot.bank_simulation import positive, show
from src.bot.telegram_transport import answer_callback
from src.integrations.payment_settlement import SettlementError

logger = logging.getLogger(__name__)


class SettlementWizard(StatesGroup):
    input = State()


def payment_settlement_router(service):
    router = Router(name='payment_settlement')

    def private(message,uid):
        return message.chat.type=='private' and message.chat.id==uid

    async def execute(message,operation):
        try:
            await operation()
        except (SettlementError,PermissionError,ValueError) as error:
            await message.answer(str(error),parse_mode=None)
        except Exception as error:
            logger.error('Payment decision failed error=%s',type(error).__name__)
            await message.answer('Не удалось завершить операцию. Проверьте миграции и журнал ошибок. '
                'Не создавайте другой ID для повтора того же возврата: повторите исходное подтверждение и проверьте карточку поступления.')

    async def start(message,state,uid,key,kind,*,page=0):
        screen = await service.context(uid,key,kind,private=private(message,uid),page=page)
        await state.set_state(SettlementWizard.input)
        await state.update_data(settlement_owner=uid,settlement_payment=key,settlement_kind=kind,settlement_request=uuid4().hex)
        await show(message,screen)

    @router.message(Command('payments','payment','allocate_payment','refund_payment'))
    async def command(message:Message,state:FSMContext):
        async def operation():
            parts=(message.text or '').split(); name=parts[0].split('@')[0];uid=message.from_user.id
            if name=='/payments' and len(parts)<=2:
                screen = await service.list(uid,positive(parts[1]) if len(parts)==2 else None,private=private(message,uid))
            elif name=='/payment' and len(parts)==2:
                screen = await service.view(uid,positive(parts[1]),private=private(message,uid))
            elif name in ('/allocate_payment','/refund_payment') and len(parts)==2:
                await start(message,state,uid,positive(parts[1]),'allocation' if name=='/allocate_payment' else 'refund')
                return
            else:
                raise SettlementError('Список: /payments. Поступление: /payment ID. Распределение: /allocate_payment ID. Возврат: /refund_payment ID.')
            await state.set_state(None)
            await show(message,screen)
        await execute(message,operation)

    @router.message(SettlementWizard.input,F.text,~F.text.startswith('/'))
    async def input(message:Message,state:FSMContext):
        async def operation():
            data=await state.get_data();uid=message.from_user.id
            if data.get('settlement_owner')!=uid:
                raise SettlementError('Начните операцию из карточки поступления.')
            screen = await service.preview(uid,data['settlement_payment'],data['settlement_kind'],message.text,
                data['settlement_request'],private=private(message,uid))
            await state.set_state(None)
            await show(message,screen)
        await execute(message,operation)

    @router.callback_query(F.data.startswith('settle:'))
    async def callback(query:CallbackQuery,state:FSMContext):
        if not isinstance(query.message,Message):
            return
        await answer_callback(query)
        async def operation():
            args=query.data.split(':');uid=query.from_user.id;message=query.message
            if len(args)<3:
                raise SettlementError('Меню устарело. Откройте /payments.')
            action=args[1]
            if action=='allocate' and len(args)==4:
                await start(message,state,uid,positive(args[2]),'allocation',page=page(args[3]));return
            if action=='refund' and len(args)==3:
                await start(message,state,uid,positive(args[2]),'refund');return
            if action=='view' and len(args)==3:
                screen=await service.view(uid,positive(args[2]),private=private(message,uid))
            elif action=='list' and len(args)==4:
                contract_id=positive(args[2]) if args[2]!='0' else None
                screen=await service.list(uid,contract_id,private=private(message,uid),page=page(args[3]))
            elif action=='confirm' and len(args)==4:
                payment_id=await service.confirm(uid,positive(args[2]),args[3],private=private(message,uid))
                screen=await service.view(uid,payment_id,private=private(message,uid))
            else:
                raise SettlementError('Меню устарело. Откройте /payments.')
            await state.set_state(None)
            await show(message,screen)
        await execute(query.message,operation)

    def page(value):
        if not value.isascii() or not value.isdigit() or not 0<=int(value)<=10000:
            raise SettlementError('Некорректная страница.')
        return int(value)

    return router
