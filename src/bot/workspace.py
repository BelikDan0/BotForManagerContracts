"""Button navigation for clients, contracts, schedules and assignments."""
import logging

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.integrations.contract_terms import ContractInputError
from src.integrations.project_inputs import positive_id, registry_status
from src.integrations.registry_presentation import sync_notice
from src.services.workspace import Screen

logger = logging.getLogger(__name__)


class WorkspaceSearch(StatesGroup):
    query = State()


async def show_screen(message, screen):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=action if action.startswith(("flow:", "bank:", "bill:", "closing:", "add:", "remind:", "settle:")) else "desk:" + action)] for label, action in screen.buttons
    ]) if screen.buttons else None
    for offset in range(0, len(screen.text), 3500):
        await message.answer(screen.text[offset:offset + 3500], parse_mode=None,
                             reply_markup=keyboard if offset + 3500 >= len(screen.text) else None)


def workspace_router(service, contracts, owner, controls, *, sync_enabled=True, sync_mock=False, overviews_enabled=True):
    router = Router(name="manager_workspace")
    notice = sync_notice(enabled=sync_enabled, mock=sync_mock, overviews_enabled=overviews_enabled)

    @router.message(Command("clients"))
    async def clients(message: Message, state: FSMContext):
        if message.chat.type != "private" or message.chat.id != message.from_user.id:
            await message.answer("Откройте список клиентов в личном чате с ботом.")
            return
        try:
            query = (message.text or "").split(maxsplit=1)
            await state.set_state(None)
            await state.update_data(desk_query=query[1][:100] if len(query) > 1 else "")
            await show_screen(message, await service.clients(message.from_user.id, private=True,
                                                             search=(await state.get_data()).get("desk_query", "")))
        except Exception as error:
            logger.error("Workspace failed error=%s", type(error).__name__)
            await message.answer("Не удалось открыть клиентов. Повторите позже.")

    @router.message(WorkspaceSearch.query, F.text, ~F.text.startswith("/"))
    async def search(message: Message, state: FSMContext):
        if message.chat.type != "private" or message.chat.id != message.from_user.id:
            return
        try:
            query = message.text.strip()[:100]
            await state.set_state(None)
            await state.update_data(desk_query=query)
            await show_screen(message, await service.clients(message.from_user.id, private=True, search=query))
        except Exception as error:
            logger.error("Workspace search failed error=%s", type(error).__name__)
            await message.answer("Поиск временно недоступен. Повторите /clients.")

    @router.callback_query(F.data.startswith("desk:"))
    async def navigate(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if (not isinstance(message, Message) or message.chat.type != "private"
                or message.chat.id != callback.from_user.id):
            await answer_callback(callback, "Откройте личный чат с ботом.", show_alert=True)
            return
        await answer_callback(callback)
        user_id = callback.from_user.id
        parts = (callback.data or "").split(":")[1:]
        action, args = parts[0], parts[1:]
        try:
            # Pause input collection while browsing; the saved questionnaire
            # remains in the persistent checkpoint and can be resumed explicitly.
            await state.set_state(None)
            if action == "home" and not args:
                await state.update_data(desk_query="")
                screen = await service.clients(user_id, private=True)
            elif action == "clients" and len(args) == 1:
                screen = await service.clients(user_id, private=True, page=page(args[0]),
                                               search=(await state.get_data()).get("desk_query", ""))
            elif action == "search" and not args:
                # Authorize before starting a stateful search.
                screen = await service.clients(user_id, private=True)
                if not screen.buttons:
                    await show_screen(message, screen)
                    return
                await state.set_state(WorkspaceSearch.query)
                screen = Screen("Введите название клиента, юрлица или ИНН.", (("Отмена", "home"),))
            elif action == "project" and len(args) == 2:
                screen = await service.project(user_id, positive_id(args[0]), private=True, page=page(args[1]))
            elif action == "contract" and len(args) == 1:
                screen = await service.contract(user_id, positive_id(args[0]), private=True)
            elif action in {"schedule", "history"} and len(args) == 2:
                screen = await getattr(service, action)(user_id, positive_id(args[0]), private=True, page=page(args[1]))
            elif action == "file" and len(args) == 2 and args[1] in {"docx", "pdf"}:
                contract_id = positive_id(args[0])
                payload = await contracts.draft_file(user_id, contract_id, args[1])
                await message.answer_document(BufferedInputFile(payload.content,
                    filename=f"contract-{contract_id}-v{payload.version}-draft.{args[1]}"))
                return
            elif action == "statuses" and len(args) == 1:
                screen = await service.statuses(user_id, positive_id(args[0]), private=True)
            elif action == "status_confirm" and len(args) == 2:
                screen = await service.statuses(user_id, positive_id(args[0]), private=True, value=registry_status(args[1]))
            elif action == "status_apply" and len(args) == 2:
                key = positive_id(args[0])
                result = await controls.set_registry_status(user_id, key, registry_status(args[1]), private=True)
                screen = Screen(result.message + ("\n" + notice if result.ok else ""), (("К договору", f"contract:{key}"),))
            elif action in {"managers", "specialists"} and len(args) == 2:
                screen = await service.staff(user_id, positive_id(args[0]), private=True,
                                              specialist=action == "specialists", page=page(args[1]))
            elif action in {"manager_confirm", "specialist_confirm"} and len(args) == 2:
                screen = await service.staff(user_id, positive_id(args[0]), private=True,
                    specialist=action == "specialist_confirm", selected=positive_id(args[1], telegram=True))
            elif action == "specialist_clear" and len(args) == 1:
                screen = await service.staff(user_id, positive_id(args[0]), private=True, specialist=True, selected=0)
            elif action == "manager_apply" and len(args) == 2:
                key = positive_id(args[0])
                result = await owner.assign_sales(user_id, key, positive_id(args[1], telegram=True))
                screen = Screen(result.message + ("\n" + notice if result.ok else ""), (("К клиенту", f"project:{key}:0"),))
            elif action == "specialist_apply" and len(args) == 2:
                key = positive_id(args[0])
                contract_id = await service.service_contract(user_id, key, private=True)
                if contract_id is None:
                    screen = service._missing()
                else:
                    target = None if args[1] == "none" else positive_id(args[1], telegram=True)
                    result = await controls.assign_responsible(user_id, key, target, private=True)
                    screen = Screen(result.message + ("\n" + notice if result.ok else ""), (("К договору", f"contract:{contract_id}"),))
            else:
                raise ValueError("Меню устарело. Откройте /clients.")
            await show_screen(message, screen)
        except (ValueError, ContractInputError) as error:
            await message.answer(str(error), parse_mode=None)
        except Exception as error:
            logger.error("Workspace navigation failed error=%s", type(error).__name__)
            await message.answer("Не удалось выполнить действие. Откройте /clients или повторите позже.")

    return router


def page(value):
    if not value.isascii() or not value.isdigit() or len(value) > 5 or int(value) > 10000:
        raise ValueError("Некорректная страница. Откройте /clients.")
    return int(value)
