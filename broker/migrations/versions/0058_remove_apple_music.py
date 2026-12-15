"""Remove Apple Music: apple_music_plays, apple_music_tokens and device_config.apple_music_enabled.

Countdown shows Spotify only (countdown-api #197 took Apple Music out of the contract). Nothing used it: no screen had
it switched on, and neither table had a row. The downgrade brings them back empty, as 0020 added them and 0029 keyed
them by user.

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-15 18:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0058"
down_revision: str | Sequence[str] | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Drop Apple Music's plays and tokens, and its switch."""
    op.drop_index("ix_apple_music_plays_user_id", table_name="apple_music_plays")
    op.drop_index("ix_apple_music_plays_played_at", table_name="apple_music_plays")
    op.drop_table("apple_music_plays")
    op.drop_table("apple_music_tokens")
    with op.batch_alter_table("device_config") as batch:
        batch.drop_column("apple_music_enabled")


def downgrade() -> None:
    """Bring back the switch, off for every screen, and the two tables, empty and keyed by user as 0029 left them."""
    with op.batch_alter_table("device_config") as batch:
        batch.add_column(sa.Column("apple_music_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.create_table(
        "apple_music_tokens",
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("token_encrypted", sa.String()),
        sa.Column("seen_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    )
    op.create_table(
        "apple_music_plays",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("played_at", sa.DateTime(), nullable=False),
        sa.Column("song_id", sa.String(), nullable=False),
        sa.Column("artist", sa.String(), nullable=False, server_default=sa.text("''")),
        sa.Column("track", sa.JSON(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
    )
    op.create_index("ix_apple_music_plays_played_at", "apple_music_plays", ["played_at"])
    op.create_index("ix_apple_music_plays_user_id", "apple_music_plays", ["user_id"])
