from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import User, UserRole
from .audit import add_audit


async def ensure_initial_owner(sessions: async_sessionmaker[AsyncSession], telegram_id: int) -> None:
    """Provision only the trusted configured owner; never repair or override roles silently."""
    if telegram_id <= 0:
        raise ValueError("OWNER_TELEGRAM_ID must be positive")
    async with sessions.begin() as session:
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
        if user is not None:
            if user.role != UserRole.OWNER or not user.is_active:
                raise RuntimeError("Configured owner exists but is not an active owner")
            return
        user = User(telegram_id=telegram_id, full_name="Owner", role=UserRole.OWNER, is_active=True)
        session.add(user)
        await session.flush()
        add_audit(session, actor=user, actor_telegram_id=telegram_id,
                  target_entity="users", target_id=user.id, action="bootstrap_owner",
                  reason="trusted_configuration", result="success")
