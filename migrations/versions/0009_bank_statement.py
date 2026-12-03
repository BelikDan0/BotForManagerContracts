"""Independent demo bank ledger and persistent statement polling cursor."""
from alembic import op
import sqlalchemy as sa

revision = '0009_bank_statement'
down_revision = '0008_bank_simulation'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('demo_bank_accounts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('account_number', sa.String(40), nullable=False, unique=True),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('is_online', sa.Boolean(), nullable=False),
        sa.Column('auto_poll', sa.Boolean(), nullable=False),
        sa.CheckConstraint('id = 1', name='ck_demo_bank_account_singleton'))
    op.create_table('demo_bank_operations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('demo_bank_accounts.id'), nullable=False),
        sa.Column('operation_id', sa.String(180), nullable=False, unique=True),
        sa.Column('payer_name', sa.String(255), nullable=False),
        sa.Column('payer_inn', sa.String(12), nullable=False),
        sa.Column('amount', sa.Numeric(18, 2), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('payment_date', sa.Date(), nullable=False),
        sa.Column('purpose', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint('amount > 0', name='ck_demo_bank_operation_positive'))
    op.create_table('bank_poll_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('cursor', sa.String(180), nullable=False),
        sa.Column('last_attempt_at', sa.DateTime(timezone=True)),
        sa.Column('last_success_at', sa.DateTime(timezone=True)),
        sa.Column('last_balance', sa.Numeric(22, 2)),
        sa.Column('error_code', sa.String(40)),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint('id = 1', name='ck_bank_poll_singleton'))
    op.execute("INSERT INTO demo_bank_accounts VALUES (1, 'DEMO-ACCOUNT-001', 'RUB', true, true)")
    op.execute("INSERT INTO bank_poll_state (id, cursor, attempts) VALUES (1, '0', 0)")


def downgrade():
    op.drop_table('bank_poll_state')
    op.drop_table('demo_bank_operations')
    op.drop_table('demo_bank_accounts')
