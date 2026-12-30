"""Add spotify_login_codes: a touchscreen's one-time Spotify login code, left by its owner's phone for it to fetch.

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-30 12:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0063"
down_revision: str | Sequence[str] | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Add the table for the one-time login codes, encrypted and keyed by the touchscreen, one each."""
    op.create_table(
        "spotify_login_codes",
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("code_encrypted", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    """Drop the one-time login codes."""
    op.drop_table("spotify_login_codes")
