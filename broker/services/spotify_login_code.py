"""A touchscreen's one-time Spotify login code: the passwordless code its owner typed on the phone, for it to fetch.

Spotify's passwordless sign-in emails or texts the owner a six-digit code. They type it into the phone wizard
(routes/setup_api.py), which leaves it here; the touchscreen fetches it (routes/devices.py) and finishes signing a
person in to Spotify with it, instead of a code to scan (services/spotify_sign_in.py).

1. The owner's phone deposits the code (deposit), over any the touchscreen had.
2. The touchscreen takes it (take) and it's gone: single-use, and answered once.

A touchscreen is only ever answered the code left for it. The code is encrypted at rest, lasts a few minutes, and is
never logged. It goes when the device changes hands or is unpaired (forget): it was its last owner's.
"""

import logging
import re
from datetime import UTC, datetime, timedelta

from cryptography.fernet import InvalidToken
from sqlalchemy import delete

from broker.db import db
from broker.models import Device, SpotifyLoginCode

logger = logging.getLogger(__name__)

# As short as Spotify's code is good for: time to read it off a phone and type it in, no more.
TTL = timedelta(minutes=5)
# What a Spotify passwordless login code is: six digits. The touchscreen submits nothing else, so a code with anything
# else in it would only be refused.
_CODE = re.compile(r"[0-9]{6}")


def code_from(typed: str) -> str | None:
    """Return the six-digit code in what the owner typed, or None if it can't be one.

    The owner may type or paste it with spaces around it, which str.strip() removes.
    """
    code = typed.strip()
    return code if _CODE.fullmatch(code) else None


def deposit(device_id: str, code: str) -> None:
    """Keep `code` as the touchscreen's one login code, over any it had, and commit. The code is never logged.

    Also clears every device's lapsed codes.
    """
    now = datetime.now(UTC)
    db.session.execute(delete(SpotifyLoginCode).where(SpotifyLoginCode.expires_at < now))
    saved = db.session.get(SpotifyLoginCode, device_id)
    if saved is None:
        saved = SpotifyLoginCode(device_id=device_id)
        db.session.add(saved)
    saved.code = code
    saved.expires_at = now + TTL
    db.session.commit()


def take(device_id: str) -> str | None:
    """Return the touchscreen's login code and remove it, so it's answered once; None if there's none or it lapsed.

    A code that won't decrypt is as good as none (CREDENTIAL_ENCRYPTION_KEY changed since it was left): it's dropped
    and None returned. The row is removed either way, as a spent, lapsed or unreadable code is no use again.
    """
    saved = db.session.get(SpotifyLoginCode, device_id)
    if saved is None:
        return None
    code: str | None = None
    if saved.expires_at >= datetime.now(UTC):
        try:
            code = saved.code
        except InvalidToken:
            logger.warning("A stored Spotify login code won't decrypt; it has to be left again")
    db.session.delete(saved)
    db.session.commit()
    return code


def forget(device: Device) -> None:
    """Drop the device's login code (not committed): for one that changes hands or is unpaired."""
    device.spotify_login_code = None
