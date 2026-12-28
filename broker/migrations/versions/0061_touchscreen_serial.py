"""Keep which Pi a touchscreen is and its node on the tailnet, and the nodes of replaced registrations to remove.

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-28 20:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0061"
down_revision: str | Sequence[str] | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Add both, empty: each touchscreen fills in its own with its next health report."""
    op.add_column("devices", sa.Column("serial", sa.String(), nullable=True))
    op.add_column("devices", sa.Column("tailscale_node_id", sa.String(), nullable=True))
    op.create_index("ix_devices_serial", "devices", ["serial"])
    op.create_index("ix_devices_tailscale_node_id", "devices", ["tailscale_node_id"])
    op.create_table(
        "stale_tailscale_nodes",
        sa.Column("node_id", sa.String(), primary_key=True),
        sa.Column("device_id", sa.String(), sa.ForeignKey("devices.device_id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_stale_tailscale_nodes_device_id", "stale_tailscale_nodes", ["device_id"])


def downgrade() -> None:
    """Drop both, and the nodes still to be removed with them."""
    op.drop_table("stale_tailscale_nodes")
    op.drop_index("ix_devices_tailscale_node_id", "devices")
    op.drop_index("ix_devices_serial", "devices")
    op.drop_column("devices", "tailscale_node_id")
    op.drop_column("devices", "serial")
