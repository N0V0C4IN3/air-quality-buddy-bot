"""Add live_card_message_id to chats

Revision ID: d4e8a2c61b07
Revises: a1292fda24f3
Create Date: 2026-12-02 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4e8a2c61b07'
down_revision: Union[str, Sequence[str], None] = 'a1292fda24f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Nullable: a chat has no live card until it is next sent one.
    op.add_column(
        'chats',
        sa.Column('live_card_message_id', sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('chats', 'live_card_message_id')
