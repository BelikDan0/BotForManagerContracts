"""Document approvals, signed originals, one-time grants and Drive outbox.

Revision ID: 0007_document_workflow
Revises: 0006_bot_dialogs
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007_document_workflow"
down_revision = "0006_bot_dialogs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("document_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_key", sa.String(150), nullable=False, unique=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id")),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("review_comment", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('create', 'access')", name="ck_document_request_kind"),
        sa.CheckConstraint("status IN ('pending', 'returned', 'approved')", name="ck_document_request_status"),
        sa.CheckConstraint("revision > 0", name="ck_document_request_revision"),
    )
    op.create_index("ix_document_requests_created_by", "document_requests", ["created_by"])
    op.create_index("ix_document_requests_status", "document_requests", ["status"])
    op.create_table("document_request_revisions",
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("document_requests.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("review_comment", sa.Text()),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
    )
    op.create_table("signed_submissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("upload_key", sa.String(64), nullable=False, unique=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("contract_version", sa.Integer(), nullable=False),
        sa.Column("signed_date", sa.Date(), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("reference_sha256", sa.String(64), nullable=False),
        sa.Column("checks", JSONB(), nullable=False),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("review_comment", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('pending', 'accepted', 'rejected')", name="ck_signed_submission_status"),
    )
    op.create_index("ix_signed_submissions_contract_id", "signed_submissions", ["contract_id"])
    op.create_index("ix_signed_submissions_status", "signed_submissions", ["status"])
    op.add_column("contracts", sa.Column("signed_submission_id", sa.Integer()))
    op.add_column("contracts", sa.Column("signed_date", sa.Date()))
    op.create_foreign_key("fk_contract_signed_submission", "contracts", "signed_submissions", ["signed_submission_id"], ["id"])
    op.add_column("file_access_permissions", sa.Column("signed_submission_id", sa.Integer(), sa.ForeignKey("signed_submissions.id")))
    op.create_table("document_archive_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_key", sa.String(150), nullable=False, unique=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("drive_file_id", sa.String(255)),
        sa.Column("reserved_file_id", sa.String(255)),
        sa.Column("error_code", sa.String(50)),
        sa.CheckConstraint("status IN ('pending', 'running', 'retry', 'synced', 'failed')", name="ck_document_archive_status"),
    )
    op.create_index("ix_document_archive_jobs_contract_id", "document_archive_jobs", ["contract_id"])
    op.create_index("ix_document_archive_jobs_status", "document_archive_jobs", ["status"])


def downgrade():
    op.drop_table("document_archive_jobs")
    op.drop_column("file_access_permissions", "signed_submission_id")
    op.drop_constraint("fk_contract_signed_submission", "contracts", type_="foreignkey")
    op.drop_column("contracts", "signed_date")
    op.drop_column("contracts", "signed_submission_id")
    op.drop_table("signed_submissions")
    op.drop_table("document_request_revisions")
    op.drop_table("document_requests")
