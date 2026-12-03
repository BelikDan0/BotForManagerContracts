"""Owner-reviewed signed closing copies and explicit contract completion evidence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='0012_contract_completion'
down_revision='0011_closing_documents'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('closing_submissions',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('document_id',sa.Integer(),sa.ForeignKey('accounting_documents.id'),nullable=False),
        sa.Column('file_path',sa.String(1024),nullable=False),
        sa.Column('file_sha256',sa.String(64),nullable=False,unique=True),
        sa.Column('signed_date',sa.Date(),nullable=False),
        sa.Column('status',sa.String(20),nullable=False),
        sa.Column('comparison_json',JSONB(),nullable=False),
        sa.Column('uploaded_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('reviewed_by',sa.Integer(),sa.ForeignKey('users.id')),
        sa.Column('reviewed_at',sa.DateTime(timezone=True)),
        sa.Column('created_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False),
        sa.CheckConstraint("status IN ('pending','accepted','rejected')",name='ck_closing_submission_status'))
    op.create_index('ix_closing_submissions_document_id','closing_submissions',['document_id'])
    op.create_index('uq_closing_submission_accepted','closing_submissions',['document_id'],unique=True,
                    postgresql_where=sa.text("status = 'accepted'"))
    op.create_table('contract_completions',
        sa.Column('contract_id',sa.Integer(),sa.ForeignKey('contracts.id'),primary_key=True),
        sa.Column('evidence_json',JSONB(),nullable=False),
        sa.Column('closed_by',sa.Integer(),sa.ForeignKey('users.id'),nullable=False),
        sa.Column('closed_at',sa.DateTime(timezone=True),server_default=sa.func.now(),nullable=False))


def downgrade():
    op.drop_table('contract_completions')
    op.drop_table('closing_submissions')
