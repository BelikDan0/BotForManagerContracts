from sqlalchemy.ext.asyncio import AsyncSession

from src.models import AuditLog, User


def add_audit(
    session: AsyncSession, *, actor: User | None, actor_telegram_id: int | None,
    target_entity: str, target_id: int | None, action: str, reason: str | None,
    result: str,
) -> None:
    """Stage a sanitized audit row in the caller's transaction."""
    session.add(AuditLog(
        user_id=actor.id if actor else None,
        actor_telegram_id=actor_telegram_id,
        target_entity=target_entity,
        target_id=target_id,
        action=action,
        reason=reason,
        result=result,
    ))
