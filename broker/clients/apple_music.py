"""Apple Music's tokens, which the broker keeps, and the log of plays its top lists are counted from.

Apple Music's web API has no now playing, no queue and no top tracks or artists: only the tracks played recently,
newest first and without times. So the music area gets the last played track and the ones before it, and the top lists
are counted from the plays this broker has seen (see record_plays), all in Spotify's shapes.

Calls need two tokens: a developer token, which the broker signs itself with the MusicKit key from the owner's Apple
Developer account (APPLE_MUSIC_*), and the listener's Music User Token, which MusicKit JS gets on the settings page
when they sign in to Apple. The music provider reads the recently played list with both (apple_music_api.py, which
needs neither this module nor the database), which the broker hands it, and the broker logs the plays it posts back
(broker/routes/internal/music.py).
"""

import base64
import json
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from flask import current_app
from sqlalchemy import select

from broker.clients.apple_music_api import as_track, new_plays
from broker.db import db
from broker.models import AppleMusicPlay, AppleMusicToken
from broker.services import accounts

# How far back the top lists count, by Spotify's time_range names.
TIME_RANGES = {"short_term": timedelta(weeks=4), "medium_term": timedelta(days=183), "long_term": timedelta(days=365)}
# A developer token may last up to six months; a fresh one each half day keeps a leaked one short-lived.
DEVELOPER_TOKEN_LIFETIME = timedelta(hours=12)

_developer_token: tuple[str, float] | None = None


def configured() -> bool:
    """Whether this broker has a MusicKit key to sign developer tokens with."""
    return all(
        current_app.config[key] for key in ("APPLE_MUSIC_TEAM_ID", "APPLE_MUSIC_KEY_ID", "APPLE_MUSIC_PRIVATE_KEY")
    )


def linked(device_id: str) -> bool:
    """Whether the device's owner's account has an Apple Music token that Apple hasn't refused."""
    user_id = accounts.owner(device_id)
    return user_id is not None and account_linked(user_id)


def linked_token(device_id: str) -> AppleMusicToken | None:
    """Return the device's owner's Apple Music token row, if it has a token Apple hasn't refused; else None."""
    user_id = accounts.owner(device_id)
    stored = db.session.get(AppleMusicToken, user_id) if user_id is not None else None
    return stored if stored is not None and stored.token_encrypted is not None else None


def forget(stored: AppleMusicToken) -> None:
    """Forget the token Apple refused, so the settings page asks to connect again.

    The log and where it got to stay, so connecting again carries on rather than counting the same plays twice.
    """
    stored.token = None
    db.session.commit()


def account_linked(user_id: str) -> bool:
    """Whether the user's account has an Apple Music token that Apple hasn't refused."""
    stored = db.session.get(AppleMusicToken, user_id)
    return stored is not None and stored.token_encrypted is not None


def developer_token() -> str:
    """Return a developer token: a JWT signed with ES256 by the MusicKit key, reused until it is half spent."""
    global _developer_token  # noqa: PLW0603 -- one token for the whole process, like a connection pool
    now = time.time()
    if _developer_token is not None and _developer_token[1] - DEVELOPER_TOKEN_LIFETIME.total_seconds() / 2 > now:
        return _developer_token[0]
    expires = now + DEVELOPER_TOKEN_LIFETIME.total_seconds()
    header = {"alg": "ES256", "kid": current_app.config["APPLE_MUSIC_KEY_ID"]}
    claims = {"iss": current_app.config["APPLE_MUSIC_TEAM_ID"], "iat": int(now), "exp": int(expires)}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    key = serialization.load_pem_private_key(current_app.config["APPLE_MUSIC_PRIVATE_KEY"].encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        msg = "APPLE_MUSIC_PRIVATE_KEY is not a MusicKit (P-256) key"
        raise TypeError(msg)
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    token = f"{signing_input}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    _developer_token = (token, expires)
    return token


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def record_plays(stored: AppleMusicToken, songs: list[dict]) -> None:
    """Log the plays in `songs` that weren't in the list last time, so the top lists can be counted."""
    ids = [song["id"] for song in songs]
    now = datetime.now(UTC)
    by_id = {song["id"]: song for song in songs}
    new = new_plays(stored.seen_ids or [], ids)
    # Oldest first, a second apart, so the log keeps their order.
    for offset, song_id in enumerate(reversed(new)):
        attributes = by_id[song_id].get("attributes", {})
        db.session.add(
            AppleMusicPlay(
                user_id=stored.user_id,
                played_at=now - timedelta(seconds=len(new) - offset),
                song_id=song_id,
                track=as_track(by_id[song_id]),
                artist=attributes.get("artistName", ""),
            )
        )
    stored.seen_ids = ids
    db.session.commit()


def top(device_id: str, type_: str, time_range: str, limit: int) -> dict[str, list[dict]]:
    """Return the most played tracks or artists (`type_`) over `time_range`, in the shape of Spotify's /me/top.

    Counted from the plays logged since the listener connected; an empty list when Apple Music isn't connected.
    """
    user_id = accounts.owner(device_id)
    if user_id is None or not account_linked(user_id):
        return {"items": []}
    since = datetime.now(UTC) - TIME_RANGES.get(time_range, TIME_RANGES["medium_term"])
    plays = db.session.scalars(
        select(AppleMusicPlay)
        .where(AppleMusicPlay.user_id == user_id, AppleMusicPlay.played_at >= since)
        .order_by(AppleMusicPlay.played_at.desc())
    ).all()
    if type_ == "artists":
        counts = Counter(play.artist for play in plays if play.artist)
        return {"items": [{"name": artist} for artist, _ in counts.most_common(limit)]}
    counts = Counter(play.song_id for play in plays)
    # The newest play of each song carries its details; most_common keeps the first seen of a tie, the newest.
    tracks = {}
    for play in plays:
        tracks.setdefault(play.song_id, play.track)
    return {"items": [tracks[song_id] for song_id, _ in counts.most_common(limit)]}
