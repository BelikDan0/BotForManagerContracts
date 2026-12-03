from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, Enum as SAEnum,
    ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base
from .enums import (
    AccountingDocumentStatus, AccountingDocumentType, BillingType,
    ContractStatus, Direction, DocType, ObligationStatus, PaymentRecordStatus,
    PaymentStatus, RegistryContractStatus, UserRole, WorkStatus,
)


def db_enum(enum_type: type, name: str) -> SAEnum:
    return SAEnum(
        enum_type, name=name, values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(255))
    role: Mapped[UserRole] = mapped_column(db_enum(UserRole, "user_role"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Brand(Base):
    __tablename__ = "brands"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    direction: Mapped[Direction | None] = mapped_column(db_enum(Direction, "brand_direction"))
    projects: Mapped[list[Project]] = relationship(back_populates="brand")


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("inn", name="uq_projects_inn"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id"), index=True)
    legal_entity_name: Mapped[str] = mapped_column(String(255))
    inn: Mapped[str] = mapped_column(String(12))
    kpp: Mapped[str | None] = mapped_column(String(9))
    ogrn: Mapped[str | None] = mapped_column(String(15))
    address: Mapped[str | None] = mapped_column(Text)
    bank_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    signer_name: Mapped[str | None] = mapped_column(String(255))
    signer_position: Mapped[str | None] = mapped_column(String(255))
    signer_basis: Mapped[str | None] = mapped_column(String(255))
    executor_name: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))
    assigned_sales_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    work_status: Mapped[WorkStatus] = mapped_column(
        db_enum(WorkStatus, "work_status"), default=WorkStatus.ACTIVE,
        server_default=WorkStatus.ACTIVE.value,
    )
    payment_status: Mapped[PaymentStatus] = mapped_column(
        db_enum(PaymentStatus, "payment_status"), default=PaymentStatus.WAITING,
        server_default=PaymentStatus.WAITING.value,
    )
    google_drive_folder_id: Mapped[str | None] = mapped_column(String(255))
    source_system: Mapped[str | None] = mapped_column(String(50))
    source_record_key: Mapped[str | None] = mapped_column(String(255), unique=True)

    brand: Mapped[Brand] = relationship(back_populates="projects")
    assigned_sales: Mapped[User | None] = relationship(foreign_keys=[assigned_sales_id])
    contracts: Mapped[list[Contract]] = relationship(back_populates="project")


class Contract(Base):
    __tablename__ = "contracts"
    __table_args__ = (
        UniqueConstraint("project_id", "contract_number", "version", name="uq_contract_version"),
        CheckConstraint("version > 0", name="ck_contract_version_positive"),
        CheckConstraint("total_amount >= 0", name="ck_contract_total_nonnegative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    contract_number: Mapped[str] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    doc_type: Mapped[DocType] = mapped_column(db_enum(DocType, "doc_type"))
    status: Mapped[ContractStatus] = mapped_column(
        db_enum(ContractStatus, "contract_status"), default=ContractStatus.DRAFT,
        server_default=ContractStatus.DRAFT.value,
    )
    template_name: Mapped[str | None] = mapped_column(String(255))
    subject: Mapped[str | None] = mapped_column(Text)
    terms_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RUB", server_default="RUB")
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    effective_date: Mapped[date | None] = mapped_column(Date)
    file_docx_path: Mapped[str | None] = mapped_column(Text)
    file_pdf_path: Mapped[str | None] = mapped_column(Text)
    drive_file_id: Mapped[str | None] = mapped_column(String(255))
    signed_submission_id: Mapped[int | None] = mapped_column(ForeignKey("signed_submissions.id", use_alter=True, name="fk_contract_signed_submission"))
    signed_date: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    agreement_date: Mapped[date | None] = mapped_column(Date)
    last_payment_date: Mapped[date | None] = mapped_column(Date)
    registry_status: Mapped[RegistryContractStatus] = mapped_column(
        db_enum(RegistryContractStatus, "registry_contract_status"),
        default=RegistryContractStatus.ACTIVE,
        server_default=RegistryContractStatus.ACTIVE.value,
    )
    asana_url: Mapped[str | None] = mapped_column(Text)
    work_group_url: Mapped[str | None] = mapped_column(Text)
    source_system: Mapped[str | None] = mapped_column(String(50))
    source_record_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    executor_legal_entity_id: Mapped[int | None] = mapped_column(
        ForeignKey("agency_legal_entities.id"), index=True
    )

    project: Mapped[Project] = relationship(back_populates="contracts")
    creator: Mapped[User] = relationship(foreign_keys=[created_by])
    obligations: Mapped[list[Obligation]] = relationship(back_populates="contract")
    services: Mapped[list[ContractService]] = relationship(back_populates="contract")
    accounting_documents: Mapped[list[AccountingDocument]] = relationship(back_populates="contract")
    executor_legal_entity: Mapped[AgencyLegalEntity | None] = relationship()


class AgencyLegalEntity(Base):
    __tablename__ = "agency_legal_entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    inn: Mapped[str] = mapped_column(String(12), unique=True)
    kpp: Mapped[str | None] = mapped_column(String(9))
    ogrn: Mapped[str | None] = mapped_column(String(15))
    address: Mapped[str | None] = mapped_column(Text)
    bank_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    signer_name: Mapped[str] = mapped_column(String(255))
    signer_position: Mapped[str | None] = mapped_column(String(255))
    signer_basis: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))


class ServiceOffering(Base):
    __tablename__ = "service_offerings"
    __table_args__ = (UniqueConstraint("direction", "name", name="uq_service_offering_direction_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    direction: Mapped[Direction] = mapped_column(db_enum(Direction, "brand_direction"))
    name: Mapped[str] = mapped_column(String(255))
    default_billing_type: Mapped[BillingType] = mapped_column(db_enum(BillingType, "billing_type"))
    contract_subject_template: Mapped[str | None] = mapped_column(Text)


class ContractService(Base):
    __tablename__ = "contract_services"
    __table_args__ = (
        UniqueConstraint("contract_id", "service_offering_id", name="uq_contract_service"),
        CheckConstraint("amount >= 0", name="ck_contract_service_amount_nonnegative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), index=True)
    service_offering_id: Mapped[int] = mapped_column(ForeignKey("service_offerings.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RUB", server_default="RUB")
    billing_type: Mapped[BillingType] = mapped_column(db_enum(BillingType, "billing_type"))
    account_manager_name: Mapped[str | None] = mapped_column(String(255))
    specialist_name: Mapped[str | None] = mapped_column(String(255))
    scope_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    responsible_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)

    contract: Mapped[Contract] = relationship(back_populates="services")
    offering: Mapped[ServiceOffering] = relationship()
    responsible_user: Mapped[User | None] = relationship()


class AccountingDocument(Base):
    __tablename__ = "accounting_documents"
    __table_args__ = (
        Index("uq_accounting_document_period", "contract_id", "document_type", "period_start", unique=True,
              postgresql_where=text("obligation_id IS NULL")),
        UniqueConstraint("obligation_id", "document_type", name="uq_accounting_document_obligation"),
        Index("uq_issued_invoice_number", "number", unique=True, postgresql_where=text("obligation_id IS NOT NULL")),
        CheckConstraint("amount >= 0", name="ck_accounting_document_amount_nonnegative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), index=True)
    document_type: Mapped[AccountingDocumentType] = mapped_column(
        db_enum(AccountingDocumentType, "accounting_document_type")
    )
    period_start: Mapped[date] = mapped_column(Date)
    number: Mapped[str | None] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    status: Mapped[AccountingDocumentStatus] = mapped_column(
        db_enum(AccountingDocumentStatus, "accounting_document_status"),
        default=AccountingDocumentStatus.PLANNED,
        server_default=AccountingDocumentStatus.PLANNED.value,
    )
    issued_at: Mapped[date | None] = mapped_column(Date)
    file_path: Mapped[str | None] = mapped_column(Text)
    drive_file_id: Mapped[str | None] = mapped_column(String(255))
    source_value: Mapped[str | None] = mapped_column(String(255))
    obligation_id: Mapped[int | None] = mapped_column(ForeignKey("obligations.id"))
    snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    file_docx_path: Mapped[str | None] = mapped_column(Text)
    file_docx_sha256: Mapped[str | None] = mapped_column(String(64))
    file_pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    contract: Mapped[Contract] = relationship(back_populates="accounting_documents")


class Obligation(Base):
    __tablename__ = "obligations"
    __table_args__ = (
        CheckConstraint("amount_due >= 0", name="ck_obligation_due_nonnegative"),
        CheckConstraint("amount_paid >= 0", name="ck_obligation_paid_nonnegative"),
        UniqueConstraint("contract_id", "source_key", name="uq_obligation_contract_source"),
        CheckConstraint("due_date IS NOT NULL OR due_event IS NOT NULL", name="ck_obligation_due_basis"),
        CheckConstraint("due_offset_days IS NULL OR due_offset_days >= 0", name="ck_obligation_due_offset"),
        CheckConstraint("due_day_type IS NULL OR due_day_type IN ('calendar', 'working', 'banking')", name="ck_obligation_day_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), index=True)
    reminder_cycle: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    stage_name: Mapped[str] = mapped_column(String(255))
    due_date: Mapped[date | None] = mapped_column(Date)
    source_key: Mapped[str | None] = mapped_column(String(100))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    due_event: Mapped[str | None] = mapped_column(String(40))
    due_offset_days: Mapped[int | None] = mapped_column(Integer)
    due_day_type: Mapped[str | None] = mapped_column(String(16))
    amount_due: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default=text("0"))
    currency: Mapped[str] = mapped_column(String(3), default="RUB", server_default="RUB")
    status: Mapped[ObligationStatus] = mapped_column(
        db_enum(ObligationStatus, "obligation_status"), default=ObligationStatus.PENDING,
        server_default=ObligationStatus.PENDING.value,
    )

    contract: Mapped[Contract] = relationship(back_populates="obligations")
    payments: Mapped[list[InvoiceAndPayment]] = relationship(back_populates="obligation")


class InvoiceAndPayment(Base):
    __tablename__ = "invoices_and_payments"
    __table_args__ = (CheckConstraint("amount >= 0", name="ck_payment_amount_nonnegative"),
                      CheckConstraint("ledger_version IN (0,1)", name="ck_payment_ledger_version"))

    ledger_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    obligation_id: Mapped[int | None] = mapped_column(ForeignKey("obligations.id"), index=True)
    invoice_number: Mapped[str | None] = mapped_column(String(100))
    bank_operation_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    payer_name: Mapped[str | None] = mapped_column(String(255))
    payer_inn: Mapped[str | None] = mapped_column(String(12))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RUB", server_default="RUB")
    payment_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[PaymentRecordStatus] = mapped_column(db_enum(PaymentRecordStatus, "payment_record_status"))
    distribution_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    obligation: Mapped[Obligation | None] = relationship(back_populates="payments")


class FileAccessPermission(Base):
    __tablename__ = "file_access_permissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id"), index=True)
    signed_submission_id: Mapped[int | None] = mapped_column(ForeignKey("signed_submissions.id"))
    is_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    granted_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(foreign_keys=[user_id])
    grantor: Mapped[User] = relationship(foreign_keys=[granted_by])
    contract: Mapped[Contract] = relationship()


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_target", "target_entity", "target_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    actor_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    target_entity: Mapped[str] = mapped_column(String(100))
    target_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str | None] = mapped_column(String(255))
    result: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User | None] = relationship()
