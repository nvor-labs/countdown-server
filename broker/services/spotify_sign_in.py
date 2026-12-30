"""A touchscreen's people sign in to Spotify on their phones, not on its screen.

1. The touchscreen makes a PKCE verifier (RFC 7636) and keeps it. It asks for a sign-in with the verifier's challenge,
   its Spotify app's client id and its scopes (start), and shows the settings site's /spotify/sign-in for it as a
   code to scan.
2. The phone opens that, and is sent on to Spotify (authorize_url), with the sign-in's id as the state and the
   settings site's callback as the redirect address. For someone new to the touchscreen it goes by way of Spotify's
   sign-out: Spotify lets an account that has approved the app before straight through, so a phone whose browser is
   still signed in as someone already on the touchscreen would otherwise sign them in again in the new person's place.
3. Spotify sends the phone back to the callback, which keeps Spotify's code or error (finish).
4. The touchscreen asks for it (take), once, and exchanges the code at Spotify with its own verifier.

A touchscreen being set up reports its first sign-in's challenge ahead of time, and the broker makes that sign-in
itself when its owner's phone gets there (services/touchscreen_setup.py); the rest is the same. It can also start one
of its own meanwhile, which it opens on its own screen.

The server never sees the verifier or a token: what it keeps for a sign-in is no use without the touchscreen. An id is
32 random hex digits that last ten minutes, so it can't be guessed, and all it lets anyone do is sign in to Spotify
for that touchscreen, as the person holding the phone.
"""

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from flask import current_app, url_for
from sqlalchemy import delete

from broker.db import db
from broker.models import Device, SpotifySignIn

# As long as a pairing code: time to pick up a phone and sign in.
TTL = timedelta(minutes=10)
# 16 random bytes as hex, the contract's SpotifySignInId.
ID_BYTES = 16
ID_RE = re.compile(r"^[0-9a-f]{32}$")
AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
# Signs the browser out of Spotify and sends it on to `continue`, which may be another of accounts.spotify.com's pages.
LOGOUT_URL = "https://accounts.spotify.com/logout"
# The longest code or error kept from Spotify: far more than either is, and short enough to turn away junk.
MAX_ANSWER = 2048

type Status = Literal["waiting", "done", "failed"]


def is_id(value: object) -> bool:
    """Whether `value` is shaped like a sign-in's id (the contract's SpotifySignInId)."""
    return isinstance(value, str) and ID_RE.match(value) is not None


def callback_uri() -> str:
    """Return the settings site's callback, the redirect address a sign-in is made and exchanged with.

    On SITE_URL where that is set, so it is the same whichever of the broker's names the request came by.
    """
    if site := current_app.config["SITE_URL"]:
        return site + url_for("spotify_sign_in_page.callback")
    return url_for("spotify_sign_in_page.callback", _external=True)


def start(  # noqa: PLR0913 -- what the touchscreen asked for, each kept as it is
    device: Device,
    client_id: str,
    code_challenge: str,
    scope: str,
    redirect_uri: str,
    *,
    someone_new: bool = False,
) -> SpotifySignIn:
    """Make and commit a sign-in for the touchscreen. Also clears every device's lapsed ones."""
    now = datetime.now(UTC)
    db.session.execute(delete(SpotifySignIn).where(SpotifySignIn.expires_at < now))
    sign_in = SpotifySignIn(
        id=secrets.token_hex(ID_BYTES),
        device_id=device.device_id,
        client_id=client_id,
        code_challenge=code_challenge,
        scope=scope,
        redirect_uri=redirect_uri,
        someone_new=someone_new,
        expires_at=now + TTL,
    )
    db.session.add(sign_in)
    db.session.commit()
    return sign_in


def open_sign_in(sign_in_id: str) -> SpotifySignIn | None:
    """Return the sign-in with that id if the phone can still use it: it hasn't lapsed or been answered."""
    if not is_id(sign_in_id):
        return None
    found = db.session.get(SpotifySignIn, sign_in_id)
    if found is None or found.expires_at < datetime.now(UTC) or found.code or found.error:
        return None
    return found


def authorize_url(sign_in: SpotifySignIn) -> str:
    """Spotify's sign-in page for the sign-in, as the touchscreen asked for it; by way of its sign-out if new."""
    query = {
        "response_type": "code",
        "client_id": sign_in.client_id,
        "redirect_uri": sign_in.redirect_uri,
        "state": sign_in.id,
        "code_challenge_method": "S256",
        "code_challenge": sign_in.code_challenge,
        "scope": sign_in.scope,
    }
    authorize = f"{AUTHORIZE_URL}?{urlencode(query)}"
    return f"{LOGOUT_URL}?{urlencode({'continue': authorize})}" if sign_in.someone_new else authorize


def finish(state: str, code: str, error: str) -> tuple[str, str] | None:
    """Keep Spotify's code, or its error, for the sign-in `state` names; return its device id and code challenge.

    None if there's no open sign-in for it.
    """
    sign_in = open_sign_in(state)
    code, error = code[:MAX_ANSWER], error[:MAX_ANSWER]
    if sign_in is None or not (code or error):
        return None
    if error:
        sign_in.error = error
    else:
        sign_in.code = code
    # Read before the commit: the touchscreen may take the sign-in, which deletes it, right after.
    finished = (sign_in.device_id, sign_in.code_challenge)
    db.session.commit()
    return finished


def take(device_id: str, sign_in_id: str) -> tuple[Status, str | None] | None:
    """Return where the touchscreen's sign-in stands, with Spotify's code or error; None if there's no such one.

    An answered sign-in is deleted as it's taken, so its code is answered once.
    """
    if not is_id(sign_in_id):
        return None
    sign_in = db.session.get(SpotifySignIn, sign_in_id)
    if sign_in is None or sign_in.device_id != device_id or sign_in.expires_at < datetime.now(UTC):
        return None
    if not (sign_in.code or sign_in.error):
        return "waiting", None
    answer: tuple[Status, str | None] = ("done", sign_in.code) if sign_in.code else ("failed", sign_in.error)
    db.session.delete(sign_in)
    db.session.commit()
    return answer
