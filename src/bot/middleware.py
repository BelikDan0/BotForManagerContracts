import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import User, UserRole
from src.bot.telegram_transport import answer_callback
from src.services.audit import add_audit
from src.services.company_card import can_extract_card


logger = logging.getLogger(__name__)


class AccessMiddleware(BaseMiddleware):
    """Install on Dispatcher.update.outer_middleware, before filters and handlers."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, open_test_mode: bool = False) -> None:
        self.sessions = sessions
        self.open_test_mode = open_test_mode

    async def __call__(
        self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Update, data: dict[str, Any],
    ) -> Any:
        update_event = event.event
        telegram_user = data.get("event_from_user") or getattr(update_event, "from_user", None)
        telegram_id = telegram_user.id if telegram_user is not None else None
        logger.info(
            "Telegram update=%s type=%s sender_telegram_id=%s",
            event.update_id, event.event_type, telegram_id,
        )

        async with self.sessions.begin() as session:
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id)) if telegram_id else None
            allowed = user is not None and user.is_active and user.role != UserRole.DISABLED
            # Guests may only preview their own upload in private test conversations.
            test_message = isinstance(update_event, Message) and update_event.chat.type == "private"
            command = ((getattr(update_event, "text", None) or "").split(maxsplit=1) or [""])[0].split("@")[0]
            test_action = test_message and (
                update_event.document is not None
                or command in ("/start", "/help", "/cancel", "/menu", "/conditions")
            )
            if isinstance(update_event, CallbackQuery):
                # Handler/service recheck selection ownership and access.
                test_action = bool(
                    isinstance(update_event.message, Message)
                    and update_event.message.chat.type == "private"
                    and ((update_event.data or "").startswith(("card_party:", "card_nav:", "card_kind:", "card_read:"))
                         or update_event.data == "card_home:upload")
                )
            guest_access = bool(self.open_test_mode and test_action and telegram_id is not None
                                and can_extract_card(user, open_test_mode=True))
            allowed = allowed or guest_access
            if telegram_id is None:
                reason = "no_telegram_user"
            elif user is None:
                reason = "unknown_user"
            elif not user.is_active:
                reason = "inactive_user"
            elif user.role == UserRole.DISABLED:
                reason = "disabled_role"
            else:
                reason = "authenticated"
            if guest_access and user is None:
                reason = "open_test_preview"
            add_audit(
                session, actor=user, actor_telegram_id=telegram_id,
                target_entity="telegram_update", target_id=event.update_id,
                action=event.event_type, reason=reason,
                result="allowed" if allowed else "denied",
            )

        if not allowed:
            if isinstance(update_event, CallbackQuery):
                if update_event.data == "integrations:google" and isinstance(update_event.message, Message) and update_event.message.chat.type == "private":
                    await answer_callback(update_event,
                        "Проверка Google доступна собственнику. "
                        f"Ваш Telegram ID: {telegram_id}. "
                        "Укажите его в OWNER_TELEGRAM_ID в .env и перезапустите бот.",
                        show_alert=True,
                    )
                else:
                    await answer_callback(update_event, "Доступ запрещён.", show_alert=True)
            elif isinstance(update_event, Message) and update_event.from_user is not None:
                await update_event.answer("Доступ запрещён.")
            return None

        data["authenticated_user"] = user
        return await handler(event, data)
