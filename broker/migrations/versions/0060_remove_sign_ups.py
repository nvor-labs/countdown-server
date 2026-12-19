"""Remove sign-ups: pending_pairings goes, as accounts are made in Pocket ID beforehand.

A broker from before it asks the table on every signed-in request, so rolling back a release means restoring the copy of
the database made before migrating (db._back_up).

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-19 07:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0060"
down_revision: str | Sequence[str] | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Drop the table: a sign-up it held for would have lasted an hour at most."""
    op.drop_table("pending_pairings")


def downgrade() -> None:
    """Bring the table back, empty, as 0057 left it."""
    op.create_table(
        "pending_pairings",
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("wizard_tag", sa.String(), nullable=True),
    )
