"""Persisted coalescing outbox for the single configured Google registry."""
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class RegistrySyncState(Base):
    __tablename__ = "registry_sync_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_registry_sync_singleton"),
        CheckConstraint("requested_version >= completed_version AND completed_version >= 0",
                        name="ck_registry_sync_versions"),
        CheckConstraint("attempts >= 0", name="ck_registry_sync_attempts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requested_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    completed_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    status: Mapped[str] = mapped_column(String(16), server_default="idle")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(80))
