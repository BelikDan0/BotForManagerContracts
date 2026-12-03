from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from src.models import User, UserRole
from src.services.audit import add_audit
from src.services.owner import OwnerService


async def _owner_only(message: Message, user: User | None, service: OwnerService, action: str) -> bool:
    if user is not None and user.role == UserRole.OWNER and user.is_active and message.chat.type == "private":
        return True
    async with service.sessions.begin() as session:
        add_audit(session, actor=user, actor_telegram_id=message.from_user.id,
                  target_entity="owner_command", target_id=None, action=action,
                  reason="owner_private_chat_required", result="denied")
    await message.answer("Доступ запрещён.")
    return False


def owner_router(service: OwnerService) -> Router:
    router = Router(name="owner_commands")

    @router.message(Command("add_employee"))
    async def add_employee(message: Message, authenticated_user: User) -> None:
        if not await _owner_only(message, authenticated_user, service, "add_employee"):
            return
        parts = (message.text or "").split(maxsplit=3)
        if len(parts) != 4:
            await message.answer("Формат: /add_employee <telegram_id> <pm|sales> <имя>")
            return
        try:
            telegram_id = int(parts[1])
            role = UserRole(parts[2].lower())
        except ValueError:
            await message.answer("Укажите числовой Telegram ID и роль pm или sales.")
            return
        result = await service.add_employee(message.from_user.id, telegram_id, parts[3], role)
        await message.answer(result.message)

    @router.message(Command("set_role"))
    async def set_role(message: Message, authenticated_user: User) -> None:
        if not await _owner_only(message, authenticated_user, service, "set_role"):
            return
        parts = (message.text or "").split()
        if len(parts) != 3:
            await message.answer("Формат: /set_role <telegram_id> <owner|pm|sales>")
            return
        try:
            telegram_id = int(parts[1])
            role = UserRole(parts[2].lower())
        except ValueError:
            await message.answer("Укажите числовой Telegram ID и корректную роль.")
            return
        result = await service.set_role(message.from_user.id, telegram_id, role)
        await message.answer(result.message)

    @router.message(Command("block_employee"))
    async def block_employee(message: Message, authenticated_user: User) -> None:
        if not await _owner_only(message, authenticated_user, service, "block_employee"):
            return
        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.answer("Формат: /block_employee <telegram_id>")
            return
        try:
            telegram_id = int(parts[1])
        except ValueError:
            await message.answer("Укажите числовой Telegram ID.")
            return
        result = await service.block_employee(message.from_user.id, telegram_id)
        await message.answer(result.message)

    @router.message(Command("assign_sales"))
    async def assign_sales(message: Message, authenticated_user: User) -> None:
        if not await _owner_only(message, authenticated_user, service, "assign_sales"):
            return
        parts = (message.text or "").split()
        if len(parts) != 3:
            await message.answer("Формат: /assign_sales <project_id> <sales_telegram_id>")
            return
        try:
            project_id, telegram_id = int(parts[1]), int(parts[2])
        except ValueError:
            await message.answer("Укажите числовые ID проекта и менеджера.")
            return
        result = await service.assign_sales(message.from_user.id, project_id, telegram_id)
        await message.answer(result.message)

    return router
