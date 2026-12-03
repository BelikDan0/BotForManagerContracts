"""Approval inbox and signed-document registration in the private chat."""
import logging
from pathlib import Path
from uuid import uuid4

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.company_cards import LimitedDownload
from src.bot.contracts import ContractWizard
from src.integrations.contract_terms import ContractInputError
from src.integrations.document_workflow import signed_day
from src.integrations.project_inputs import positive_id
from src.services.workspace import Screen

logger = logging.getLogger(__name__)


class DocumentDialog(StatesGroup):
    comment = State()
    signing_date = State()
    signed_file = State()


async def show_flow(message, screen):
    def callback(action):
        if action.startswith("contract:"):
            return "desk:" + action
        if action == "resume_wizard":
            return "contract:resume"
        return "flow:" + action
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label[:64], callback_data=callback(action))] for label, action in screen.buttons
    ]) if screen.buttons else None
    for offset in range(0, len(screen.text), 3500):
        await message.answer(screen.text[offset:offset + 3500], parse_mode=None,
                             reply_markup=keyboard if offset + 3500 >= len(screen.text) else None)


async def notify_document(message, service, actor_id, object_id, *, signature=False, owners=False):
    """The queue is authoritative even when Telegram delivery fails."""
    try:
        targets = await service.notification_targets(actor_id, object_id, private=True, signature=signature, owners=owners)
        success = bool(targets)
        action = f"signature:{object_id}" if signature else f"request:{object_id}"
        text = ("Новый документ ожидает вашего решения." if owners else "По вашей заявке принято решение. Откройте карточку для просмотра.")
        for target in targets:
            delivered = False
            try:
                await message.bot.send_message(target, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Открыть", callback_data="flow:" + action),
                ]]))
                delivered = True
            except Exception as error:
                logger.error("Document notification error=%s", type(error).__name__)
                success = False
            await service.record_notification(actor_id, object_id, signature=signature, success=delivered)
        return success
    except Exception as error:
        logger.error("Document notification preparation error=%s", type(error).__name__)
        return False


