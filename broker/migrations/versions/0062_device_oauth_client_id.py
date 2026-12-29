"""Keep each device's client in Pocket ID, which its OAuth tokens find it by.

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-29 12:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0062"
down_revision: str | Sequence[str] | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Add it, empty: a paired screen is made its client when it first asks for one, and no two share a client."""
    op.add_column("devices", sa.Column("oauth_client_id", sa.String(), nullable=True))
    op.create_index("ix_devices_oauth_client_id", "devices", ["oauth_client_id"], unique=True)


def downgrade() -> None:
    """Drop it. The clients stay in Pocket ID, each named for its screen, so one that asks again gets the same one."""
    op.drop_index("ix_devices_oauth_client_id", "devices")
    op.drop_column("devices", "oauth_client_id")
