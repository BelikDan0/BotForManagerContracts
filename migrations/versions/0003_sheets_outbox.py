"""Transactional Sheets outbox and dirty-generation triggers.

Revision ID: 0003_sheets_outbox
Revises: 0002_registry_sync
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_sheets_outbox"
down_revision = "0002_registry_sync"
branch_labels = None
depends_on = None

SOURCE_TABLES = (
    "projects", "contracts", "contract_services", "service_offerings", "brands",
    "obligations", "accounting_documents", "invoices_and_payments",
)


def upgrade() -> None:
    op.create_table(
        "registry_sync_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("requested_version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("completed_version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="idle"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(80)),
        sa.CheckConstraint("id = 1", name="ck_registry_sync_singleton"),
        sa.CheckConstraint("requested_version >= completed_version AND completed_version >= 0",
                           name="ck_registry_sync_versions"),
        sa.CheckConstraint("attempts >= 0", name="ck_registry_sync_attempts"),
    )
    # Existing data is exported only after an explicit owner rebuild or a change.
    op.execute("INSERT INTO registry_sync_state (id) VALUES (1)")
    # DDL must bypass TextClause bind parsing: ':version=' is a literal in
    # the function body, not a SQLAlchemy named parameter.
    op.execute(sa.DDL("""
        CREATE FUNCTION mark_google_registry_dirty() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE generation bigint;
        BEGIN
            UPDATE registry_sync_state
            SET requested_version = requested_version + 1,
                status = CASE WHEN status = 'running' THEN 'running' ELSE 'pending' END,
                attempts = CASE WHEN status = 'running' THEN attempts ELSE 0 END,
                next_attempt_at = NULL,
                last_error_code = NULL
            WHERE id = 1 RETURNING requested_version INTO generation;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Registry outbox singleton is missing';
            END IF;
            INSERT INTO audit_logs (target_entity, target_id, action, reason, result)
            VALUES ('google_registry', 1, 'registry_dirty',
                    TG_TABLE_NAME || ':version=' || generation::text, 'queued');
            RETURN NULL;
        END;
        $$
    """))
    for table in SOURCE_TABLES:
        op.execute(f"""CREATE TRIGGER google_registry_dirty
            AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION mark_google_registry_dirty()""")


def downgrade() -> None:
    for table in reversed(SOURCE_TABLES):
        op.execute(f"DROP TRIGGER google_registry_dirty ON {table}")
    op.execute("DROP FUNCTION mark_google_registry_dirty()")
    op.drop_table("registry_sync_state")
