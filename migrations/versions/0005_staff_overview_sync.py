"""Refresh exported assignments when staff are renamed, blocked or change role.

Revision ID: 0005_staff_overview_sync
Revises: 0004_contract_finance
"""
from alembic import op

revision = "0005_staff_overview_sync"
down_revision = "0004_contract_finance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TRIGGER google_registry_dirty
        AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON users
        FOR EACH STATEMENT EXECUTE FUNCTION mark_google_registry_dirty()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER google_registry_dirty ON users")
