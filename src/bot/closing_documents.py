"""Owner-reviewed closing documents, with persistent and nonce-bound input."""
import logging
from pathlib import Path
from uuid import uuid4

from aiogram import F,Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State,StatesGroup
from aiogram.types import BufferedInputFile,CallbackQuery,InlineKeyboardButton,InlineKeyboardMarkup,Message

from src.bot.telegram_transport import answer_callback
from src.bot.company_cards import LimitedDownload
from src.integrations.document_workflow import signed_day
from src.integrations.bank_simulation import business_today
from src.integrations.closing_documents import ClosingInputError,EVENTS,KINDS,closing_date
from src.integrations.contract_terms import ContractInputError
from src.integrations.invoices import InvoiceInputError,tax_code
from src.integrations.project_inputs import positive_id
from src.services.workspace import Screen

logger=logging.getLogger(__name__)


class ClosingWizard(StatesGroup):
    kind=State()
    event=State()
    day=State()
    tax=State()
    rate=State()
    signed_day=State()
    signed_file=State()


async def show(message,screen):
    keyboard=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label,callback_data=action)] for label,action in screen.buttons]) if screen.buttons else None
    for offset in range(0,len(screen.text),3500):
        await message.answer(screen.text[offset:offset+3500],parse_mode=None,reply_markup=keyboard if offset+3500>=len(screen.text) else None)


