"""Add spotify_email_confirmed and location_wanted: what a touchscreen's guided setup asks of its owner's phone.

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-30 20:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0065"
down_revision: str | Sequence[str] | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]

COLUMNS = ("spotify_email_confirmed", "location_wanted")


def upgrade() -> None:
    """Add both, off for every touchscreen."""
    for name in COLUMNS:
        op.add_column("touchscreen_setups", sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    """Drop both."""
    for name in COLUMNS:
        op.drop_column("touchscreen_setups", name)
