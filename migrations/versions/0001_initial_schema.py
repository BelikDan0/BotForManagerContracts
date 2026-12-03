"""Initial T02 database schema.

Revision ID: 0001_initial_schema
Revises:
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


ENUMS = [
    postgresql.ENUM("owner", "pm", "sales", "disabled", name="user_role"),
    postgresql.ENUM("Chilly Pepper", "Traffic Jet", "Resto Communication", name="brand_direction"),
    postgresql.ENUM("в работе", "завершен", "на паузе", name="work_status"),
    postgresql.ENUM("ок", "ожидает", "задолженность", name="payment_status"),
    postgresql.ENUM("contract", "addendum", name="doc_type"),
    postgresql.ENUM("draft", "signed", "superseded", name="contract_status"),
    postgresql.ENUM("pending", "partial", "paid", "overdue", name="obligation_status"),
    postgresql.ENUM("confirmed", "manual_review", "refunded", name="payment_record_status"),
]


def enum(name: str) -> postgresql.ENUM:
    values = next(e.enums for e in ENUMS if e.name == name)
    return postgresql.ENUM(*values, name=name, create_type=False)


def upgrade() -> None:
    for enum_type in ENUMS:
        enum_type.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.String(255), nullable=False),
        sa.Column("role", enum("user_role"), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_users_telegram_id", "users", ["telegram_id"], unique=True)

    op.create_table(
        "brands",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("direction", enum("brand_direction"), nullable=False),
    )

    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("brand_id", sa.Integer(), sa.ForeignKey("brands.id"), nullable=False),
        sa.Column("legal_entity_name", sa.String(255), nullable=False),
        sa.Column("inn", sa.String(12), nullable=False),
        sa.Column("kpp", sa.String(9)),
        sa.Column("ogrn", sa.String(15)),
        sa.Column("address", sa.Text()),
        sa.Column("bank_details", postgresql.JSONB()),
        sa.Column("signer_name", sa.String(255)),
        sa.Column("executor_name", sa.String(255)),
        sa.Column("assigned_sales_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("work_status", enum("work_status"), nullable=False, server_default="в работе"),
        sa.Column("payment_status", enum("payment_status"), nullable=False, server_default="ожидает"),
        sa.Column("google_drive_folder_id", sa.String(255)),
        sa.UniqueConstraint("inn", name="uq_projects_inn"),
    )
    op.create_index("ix_projects_brand_id", "projects", ["brand_id"])
    op.create_index("ix_projects_assigned_sales_id", "projects", ["assigned_sales_id"])

    op.create_table(
        "contracts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("contract_number", sa.String(100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("doc_type", enum("doc_type"), nullable=False),
        sa.Column("status", enum("contract_status"), nullable=False, server_default="draft"),
        sa.Column("template_name", sa.String(255)),
        sa.Column("subject", sa.Text()),
        sa.Column("total_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
        sa.Column("start_date", sa.Date()),
        sa.Column("end_date", sa.Date()),
        sa.Column("effective_date", sa.Date()),
        sa.Column("file_docx_path", sa.Text()),
        sa.Column("file_pdf_path", sa.Text()),
        sa.Column("drive_file_id", sa.String(255)),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.UniqueConstraint("project_id", "contract_number", "version", name="uq_contract_version"),
        sa.CheckConstraint("version > 0", name="ck_contract_version_positive"),
        sa.CheckConstraint("total_amount >= 0", name="ck_contract_total_nonnegative"),
    )
    op.create_index("ix_contracts_project_id", "contracts", ["project_id"])

    op.create_table(
        "obligations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("stage_name", sa.String(255), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("amount_due", sa.Numeric(18, 2), nullable=False),
        sa.Column("amount_paid", sa.Numeric(18, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
        sa.Column("status", enum("obligation_status"), nullable=False, server_default="pending"),
        sa.CheckConstraint("amount_due >= 0", name="ck_obligation_due_nonnegative"),
        sa.CheckConstraint("amount_paid >= 0", name="ck_obligation_paid_nonnegative"),
    )
    op.create_index("ix_obligations_contract_id", "obligations", ["contract_id"])

    op.create_table(
        "invoices_and_payments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("obligation_id", sa.Integer(), sa.ForeignKey("obligations.id")),
        sa.Column("invoice_number", sa.String(100)),
        sa.Column("bank_operation_id", sa.String(255), unique=True),
        sa.Column("payer_name", sa.String(255)),
        sa.Column("payer_inn", sa.String(12)),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
        sa.Column("payment_date", sa.Date()),
        sa.Column("status", enum("payment_record_status"), nullable=False),
        sa.Column("distribution_json", postgresql.JSONB()),
        sa.CheckConstraint("amount >= 0", name="ck_payment_amount_nonnegative"),
    )
    op.create_index("ix_invoices_and_payments_obligation_id", "invoices_and_payments", ["obligation_id"])

    op.create_table(
        "file_access_permissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("is_used", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("granted_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_file_access_permissions_user_id", "file_access_permissions", ["user_id"])
    op.create_index("ix_file_access_permissions_contract_id", "file_access_permissions", ["contract_id"])

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("actor_telegram_id", sa.BigInteger()),
        sa.Column("target_entity", sa.String(100), nullable=False),
        sa.Column("target_id", sa.BigInteger()),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("reason", sa.String(255)),
        sa.Column("result", sa.String(50), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_audit_logs_user_id", "audit_logs", ["user_id"])
    op.create_index("ix_audit_logs_target", "audit_logs", ["target_entity", "target_id"])


def downgrade() -> None:
    for table in (
        "audit_logs", "file_access_permissions", "invoices_and_payments", "obligations",
        "contracts", "projects", "brands", "users",
    ):
        op.drop_table(table)
    for enum_type in reversed(ENUMS):
        enum_type.drop(op.get_bind(), checkfirst=True)
