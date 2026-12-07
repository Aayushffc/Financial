"""refine phase2 schema composite fks source id and retention

Revision ID: 14214fedb588
Revises: 3951984e8915
Create Date: 2026-12-07 22:53:23.421906

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '14214fedb588'
down_revision: str | Sequence[str] | None = '3951984e8915'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # 1. Create composite unique targets first so composite FKs can reference them.
    op.create_unique_constraint(
        'uq_financial_connections_id_user_id',
        'financial_connections',
        ['id', 'user_id'],
    )
    op.create_unique_constraint(
        'uq_raw_financial_records_id_user_id',
        'raw_financial_records',
        ['id', 'user_id'],
    )

    # 2. Update email_syncs (pure 1:1 connection sync state; remove job progress & circular FK).
    op.add_column(
        'email_syncs',
        sa.Column('initial_sync_lookback_days', sa.Integer(), server_default='365', nullable=False),
    )
    op.drop_index(op.f('ix_email_syncs_sync_status'), table_name='email_syncs')
    op.drop_constraint(
        op.f('fk_email_syncs_connection_id_financial_connections'),
        'email_syncs',
        type_='foreignkey',
    )
    op.drop_constraint(
        op.f('fk_email_syncs_checkpoint_job_id_ingestion_jobs'),
        'email_syncs',
        type_='foreignkey',
    )
    op.create_foreign_key(
        'fk_email_syncs_connection_user',
        'email_syncs',
        'financial_connections',
        ['connection_id', 'user_id'],
        ['id', 'user_id'],
        ondelete='CASCADE',
    )
    op.drop_column('email_syncs', 'checkpoint_job_id')
    op.drop_column('email_syncs', 'checkpoint_page_token')
    op.drop_column('email_syncs', 'lookback_window')
    op.drop_column('email_syncs', 'sync_status')
    op.drop_column('email_syncs', 'last_error')

    # 3. Update ingestion_jobs composite FK.
    op.drop_constraint(
        op.f('fk_ingestion_jobs_connection_id_financial_connections'),
        'ingestion_jobs',
        type_='foreignkey',
    )
    op.create_foreign_key(
        'fk_ingestion_jobs_connection_user',
        'ingestion_jobs',
        'financial_connections',
        ['connection_id', 'user_id'],
        ['id', 'user_id'],
        ondelete='CASCADE',
    )

    # 4. Update raw_financial_records (source_record_id, retention, composite FK).
    op.add_column(
        'raw_financial_records',
        sa.Column('source_record_id', sa.String(length=255), nullable=False),
    )
    op.add_column(
        'raw_financial_records',
        sa.Column('is_redacted', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    )
    op.add_column(
        'raw_financial_records',
        sa.Column('retained_until', sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_index(
        op.f('uq_raw_financial_records_connection_gmail_msg'),
        table_name='raw_financial_records',
        postgresql_where='((connection_id IS NOT NULL) AND (gmail_message_id IS NOT NULL))',
    )
    op.create_index(
        op.f('ix_raw_financial_records_retained_until'),
        'raw_financial_records',
        ['retained_until'],
        unique=False,
    )
    op.create_index(
        'uq_raw_records_conn_source_id',
        'raw_financial_records',
        ['connection_id', 'source_type', 'source_record_id'],
        unique=True,
        postgresql_where=sa.text('connection_id IS NOT NULL'),
    )
    op.create_index(
        'uq_raw_records_user_source_id_no_conn',
        'raw_financial_records',
        ['user_id', 'source_type', 'source_record_id'],
        unique=True,
        postgresql_where=sa.text('connection_id IS NULL'),
    )
    op.drop_constraint(
        op.f('fk_raw_financial_records_connection_id_financial_connections'),
        'raw_financial_records',
        type_='foreignkey',
    )
    op.create_foreign_key(
        'fk_raw_records_connection_user',
        'raw_financial_records',
        'financial_connections',
        ['connection_id', 'user_id'],
        ['id', 'user_id'],
        ondelete='CASCADE',
    )

    # 5. Update email_attachments composite FK.
    op.drop_constraint(
        op.f('fk_email_attachments_raw_financial_record_id_raw_financ_e8dc'),
        'email_attachments',
        type_='foreignkey',
    )
    op.create_foreign_key(
        'fk_email_attachments_record_user',
        'email_attachments',
        'raw_financial_records',
        ['raw_financial_record_id', 'user_id'],
        ['id', 'user_id'],
        ondelete='CASCADE',
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('fk_email_attachments_record_user', 'email_attachments', type_='foreignkey')
    op.create_foreign_key(
        op.f('fk_email_attachments_raw_financial_record_id_raw_financ_e8dc'),
        'email_attachments',
        'raw_financial_records',
        ['raw_financial_record_id'],
        ['id'],
        ondelete='CASCADE',
    )

    op.drop_constraint('fk_raw_records_connection_user', 'raw_financial_records', type_='foreignkey')
    op.create_foreign_key(
        op.f('fk_raw_financial_records_connection_id_financial_connections'),
        'raw_financial_records',
        'financial_connections',
        ['connection_id'],
        ['id'],
        ondelete='CASCADE',
    )
    op.drop_index(
        'uq_raw_records_user_source_id_no_conn',
        table_name='raw_financial_records',
        postgresql_where=sa.text('connection_id IS NULL'),
    )
    op.drop_index(
        'uq_raw_records_conn_source_id',
        table_name='raw_financial_records',
        postgresql_where=sa.text('connection_id IS NOT NULL'),
    )
    op.drop_index(op.f('ix_raw_financial_records_retained_until'), table_name='raw_financial_records')
    op.create_index(
        op.f('uq_raw_financial_records_connection_gmail_msg'),
        'raw_financial_records',
        ['connection_id', 'gmail_message_id'],
        unique=True,
        postgresql_where=sa.text('((connection_id IS NOT NULL) AND (gmail_message_id IS NOT NULL))'),
    )
    op.drop_column('raw_financial_records', 'retained_until')
    op.drop_column('raw_financial_records', 'is_redacted')
    op.drop_column('raw_financial_records', 'source_record_id')

    op.drop_constraint('fk_ingestion_jobs_connection_user', 'ingestion_jobs', type_='foreignkey')
    op.create_foreign_key(
        op.f('fk_ingestion_jobs_connection_id_financial_connections'),
        'ingestion_jobs',
        'financial_connections',
        ['connection_id'],
        ['id'],
        ondelete='CASCADE',
    )

    op.add_column('email_syncs', sa.Column('last_error', sa.TEXT(), autoincrement=False, nullable=True))
    op.add_column(
        'email_syncs',
        sa.Column(
            'sync_status',
            sa.VARCHAR(length=32),
            server_default=sa.text("'idle'::character varying"),
            autoincrement=False,
            nullable=False,
        ),
    )
    op.add_column(
        'email_syncs',
        sa.Column(
            'lookback_window',
            sa.VARCHAR(length=16),
            server_default=sa.text("'12m'::character varying"),
            autoincrement=False,
            nullable=False,
        ),
    )
    op.add_column(
        'email_syncs',
        sa.Column('checkpoint_page_token', sa.VARCHAR(length=255), autoincrement=False, nullable=True),
    )
    op.add_column(
        'email_syncs',
        sa.Column('checkpoint_job_id', sa.UUID(), autoincrement=False, nullable=True),
    )
    op.drop_constraint('fk_email_syncs_connection_user', 'email_syncs', type_='foreignkey')
    op.create_foreign_key(
        op.f('fk_email_syncs_checkpoint_job_id_ingestion_jobs'),
        'email_syncs',
        'ingestion_jobs',
        ['checkpoint_job_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        op.f('fk_email_syncs_connection_id_financial_connections'),
        'email_syncs',
        'financial_connections',
        ['connection_id'],
        ['id'],
        ondelete='CASCADE',
    )
    op.create_index(op.f('ix_email_syncs_sync_status'), 'email_syncs', ['sync_status'], unique=False)
    op.drop_column('email_syncs', 'initial_sync_lookback_days')

    op.drop_constraint('uq_raw_financial_records_id_user_id', 'raw_financial_records', type_='unique')
    op.drop_constraint('uq_financial_connections_id_user_id', 'financial_connections', type_='unique')
