"""One reviewed closing case per contract service period."""
from datetime import date, datetime
from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint, Index, text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped,mapped_column
from .base import Base


class ClosingCase(Base):
    __tablename__='closing_cases'
    __table_args__=(UniqueConstraint('contract_id','scope_key',name='uq_closing_case_period'),
                   CheckConstraint('revision > 0',name='ck_closing_case_revision'))
    id: Mapped[int]=mapped_column(Integer,primary_key=True)
    contract_id: Mapped[int]=mapped_column(ForeignKey('contracts.id'),index=True)
    scope_key: Mapped[str]=mapped_column(String(40))
    revision: Mapped[int]=mapped_column(Integer,default=1)
    snapshot_json: Mapped[dict]=mapped_column(JSONB)
    created_by: Mapped[int]=mapped_column(ForeignKey('users.id'))
    document_id: Mapped[int|None]=mapped_column(ForeignKey('accounting_documents.id'),unique=True)
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now())


class ClosingSubmission(Base):
    """Immutable uploaded copy; an owner must explicitly accept its signatures."""
    __tablename__='closing_submissions'
    id: Mapped[int]=mapped_column(Integer,primary_key=True)
    document_id: Mapped[int]=mapped_column(ForeignKey('accounting_documents.id'),index=True)
    file_path: Mapped[str]=mapped_column(String(1024))
    file_sha256: Mapped[str]=mapped_column(String(64),unique=True)
    signed_date: Mapped[date]=mapped_column(Date())
    status: Mapped[str]=mapped_column(String(20),default='pending')
    comparison_json: Mapped[dict]=mapped_column(JSONB)
    uploaded_by: Mapped[int]=mapped_column(ForeignKey('users.id'))
    reviewed_by: Mapped[int|None]=mapped_column(ForeignKey('users.id'))
    reviewed_at: Mapped[datetime|None]=mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now())
    __table_args__=(CheckConstraint("status IN ('pending','accepted','rejected')",name='ck_closing_submission_status'),
        Index('uq_closing_submission_accepted','document_id',unique=True,postgresql_where=text("status = 'accepted'")))


class ContractCompletion(Base):
    __tablename__='contract_completions'
    contract_id: Mapped[int]=mapped_column(ForeignKey('contracts.id'),primary_key=True)
    evidence_json: Mapped[dict]=mapped_column(JSONB)
    closed_by: Mapped[int]=mapped_column(ForeignKey('users.id'))
    closed_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now())
