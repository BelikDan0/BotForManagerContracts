from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import Project, User, UserRole
from .access import active_user_for_update
from .audit import add_audit


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    message: str


class OwnerService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def _actor(self, session: AsyncSession, telegram_id: int, action: str) -> User | None:
        actor = await active_user_for_update(session, telegram_id)
        if actor is None or actor.role != UserRole.OWNER:
            add_audit(session, actor=actor, actor_telegram_id=telegram_id,
                      target_entity="users", target_id=None, action=action,
                      reason="owner_role_required", result="denied")
            return None
        return actor

    @staticmethod
    def _reject(
        session: AsyncSession, actor: User, actor_id: int, action: str,
        target_entity: str, target_id: int | None, reason: str, message: str,
    ) -> ActionResult:
        add_audit(session, actor=actor, actor_telegram_id=actor_id,
                  target_entity=target_entity, target_id=target_id, action=action,
                  reason=reason, result="denied")
        return ActionResult(False, message)

    async def add_employee(self, actor_id: int, telegram_id: int, full_name: str, role: UserRole) -> ActionResult:
        async with self.sessions.begin() as session:
            actor = await self._actor(session, actor_id, "add_employee")
            if actor is None:
                return ActionResult(False, "Доступ запрещён.")
            if telegram_id <= 0 or not full_name.strip() or role not in (UserRole.PM, UserRole.SALES):
                return self._reject(session, actor, actor_id, "add_employee", "users", None,
                                    "invalid_input", "Укажите положительный Telegram ID, имя и роль pm или sales.")
            existing = await session.scalar(select(User).where(User.telegram_id == telegram_id))
            if existing:
                return self._reject(session, actor, actor_id, "add_employee", "users", existing.id,
                                    "duplicate_telegram_id", "Сотрудник с таким Telegram ID уже существует.")
            user = User(telegram_id=telegram_id, full_name=full_name.strip()[:255], role=role, is_active=True)
            session.add(user)
            await session.flush()
            add_audit(session, actor=actor, actor_telegram_id=actor_id,
                      target_entity="users", target_id=user.id, action="add_employee",
                      reason="owner_command", result="success")
            return ActionResult(True, f"Сотрудник добавлен, ID {user.id}.")

    async def set_role(self, actor_id: int, telegram_id: int, role: UserRole) -> ActionResult:
        async with self.sessions.begin() as session:
            actor = await self._actor(session, actor_id, "set_role")
            if actor is None:
                return ActionResult(False, "Доступ запрещён.")
            if role == UserRole.DISABLED:
                return self._reject(session, actor, actor_id, "set_role", "users", None,
                                    "use_block_command", "Для блокировки используйте /block_employee.")
            target = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
            if target is None:
                return self._reject(session, actor, actor_id, "set_role", "users", None,
                                    "not_found", "Сотрудник не найден.")
            if not target.is_active or target.role == UserRole.DISABLED:
                return self._reject(session, actor, actor_id, "set_role", "users", target.id,
                                    "target_disabled", "Заблокированному сотруднику нельзя сменить роль.")
            if target.id == actor.id and role != UserRole.OWNER:
                return self._reject(session, actor, actor_id, "set_role", "users", target.id,
                                    "self_demote", "Нельзя снять роль owner с самого себя.")
            if target.role == UserRole.OWNER and role != UserRole.OWNER:
                owners = (await session.scalars(select(User).where(User.role == UserRole.OWNER, User.is_active).with_for_update())).all()
                if len(owners) <= 1:
                    return self._reject(session, actor, actor_id, "set_role", "users", target.id,
                                        "last_owner", "Нельзя снять роль с последнего активного owner.")
            target.role = role
            add_audit(session, actor=actor, actor_telegram_id=actor_id,
                      target_entity="users", target_id=target.id, action="set_role",
                      reason="owner_command", result="success")
            return ActionResult(True, f"Роль сотрудника: {role.value}.")

    async def block_employee(self, actor_id: int, telegram_id: int) -> ActionResult:
        async with self.sessions.begin() as session:
            actor = await self._actor(session, actor_id, "block_employee")
            if actor is None:
                return ActionResult(False, "Доступ запрещён.")
            target = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
            if target is None:
                return self._reject(session, actor, actor_id, "block_employee", "users", None,
                                    "not_found", "Сотрудник не найден.")
            if target.id == actor.id:
                return self._reject(session, actor, actor_id, "block_employee", "users", target.id,
                                    "self_block", "Нельзя заблокировать самого себя.")
            if target.role == UserRole.OWNER and target.is_active:
                owners = (await session.scalars(select(User).where(User.role == UserRole.OWNER, User.is_active).with_for_update())).all()
                if len(owners) <= 1:
                    return self._reject(session, actor, actor_id, "block_employee", "users", target.id,
                                        "last_owner", "Нельзя заблокировать последнего активного owner.")
            target.is_active = False
            target.role = UserRole.DISABLED
            add_audit(session, actor=actor, actor_telegram_id=actor_id,
                      target_entity="users", target_id=target.id, action="block_employee",
                      reason="owner_command", result="success")
            return ActionResult(True, "Сотрудник заблокирован.")

    async def assign_sales(self, actor_id: int, project_id: int, sales_telegram_id: int) -> ActionResult:
        async with self.sessions.begin() as session:
            actor = await self._actor(session, actor_id, "assign_sales")
            if actor is None:
                return ActionResult(False, "Доступ запрещён.")
            project = await session.get(Project, project_id, with_for_update=True)
            sales = await session.scalar(select(User).where(User.telegram_id == sales_telegram_id).with_for_update())
            if project is None or sales is None or not sales.is_active or sales.role != UserRole.SALES:
                return self._reject(session, actor, actor_id, "assign_sales", "projects", project_id,
                                    "project_or_sales_unavailable", "Проект или активный менеджер продаж не найден.")
            project.assigned_sales_id = sales.id
            add_audit(session, actor=actor, actor_telegram_id=actor_id,
                      target_entity="projects", target_id=project.id, action="assign_sales",
                      reason="owner_command", result="success")
            return ActionResult(True, "Менеджер назначен на проект.")
