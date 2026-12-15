"""Delete a device's pending pairings with it (pending_pairings.device_id ON DELETE CASCADE).

A device held for a sign-up (pending_pairings, 0031) couldn't be deleted while the hold was there: SQLite enforces the
foreign key, which had no ON DELETE, and nothing deleted the hold first, so dropping a stale unpaired screen at
registration and `flask devices forget` failed with an IntegrityError. The device now deletes its holds through the
ORM (Device.pending_pairings), and the database does too.

SQLite can't change a foreign key in place, so the table is rebuilt by hand, as 0054 rebuilt soloist_keys: a batch
copies the constraints in an order of its own (see 0023), and the schema would then not be the same everywhere.

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-15 12:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0057"
down_revision: str | Sequence[str] | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def _rebuild(ondelete: str | None) -> None:
    """Rebuild pending_pairings with its device_id foreign key deleting as `ondelete` says, keeping every row."""
    op.create_table(
        "pending_pairings_new",
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete=ondelete), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("wizard_tag", sa.String(), nullable=True),
    )
    op.execute(
        "INSERT INTO pending_pairings_new (user_id, device_id, expires_at, wizard_tag)"
        " SELECT user_id, device_id, expires_at, wizard_tag FROM pending_pairings"
    )
    op.drop_table("pending_pairings")
    op.rename_table("pending_pairings_new", "pending_pairings")


def upgrade() -> None:
    """Make the foreign key cascade."""
    _rebuild("CASCADE")


def downgrade() -> None:
    """Make it plain again."""
    _rebuild(None)
