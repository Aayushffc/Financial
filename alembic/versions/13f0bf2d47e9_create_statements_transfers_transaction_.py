"""create_statements_transfers_transaction_matches

Revision ID: 13f0bf2d47e9
Revises: d1dc764fed59
Create Date: 2026-12-07 23:38:00.445684

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '13f0bf2d47e9'
down_revision: str | Sequence[str] | None = 'd1dc764fed59'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Ensure parent composite unique keys exist before creating referencing FKs.
    op.create_unique_constraint('uq_ingestion_jobs_id_user_id', 'ingestion_jobs', ['id', 'user_id'])
    op.create_unique_constraint('uq_transaction_sources_id_user_id', 'transaction_sources', ['id', 'user_id'])
    op.create_table('transfers',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('from_account_id', sa.Uuid(), nullable=False),
    sa.Column('to_account_id', sa.Uuid(), nullable=False),
    sa.Column('outgoing_transaction_id', sa.Uuid(), nullable=False),
    sa.Column('incoming_transaction_id', sa.Uuid(), nullable=False),
    sa.Column('transfer_type', sa.Enum('self_transfer', 'card_bill_payment', 'cash_withdrawal', 'cash_deposit', name='transfertype', native_enum=False, length=32), nullable=False),
    sa.Column('status', sa.Enum('completed', 'reversed', name='transferstatus', native_enum=False, length=24), server_default='completed', nullable=False),
    sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('currency', sa.String(length=3), server_default='INR', nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('reversed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('reversal_outgoing_transaction_id', sa.Uuid(), nullable=True),
    sa.Column('reversal_incoming_transaction_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('amount > 0', name=op.f('ck_transfers_transfer_amount_positive')),
    sa.CheckConstraint('from_account_id <> to_account_id', name=op.f('ck_transfers_transfer_distinct_accounts')),
    sa.CheckConstraint('outgoing_transaction_id <> incoming_transaction_id', name=op.f('ck_transfers_transfer_distinct_transactions')),
    sa.ForeignKeyConstraint(['from_account_id', 'user_id'], ['financial_accounts.id', 'financial_accounts.user_id'], name='fk_transfers_from_account_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['incoming_transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transfers_incoming_tx_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['outgoing_transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transfers_outgoing_tx_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['reversal_incoming_transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transfers_rev_incoming_tx_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['reversal_outgoing_transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transfers_rev_outgoing_tx_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['to_account_id', 'user_id'], ['financial_accounts.id', 'financial_accounts.user_id'], name='fk_transfers_to_account_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_transfers_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_transfers')),
    sa.UniqueConstraint('incoming_transaction_id', name='uq_transfers_incoming_tx'),
    sa.UniqueConstraint('outgoing_transaction_id', name='uq_transfers_outgoing_tx'),
    sa.UniqueConstraint('reversal_incoming_transaction_id', name='uq_transfers_reversal_incoming_tx'),
    sa.UniqueConstraint('reversal_outgoing_transaction_id', name='uq_transfers_reversal_outgoing_tx')
    )
    op.create_index(op.f('ix_transfers_status'), 'transfers', ['status'], unique=False)
    op.create_index(op.f('ix_transfers_user_id'), 'transfers', ['user_id'], unique=False)
    op.create_index('ix_transfers_user_occurred', 'transfers', ['user_id', 'occurred_at'], unique=False)
    op.create_table('statements',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('statement_type', sa.Enum('bank', 'credit_card', name='statementtype', native_enum=False, length=32), nullable=False),
    sa.Column('file_name', sa.String(length=255), nullable=False),
    sa.Column('file_hash', sa.String(length=64), nullable=False),
    sa.Column('storage_location', sa.String(length=512), nullable=True),
    sa.Column('statement_period_start', sa.Date(), nullable=True),
    sa.Column('statement_period_end', sa.Date(), nullable=True),
    sa.Column('opening_balance', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('closing_balance', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('total_debits', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('total_credits', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('due_date', sa.Date(), nullable=True),
    sa.Column('minimum_due', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('processing_status', sa.Enum('uploaded', 'processing', 'completed', 'partial_success', 'failed', name='statementprocessingstatus', native_enum=False, length=32), server_default='uploaded', nullable=False),
    sa.Column('ingestion_job_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('statement_period_start IS NULL OR statement_period_end IS NULL OR statement_period_end >= statement_period_start', name=op.f('ck_statements_statement_period_valid')),
    sa.CheckConstraint('total_credits IS NULL OR total_credits >= 0', name=op.f('ck_statements_statement_credits_non_negative')),
    sa.CheckConstraint('total_debits IS NULL OR total_debits >= 0', name=op.f('ck_statements_statement_debits_non_negative')),
    sa.ForeignKeyConstraint(['account_id', 'user_id'], ['financial_accounts.id', 'financial_accounts.user_id'], name='fk_statements_account_user', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['ingestion_job_id', 'user_id'], ['ingestion_jobs.id', 'ingestion_jobs.user_id'], name='fk_statements_ingestion_job_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_statements_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_statements')),
    sa.UniqueConstraint('id', 'user_id', name='uq_statements_id_user_id'),
    sa.UniqueConstraint('user_id', 'file_hash', name='uq_statements_user_file_hash')
    )
    op.create_index(op.f('ix_statements_account_id'), 'statements', ['account_id'], unique=False)
    op.create_index(op.f('ix_statements_ingestion_job_id'), 'statements', ['ingestion_job_id'], unique=False)
    op.create_index(op.f('ix_statements_processing_status'), 'statements', ['processing_status'], unique=False)
    op.create_index('ix_statements_user_account', 'statements', ['user_id', 'account_id'], unique=False)
    op.create_index(op.f('ix_statements_user_id'), 'statements', ['user_id'], unique=False)
    op.create_index('ix_statements_user_status', 'statements', ['user_id', 'processing_status'], unique=False)
    op.create_table('transaction_matches',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('transaction_id', sa.Uuid(), nullable=False),
    sa.Column('matched_transaction_id', sa.Uuid(), nullable=True),
    sa.Column('raw_financial_record_id', sa.Uuid(), nullable=True),
    sa.Column('statement_id', sa.Uuid(), nullable=True),
    sa.Column('transaction_source_id', sa.Uuid(), nullable=True),
    sa.Column('source_type', sa.Enum('gmail_email', 'bank_statement_line', 'card_statement_line', 'manual_nl', 'manual_form', 'csv_import', name='transactionsourcetype', native_enum=False, length=32), nullable=True),
    sa.Column('external_ref', sa.String(length=255), nullable=True),
    sa.Column('status', sa.Enum('suggested', 'confirmed', 'rejected', 'auto_confirmed', name='matchstatus', native_enum=False, length=24), server_default='suggested', nullable=False),
    sa.Column('confidence', sa.Numeric(precision=4, scale=3), nullable=False),
    sa.Column('match_rule', sa.String(length=64), nullable=False),
    sa.Column('evidence', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('confidence >= 0 AND confidence <= 1', name=op.f('ck_transaction_matches_match_confidence_range')),
    sa.CheckConstraint('matched_transaction_id IS NULL OR matched_transaction_id <> transaction_id', name=op.f('ck_transaction_matches_match_distinct_transactions')),
    sa.ForeignKeyConstraint(['matched_transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transaction_matches_matched_tx_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['raw_financial_record_id', 'user_id'], ['raw_financial_records.id', 'raw_financial_records.user_id'], name='fk_transaction_matches_raw_record_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['statement_id', 'user_id'], ['statements.id', 'statements.user_id'], name='fk_transaction_matches_statement_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['transaction_id', 'user_id'], ['transactions.id', 'transactions.user_id'], name='fk_transaction_matches_tx_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['transaction_source_id', 'user_id'], ['transaction_sources.id', 'transaction_sources.user_id'], name='fk_transaction_matches_source_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_transaction_matches_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_transaction_matches'))
    )
    op.create_index(op.f('ix_transaction_matches_matched_transaction_id'), 'transaction_matches', ['matched_transaction_id'], unique=False)
    op.create_index(op.f('ix_transaction_matches_raw_financial_record_id'), 'transaction_matches', ['raw_financial_record_id'], unique=False)
    op.create_index(op.f('ix_transaction_matches_statement_id'), 'transaction_matches', ['statement_id'], unique=False)
    op.create_index(op.f('ix_transaction_matches_status'), 'transaction_matches', ['status'], unique=False)
    op.create_index(op.f('ix_transaction_matches_transaction_id'), 'transaction_matches', ['transaction_id'], unique=False)
    op.create_index(op.f('ix_transaction_matches_transaction_source_id'), 'transaction_matches', ['transaction_source_id'], unique=False)
    op.create_index(op.f('ix_transaction_matches_user_id'), 'transaction_matches', ['user_id'], unique=False)
    op.create_index('ix_transaction_matches_user_status', 'transaction_matches', ['user_id', 'status'], unique=False)
    op.create_index('ix_transaction_matches_user_tx', 'transaction_matches', ['user_id', 'transaction_id'], unique=False)
    op.add_column('transaction_sources', sa.Column('statement_id', sa.Uuid(), nullable=True))
    op.create_index(op.f('ix_transaction_sources_statement_id'), 'transaction_sources', ['statement_id'], unique=False)
    op.create_foreign_key('fk_transaction_sources_statement_user', 'transaction_sources', 'statements', ['statement_id', 'user_id'], ['id', 'user_id'], ondelete='SET NULL')
    # ### end Alembic commands ###


def downgrade() -> None:
    """Downgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_constraint('fk_transaction_sources_statement_user', 'transaction_sources', type_='foreignkey')
    op.drop_constraint('uq_transaction_sources_id_user_id', 'transaction_sources', type_='unique')
    op.drop_index(op.f('ix_transaction_sources_statement_id'), table_name='transaction_sources')
    op.drop_column('transaction_sources', 'statement_id')
    op.drop_constraint('uq_ingestion_jobs_id_user_id', 'ingestion_jobs', type_='unique')
    op.drop_index('ix_transaction_matches_user_tx', table_name='transaction_matches')
    op.drop_index('ix_transaction_matches_user_status', table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_user_id'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_transaction_source_id'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_transaction_id'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_status'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_statement_id'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_raw_financial_record_id'), table_name='transaction_matches')
    op.drop_index(op.f('ix_transaction_matches_matched_transaction_id'), table_name='transaction_matches')
    op.drop_table('transaction_matches')
    op.drop_index('ix_statements_user_status', table_name='statements')
    op.drop_index(op.f('ix_statements_user_id'), table_name='statements')
    op.drop_index('ix_statements_user_account', table_name='statements')
    op.drop_index(op.f('ix_statements_processing_status'), table_name='statements')
    op.drop_index(op.f('ix_statements_ingestion_job_id'), table_name='statements')
    op.drop_index(op.f('ix_statements_account_id'), table_name='statements')
    op.drop_table('statements')
    op.drop_index('ix_transfers_user_occurred', table_name='transfers')
    op.drop_index(op.f('ix_transfers_user_id'), table_name='transfers')
    op.drop_index(op.f('ix_transfers_status'), table_name='transfers')
    op.drop_table('transfers')
    # ### end Alembic commands ###
