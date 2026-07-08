"""scheduled_conversions

Revision ID: 1d51a1dae003
Revises: c620fe659f16
Create Date: 2026-07-08 00:00:36.489728

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '1d51a1dae003'
down_revision: Union[str, Sequence[str], None] = 'c620fe659f16'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # immutable fact: a pure derivation of the source trial_started event, never patched.
    op.create_table(
        'scheduled_conversions',
        sa.Column('source_event_id', sa.String(), nullable=False),
        sa.Column('conversion_type', sa.String(), nullable=False),
        sa.Column('device_id', sa.String(), nullable=False),
        sa.Column('event_ts', sa.DateTime(timezone=True), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revenue', sa.Numeric(), nullable=True),
        sa.Column('currency', sa.String(), nullable=True),
        sa.Column('properties', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('source_event_id', 'conversion_type'),
    )
    op.create_index(
        op.f('ix_scheduled_conversions_device_id'), 'scheduled_conversions', ['device_id'], unique=False
    )
    op.create_index('ix_scheduled_due', 'scheduled_conversions', ['due_at'], unique=False)
    # append-only lifecycle log: one row per state transition, latest id wins; no row = pending.
    op.create_table(
        'scheduled_send_events',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('source_event_id', sa.String(), nullable=False),
        sa.Column('conversion_type', sa.String(), nullable=False),
        sa.Column(
            'state',
            sa.Enum('claimed', 'delivered', 'failed', 'cancelled', name='sendstate', native_enum=False, length=16),
            nullable=False,
        ),
        sa.Column('worker', sa.String(), nullable=True),
        sa.Column('detail', sa.String(), nullable=True),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['source_event_id', 'conversion_type'],
            ['scheduled_conversions.source_event_id', 'scheduled_conversions.conversion_type'],
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_send_event_latest', 'scheduled_send_events', ['source_event_id', 'conversion_type', 'id'], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_send_event_latest', table_name='scheduled_send_events')
    op.drop_table('scheduled_send_events')
    op.drop_index('ix_scheduled_due', table_name='scheduled_conversions')
    op.drop_index(op.f('ix_scheduled_conversions_device_id'), table_name='scheduled_conversions')
    op.drop_table('scheduled_conversions')
