"""Private-chat amendment wizard and reminder history."""
import logging
from pathlib import Path
from uuid import uuid4

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from src.bot.closing_documents import show
from src.bot.telegram_transport import answer_callback
from src.integrations.addenda import AddendumError
from src.integrations.contract_terms import ContractInputError
from src.integrations.document_workflow import signed_day
from src.integrations.invoices import InvoiceInputError
from src.integrations.project_inputs import positive_id
from src.services.workspace import Screen

logger = logging.getLogger(__name__)


class AddendumWizard(StatesGroup):
    changes = State()
    signed_day = State()
    signed_file = State()


def addenda_router(service, reminders):
    router = Router(name='addenda_reminders')

    def private(message, uid):
        return message.chat.type == 'private' and message.chat.id == uid

    async def execute(message, operation):
        try:
            await operation()
        except (InvoiceInputError, ContractInputError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error('Amendment/reminder operation failed error=%s', type(error).__name__)
            await message.answer('Не удалось выполнить операцию. Проверьте миграции и журнал ошибок. Для Word/PDF нужен LibreOffice. Повтор подтверждения не создаёт дубль.')

    @router.message(Command('addenda','addendum','reminders'))
    async def command(message: Message, state: FSMContext):
        async def operation():
            args = (message.text or '').split()
            if len(args) != 2:
                raise AddendumError('Используйте /addenda ID_договора, /addendum ID_допсоглашения или /reminders ID_договора. Разделы также доступны из карточки договора.')
            key,uid = positive_id(args[1]),message.from_user.id
            name = args[0].split('@')[0]
            screen = await (reminders.view(uid,key,private=private(message,uid)) if name == '/reminders' else
                service.list(uid,key,private=private(message,uid)) if name == '/addenda' else service.view(uid,key,private=private(message,uid)))
            await state.set_state(None)
            await show(message,screen)
        await execute(message,operation)

    @router.message(AddendumWizard.changes,F.text,~F.text.startswith('/'))
    async def changes(message: Message, state: FSMContext):
        async def operation():
            data,uid = await state.get_data(),message.from_user.id
            if data.get('add_owner') != uid:
                raise AddendumError('Начните создание из карточки договора.')
            key = await service.preview(uid,data['add_contract'],message.text,data['add_request'],private=private(message,uid))
            await state.set_state(None)
            await show(message,await service.view(uid,key,private=private(message,uid)))
        await execute(message,operation)

    @router.message(AddendumWizard.signed_day,F.text,~F.text.startswith('/'))
    async def day(message: Message, state: FSMContext):
        async def operation():
            data,uid = await state.get_data(),message.from_user.id
            if data.get('add_owner') != uid:
                raise AddendumError('Начните загрузку из карточки допсоглашения.')
            await service.upload_context(uid,data['add_id'],private=private(message,uid))
            day = signed_day(message.text)
            await state.update_data(add_signed_day=day.strftime('%d.%m.%Y'))
            await state.set_state(AddendumWizard.signed_file)
            await message.answer('Пришлите подписанный PDF или DOCX как файл (до 10 МБ). Затем отдельно проверьте подписи и подтвердите изменения.')
        await execute(message,operation)

    @router.message(AddendumWizard.signed_file,F.document)
    async def upload(message: Message, state: FSMContext):
        async def operation():
            data,uid = await state.get_data(),message.from_user.id
            if data.get('add_owner') != uid:
                raise AddendumError('Начните загрузку из карточки допсоглашения.')
            await service.upload_context(uid,data['add_id'],private=private(message,uid))
            doc = message.document
            suffix = Path(doc.file_name or '').suffix.lower()
            if suffix not in ('.pdf','.docx') or not doc.file_size or doc.file_size > 10*1024*1024:
                raise AddendumError('Пришлите PDF или DOCX до 10 МБ.')
            stream = await message.bot.download(doc.file_id)
            if stream is None:
                raise AddendumError('Не удалось получить файл из Telegram.')
            await service.upload(uid,data['add_id'],stream.read(),suffix,data['add_signed_day'],private=private(message,uid))
            await state.set_state(None)
            await show(message,await service.review(uid,data['add_id'],private=private(message,uid)))
        await execute(message,operation)

    @router.callback_query(F.data.startswith('remind:'))
    async def reminder_history(callback: CallbackQuery, state: FSMContext):
        if not isinstance(callback.message,Message):
            return
        await answer_callback(callback)
        async def operation():
            uid = callback.from_user.id
            parts = callback.data.split(':')
            if len(parts)==3 and parts[1]=='retry':
                key = await reminders.retry(uid,positive_id(parts[2]),private=private(callback.message,uid))
            elif len(parts)==2:
                key = positive_id(parts[1])
            else:
                raise AddendumError('Меню устарело.')
            screen = await reminders.view(uid,key,private=private(callback.message,uid))
            await state.set_state(None)
            await show(callback.message,screen)
        await execute(callback.message,operation)

    @router.callback_query(F.data.startswith('add:'))
    async def navigate(callback: CallbackQuery, state: FSMContext):
        if not isinstance(callback.message,Message):
            return
        await answer_callback(callback)
        async def operation():
            message,uid = callback.message,callback.from_user.id
            args = callback.data.split(':')
            if len(args)<3:
                raise AddendumError('Меню устарело.')
            action,key = args[1],positive_id(args[2])
            is_private = private(message,uid)
            if action == 'new':
                screen = await service.context(uid,key,private=is_private)
                await state.set_state(AddendumWizard.changes)
                await state.update_data(add_owner=uid,add_contract=key,add_request=uuid4().hex)
            elif action == 'upload':
                number = await service.upload_context(uid,key,private=is_private)
                await state.set_state(AddendumWizard.signed_day)
                await state.update_data(add_owner=uid,add_id=key)
                screen = Screen(f'{number}: введите дату подписания ДД.ММ.ГГГГ.',(('Отмена',f'add:view:{key}'),))
            else:
                await state.set_state(None)
                if action == 'list':
                    screen = await service.list(uid,key,private=is_private,page=int(args[3]) if len(args)>3 else 0)
                elif action == 'view':
                    screen = await service.view(uid,key,private=is_private)
                elif action == 'issue' and len(args)==4:
                    await service.issue(uid,key,args[3],private=is_private)
                    screen = await service.view(uid,key,private=is_private)
                elif action == 'review':
                    screen = await service.review(uid,key,private=is_private)
                elif action == 'accept' and len(args)==4:
                    await service.accept(uid,key,args[3],private=is_private)
                    screen = await service.view(uid,key,private=is_private)
                elif action == 'cancelask':
                    screen = await service.cancel_preview(uid,key,private=is_private)
                elif action == 'retry':
                    await service.retry(uid,key,private=is_private)
                    screen = await service.view(uid,key,private=is_private)
                elif action == 'cancel':
                    await service.cancel(uid,key,private=is_private)
                    screen = await service.view(uid,key,private=is_private)
                elif action == 'file' and len(args)==4:
                    content,suffix = await service.file(uid,key,args[3],private=is_private)
                    await message.answer_document(BufferedInputFile(content,filename=f'addendum-{key}{suffix}'))
                    return
                else:
                    raise AddendumError('Меню устарело. Откройте допсоглашение заново.')
            await show(message,screen)
        await execute(callback.message,operation)

    return router
