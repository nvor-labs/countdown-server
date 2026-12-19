"""Encrypt the Spotify links' tokens (spotify_tokens), as the other logins are, under CREDENTIAL_ENCRYPTION_KEY.

The tokens move to refresh_token_encrypted and access_token_encrypted, each existing one encrypted on the way. Needs
the key while there are links. A broker from before it can't read the new columns, so rolling back a release means
restoring the copy of the database made before migrating (db._back_up).

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-19 02:00:00.000000

"""

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op
from cryptography.fernet import Fernet
from flask import current_app

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0059"
down_revision: str | Sequence[str] | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic looks these up by name, so export them rather than leave them looking unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "downgrade", "revision", "upgrade"]


def upgrade() -> None:
    """Add the encrypted columns, encrypt each link's tokens into them, and drop the plaintext ones."""
    _move_tokens("refresh_token", "access_token", "refresh_token_encrypted", "access_token_encrypted", encrypt=True)


def downgrade() -> None:
    """Bring back the plaintext columns, with each link's tokens decrypted into them."""
    _move_tokens("refresh_token_encrypted", "access_token_encrypted", "refresh_token", "access_token", encrypt=False)


def _move_tokens(old_refresh: str, old_access: str, new_refresh: str, new_access: str, *, encrypt: bool) -> None:
    connection = op.get_bind()
    select = f"SELECT user_id, {old_refresh}, {old_access} FROM spotify_tokens"  # noqa: S608 -- names from this file
    update = f"UPDATE spotify_tokens SET {new_refresh} = :refresh, {new_access} = :access WHERE user_id = :user"  # noqa: S608
    rows = connection.execute(sa.text(select)).all()
    key = current_app.config.get("CREDENTIAL_ENCRYPTION_KEY")
    if rows and not key:
        msg = "CREDENTIAL_ENCRYPTION_KEY is needed to move the Spotify links' tokens"
        raise RuntimeError(msg)
    fernet = Fernet(key) if key else None

    def convert(value: str | None) -> str | None:
        if value is None or fernet is None:
            return None
        return (fernet.encrypt(value.encode()) if encrypt else fernet.decrypt(value.encode())).decode()

    with op.batch_alter_table("spotify_tokens") as batch:
        batch.add_column(sa.Column(new_refresh, sa.String()))
        batch.add_column(sa.Column(new_access, sa.String()))
    for user_id, refresh_token, access_token in rows:
        connection.execute(
            sa.text(update), {"user": user_id, "refresh": convert(refresh_token), "access": convert(access_token)}
        )
    with op.batch_alter_table("spotify_tokens") as batch:
        batch.alter_column(new_refresh, existing_type=sa.String(), nullable=False)
        batch.drop_column(old_refresh)
        batch.drop_column(old_access)
