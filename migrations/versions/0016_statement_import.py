"""Owner-confirmed file imports, canonical bank identities and outgoing review."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='0016_statement_import'
down_revision='0015_payment_settlement'
branch_labels=depends_on=None


def upgrade():
    op.create_table('statement_imports',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('file_sha256',sa.String(64),nullable=False),
        sa.Column('format',sa.String(10),nullable=False),
        sa.Column('account',sa.String(20),nullable=False),
        sa.Column('agency_id',sa.Integer(),sa.ForeignKey('agency_legal_entities.id'),nullable=False),
        sa.Column('period_start',sa.Date(),nullable=False),
        sa.Column('period_end',sa.Date(),nullable=False),
        sa.Column('snapshot_json',JSONB(),nullable=False),
        sa.Column('result_json',JSONB()),
        sa.Column('status',sa.String(20),nullable=False),
        sa.Column('created_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('approved_by',sa.Integer(),sa.ForeignKey('users.id')),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.Column('applied_at',sa.DateTime(timezone=True)),
        sa.UniqueConstraint('file_sha256','account',name='uq_statement_file_account'),
        sa.CheckConstraint("status IN ('preview','applied')",name='ck_statement_import_status'))
    op.create_table('statement_operations',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('import_id',sa.Integer(),sa.ForeignKey('statement_imports.id'),nullable=False),
        sa.Column('operation_id',sa.String(80),unique=True,nullable=False),
        sa.Column('fingerprint',sa.String(64),nullable=False),
        sa.Column('account',sa.String(20),nullable=False),
        sa.Column('native_id',sa.String(180)),
        sa.Column('direction',sa.String(10),nullable=False),
        sa.Column('amount',sa.Numeric(18,2),nullable=False),
        sa.Column('booking_date',sa.Date(),nullable=False),
        sa.Column('snapshot_json',JSONB(),nullable=False),
        sa.Column('status',sa.String(25),nullable=False),
        sa.Column('payment_id',sa.Integer(),sa.ForeignKey('invoices_and_payments.id'),unique=True),
        sa.Column('refund_id',sa.Integer(),sa.ForeignKey('payment_refunds.id'),unique=True),
        sa.Column('possible_refund_id',sa.Integer(),sa.ForeignKey('payment_refunds.id')),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.UniqueConstraint('account','native_id',name='uq_statement_native_account'),
        sa.CheckConstraint("direction IN ('credit','debit')",name='ck_statement_operation_direction'),
        sa.CheckConstraint("status IN ('credit_imported','debit_review','internal','ignored','refund_linked')",name='ck_statement_operation_status'),
        sa.CheckConstraint('amount > 0',name='ck_statement_operation_positive'))
    op.create_index('ix_statement_operations_import_id','statement_operations',['import_id'])
    op.create_index('ix_statement_operations_account','statement_operations',['account'])
    for table in ('statement_imports','statement_operations'):
        op.execute(f'CREATE TRIGGER google_registry_dirty AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION mark_google_registry_dirty()')


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT EXISTS(SELECT 1 FROM statement_operations)')):
        raise RuntimeError('Imported bank history exists; automatic downgrade is unsafe.')
    op.drop_table('statement_operations');op.drop_table('statement_imports')