def document_workflow_router(service):
    router = Router(name="document_workflow")

    @router.message(Command("requests", "approvals"))
    async def queue(message: Message, state: FSMContext):
        if not private(message, message.from_user.id):
            await message.answer("Откройте личный чат с ботом.")
            return
        try:
            await state.set_state(None)
            command = (message.text or "").split()[0].split("@")[0]
            await show_flow(message, await service.requests(message.from_user.id, private=True, inbox=command == "/approvals"))
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.callback_query(F.data.startswith("flow:"))
    async def navigate(callback: CallbackQuery, state: FSMContext):
        message, user_id = callback.message, callback.from_user.id
        if not isinstance(message, Message) or not private(message, user_id):
            await answer_callback(callback, "Откройте личный чат с ботом.", show_alert=True)
            return
        await answer_callback(callback)
        parts = (callback.data or "").split(":")[1:]
        action, args = parts[0], parts[1:]
        try:
            await state.set_state(None)
            if action in {"mine", "inbox", "signatures"} and len(args) == 1:
                if not args[0].isascii() or not args[0].isdigit() or len(args[0]) > 5 or int(args[0]) > 10000:
                    raise ContractInputError("Страница недоступна.")
                if action == "signatures":
                    screen = await service.signatures(user_id, private=True, page=int(args[0]))
                else:
                    screen = await service.requests(user_id, private=True, page=int(args[0]), inbox=action == "inbox")
            elif action == "request" and len(args) == 1:
                screen = await service.request_view(user_id, positive_id(args[0]), private=True)
            elif action == "request_history" and len(args) == 2:
                index = int(args[1]) if args[1].isascii() and args[1].isdigit() and len(args[1]) <= 5 else -1
                screen = await service.request_history(user_id, positive_id(args[0]), private=True, page=index)
            elif action in {"approve", "grant"} and len(args) == 2:
                key, revision = positive_id(args[0]), positive_id(args[1])
                if action == "approve":
                    await message.answer("Проверяю заявку и формирую Word/PDF…")
                    contract_id = await service.approve(user_id, key, revision, private=True)
                else:
                    contract_id = await service.grant(user_id, key, revision, private=True)
                await notify_document(message, service, user_id, key)
                screen = Screen("Договор создан и заявка утверждена. Выгрузка файлов и таблицы выполняется отдельно."
                                if action == "approve" else "Разрешена одна выдача подписанного файла в течение часа.",
                                (("Открыть договор", f"contract:{contract_id}"), ("Очередь согласований", "inbox:0")))
            elif action == "withdraw" and len(args) == 2:
                key, revision = positive_id(args[0]), positive_id(args[1])
                await service.return_request(user_id, key, revision, "Отозвана автором для исправления", private=True, withdraw=True)
                screen = await service.request_view(user_id, key, private=True)
            elif action == "restore" and len(args) == 2:
                data = await service.restore(user_id, positive_id(args[0]), positive_id(args[1]), private=True)
                await state.set_data(data)
                await state.set_state(ContractWizard.prepared)
                screen = Screen("Анкета восстановлена. Продолжите её, исправьте данные и отправьте повторно.",
                                (("Продолжить исправление анкеты", "resume_wizard"),))
            elif action in {"return", "reject"} and len(args) == (2 if action == "return" else 1):
                key = positive_id(args[0])
                revision = positive_id(args[1]) if action == "return" else None
                await service.comment_context(user_id, key, revision, private=True, signature=action == "reject")
                await state.update_data(flow_actor=user_id, flow_object=key, flow_revision=revision, flow_action=action)
                await state.set_state(DocumentDialog.comment)
                screen = Screen("Напишите причину возврата одним сообщением, до 1000 символов. Отмена: /menu.")
            elif action == "documents" and len(args) == 1:
                screen = await service.document_screen(user_id, positive_id(args[0]), private=True)
            elif action == "upload" and len(args) == 1:
                key = positive_id(args[0])
                number = await service.upload_context(user_id, key, private=True)
                await state.set_data({"flow_actor": user_id, "flow_contract": key, "flow_upload_key": str(uuid4())})
                await state.set_state(DocumentDialog.signing_date)
                screen = Screen(f"Договор № {number}. Укажите фактическую дату подписания: ДД.ММ.ГГГГ. Затем загрузите файл.")
            elif action == "signature" and len(args) == 1:
                screen = await service.signature_view(user_id, positive_id(args[0]), private=True)
            elif action == "recheck" and len(args) == 1:
                key = positive_id(args[0])
                await message.answer("Повторно сверяю файл с выданным черновиком того же формата…")
                await service.recheck(user_id, key, private=True)
                screen = await service.signature_view(user_id, key, private=True)
            elif action == "preview" and len(args) == 1:
                key = positive_id(args[0])
                content, suffix = await service.preview(user_id, key, private=True)
                await message.answer_document(BufferedInputFile(content, filename=f"review-{key}{suffix}"), protect_content=True)
                return
            elif action == "draft_source" and len(args) == 2 and args[1] == "pdf":
                key = positive_id(args[0])
                payload = await service.contracts.draft_file(user_id, key, "pdf")
                await message.answer_document(BufferedInputFile(payload.content, filename=f"agreed-draft-{key}.pdf"))
                return
            elif action == "accept" and len(args) == 1:
                key = positive_id(args[0])
                contract_id = await service.accept(user_id, key, private=True)
                await notify_document(message, service, user_id, key, signature=True)
                screen = await service.document_screen(user_id, contract_id, private=True)
            elif action == "file_request" and len(args) == 1:
                key = await service.request_file(user_id, positive_id(args[0]), private=True)
                delivered = await notify_document(message, service, user_id, key, owners=True)
                screen = await service.request_view(user_id, key, private=True)
                if not delivered:
                    screen = Screen(screen.text + "\nУведомление не доставлено; запрос сохранён в очереди.", screen.buttons)
            elif action == "signed_file" and len(args) == 1:
                key = positive_id(args[0])
                content, suffix = await service.signed_file(user_id, key, private=True)
                try:
                    await message.answer_document(BufferedInputFile(content, filename=f"signed-contract-{key}{suffix}"), protect_content=True)
                except Exception:
                    await message.answer("Не удалось отправить файл. Если выдача выполнялась по разовому разрешению, потребуется новое разрешение.")
                return
            elif action == "retry_archive" and len(args) == 1:
                key = positive_id(args[0])
                await service.retry_archive(user_id, key, private=True)
                screen = await service.document_screen(user_id, key, private=True)
            else:
                raise ContractInputError("Меню устарело. Откройте /requests или карточку договора.")
            await show_flow(message, screen)
        except (ContractInputError, ValueError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error("Document handler action=%s error=%s", action, type(error).__name__)
            await message.answer("Не удалось завершить действие. Проверьте состояние в /requests или карточке договора.")

    @router.message(DocumentDialog.comment, F.text, ~F.text.startswith("/"))
    async def comment(message: Message, state: FSMContext):
        data = await state.get_data()
        user_id = message.from_user.id
        if not private(message, user_id) or data.get("flow_actor") != user_id:
            return
        try:
            key = data["flow_object"]
            signature = data["flow_action"] == "reject"
            if signature:
                await service.reject(user_id, key, message.text, private=True)
            else:
                await service.return_request(user_id, key, data["flow_revision"], message.text, private=True)
            await state.set_state(None)
            await notify_document(message, service, user_id, key, signature=signature)
            screen = await service.signature_view(user_id, key, private=True) if signature else await service.request_view(user_id, key, private=True)
            await show_flow(message, screen)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.message(DocumentDialog.signing_date, F.text, ~F.text.startswith("/"))
    async def signing_date(message: Message, state: FSMContext):
        data = await state.get_data()
        user_id = message.from_user.id
        if not private(message, user_id) or data.get("flow_actor") != user_id:
            return
        try:
            signed_day(message.text)
            await service.upload_context(user_id, data["flow_contract"], private=True)
            await state.update_data(flow_signed_date=message.text.strip())
            await state.set_state(DocumentDialog.signed_file)
            await message.answer("Загрузите подписанный PDF или DOCX, до 10 МБ. Для PDF без текста будет доступна только ручная сверка собственником; OCR не выполняется.")
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)

    @router.message(DocumentDialog.signed_file, F.document)
    async def signed_upload(message: Message, state: FSMContext):
        data = await state.get_data()
        user_id = message.from_user.id
        if not private(message, user_id) or data.get("flow_actor") != user_id:
            return
        try:
            await service.upload_context(user_id, data["flow_contract"], private=True)
            upload = message.document
            suffix = Path(upload.file_name or "").suffix.lower()
            if suffix not in {".pdf", ".docx"} or upload.file_size is None or not 0 < upload.file_size <= 10 * 1024 * 1024:
                raise ContractInputError("Нужен PDF или DOCX размером до 10 МБ.")
            await message.answer("Сохраняю экземпляр и сверяю текст с согласованным черновиком…")
            with LimitedDownload(10 * 1024 * 1024) as stream:
                await message.bot.download(upload.file_id, destination=stream)
                key = await service.upload(user_id, data["flow_contract"], data["flow_upload_key"], stream.getvalue(), suffix,
                                           data["flow_signed_date"], private=True)
            await state.set_state(None)
            await state.set_data({})
            delivered = await notify_document(message, service, user_id, key, signature=True, owners=True)
            screen = await service.signature_view(user_id, key, private=True)
            if not delivered:
                screen = Screen(screen.text + "\nУведомление не доставлено; экземпляр сохранён в очереди проверки.", screen.buttons)
            await show_flow(message, screen)
        except ContractInputError as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error("Signed upload error=%s", type(error).__name__)
            await message.answer("Не удалось завершить загрузку. Проверьте карточку договора перед повторной отправкой.")

    @router.message(DocumentDialog.signing_date, F.document)
    @router.message(DocumentDialog.comment, F.document)
    async def expected_text(message: Message):
        await message.answer("Сначала ответьте текстом на предыдущий запрос. Для выхода используйте /menu.")

    @router.message(DocumentDialog.signed_file, F.text, ~F.text.startswith("/"))
    async def expected_file(message: Message):
        await message.answer("Ожидаю подписанный экземпляр файлом PDF или DOCX. Для выхода используйте /menu.")

    return router


def private(message, user_id):
    return message.chat.type == "private" and message.chat.id == user_id
