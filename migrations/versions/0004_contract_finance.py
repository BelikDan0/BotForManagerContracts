"""Stable payment plan keys and event-based deadlines without invented dates.

Revision ID: 0004_contract_finance
Revises: 0003_sheets_outbox
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_contract_finance"
down_revision = "0003_sheets_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name, type_ in (
        ("source_key", sa.String(100)), ("period_start", sa.Date()), ("period_end", sa.Date()),
        ("due_event", sa.String(40)), ("due_offset_days", sa.Integer()), ("due_day_type", sa.String(16)),
    ):
        op.add_column("obligations", sa.Column(name, type_, nullable=True))
    op.alter_column("obligations", "due_date", existing_type=sa.Date(), nullable=True)
    op.create_unique_constraint("uq_obligation_contract_source", "obligations", ["contract_id", "source_key"])
    op.create_check_constraint("ck_obligation_due_basis", "obligations", "due_date IS NOT NULL OR due_event IS NOT NULL")
    op.create_check_constraint("ck_obligation_due_offset", "obligations", "due_offset_days IS NULL OR due_offset_days >= 0")
    op.create_check_constraint("ck_obligation_day_type", "obligations", "due_day_type IS NULL OR due_day_type IN ('calendar', 'working', 'banking')")


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM obligations WHERE due_date IS NULL")):
        raise RuntimeError("Нельзя откатить миграцию: есть обязательства, ожидающие даты события.")
    for name in ("ck_obligation_day_type", "ck_obligation_due_offset", "ck_obligation_due_basis"):
        op.drop_constraint(name, "obligations", type_="check")
    op.drop_constraint("uq_obligation_contract_source", "obligations", type_="unique")
    op.alter_column("obligations", "due_date", existing_type=sa.Date(), nullable=False)
    for name in ("due_day_type", "due_offset_days", "due_event", "period_end", "period_start", "source_key"):
        op.drop_column("obligations", name)
