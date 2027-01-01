"""Keep what a setup that Claude runs needs (touchscreen_setups): what the phone is asked for, and the stops offered.

Revision ID: 0065
Revises: 0064
Create Date: 2027-01-01 20:00:00.000000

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


def upgrade() -> None:
    """Add the columns; no setup already there is guided."""
    op.add_column("touchscreen_setups", sa.Column("guided", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("touchscreen_setups", sa.Column("phone_request_id", sa.String(), nullable=True))
    op.add_column("touchscreen_setups", sa.Column("phone_request_kind", sa.String(), nullable=True))
    op.add_column("touchscreen_setups", sa.Column("phone_answered_id", sa.String(), nullable=True))
    op.add_column(
        "touchscreen_setups", sa.Column("offered_stop_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'"))
    )


def downgrade() -> None:
    """Drop the columns."""
    op.drop_column("touchscreen_setups", "offered_stop_ids")
    op.drop_column("touchscreen_setups", "phone_answered_id")
    op.drop_column("touchscreen_setups", "phone_request_kind")
    op.drop_column("touchscreen_setups", "phone_request_id")
    op.drop_column("touchscreen_setups", "guided")
