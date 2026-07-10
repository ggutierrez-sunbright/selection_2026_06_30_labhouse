"""click_claims

Revision ID: f3a9c1b70e42
Revises: 1d51a1dae003
Create Date: 2026-07-10 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3a9c1b70e42'
down_revision: Union[str, Sequence[str], None] = '1d51a1dae003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # mutable current-ownership projection: one row per claimed click, enforcing one-click-one-install
    # under first-claim-wins exclusivity. the append-only install_attributions log keeps history.
    op.create_table(
        'click_claims',
        sa.Column('click_id', sa.String(), nullable=False),
        sa.Column('install_id', sa.String(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['click_id'], ['raw_clicks.click_id']),
        sa.ForeignKeyConstraint(['install_id'], ['raw_installs.install_id']),
        sa.PrimaryKeyConstraint('click_id'),
    )
    op.create_index(op.f('ix_click_claims_install_id'), 'click_claims', ['install_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_click_claims_install_id'), table_name='click_claims')
    op.drop_table('click_claims')
