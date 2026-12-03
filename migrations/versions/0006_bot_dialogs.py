"""Durable private dialogs and resumable contract questionnaires.

Revision ID: 0006_bot_dialogs
Revises: 0005_staff_overview_sync
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0006_bot_dialogs"
down_revision = "0005_staff_overview_sync"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bot_dialogs",
        sa.Column("key", sa.String(512), primary_key=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False, unique=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_role", sa.String(20), nullable=False),
        sa.Column("state", sa.String(128)),
        sa.Column("data", postgresql.JSONB(), nullable=False),
        sa.Column("saved_state", sa.String(128)),
        sa.Column("saved_data", postgresql.JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_bot_dialogs_telegram_id", "bot_dialogs", ["telegram_id"])


def downgrade():
    op.drop_index("ix_bot_dialogs_telegram_id", table_name="bot_dialogs")
    op.drop_table("bot_dialogs")
