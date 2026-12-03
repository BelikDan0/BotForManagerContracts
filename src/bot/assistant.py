"""Free-text database search; explicit command works alongside document dialogs."""
import asyncio
import logging

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.company_cards import CardDialog
from src.bot.contracts import ContractWizard
from src.integrations.assistant_query import AssistantQueryError
from src.services.assistant import AssistantService

logger = logging.getLogger(__name__)
HELP = (
    "Напишите, что найти в базе, например:\n"
    "• Дай реквизиты компании Ромашка\n"
    "• Какой ИНН у проекта ID 12?\n"
    "• Покажи договоры Traffic Jet от 50000 рублей\n"
    "• Кто просрочил оплату?\n"
    "• Найди договоры, которые уже оплачены\n"
    "• Покажи частично оплаченные договоры\n"
    "• Какие счета ещё не оплачены?\n"
    "• Какие поступления были за этот месяц?\n"
    "• Какой пункт об оплате в договоре № 26-11/01 компании Ромашка?\n\n"
    "Поиск выполняется только по доступным вам данным БД. "
    "Во время заполнения договора используйте /ask ваш вопрос."
)


def assistant_router(service: AssistantService) -> Router:
    router = Router(name="natural_language_assistant")
    semaphore = asyncio.Semaphore(2)

    async def search(message: Message, state: FSMContext, text: str) -> None:
        if message.from_user is None:
            return
        previous = (await state.get_data()).get("assistant_project_id")
        try:
            async with semaphore:
                result = await service.ask(
                    message.from_user.id, text, private=message.chat.type == "private", project_id=previous,
                )
            # Persist just an ID in this user's FSM, never a shared result cache.
            await state.update_data(assistant_project_id=result.project_id)
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Открыть мастер договора", callback_data="contract:new"),
            ]]) if result.create_contract else None
            output = result.text
            if len(output) > 14000:
                output = output[:14000] + "\n[Ответ сокращён. Уточните фильтры.]"
            for offset in range(0, len(output), 3500):
                await message.answer(output[offset:offset + 3500], parse_mode=None,
                                     reply_markup=keyboard if offset == 0 else None)
        except AssistantQueryError as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error("Assistant request failed error=%s", type(error).__name__)
            await message.answer("Не удалось выполнить поиск. Повторите запрос позже.")

    @router.message(Command("ask", "search"))
    async def ask_command(message: Message, state: FSMContext) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 1:
            if await service.authorize(message.from_user.id, private=message.chat.type == "private"):
                await message.answer(HELP)
            else:
                await message.answer("Доступ запрещён.")
            return
        await search(message, state, parts[1])

    @router.callback_query(F.data == "assistant:search")
    async def open_search(callback: CallbackQuery, state: FSMContext) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await answer_callback(callback)
            return
        if not await service.authorize(callback.from_user.id, private=message.chat.type == "private"):
            await answer_callback(callback, "Поиск доступен сотрудникам в личном чате.", show_alert=True)
            return
        await answer_callback(callback)
        await state.clear()
        await message.answer(HELP)

    @router.message(StateFilter(None, CardDialog.choosing_party, ContractWizard.complete, ContractWizard.prepared),
                    F.text, ~F.text.startswith("/"))
    async def free_text(message: Message, state: FSMContext) -> None:
        await search(message, state, message.text)

    return router
