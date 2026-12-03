"""Explicit invoice allocations, owner-attested refunds and reminder cycles."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = '0015_payment_settlement'
down_revision = '0014_addenda'
branch_labels = depends_on = None


def upgrade():
    op.add_column('invoices_and_payments',sa.Column('ledger_version',sa.Integer(),nullable=False,server_default='0'))
    op.create_check_constraint('ck_payment_ledger_version','invoices_and_payments','ledger_version IN (0,1)')
    op.add_column('obligations',sa.Column('reminder_cycle',sa.Integer(),nullable=False,server_default='0'))
    op.add_column('reminder_deliveries',sa.Column('cycle',sa.Integer(),nullable=False,server_default='0'))
    op.drop_constraint('uq_reminder_delivery','reminder_deliveries',type_='unique')
    op.create_unique_constraint('uq_reminder_delivery','reminder_deliveries',['obligation_id','due_date','stage','user_id','cycle'])
    op.alter_column('payment_notifications','kind',type_=sa.String(100),existing_type=sa.String(20),existing_nullable=False)
    op.create_table('payment_decisions',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('payment_id',sa.Integer(),sa.ForeignKey('invoices_and_payments.id'),nullable=False),
        sa.Column('request_key',sa.String(32),unique=True,nullable=False),
        sa.Column('kind',sa.String(20),nullable=False),
        sa.Column('status',sa.String(20),nullable=False),
        sa.Column('snapshot_json',JSONB(),nullable=False),
        sa.Column('created_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('approved_by',sa.Integer(),sa.ForeignKey('users.id')),
        sa.Column('approved_at',sa.DateTime(timezone=True)),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.CheckConstraint("kind IN ('allocation','refund')",name='ck_payment_decision_kind'),
        sa.CheckConstraint("status IN ('preview','applied')",name='ck_payment_decision_status'))
    op.create_index('ix_payment_decisions_payment_id','payment_decisions',['payment_id'])
    op.create_table('payment_allocations',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('payment_id',sa.Integer(),sa.ForeignKey('invoices_and_payments.id'),nullable=False),
        sa.Column('obligation_id',sa.Integer(),sa.ForeignKey('obligations.id'),nullable=False),
        sa.Column('invoice_id',sa.Integer(),sa.ForeignKey('accounting_documents.id')),
        sa.Column('decision_id',sa.Integer(),sa.ForeignKey('payment_decisions.id')),
        sa.Column('amount',sa.Numeric(18,2),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.CheckConstraint('amount > 0',name='ck_payment_allocation_positive'))
    for field in ('payment_id','obligation_id','invoice_id'):
        op.create_index('ix_payment_allocations_'+field,'payment_allocations',[field])
    op.create_table('payment_refunds',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('payment_id',sa.Integer(),sa.ForeignKey('invoices_and_payments.id'),nullable=False),
        sa.Column('decision_id',sa.Integer(),sa.ForeignKey('payment_decisions.id'),unique=True,nullable=False),
        sa.Column('operation_id',sa.String(180),unique=True,nullable=False),
        sa.Column('refund_date',sa.Date(),nullable=False),
        sa.Column('amount',sa.Numeric(18,2),nullable=False),
        sa.Column('excess_amount',sa.Numeric(18,2),nullable=False),
        sa.Column('reason',sa.Text(),nullable=False),
        sa.Column('approved_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.CheckConstraint('amount > 0 AND excess_amount >= 0 AND excess_amount <= amount',name='ck_payment_refund_amount'))
    op.create_index('ix_payment_refunds_payment_id','payment_refunds',['payment_id'])
    op.create_table('payment_refund_lines',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('refund_id',sa.Integer(),sa.ForeignKey('payment_refunds.id'),nullable=False),
        sa.Column('allocation_id',sa.Integer(),sa.ForeignKey('payment_allocations.id'),nullable=False),
        sa.Column('amount',sa.Numeric(18,2),nullable=False),
        sa.UniqueConstraint('refund_id','allocation_id',name='uq_refund_allocation'),
        sa.CheckConstraint('amount > 0',name='ck_refund_line_positive'))
    for field in ('refund_id','allocation_id'):
        op.create_index('ix_payment_refund_lines_'+field,'payment_refund_lines',[field])
    for table in ('payment_allocations','payment_refunds','payment_refund_lines'):
        op.execute(f'CREATE TRIGGER google_registry_dirty AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION mark_google_registry_dirty()')


def downgrade():
    # Never erase booked refunds or collapse sent reminder history on rollback.
    bind = op.get_bind()
    if bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM payment_allocations) OR EXISTS(SELECT 1 FROM payment_refunds) OR EXISTS(SELECT 1 FROM reminder_deliveries WHERE cycle > 0)")):
        raise RuntimeError('Payment settlement history exists; automatic downgrade is unsafe.')
    for table in ('payment_refund_lines','payment_refunds','payment_allocations','payment_decisions'):
        op.drop_table(table)
    op.alter_column('payment_notifications','kind',type_=sa.String(20),existing_type=sa.String(100),existing_nullable=False)
    op.drop_constraint('uq_reminder_delivery','reminder_deliveries',type_='unique')
    op.create_unique_constraint('uq_reminder_delivery','reminder_deliveries',['obligation_id','due_date','stage','user_id'])
    op.drop_column('reminder_deliveries','cycle')
    op.drop_column('obligations','reminder_cycle')
    op.drop_constraint('ck_payment_ledger_version','invoices_and_payments',type_='check')
    op.drop_column('invoices_and_payments','ledger_version')
