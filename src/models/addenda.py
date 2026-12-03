from datetime import date, datetime
from typing import Any
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class Addendum(Base):
    __tablename__ = 'addenda'
    __table_args__ = (
        UniqueConstraint('contract_id', 'sequence', name='uq_addendum_sequence'),
        UniqueConstraint('contract_id', 'request_key', name='uq_addendum_request'),
        CheckConstraint("status IN ('preview','draft','scheduled','applied','blocked','cancelled')", name='ck_addendum_status'),
        CheckConstraint('sequence > 0', name='ck_addendum_sequence'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey('contracts.id'), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    request_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default='preview', index=True)
    effective_date: Mapped[date] = mapped_column(Date)
    snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    baseline_signature: Mapped[str] = mapped_column(String(24))
    file_docx_path: Mapped[str | None] = mapped_column(Text)
    file_pdf_path: Mapped[str | None] = mapped_column(Text)
    file_docx_sha256: Mapped[str | None] = mapped_column(String(64))
    file_pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    signed_path: Mapped[str | None] = mapped_column(Text)
    signed_sha256: Mapped[str | None] = mapped_column(String(64))
    signed_date: Mapped[date | None] = mapped_column(Date)
    checks_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    approved_by: Mapped[int | None] = mapped_column(ForeignKey('users.id'))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
