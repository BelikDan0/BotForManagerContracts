"""Reviewed, idempotent closing documents for a confirmed service period."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='0011_closing_documents'
down_revision='0010_invoices'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('closing_cases',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('contract_id',sa.Integer(),sa.ForeignKey('contracts.id'),nullable=False),
        sa.Column('scope_key',sa.String(40),nullable=False),
        sa.Column('revision',sa.Integer(),nullable=False),
        sa.Column('snapshot_json',JSONB(),nullable=False),
        sa.Column('created_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('document_id',sa.Integer(),sa.ForeignKey('accounting_documents.id'),unique=True),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.UniqueConstraint('contract_id','scope_key',name='uq_closing_case_period'),
        sa.CheckConstraint('revision > 0',name='ck_closing_case_revision'))
    op.create_index('ix_closing_cases_contract_id','closing_cases',['contract_id'])


def downgrade():
    op.drop_table('closing_cases')
