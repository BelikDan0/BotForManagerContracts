from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Project, User, UserRole


async def active_user(session: AsyncSession, telegram_id: int) -> User | None:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if user is None or not user.is_active or user.role == UserRole.DISABLED:
        return None
    return user


async def active_user_for_update(session: AsyncSession, telegram_id: int) -> User | None:
    user = await session.scalar(
        select(User).where(User.telegram_id == telegram_id).with_for_update()
    )
    if user is None or not user.is_active or user.role == UserRole.DISABLED:
        return None
    return user


def visible_projects(actor: User):
    """Always apply this SQL scope before listing/searching project data."""
    stmt = select(Project)
    if not actor.is_active or actor.role == UserRole.DISABLED:
        return stmt.where(False)
    if actor.role in (UserRole.OWNER, UserRole.PM):
        return stmt
    if actor.role == UserRole.SALES:
        return stmt.where(Project.assigned_sales_id == actor.id)
    return stmt.where(False)
