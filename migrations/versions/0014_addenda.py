"""Owner-approved amendments retain immutable before/after snapshots."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = '0014_addenda'
down_revision = '0013_reminders'
branch_labels = depends_on = None


def upgrade():
    op.create_table('addenda',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('contract_id', sa.Integer(), sa.ForeignKey('contracts.id'), nullable=False),
        sa.Column('sequence', sa.Integer(), nullable=False),
        sa.Column('request_key', sa.String(64), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('effective_date', sa.Date(), nullable=False),
        sa.Column('snapshot_json', JSONB(), nullable=False),
        sa.Column('baseline_signature', sa.String(24), nullable=False),
        *(sa.Column(name, sa.Text()) for name in ('file_docx_path','file_pdf_path','signed_path')),
        *(sa.Column(name, sa.String(64)) for name in ('file_docx_sha256','file_pdf_sha256','signed_sha256')),
        sa.Column('signed_date', sa.Date()),
        sa.Column('checks_json', JSONB()),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('approved_by', sa.Integer(), sa.ForeignKey('users.id')),
        sa.Column('approved_at', sa.DateTime(timezone=True)),
        sa.Column('applied_at', sa.DateTime(timezone=True)),
        sa.Column('error_code', sa.String(50)),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('contract_id','sequence',name='uq_addendum_sequence'),
        sa.UniqueConstraint('contract_id','request_key',name='uq_addendum_request'),
        sa.CheckConstraint("status IN ('preview','draft','scheduled','applied','blocked','cancelled')", name='ck_addendum_status'),
        sa.CheckConstraint('sequence > 0', name='ck_addendum_sequence'))
    op.create_index('ix_addenda_contract_id','addenda',['contract_id'])
    op.create_index('ix_addenda_status','addenda',['status'])
    # Amendments drive the same confirmed registry snapshot as the base contract.
    op.execute('CREATE TRIGGER registry_sync_addenda AFTER INSERT OR UPDATE OR DELETE ON addenda FOR EACH STATEMENT EXECUTE FUNCTION mark_google_registry_dirty()')


def downgrade():
    op.drop_table('addenda')
