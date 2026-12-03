"""Transactional FSM persistence; audit contains no questionnaire contents."""
from copy import deepcopy
import logging
from functools import wraps

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.models import BotDialog, Project, User, UserRole
from src.services.access import visible_projects
from src.services.audit import add_audit
from src.integrations.dialog_state import checkpoint, dialog_data, DialogStorageError

logger = logging.getLogger(__name__)


def safe_operation(method):
    @wraps(method)
    async def call(self, key, telegram_id, **kwargs):
        try:
            return await method(self, key, telegram_id, **kwargs)
        except Exception as error:
            logger.error("Dialog operation=%s error=%s", method.__name__, type(error).__name__)
            try:
                async with self.sessions.begin() as session:
                    actor, _ = await self._actor(session, telegram_id, kwargs.get("private", False))
                    add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="bot_dialogs", target_id=None,
                              action="dialog_failed", reason=method.__name__, result="failed")
            except Exception as audit_error:
                logger.error("Dialog failure audit unavailable error=%s", type(audit_error).__name__)
            raise DialogStorageError("Анкета недоступна. Проверьте подключение к БД и миграции.") from None
    return call


class DialogStore:
    def __init__(self, sessions, *, open_test_mode=False):
        self.sessions = sessions
        self.open_test_mode = open_test_mode

    async def _actor(self, session, telegram_id, private):
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
        allowed = private and user and user.is_active and user.role in (UserRole.OWNER, UserRole.PM, UserRole.SALES)
        role = user.role.value if allowed else "guest" if private and user is None and self.open_test_mode else None
        return user, role

    async def _visible(self, session, row, actor, role, *, saved=False):
        if not role or row.actor_role != role:
            return False
        data = row.saved_data if saved else row.data
        state = row.saved_state if saved else row.state
        if role == "guest":
            return not state or state.startswith("CardDialog:")
        if actor.role == UserRole.SALES and data.get("brand_locked"):
            customer = data.get("customer") or {}
            return await session.scalar(select(Project.id).where(
                Project.inn == customer.get("inn"),
                Project.id.in_(visible_projects(actor).with_only_columns(Project.id)),
            )) is not None
        return True

    @safe_operation
    async def read(self, key, telegram_id, *, private, saved=False):
        async with self.sessions.begin() as session:
            actor, role = await self._actor(session, telegram_id, private)
            row = await session.get(BotDialog, key)
            allowed = bool(row and row.telegram_id == telegram_id and await self._visible(session, row, actor, role, saved=saved))
            if not role or (row and not allowed):
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="bot_dialogs", target_id=row.id if row else None,
                          action="read_dialog", reason="not_found_or_forbidden", result="denied")
            if not allowed:
                return None, {}
            return (row.saved_state, deepcopy(row.saved_data)) if saved else (row.state, deepcopy(row.data))

    @safe_operation
    async def write(self, key, telegram_id, *, private, state=None, data=None, change_state=False, merge=False):
        if data is not None:
            data = dialog_data(data)
        async with self.sessions.begin() as session:
            actor, role = await self._actor(session, telegram_id, private)
            guest_fields = {"file_id", "file_name", "suffix", "nonce", "owner_id", "kind", "prompt_id"}
            allowed = role is not None and (role != "guest" or (
                (not state or state.startswith("CardDialog:")) and (data is None or set(data) <= guest_fields)))
            if not allowed:
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="bot_dialogs", target_id=None,
                          action="save_dialog", reason="insufficient_access", result="denied")
                return {}
            await session.execute(insert(BotDialog).values(key=key, telegram_id=telegram_id, actor_role=role,
                data={}, saved_data={}).on_conflict_do_nothing(index_elements=[BotDialog.key]))
            row = await session.get(BotDialog, key, with_for_update=True)
            if row.telegram_id != telegram_id:
                add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="bot_dialogs", target_id=row.id,
                          action="save_dialog", reason="dialog_owner_mismatch", result="denied")
                return {}
            if row.actor_role != role:
                row.state, row.data, row.saved_state, row.saved_data = None, {}, None, {}
            elif not await self._visible(session, row, actor, role):
                row.state, row.data = None, {}
            row.actor_role = role
            if change_state:
                row.state = state
            if data is not None:
                row.data = dialog_data({**row.data, **data}) if merge else data
            row.saved_state, row.saved_data = checkpoint(row.state, row.data, row.saved_state, row.saved_data)
            add_audit(session, actor=actor, actor_telegram_id=telegram_id, target_entity="bot_dialogs", target_id=row.id,
                      action="save_dialog", reason="private_questionnaire" if role != "guest" else "test_preview", result="success")
            return deepcopy(row.data)
