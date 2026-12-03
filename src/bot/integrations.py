import asyncio

from src.bot.telegram_transport import answer_callback
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.integrations.google_status import check_google_connections
from src.models import UserRole
from src.services.access import active_user
from src.services.audit import add_audit


def integrations_router(settings, sessions) -> Router:
    router = Router(name="google_integrations")
    lock = asyncio.Lock()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 Проверить Google", callback_data="integrations:google"),
    ]])

    async def permitted(telegram_id: int, private: bool) -> bool:
        async with sessions.begin() as session:
            actor = await active_user(session, telegram_id)
            allowed = bool(private and actor and actor.role == UserRole.OWNER)
            add_audit(
                session, actor=actor, actor_telegram_id=telegram_id,
                target_entity="google_integrations", target_id=None, action="check_access",
                reason="owner_private_chat" if allowed else "owner_private_chat_required",
                result="allowed" if allowed else "denied",
            )
        return allowed

    async def run_check(message: Message, telegram_id: int):
        if lock.locked():
            await message.answer("Проверка уже выполняется. Дождитесь результата.")
            return
        async with lock:
            await message.answer("Проверяю Google Drive и Google Sheets…")
            results = await asyncio.to_thread(check_google_connections, settings)
            # Recheck access before displaying results after network operations.
            if not await permitted(telegram_id, message.chat.type == "private"):
                await message.answer("Доступ запрещён.")
                return
            async with sessions.begin() as session:
                actor = await active_user(session, telegram_id)
                if actor is None or actor.role != UserRole.OWNER:
                    await message.answer("Доступ запрещён.")
                    return
                for result in results:
                    add_audit(
                        session, actor=actor, actor_telegram_id=telegram_id,
                        target_entity="google_integrations", target_id=None,
                        action=f"check_{result.service.lower()}", reason=result.code,
                        result="success" if result.code == "ok" else "failed",
                    )
            text = "\n\n".join(f"Google {item.service}\n{item.message}" for item in results)
            await message.answer(
                text + "\n\nПроверено чтение. Файлы и строки не создавались; запись в Sheets не проверялась.",
                reply_markup=keyboard, parse_mode=None,
            )

    @router.message(Command("integrations", "google_status"))
    async def status(message: Message):
        if not await permitted(message.from_user.id, message.chat.type == "private"):
            await message.answer("Проверка интеграций доступна только собственнику в личном чате.")
            return
        await run_check(message, message.from_user.id)

    @router.callback_query(F.data == "integrations:google")
    async def refresh(callback: CallbackQuery):
        message = callback.message
        if not isinstance(message, Message):
            await answer_callback(callback)
            return
        if not await permitted(callback.from_user.id, message.chat.type == "private"):
            await answer_callback(callback,
                "Нужна активная роль собственника и личный чат с ботом. "
                f"Ваш Telegram ID: {callback.from_user.id}.",
                show_alert=True,
            )
            return
        await answer_callback(callback)
        await run_check(message, callback.from_user.id)

    return router
