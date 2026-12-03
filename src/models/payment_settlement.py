from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class PaymentDecision(Base):
    __tablename__ = 'payment_decisions'
    __table_args__ = (CheckConstraint("kind IN ('allocation','refund')",name='ck_payment_decision_kind'),
                     CheckConstraint("status IN ('preview','applied')",name='ck_payment_decision_status'))
    id: Mapped[int] = mapped_column(Integer,primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey('invoices_and_payments.id'),index=True)
    request_key: Mapped[str] = mapped_column(String(32),unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20),default='preview')
    snapshot_json: Mapped[dict] = mapped_column(JSONB)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    approved_by: Mapped[int | None] = mapped_column(ForeignKey('users.id'))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),server_default=func.now())


class PaymentAllocation(Base):
    __tablename__ = 'payment_allocations'
    __table_args__ = (CheckConstraint('amount > 0',name='ck_payment_allocation_positive'),)
    id: Mapped[int] = mapped_column(Integer,primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey('invoices_and_payments.id'),index=True)
    obligation_id: Mapped[int] = mapped_column(ForeignKey('obligations.id'),index=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey('accounting_documents.id'),index=True)
    decision_id: Mapped[int | None] = mapped_column(ForeignKey('payment_decisions.id'))
    amount: Mapped[Decimal] = mapped_column(Numeric(18,2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),server_default=func.now())


class PaymentRefund(Base):
    __tablename__ = 'payment_refunds'
    __table_args__ = (CheckConstraint('amount > 0 AND excess_amount >= 0 AND excess_amount <= amount',name='ck_payment_refund_amount'),)
    id: Mapped[int] = mapped_column(Integer,primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey('invoices_and_payments.id'),index=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey('payment_decisions.id'),unique=True)
    operation_id: Mapped[str] = mapped_column(String(180),unique=True)
    refund_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(18,2))
    excess_amount: Mapped[Decimal] = mapped_column(Numeric(18,2))
    reason: Mapped[str] = mapped_column(Text)
    approved_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),server_default=func.now())


class PaymentRefundLine(Base):
    __tablename__ = 'payment_refund_lines'
    __table_args__ = (UniqueConstraint('refund_id','allocation_id',name='uq_refund_allocation'),
                     CheckConstraint('amount > 0',name='ck_refund_line_positive'))
    id: Mapped[int] = mapped_column(Integer,primary_key=True)
    refund_id: Mapped[int] = mapped_column(ForeignKey('payment_refunds.id'),index=True)
    allocation_id: Mapped[int] = mapped_column(ForeignKey('payment_allocations.id'),index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18,2))
