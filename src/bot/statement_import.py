"""Explicit owner upload mode; ordinary company documents keep their original routes."""
from io import BytesIO
import logging
from uuid import uuid4
from aiogram import F,Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State,StatesGroup
from aiogram.types import CallbackQuery,Message
from src.bot.bank_simulation import positive,show
from src.bot.telegram_transport import answer_callback
from src.integrations.statement_file import MAX_BYTES,StatementFileError
from src.integrations.payment_settlement import SettlementError

logger=logging.getLogger(__name__)


class StatementWizard(StatesGroup):
    file=State()
    refund_payment=State()
    refund_input=State()


class LimitedBuffer(BytesIO):
    def write(self,value):
        if self.tell()+len(value)>MAX_BYTES:raise StatementFileError('Файл превышает 10 МБ.')
        return super().write(value)


def statement_import_router(service,settlements):
    router=Router(name='bank_statement_import')

    def private(message,uid):return message.chat.type=='private' and message.chat.id==uid

    async def execute(message,operation):
        try:await operation()
        except (StatementFileError,SettlementError,PermissionError,ValueError) as error:
            await message.answer(str(error),parse_mode=None)
        except Exception as error:
            logger.error('Statement import failed error=%s',type(error).__name__)
            await message.answer('Не удалось завершить импорт. Проверьте миграции и журнал ошибок. '
                'Файл применяется одной транзакцией. Откройте историю импорта или повторите исходное подтверждение: повтор не должен зачислять деньги заново.')

    async def upload_start(message,state,uid,agency_id):
        screen=await service.upload_context(uid,agency_id,private=private(message,uid))
        await state.set_state(StatementWizard.file)
        await state.update_data(statement_owner=uid,statement_agency=agency_id)
        await show(message,screen)

    @router.message(Command('bank_import','statement_imports','statement_import'))
    async def command(message:Message,state:FSMContext):
        async def operation():
            args=(message.text or '').split();name=args[0].split('@')[0];uid=message.from_user.id
            if name=='/bank_import' and len(args)==2:
                await upload_start(message,state,uid,positive(args[1]));return
            if name=='/bank_import' and len(args)==1:
                screen=await service.accounts(uid,private=private(message,uid))
            elif name=='/statement_imports' and len(args)==1:
                screen=await service.history(uid,private=private(message,uid))
            elif name=='/statement_import' and len(args)==2:
                screen=await service.view(uid,positive(args[1]),private=private(message,uid))
            else:raise StatementFileError('Импорт: /bank_import. История: /statement_imports. Результат: /statement_import ID.')
            await state.set_state(None);await show(message,screen)
        await execute(message,operation)

    @router.message(StatementWizard.file,F.document)
    async def upload(message:Message,state:FSMContext):
        async def operation():
            uid=message.from_user.id;data=await state.get_data()
            if data.get('statement_owner')!=uid:raise StatementFileError('Начните загрузку выписки заново.')
            await service.upload_context(uid,data['statement_agency'],private=private(message,uid))
            doc=message.document
            if not doc.file_size or doc.file_size>MAX_BYTES:raise StatementFileError('Пришлите непустую выписку до 10 МБ.')
            from pathlib import Path
            if Path(doc.file_name or '').suffix.lower() not in ('.txt','.csv','.xlsx'):
                raise StatementFileError('Для выписки нужны 1С TXT, CSV или XLSX. Экспортируйте её из банка в одном из этих форматов.')
            with LimitedBuffer() as target:
                await message.bot.download(doc.file_id,destination=target)
                key=await service.preview(uid,data['statement_agency'],target.getvalue(),doc.file_name,private=private(message,uid))
            await state.set_state(None)
            await show(message,await service.view(uid,key,private=private(message,uid)))
        await execute(message,operation)

    @router.message(StatementWizard.refund_payment,F.text,~F.text.startswith('/'))
    async def choose_original(message:Message,state:FSMContext):
        async def operation():
            uid=message.from_user.id;data=await state.get_data()
            if data.get('statement_owner')!=uid:raise StatementFileError('Откройте операцию выписки заново.')
            payment_id=positive(message.text.strip())
            screen=await settlements.context(uid,payment_id,'refund',private=private(message,uid),statement_operation_id=data['statement_operation'])
            await state.set_state(StatementWizard.refund_input)
            await state.update_data(statement_payment=payment_id,statement_request=uuid4().hex)
            await show(message,screen)
        await execute(message,operation)

    @router.message(StatementWizard.refund_input,F.text,~F.text.startswith('/'))
    async def refund_input(message:Message,state:FSMContext):
        async def operation():
            uid=message.from_user.id;data=await state.get_data()
            if data.get('statement_owner')!=uid:raise StatementFileError('Откройте операцию выписки заново.')
            screen=await settlements.preview(uid,data['statement_payment'],'refund',message.text,data['statement_request'],
                private=private(message,uid),statement_operation_id=data['statement_operation'])
            await state.set_state(None);await show(message,screen)
        await execute(message,operation)

    @router.callback_query(F.data.startswith('stmt:'))
    async def callback(query:CallbackQuery,state:FSMContext):
        if not isinstance(query.message,Message):return
        await answer_callback(query)
        async def operation():
            uid=query.from_user.id;message=query.message;args=query.data.split(':');action=args[1] if len(args)>1 else ''
            own=private(message,uid)
            if action=='upload' and len(args)==3:
                await upload_start(message,state,uid,positive(args[2]));return
            if action=='accounts' and len(args)==2:screen=await service.accounts(uid,private=own)
            elif action=='view' and len(args)==4:screen=await service.view(uid,positive(args[2]),private=own,page=page(args[3]))
            elif action=='history' and len(args)==3:screen=await service.history(uid,private=own,page=page(args[2]))
            elif action=='apply' and len(args)==4:
                key=await service.confirm(uid,positive(args[2]),args[3],private=own)
                screen=await service.view(uid,key,private=own)
            elif action=='op' and len(args)==3:screen=await service.operation_view(uid,positive(args[2]),private=own)
            elif action in ('ignoreask','linkask') and len(args)==3:
                screen=await service.action_preview(uid,positive(args[2]),action.removesuffix('ask'),private=own)
            elif action in ('ignore','link') and len(args)==4:
                await service.decide(uid,positive(args[2]),action,args[3],private=own)
                screen=await service.operation_view(uid,positive(args[2]),private=own)
            elif action=='restore' and len(args)==3:
                await service.decide(uid,positive(args[2]),'restore',private=own)
                screen=await service.operation_view(uid,positive(args[2]),private=own)
            elif action=='refund' and len(args)==3:
                key=positive(args[2])
                screen=await service.refund_start(uid,key,private=own)
                await state.set_state(StatementWizard.refund_payment)
                await state.update_data(statement_owner=uid,statement_operation=key)
                await show(message,screen)
                return
            else:raise StatementFileError('Кнопка устарела. Откройте /bank_import.')
            await state.set_state(None);await show(message,screen)
        await execute(query.message,operation)

    def page(value):
        if not value.isascii() or not value.isdigit() or not 0<=int(value)<=10000:raise StatementFileError('Некорректная страница.')
        return int(value)

    return router