def closing_router(service):
    router=Router(name='closing_documents')

    def private(message,uid):return message.chat.type=='private' and message.chat.id==uid

    async def execute(message,operation):
        try:await operation()
        except (InvoiceInputError,ContractInputError) as error:await message.answer(str(error),parse_mode=None)
        except Exception as error:
            logger.error('Closing document operation failed error=%s',type(error).__name__)
            await message.answer('Не удалось выполнить операцию с закрывающим документом. Проверьте миграции БД и журнал ошибок. Для формирования PDF также нужен LibreOffice. Повтор подтверждения не создаёт дубль.')

    async def wizard_data(message,state,uid,nonce=None):
        data=await state.get_data()
        if data.get('closing_owner')!=uid or (nonce is not None and data.get('closing_nonce')!=nonce):
            raise ClosingInputError('Меню устарело. Откройте закрывающие документы договора заново.')
        context=await service.wizard_context(uid,data['closing_contract'],data['closing_period'],private=private(message,uid))
        if context['existing']:
            await state.set_state(None)
            await show(message,await service.view(uid,context['existing'],private=private(message,uid)))
            return None
        return data

    async def tax_prompt(message,state,uid,value,nonce=None):
        data=await wizard_data(message,state,uid,nonce)
        if data is None:return
        # Date/event validation is repeated by the service at final preview/issue.
        day=closing_date(value)
        if day>business_today():raise ClosingInputError('Дата не может быть позже сегодняшней.')
        await state.update_data(closing_day=day.isoformat())
        await state.set_state(ClosingWizard.tax)
        nonce=data['closing_nonce']
        await show(message,Screen('Выберите НДС по данным исполнителя. Он выделяется из стоимости услуг и не увеличивает сумму договора.',(
            ('Без НДС',f'closing:none:{nonce}'),('Указать НДС в сумме',f'closing:rate:{nonce}'))))

    async def finish_preview(message,state,uid,tax,nonce=None):
        data=await wizard_data(message,state,uid,nonce)
        if data is None:return
        result=await service.preview(uid,data['closing_contract'],data['closing_period'],data['closing_kind'],
            data['closing_event'],data['closing_day'],tax,private=private(message,uid))
        await state.set_state(None)
        await show(message,result)

    @router.message(Command('closing','closing_document'))
    async def command(message:Message,state:FSMContext):
        async def operation():
            parts=(message.text or '').split()
            if len(parts)!=2:raise ClosingInputError('Список: /closing ID_договора. Документ: /closing_document ID. Или откройте карточку договора.')
            uid=message.from_user.id;key=positive_id(parts[1])
            result=await (service.list(uid,key,private=private(message,uid)) if parts[0].split('@')[0]=='/closing' else service.view(uid,key,private=private(message,uid)))
            await state.set_state(None);await show(message,result)
        await execute(message,operation)

    @router.message(ClosingWizard.day,F.text,~F.text.startswith('/'))
    async def day(message:Message,state:FSMContext):
        await execute(message,lambda:tax_prompt(message,state,message.from_user.id,message.text))

    @router.message(ClosingWizard.rate,F.text,~F.text.startswith('/'))
    async def rate(message:Message,state:FSMContext):
        async def operation():await finish_preview(message,state,message.from_user.id,tax_code(message.text))
        await execute(message,operation)

    @router.message(ClosingWizard.signed_day,F.text,~F.text.startswith('/'))
    async def signature_day(message:Message,state:FSMContext):
        async def operation():
            data=await state.get_data();uid=message.from_user.id
            if data.get('closing_upload_owner')!=uid:raise ClosingInputError('Начните загрузку из карточки документа.')
            await service.upload_context(uid,data['closing_upload_document'],private=private(message,uid))
            day=signed_day(message.text)
            await state.update_data(closing_signed_day=day.strftime('%d.%m.%Y'))
            await state.set_state(ClosingWizard.signed_file)
            await message.answer('Пришлите подписанный акт или УПД файлом PDF/DOCX до 10 МБ. После загрузки нужно отдельное подтверждение подписей собственником.')
        await execute(message,operation)

    @router.message(ClosingWizard.signed_file,F.document)
    async def signature_file(message:Message,state:FSMContext):
        async def operation():
            data=await state.get_data();uid=message.from_user.id
            if data.get('closing_upload_owner')!=uid:raise ClosingInputError('Начните загрузку из карточки документа.')
            key=data['closing_upload_document']
            await service.upload_context(uid,key,private=private(message,uid))
            suffix=Path(message.document.file_name or '').suffix.lower()
            if suffix not in ('.pdf','.docx') or (message.document.file_size or 0)>10*1024*1024:
                raise ClosingInputError('Пришлите PDF или DOCX до 10 МБ.')
            with LimitedDownload(10*1024*1024) as stream:
                await message.bot.download(message.document.file_id,destination=stream)
                submission=await service.upload_signed(uid,key,stream.getvalue(),suffix,data['closing_signed_day'],private=private(message,uid))
            await state.set_state(None)
            await show(message,await service.signed_view(uid,submission,private=private(message,uid)))
        await execute(message,operation)

    @router.callback_query(F.data.startswith('closing:'))
    async def callback(query:CallbackQuery,state:FSMContext):
        await answer_callback(query)
        if not isinstance(query.message,Message):return
        async def operation():
            message,uid=query.message,query.from_user.id
            parts=(query.data or '').split(':')[1:];action=parts[0]
            is_private=private(message,uid)
            if action=='list' and len(parts)==3:
                screen=await service.list(uid,positive_id(parts[1]),private=is_private,page=int(parts[2]))
                await state.set_state(None);await show(message,screen)
            elif action=='view' and len(parts)==2:
                screen=await service.view(uid,positive_id(parts[1]),private=is_private)
                await state.set_state(None);await show(message,screen)
            elif action=='upload' and len(parts)==2:
                key=positive_id(parts[1])
                number=await service.upload_context(uid,key,private=is_private)
                await state.update_data(closing_upload_owner=uid,closing_upload_document=key)
                await state.set_state(ClosingWizard.signed_day)
                await message.answer(f'Подписанный экземпляр: {number}. Введите дату подписания ДД.ММ.ГГГГ.',parse_mode=None)
            elif action=='signed' and len(parts)==2:
                await show(message,await service.signed_view(uid,positive_id(parts[1]),private=is_private))
                await state.set_state(None)
            elif action=='signedfile' and len(parts)==2:
                key=positive_id(parts[1])
                content,suffix=await service.signed_file(uid,key,private=is_private)
                await message.answer_document(BufferedInputFile(content,filename=f'closing-signed-{key}{suffix}'))
            elif action in ('accept','reject') and len(parts)==2:
                key=positive_id(parts[1])
                await service.review_signed(uid,key,action=='accept',private=is_private)
                await show(message,await service.signed_view(uid,key,private=is_private))
            elif action=='signedretry' and len(parts)==2:
                key=positive_id(parts[1])
                await service.retry_signed(uid,key,private=is_private)
                await show(message,await service.signed_view(uid,key,private=is_private))
            elif action=='finish' and len(parts)==2:
                await show(message,await service.completion_view(uid,positive_id(parts[1]),private=is_private))
                await state.set_state(None)
            elif action=='complete' and len(parts)==3:
                key=positive_id(parts[1])
                await service.complete(uid,key,parts[2],private=is_private)
                await show(message,await service.completion_view(uid,key,private=is_private))
                await state.set_state(None)
            elif action=='new' and len(parts)==3:
                cid,key=positive_id(parts[1]),parts[2]
                context=await service.wizard_context(uid,cid,key,private=is_private)
                if context['existing']:
                    await show(message,await service.view(uid,context['existing'],private=is_private));return
                nonce=uuid4().hex[:16]
                await state.update_data(closing_contract=cid,closing_period=key,closing_nonce=nonce,closing_owner=uid,
                    closing_kind=None,closing_event=None,closing_day=None)
                await state.set_state(ClosingWizard.kind)
                await show(message,Screen(f'Расчётный период: {context["start"]} — {context["end"]}\nСтоимость услуг: {context["amount"]} ₽\n'
                    'Выберите один документ за этот период. УПД сейчас — статус 2, передаточный документ; встроенная форма демонстрационная.',
                    tuple((label,f'closing:kind:{nonce}:{kind}') for kind,label in KINDS.items())))
            elif action=='kind' and len(parts)==3:
                data=await wizard_data(message,state,uid,parts[1])
                if data is None:return
                if await state.get_state()!=ClosingWizard.kind.state or parts[2] not in KINDS:raise ClosingInputError('Выберите тип заново.')
                await state.update_data(closing_kind=parts[2]);await state.set_state(ClosingWizard.event)
                await show(message,Screen('По какому факту формируем документ? Полная оплата сама по себе не доказывает выполнение услуг.',
                    tuple((label,f'closing:event:{parts[1]}:{event}') for event,label in EVENTS.items())))
            elif action=='event' and len(parts)==3:
                data=await wizard_data(message,state,uid,parts[1])
                if data is None:return
                if await state.get_state()!=ClosingWizard.event.state or parts[2] not in EVENTS:raise ClosingInputError('Выберите основание заново.')
                await state.update_data(closing_event=parts[2]);await state.set_state(ClosingWizard.day)
                await show(message,Screen('Введите дату документа и факта выполнения: ДД.ММ.ГГГГ. Дата не должна быть будущей. '
                    '«Закрыт период» требует завершившегося периода; досрочное завершение — подтверждения всего объёма.',
                    ((f'Сегодня, {business_today():%d.%m.%Y}',f'closing:today:{parts[1]}'),)))
            elif action=='today' and len(parts)==2:
                if await state.get_state()!=ClosingWizard.day.state:raise ClosingInputError('Меню даты устарело.')
                await tax_prompt(message,state,uid,business_today(),parts[1])
            elif action=='none' and len(parts)==2:
                if await state.get_state()!=ClosingWizard.tax.state:raise ClosingInputError('Выберите НДС заново.')
                await finish_preview(message,state,uid,'none',parts[1])
            elif action=='rate' and len(parts)==2:
                data=await wizard_data(message,state,uid,parts[1])
                if data is None:return
                if await state.get_state()!=ClosingWizard.tax.state:raise ClosingInputError('Выберите НДС заново.')
                await state.set_state(ClosingWizard.rate)
                await message.answer('Введите ставку НДС в процентах. НДС выделяется из общей стоимости услуг.',parse_mode=None)
            elif action=='issue' and len(parts)==3:
                await message.answer('Формирую Word и PDF закрывающего документа…')
                document_id=await service.issue(uid,positive_id(parts[1]),positive_id(parts[2]),private=is_private)
                await state.set_state(None);await show(message,await service.view(uid,document_id,private=is_private))
            elif action=='file' and len(parts)==3:
                key,extension=positive_id(parts[1]),parts[2]
                content=await service.file(uid,key,extension,private=is_private)
                await message.answer_document(BufferedInputFile(content,filename=f'closing-{key}.{extension}'))
            elif action=='retry' and len(parts)==2:
                key=positive_id(parts[1]);await service.retry(uid,key,private=is_private)
                await show(message,await service.view(uid,key,private=is_private))
            else:raise ClosingInputError('Кнопка устарела. Откройте закрывающие документы из карточки договора.')
        await execute(query.message,operation)
    return router
