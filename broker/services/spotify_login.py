"""What a touchscreen signs its owner in to Spotify with on its own screen: their email, then the code Spotify sends.

Spotify's passwordless sign-in takes an email and emails or texts a six-digit code. The owner types both into the
phone wizard (routes/setup_api.py), which leaves them here; the touchscreen fetches each (routes/devices.py) and types
it into Spotify's page, instead of the owner signing in on the phone (services/spotify_sign_in.py).

1. The owner's phone deposits the email or the code (deposit), over any of that kind the touchscreen had.
2. The touchscreen takes it (take) and it's gone: answered once.

A touchscreen is only ever answered what was left for it. Both are encrypted at rest, last a few minutes, and are
never logged. They go when the device changes hands or is unpaired (forget): they were its last owner's.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from cryptography.fernet import InvalidToken
from sqlalchemy import delete

from broker.db import db
from broker.models import Device, SpotifyLogin

logger = logging.getLogger(__name__)

type Kind = Literal["email", "code"]

# As short as Spotify's code is good for: time to read it off a phone and type it in, no more.
TTL = timedelta(minutes=5)
# What each is. The touchscreen types nothing else into Spotify's page: a code of six digits, and an email address of
# printable ASCII with no spaces (the contract's SpotifyLoginEmail).
_SHAPES: dict[Kind, re.Pattern[str]] = {
    "code": re.compile(r"[0-9]{6}"),
    "email": re.compile(r"(?=.{3,254}\Z)[!-?A-~]+@[!-?A-~]+"),
}


def read(kind: Kind, typed: str) -> str | None:
    """Return the email or the code in what the owner typed, or None if it can't be one.

    The owner may type or paste it with spaces around it, which str.strip() removes.
    """
    value = typed.strip()
    return value if _SHAPES[kind].fullmatch(value) else None


def deposit(device_id: str, kind: Kind, value: str) -> None:
    """Keep `value` as the touchscreen's one email or code, over any it had, and commit. It is never logged.

    Also clears every device's lapsed ones.
    """
    now = datetime.now(UTC)
    db.session.execute(delete(SpotifyLogin).where(SpotifyLogin.expires_at < now))
    saved = db.session.get(SpotifyLogin, (device_id, kind))
    if saved is None:
        saved = SpotifyLogin(device_id=device_id, kind=kind)
        db.session.add(saved)
    saved.value = value
    saved.expires_at = now + TTL
    db.session.commit()


def take(device_id: str, kind: Kind) -> str | None:
    """Return the touchscreen's email or code and remove it, so it's answered once; None if there's none or it lapsed.

    One that won't decrypt is as good as none (CREDENTIAL_ENCRYPTION_KEY changed since it was left): it's dropped and
    None returned. The row is removed either way, as a spent, lapsed or unreadable one is no use again.
    """
    saved = db.session.get(SpotifyLogin, (device_id, kind))
    if saved is None:
        return None
    value: str | None = None
    if saved.expires_at >= datetime.now(UTC):
        try:
            value = saved.value
        except InvalidToken:
            logger.warning("A stored Spotify login %s won't decrypt; it has to be left again", kind)
    db.session.delete(saved)
    db.session.commit()
    return value


def forget(device: Device) -> None:
    """Drop the device's email and code (not committed): for one that changes hands or is unpaired."""
    device.spotify_logins.clear()
