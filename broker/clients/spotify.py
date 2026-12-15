"""Talks to Spotify on a device's behalf: the OAuth token exchange, keeping its tokens fresh, and the Web API calls.

The tokens are its owner's account's (services/accounts.py): one link serves all their screens. They are kept and
refreshed in the broker alone; the Web API calls take an access token and touch nothing else, so the music provider
makes them with the one the broker hands it (broker/routes/internal/music.py).
"""

import threading
import urllib.parse
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

import requests
from countdown_api.models import SpotifyAccessToken
from flask import current_app

from broker.db import db
from broker.models import SpotifyToken
from broker.services import accounts

# What a touchscreen (the Max Mix) plays and browses with, through its Web Playback SDK and the Web API.
TOUCHSCREEN_SCOPES = frozenset(
    {
        "streaming",
        "user-read-email",
        "user-read-private",
        "user-read-playback-state",
        "user-modify-playback-state",
        "user-read-currently-playing",
        "user-library-read",
        "user-read-recently-played",
        "playlist-read-private",
    }
)
# A touchscreen gets a token with at least this long left, so it isn't back for another at once.
TOUCHSCREEN_TOKEN_MARGIN_S = 600
# The music provider gets a token with at least this long left: it calls Spotify with it for a whole screen's cycle.
PROVIDER_TOKEN_MARGIN_S = 60
# One link serves every screen of the account, so it asks for what the music panel reads and a touchscreen plays with.
SCOPE = " ".join(sorted(TOUCHSCREEN_SCOPES | {"user-top-read"}))
AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105 -- a URL, not a password

# Each account's refresh lock (_refresh_lock), and the lock that guards making them.
_refresh_locks: dict[str, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def authorize_url(state: str) -> str:
    """Return the URL that sends the browser to Spotify's consent page, carrying `state` to the callback."""
    params = {
        "client_id": current_app.config["SPOTIFY_CLIENT_ID"],
        "response_type": "code",
        "redirect_uri": current_app.config["SPOTIFY_REDIRECT_URI"],
        "scope": SCOPE,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def exchange_code(user_id: str, code: str | None) -> None:
    """Swap the code from Spotify's OAuth callback for tokens and store them against the user's account."""
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": current_app.config["SPOTIFY_REDIRECT_URI"],
        },
        auth=_client_credentials(),
        timeout=10,
    )
    response.raise_for_status()
    _store_tokens(user_id, response.json())


def _client_credentials() -> tuple[str, str]:
    return current_app.config["SPOTIFY_CLIENT_ID"], current_app.config["SPOTIFY_CLIENT_SECRET"]


def _store_tokens(user_id: str, payload: dict) -> None:
    expires_at = datetime.now(UTC).timestamp() + payload["expires_in"]
    refresh_token = payload.get("refresh_token") or _existing_refresh_token(user_id)
    if refresh_token is None:
        # Spotify sends one with an account's first tokens, and the row keeps it from then on.
        msg = "Spotify sent no refresh token and the account has none stored"
        raise ValueError(msg)

    token = db.session.get(SpotifyToken, user_id) or SpotifyToken(user_id=user_id)
    token.refresh_token = refresh_token
    token.access_token = payload["access_token"]
    token.expires_at = expires_at
    # A refresh's answer may leave it out, which means the scopes are as they were.
    token.scope = payload.get("scope") or token.scope
    db.session.add(token)
    db.session.commit()


def _existing_refresh_token(user_id: str) -> str | None:
    token = db.session.get(SpotifyToken, user_id)
    return token.refresh_token if token else None


