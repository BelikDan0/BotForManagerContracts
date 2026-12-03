from datetime import date, datetime
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class ReminderDelivery(Base):
    __tablename__ = 'reminder_deliveries'
    __table_args__ = (
        UniqueConstraint('obligation_id', 'due_date', 'stage', 'user_id', 'cycle', name='uq_reminder_delivery'),
        CheckConstraint("stage IN ('before','due','debt','late','invoice','invoice_missing')", name='ck_reminder_stage'),
        CheckConstraint("status IN ('pending','sent','cancelled','failed')", name='ck_reminder_status'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    obligation_id: Mapped[int] = mapped_column(ForeignKey('obligations.id'), index=True)
    due_date: Mapped[date] = mapped_column(Date)
    stage: Mapped[str] = mapped_column(String(20))
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    status: Mapped[str] = mapped_column(String(20), default='pending', index=True)
    cycle: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
