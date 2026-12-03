"""Persistent, dated and recipient-scoped reminder outbox."""
from alembic import op
import sqlalchemy as sa
revision = '0013_reminders'
down_revision = '0012_contract_completion'
branch_labels = depends_on = None


def upgrade():
    op.create_table('reminder_deliveries',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('obligation_id', sa.Integer(), sa.ForeignKey('obligations.id'), nullable=False),
        sa.Column('due_date', sa.Date(), nullable=False),
        sa.Column('stage', sa.String(20), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True)),
        sa.Column('sent_at', sa.DateTime(timezone=True)),
        sa.Column('error_code', sa.String(50)),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('obligation_id', 'due_date', 'stage', 'user_id', name='uq_reminder_delivery'),
        sa.CheckConstraint("stage IN ('before','due','debt','late','invoice','invoice_missing')", name='ck_reminder_stage'),
        sa.CheckConstraint("status IN ('pending','sent','cancelled','failed')", name='ck_reminder_status'))
    op.create_index('ix_reminder_deliveries_obligation_id', 'reminder_deliveries', ['obligation_id'])
    op.create_index('ix_reminder_deliveries_status', 'reminder_deliveries', ['status'])


def downgrade():
    op.drop_table('reminder_deliveries')
