from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Identity, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class BotDialog(Base):
    __tablename__ = "bot_dialogs"

    key: Mapped[str] = mapped_column(String(512), primary_key=True)
    id: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    actor_role: Mapped[str] = mapped_column(String(20))
    state: Mapped[str | None] = mapped_column(String(128))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    saved_state: Mapped[str | None] = mapped_column(String(128))
    saved_data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
