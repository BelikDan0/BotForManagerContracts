"""Support registry synchronization and document preparation.

Revision ID: 0002_registry_sync
Revises: 0001_initial_schema
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_registry_sync"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    billing_type = postgresql.ENUM("monthly", "one_time", name="billing_type")
    registry_status = postgresql.ENUM("active", "paused", "archived", name="registry_contract_status")
    document_type = postgresql.ENUM("invoice", "act", "upd", name="accounting_document_type")
    document_status = postgresql.ENUM(
        "planned", "prepared", "issued", "signed", "cancelled",
        name="accounting_document_status",
    )
    for enum_type in (billing_type, registry_status, document_type, document_status):
        enum_type.create(op.get_bind(), checkfirst=True)

    billing_type_column = postgresql.ENUM(name="billing_type", create_type=False)
    registry_status_column = postgresql.ENUM(name="registry_contract_status", create_type=False)
    document_type_column = postgresql.ENUM(name="accounting_document_type", create_type=False)
    document_status_column = postgresql.ENUM(name="accounting_document_status", create_type=False)

    op.alter_column("brands", "direction", existing_type=postgresql.ENUM(name="brand_direction"), nullable=True)

    op.add_column("projects", sa.Column("signer_position", sa.String(255)))
    op.add_column("projects", sa.Column("signer_basis", sa.String(255)))
    op.add_column("projects", sa.Column("phone", sa.String(100)))
    op.add_column("projects", sa.Column("email", sa.String(255)))
    op.add_column("projects", sa.Column("source_system", sa.String(50)))
    op.add_column("projects", sa.Column("source_record_key", sa.String(255)))
    op.create_unique_constraint("uq_projects_source_record_key", "projects", ["source_record_key"])

    op.create_table(
        "agency_legal_entities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False, unique=True),
        sa.Column("inn", sa.String(12), nullable=False, unique=True),
        sa.Column("kpp", sa.String(9)),
        sa.Column("ogrn", sa.String(15)),
        sa.Column("address", sa.Text()),
        sa.Column("bank_details", postgresql.JSONB()),
        sa.Column("signer_name", sa.String(255), nullable=False),
        sa.Column("signer_position", sa.String(255)),
        sa.Column("signer_basis", sa.String(255)),
        sa.Column("phone", sa.String(100)),
        sa.Column("email", sa.String(255)),
    )

    op.add_column("contracts", sa.Column("agreement_date", sa.Date()))
    op.add_column("contracts", sa.Column("last_payment_date", sa.Date()))
    op.add_column("contracts", sa.Column("terms_json", postgresql.JSONB()))
    op.add_column(
        "contracts",
        sa.Column("registry_status", registry_status_column, nullable=False, server_default="active"),
    )
    op.add_column("contracts", sa.Column("asana_url", sa.Text()))
    op.add_column("contracts", sa.Column("work_group_url", sa.Text()))
    op.add_column("contracts", sa.Column("source_system", sa.String(50)))
    op.add_column("contracts", sa.Column("source_record_key", sa.String(255)))
    op.add_column(
        "contracts",
        sa.Column("executor_legal_entity_id", sa.Integer(), sa.ForeignKey("agency_legal_entities.id")),
    )
    op.create_unique_constraint("uq_contracts_source_record_key", "contracts", ["source_record_key"])
    op.create_index("ix_contracts_executor_legal_entity_id", "contracts", ["executor_legal_entity_id"])

    op.create_table(
        "service_offerings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("direction", postgresql.ENUM(name="brand_direction", create_type=False), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("default_billing_type", billing_type_column, nullable=False),
        sa.Column("contract_subject_template", sa.Text()),
        sa.UniqueConstraint("direction", "name", name="uq_service_offering_direction_name"),
    )
    op.create_table(
        "contract_services",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("service_offering_id", sa.Integer(), sa.ForeignKey("service_offerings.id"), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
        sa.Column("billing_type", billing_type_column, nullable=False),
        sa.Column("account_manager_name", sa.String(255)),
        sa.Column("specialist_name", sa.String(255)),
        sa.Column("scope_json", postgresql.JSONB()),
        sa.Column("responsible_user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.UniqueConstraint("contract_id", "service_offering_id", name="uq_contract_service"),
        sa.CheckConstraint("amount >= 0", name="ck_contract_service_amount_nonnegative"),
    )
    op.create_index("ix_contract_services_contract_id", "contract_services", ["contract_id"])
    op.create_index("ix_contract_services_service_offering_id", "contract_services", ["service_offering_id"])
    op.create_index("ix_contract_services_responsible_user_id", "contract_services", ["responsible_user_id"])

    op.create_table(
        "accounting_documents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("document_type", document_type_column, nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("number", sa.String(100)),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", document_status_column, nullable=False, server_default="planned"),
        sa.Column("issued_at", sa.Date()),
        sa.Column("file_path", sa.Text()),
        sa.Column("drive_file_id", sa.String(255)),
        sa.Column("source_value", sa.String(255)),
        sa.UniqueConstraint("contract_id", "document_type", "period_start", name="uq_accounting_document_period"),
        sa.CheckConstraint("amount >= 0", name="ck_accounting_document_amount_nonnegative"),
    )
    op.create_index("ix_accounting_documents_contract_id", "accounting_documents", ["contract_id"])


def downgrade() -> None:
    op.drop_table("accounting_documents")
    op.drop_table("contract_services")
    op.drop_table("service_offerings")
    op.drop_constraint("uq_contracts_source_record_key", "contracts", type_="unique")
    op.drop_index("ix_contracts_executor_legal_entity_id", table_name="contracts")
    for column in (
        "executor_legal_entity_id", "source_record_key", "source_system", "work_group_url",
        "asana_url", "registry_status", "terms_json", "last_payment_date", "agreement_date",
    ):
        op.drop_column("contracts", column)
    op.drop_table("agency_legal_entities")
    op.drop_constraint("uq_projects_source_record_key", "projects", type_="unique")
    for column in ("source_record_key", "source_system", "email", "phone", "signer_basis", "signer_position"):
        op.drop_column("projects", column)
    # Keep the legacy column nullable: imported client brands may span directions,
    # so a downgrade cannot reconstruct a truthful single direction value.
    for name in (
        "accounting_document_status", "accounting_document_type",
        "registry_contract_status", "billing_type",
    ):
        postgresql.ENUM(name=name).drop(op.get_bind(), checkfirst=True)
