from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class StatementImport(Base):
    __tablename__='statement_imports'
    __table_args__=(UniqueConstraint('file_sha256','account',name='uq_statement_file_account'),
        CheckConstraint("status IN ('preview','applied')",name='ck_statement_import_status'))
    id: Mapped[int]=mapped_column(Integer,primary_key=True)
    file_sha256: Mapped[str]=mapped_column(String(64))
    format: Mapped[str]=mapped_column(String(10))
    account: Mapped[str]=mapped_column(String(20))
    agency_id: Mapped[int]=mapped_column(ForeignKey('agency_legal_entities.id'))
    period_start: Mapped[date]=mapped_column(Date)
    period_end: Mapped[date]=mapped_column(Date)
    snapshot_json: Mapped[dict]=mapped_column(JSONB)
    result_json: Mapped[dict | None]=mapped_column(JSONB)
    status: Mapped[str]=mapped_column(String(20),default='preview')
    created_by: Mapped[int]=mapped_column(ForeignKey('users.id'))
    approved_by: Mapped[int | None]=mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now())
    applied_at: Mapped[datetime | None]=mapped_column(DateTime(timezone=True))


class StatementOperation(Base):
    __tablename__='statement_operations'
    __table_args__=(UniqueConstraint('account','native_id',name='uq_statement_native_account'),
        CheckConstraint("direction IN ('credit','debit')",name='ck_statement_operation_direction'),
        CheckConstraint("status IN ('credit_imported','debit_review','internal','ignored','refund_linked')",name='ck_statement_operation_status'),
        CheckConstraint('amount > 0',name='ck_statement_operation_positive'))
    id: Mapped[int]=mapped_column(Integer,primary_key=True)
    import_id: Mapped[int]=mapped_column(ForeignKey('statement_imports.id'),index=True)
    operation_id: Mapped[str]=mapped_column(String(80),unique=True)
    fingerprint: Mapped[str]=mapped_column(String(64))
    account: Mapped[str]=mapped_column(String(20),index=True)
    native_id: Mapped[str | None]=mapped_column(String(180))
    direction: Mapped[str]=mapped_column(String(10))
    amount: Mapped[Decimal]=mapped_column(Numeric(18,2))
    booking_date: Mapped[date]=mapped_column(Date)
    snapshot_json: Mapped[dict]=mapped_column(JSONB)
    status: Mapped[str]=mapped_column(String(25))
    payment_id: Mapped[int | None]=mapped_column(ForeignKey('invoices_and_payments.id'),unique=True)
    refund_id: Mapped[int | None]=mapped_column(ForeignKey('payment_refunds.id'),unique=True)
    possible_refund_id: Mapped[int | None]=mapped_column(ForeignKey('payment_refunds.id'))
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now())
