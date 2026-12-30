"""Add spotify_logins, for an email as well as a code, in place of spotify_login_codes; and spotify_on_screen.

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-30 18:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0064"
down_revision: str | Sequence[str] | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Replace the table, dropping any code in it: one lasts five minutes. Every touchscreen starts off screen."""
    op.drop_table("spotify_login_codes")
    op.create_table(
        "spotify_logins",
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("value_encrypted", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.add_column(
        "touchscreen_setups",
        sa.Column("spotify_on_screen", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    """Put the codes' own table back, empty."""
    op.drop_column("touchscreen_setups", "spotify_on_screen")
    op.drop_table("spotify_logins")
    op.create_table(
        "spotify_login_codes",
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("code_encrypted", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
