"""Independent test bank ledger, polling state and Telegram delivery queue."""
from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class PaymentNotification(Base):
    __tablename__ = 'payment_notifications'
    __table_args__ = (UniqueConstraint('payment_id', 'user_id', 'kind', name='uq_payment_notification'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey('invoices_and_payments.id'), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    project_id: Mapped[int | None] = mapped_column(ForeignKey('projects.id'))
    kind: Mapped[str] = mapped_column(String(100))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default='pending')
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DemoBankAccount(Base):
    __tablename__ = 'demo_bank_accounts'
    __table_args__ = (CheckConstraint('id = 1', name='ck_demo_bank_account_singleton'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_number: Mapped[str] = mapped_column(String(40), unique=True)
    currency: Mapped[str] = mapped_column(String(3))
    is_online: Mapped[bool] = mapped_column(Boolean)
    auto_poll: Mapped[bool] = mapped_column(Boolean)


class DemoBankOperation(Base):
    """Bank-side ledger; posting here never touches contract accounting."""
    __tablename__ = 'demo_bank_operations'
    __table_args__ = (CheckConstraint('amount > 0', name='ck_demo_bank_operation_positive'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey('demo_bank_accounts.id'))
    operation_id: Mapped[str] = mapped_column(String(180), unique=True)
    payer_name: Mapped[str] = mapped_column(String(255))
    payer_inn: Mapped[str] = mapped_column(String(12))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    payment_date: Mapped[date] = mapped_column(Date)
    purpose: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BankPollState(Base):
    __tablename__ = 'bank_poll_state'
    __table_args__ = (CheckConstraint('id = 1', name='ck_bank_poll_singleton'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cursor: Mapped[str] = mapped_column(String(180))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_balance: Mapped[Decimal | None] = mapped_column(Numeric(22, 2))
    error_code: Mapped[str | None] = mapped_column(String(40))
    attempts: Mapped[int] = mapped_column(Integer)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
