"""Explicit owner commands; table dropdowns never mutate the database."""
import logging

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.integrations.project_inputs import positive_id, registry_status, work_status
from src.services.project_controls import ProjectControlService
from src.integrations.registry_presentation import sync_notice

logger = logging.getLogger(__name__)
HELP = (
    "Команда и статусы — для собственника\n\n"
    "/employees — сотрудники и их Telegram ID\n"
    "/project_team 1 — менеджер и услуги проекта ID 1\n"
    "/assign_sales 1 TELEGRAM_ID — назначить менеджера продаж проекту\n"
    "/assign_responsible 1 TELEGRAM_ID — назначить исполнителя услуге ID 1\n"
    "/assign_responsible 1 none — снять исполнителя услуги\n\n"
    "/project_status 1 active — проект в работе\n"
    "/project_status 1 paused — проект на паузе\n"
    "/project_status 1 completed — завершить проект, отразить его в Архиве\n"
    "/contract_registry_status 1 archived — архивировать только договор ID 1\n"
    "/contract_registry_status 1 active — вернуть договор в активный реестр, если проект не завершён\n\n"
    "Назначения и рабочие статусы сохраняются в БД и затем появляются в сводке «Клиенты»/«Архив». "
    "Эти команды не подтверждают подписание или получение оплаты. "
    "Можно писать active, актив, активен или активный. "
    "В таблице «Статус» означает рабочую активность, «Состояние документа» — подписание."
)


def project_controls_router(service: ProjectControlService, *, sync_enabled: bool = True,
                            sync_mock: bool = False, overviews_enabled: bool = True) -> Router:
    router = Router(name="project_controls")

    async def reply(message: Message, text: str) -> None:
        for start in range(0, len(text), 3500):
            await message.answer(text[start:start + 3500], parse_mode=None)

    @router.message(Command("project_controls", "employees", "project_team", "assign_responsible",
                            "project_status", "contract_registry_status"))
    async def command(message: Message) -> None:
        private = message.chat.type == "private"
        try:
            if not await service.authorize(message.from_user.id, private=private):
                await message.answer("Доступно только собственнику в личном чате.")
                return
            parts = (message.text or "").split(maxsplit=2)
            name = parts[0].split("@")[0]
            user_id = message.from_user.id
            if name == "/project_controls":
                await reply(message, HELP)
                return
            if name == "/employees":
                result = await service.employees(user_id, private=private)
            elif name == "/project_team" and len(parts) == 2:
                result = await service.team(user_id, positive_id(parts[1]), private=private)
            elif name == "/assign_responsible" and len(parts) == 3:
                target = None if parts[2].casefold() in {"none", "нет"} else positive_id(parts[2], telegram=True)
                result = await service.assign_responsible(user_id, positive_id(parts[1]), target, private=private)
            elif name == "/project_status" and len(parts) == 3:
                result = await service.set_project_status(user_id, positive_id(parts[1]), work_status(parts[2]), private=private)
            elif name == "/contract_registry_status" and len(parts) == 3:
                result = await service.set_registry_status(user_id, positive_id(parts[1]), registry_status(parts[2]), private=private)
            else:
                await reply(message, HELP)
                return
            text = result.message
            if result.ok and name in {"/assign_responsible", "/project_status", "/contract_registry_status"}:
                text += "\n" + sync_notice(enabled=sync_enabled, mock=sync_mock, overviews_enabled=overviews_enabled)
            await reply(message, text)
        except ValueError as error:
            await message.answer(str(error) + ". Справка: /project_controls", parse_mode=None)
        except Exception as error:
            logger.error("Project controls failed error=%s", type(error).__name__)
            await message.answer("Не удалось выполнить операцию. Проверьте БД и миграции; изменения не подтверждены.")

    @router.callback_query(F.data == "project_controls:help")
    async def open_controls(callback: CallbackQuery) -> None:
        message = callback.message
        if not isinstance(message, Message):
            await answer_callback(callback)
            return
        try:
            allowed = await service.authorize(callback.from_user.id, private=message.chat.type == "private")
        except Exception as error:
            logger.error("Project controls authorization failed error=%s", type(error).__name__)
            await answer_callback(callback, "Не удалось проверить доступ. Повторите позже.", show_alert=True)
            return
        if not allowed:
            await answer_callback(callback, "Доступно только собственнику в личном чате.", show_alert=True)
            return
        await answer_callback(callback)
        await reply(message, HELP)

    return router
