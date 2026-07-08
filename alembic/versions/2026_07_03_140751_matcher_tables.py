"""matcher_tables

Revision ID: ec78635c0962
Revises: c9fce2725459
Create Date: 2026-07-03 14:07:51.989257

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'ec78635c0962'
down_revision: Union[str, Sequence[str], None] = 'c9fce2725459'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('click_fingerprints',
    sa.Column('click_id', sa.String(), nullable=False),
    sa.Column('event_ts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('platform', sa.String(), nullable=True),
    sa.Column('os_family', sa.String(), nullable=True),
    sa.Column('os_version', sa.String(), nullable=True),
    sa.Column('os_major', sa.Integer(), nullable=True),
    sa.Column('device_brand', sa.String(), nullable=True),
    sa.Column('device_model', sa.String(), nullable=True),
    sa.Column('ip', sa.String(), nullable=True),
    sa.Column('is_bot', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['click_id'], ['raw_clicks.click_id'], ),
    sa.PrimaryKeyConstraint('click_id')
    )
    op.create_index('ix_click_fp_lookup', 'click_fingerprints', ['platform', 'os_major', 'event_ts'], unique=False)
    # append-only decision log: many rows per install, latest id wins (DESIGN_NOTES section 6).
    op.create_table('install_attributions',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('install_id', sa.String(), nullable=False),
    sa.Column('verdict', sa.Enum('PENDING', 'WEB', 'ORGANIC', 'AMBIGUOUS', name='verdict', native_enum=False, length=16), nullable=False),
    sa.Column('winning_click_id', sa.String(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['install_id'], ['raw_installs.install_id'], ),
    sa.ForeignKeyConstraint(['winning_click_id'], ['raw_clicks.click_id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_install_attr_latest', 'install_attributions', ['install_id', 'id'], unique=False)
    # edges are frozen to the decision (attribution_id) that scored them, never rewritten.
    op.create_table('attribution_edges',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('attribution_id', sa.BigInteger(), nullable=False),
    sa.Column('click_id', sa.String(), nullable=False),
    sa.Column('confidence', sa.Numeric(precision=4, scale=3), nullable=False),
    sa.Column('is_winner', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['attribution_id'], ['install_attributions.id'], ),
    sa.ForeignKeyConstraint(['click_id'], ['raw_clicks.click_id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('attribution_id', 'click_id', name='uq_edge_attribution_click')
    )
    op.create_index(op.f('ix_attribution_edges_attribution_id'), 'attribution_edges', ['attribution_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_attribution_edges_attribution_id'), table_name='attribution_edges')
    op.drop_table('attribution_edges')
    op.drop_index('ix_install_attr_latest', table_name='install_attributions')
    op.drop_table('install_attributions')
    op.drop_index('ix_click_fp_lookup', table_name='click_fingerprints')
    op.drop_table('click_fingerprints')
