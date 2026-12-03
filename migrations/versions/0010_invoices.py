"""Issued invoices tied to a payment stage, with immutable facts and files."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0010_invoices'
down_revision = '0009_bank_statement'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('accounting_documents', sa.Column('obligation_id', sa.Integer(), sa.ForeignKey('obligations.id')))
    op.add_column('accounting_documents', sa.Column('snapshot_json', JSONB()))
    op.add_column('accounting_documents', sa.Column('file_docx_path', sa.Text()))
    op.add_column('accounting_documents', sa.Column('file_docx_sha256', sa.String(64)))
    op.add_column('accounting_documents', sa.Column('file_pdf_sha256', sa.String(64)))
    op.add_column('accounting_documents', sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id')))
    op.drop_constraint('uq_accounting_document_period', 'accounting_documents', type_='unique')
    # Old imported documents keep their uniqueness; stage invoices may share a month.
    op.create_index('uq_accounting_document_period', 'accounting_documents',
        ['contract_id', 'document_type', 'period_start'], unique=True,
        postgresql_where=sa.text('obligation_id IS NULL'))
    op.create_unique_constraint('uq_accounting_document_obligation', 'accounting_documents', ['obligation_id', 'document_type'])
    op.create_index('uq_issued_invoice_number', 'accounting_documents', ['number'], unique=True,
        postgresql_where=sa.text('obligation_id IS NOT NULL'))


def downgrade():
    # Multiple stage invoices can now share a period. Don't destroy/merge them.
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM accounting_documents GROUP BY contract_id, document_type, period_start HAVING count(*) > 1)
      THEN RAISE EXCEPTION 'Stage invoices share a period; downgrade requires an explicit data migration'; END IF;
    END $$""")
    op.drop_index('uq_issued_invoice_number', table_name='accounting_documents')
    op.drop_constraint('uq_accounting_document_obligation', 'accounting_documents', type_='unique')
    op.drop_index('uq_accounting_document_period', table_name='accounting_documents')
    op.create_unique_constraint('uq_accounting_document_period', 'accounting_documents', ['contract_id', 'document_type', 'period_start'])
    for column in ('created_by', 'file_pdf_sha256', 'file_docx_sha256', 'file_docx_path', 'snapshot_json', 'obligation_id'):
        op.drop_column('accounting_documents', column)
