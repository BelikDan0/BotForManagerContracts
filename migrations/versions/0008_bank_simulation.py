"""Durable notifications for simulated bank receipts."""
from alembic import op
import sqlalchemy as sa

revision = '0008_bank_simulation'
down_revision = '0007_document_workflow'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('payment_notifications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('payment_id', sa.Integer(), sa.ForeignKey('invoices_and_payments.id'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id')),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True)),
        sa.Column('error_code', sa.String(40)),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('payment_id', 'user_id', 'kind', name='uq_payment_notification'))
    op.create_index('ix_payment_notifications_payment_id', 'payment_notifications', ['payment_id'])


def downgrade():
    op.drop_table('payment_notifications')