def _refresh_access_token(user_id: str, refresh_token: str) -> str:
    response = requests.post(
        TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        auth=_client_credentials(),
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    _store_tokens(user_id, payload)
    return payload["access_token"]


def _get_access_token(device_id: str, margin: float = 30, *, force: bool = False) -> str | None:
    """Return a valid access token for the device's owner's Spotify, refreshing it if it has under `margin` s left.

    Refreshed whatever it has left if `force`. None when their account hasn't linked Spotify (or nobody owns the
    device).
    """
    user_id = accounts.owner(device_id)
    if user_id is None:
        return None
    with _refresh_lock(user_id):
        # Read again under the lock, not from the session's cache: another thread may have just refreshed it.
        token = db.session.get(SpotifyToken, user_id, populate_existing=True)
        if token is None:
            return None
        if force or token.expires_at is None or token.expires_at - margin < datetime.now(UTC).timestamp():
            return _refresh_access_token(user_id, token.refresh_token)
        return token.access_token


def _refresh_lock(user_id: str) -> threading.Lock:
    """Return the lock that one account's refreshes take, so only one thread at a time refreshes its token.

    Spotify may send a new refresh token with a refresh, replacing the one sent with it: two at once could leave the
    stored one dead. So a touchscreen's token (GET /api/devices/spotify/token) and the music provider's
    (POST /internal/providers/music/devices/<id>/spotify-token) wait for each other, and the one that waited finds
    the token the other got. In-process locks are enough, as the broker runs one process (gunicorn.conf.py).
    """
    with _refresh_locks_guard:
        return _refresh_locks.setdefault(user_id, threading.Lock())


def provider_token(device_id: str, *, force_refresh: bool = False) -> str | None:
    """Return an access token for the music provider to call Spotify with for the device, refreshed if it's due.

    Refreshed whatever it has left if `force_refresh` (Spotify refused it). None when the device's owner hasn't
    linked Spotify. The refresh token never leaves the broker. Raises requests.RequestException if Spotify can't
    refresh it.
    """
    return _get_access_token(device_id, PROVIDER_TOKEN_MARGIN_S, force=force_refresh)


def lacks_touchscreen_scopes(token: SpotifyToken) -> bool:
    """Whether the link was made without what a touchscreen plays with (made before it was asked for, if unknown)."""
    return not set((token.scope or "").split()) >= TOUCHSCREEN_SCOPES


def touchscreen_token(device_id: str) -> SpotifyAccessToken | None:
    """Return an access token for a touchscreen to play its owner's Spotify with, renewed if it's about to expire.

    None when the owner's account hasn't linked Spotify. The refresh token never leaves the broker. Raises
    requests.RequestException if Spotify can't renew it.
    """
    access_token = _get_access_token(device_id, margin=TOUCHSCREEN_TOKEN_MARGIN_S)
    user_id = accounts.owner(device_id)
    token = db.session.get(SpotifyToken, user_id) if user_id is not None else None
    if access_token is None or token is None:
        return None
    expires_in = max(0, int((token.expires_at or 0) - datetime.now(UTC).timestamp()))
    return SpotifyAccessToken(
        access_token=access_token,
        token_type="Bearer",  # noqa: S106 -- the scheme's name, not a password
        expires_in=expires_in,
        scope=token.scope or "",
    )


API_URL = "https://api.spotify.com/v1"


def get_queue(access_token: str) -> dict[str, Any]:
    """Return Spotify's /me/player/queue: what's playing and what's up next, with `currently_playing` and `queue`.

    {} when nothing is playing (204). Raises requests.HTTPError for an error answer: a 401 when Spotify refused the
    token, a 429 when it's rate-limiting the app.
    """
    return _get("/me/player/queue", access_token)


def get_currently_playing(access_token: str) -> dict[str, Any]:
    """Return Spotify's /me/player/currently-playing: the track, `progress_ms` and `is_playing`.

    {} when nothing is playing (204). Much cheaper than the queue, so the music provider asks it every few seconds
    while something plays. Raises requests.HTTPError for an error answer.
    """
    return _get("/me/player/currently-playing", access_token)


def get_users_top_items(access_token: str, type_: str, params: dict[str, str]) -> dict[str, Any]:
    """Return Spotify's top artists or tracks (`type_`), as its paging object (`items`, `total`, ...).

    {} for a 204. Raises requests.HTTPError for an error answer.
    """
    return _get(f"/me/top/{type_}", access_token, params)


def _get(path: str, access_token: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    """GET a Web API path with `access_token` and return its JSON; {} for an empty answer (204)."""
    response = requests.get(
        f"{API_URL}{path}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
        params=params,
    )
    if response.status_code == HTTPStatus.NO_CONTENT or not response.content:
        return {}
    response.raise_for_status()
    return response.json()
