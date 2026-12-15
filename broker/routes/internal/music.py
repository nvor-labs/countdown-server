"""The internal API of the music provider (broker/providers/music.py), at /internal/providers/music.

What the provider needs from the database, so it never opens it: which screens show music (targets), a Spotify access
token for each (spotify-token, refreshed here), the Apple Music tokens (apple-music-token, the developer token signed
here), and the log of Apple Music plays the top lists are counted from (apple-music-plays). The Spotify refresh token
and the MusicKit key never leave the broker.

Each route takes require_internal_auth (broker/internal_auth.py). A screen whose owner hasn't linked the service is a
404 with the error `not_linked`, which the provider tells apart from a route that isn't there (a broker older than it).
Nothing here logs a token, a song or what Spotify or Apple answered.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, TypeIs

import requests
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import or_, select

from broker.clients import apple_music, spotify
from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig, SpotifyToken
from broker.services import music

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("music", __name__, url_prefix="/music")

SPOTIFY = "spotify"
APPLE_MUSIC = "apple_music"
# The top lists as the renderer's top pages show them: over Spotify's time ranges, five of each (music_top.json).
TIME_RANGES = ("long_term", "short_term")
TOP_TYPES = ("tracks", "artists")
TOP_LIMIT = 5


def _not_linked() -> ResponseReturnValue:
    return jsonify(error="not_linked"), HTTPStatus.NOT_FOUND


def _bad_request(message: str) -> ResponseReturnValue:
    return jsonify(error=message), HTTPStatus.BAD_REQUEST


@bp.get("/targets")
@require_internal_auth
def targets() -> ResponseReturnValue:
    """Answer the screens to fetch, by device id: {"targets": [{"device_id": ..., "services": [...]}]}.

    Spotify when it's switched on and linked to the screen's owner's account (unlinked, there's nothing to fetch);
    Apple Music whenever it's switched on, as one not connected is fetched as "nothing playing".
    """
    rows = db.session.execute(
        select(
            DeviceConfig.device_id,
            DeviceConfig.spotify_enabled,
            DeviceConfig.apple_music_enabled,
            SpotifyToken.user_id.is_not(None),
        )
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .outerjoin(SpotifyToken, SpotifyToken.user_id == Device.owner)
        .where(or_(DeviceConfig.spotify_enabled, DeviceConfig.apple_music_enabled))
        .order_by(DeviceConfig.device_id)
    ).all()
    wanted = []
    for device_id, spotify_enabled, apple_music_enabled, linked in rows:
        services = ([SPOTIFY] if spotify_enabled and linked else []) + ([APPLE_MUSIC] if apple_music_enabled else [])
        if services:
            wanted.append({"device_id": device_id, "services": services})
    return jsonify(targets=wanted)


@bp.post("/devices/<device_id>/spotify-token")
@require_internal_auth
def spotify_token(device_id: str) -> ResponseReturnValue:
    """Answer an access token for the screen's owner's Spotify, refreshed first if it's about to expire.

    The body may ask for `{"force_refresh": true}`, for when Spotify refused the token it was given. 404 `not_linked`
    when the owner hasn't linked Spotify, and 502 `spotify_unavailable` when Spotify won't refresh it (a revoked
    link, say).
    """
    body = request.get_json(silent=True)
    body = {} if body is None else body
    force_refresh = body.get("force_refresh", False) if isinstance(body, dict) else None
    if not isinstance(force_refresh, bool):
        return _bad_request("force_refresh must be true or false")
    try:
        access_token = spotify.provider_token(device_id, force_refresh=force_refresh)
    except requests.RequestException as error:
        # Its type only: the error's text may carry the request, and so the refresh token.
        current_app.logger.warning("Spotify didn't refresh a screen's token for its provider: %s", type(error).__name__)
        return jsonify(error="spotify_unavailable"), HTTPStatus.BAD_GATEWAY
    if access_token is None:
        return _not_linked()
    return jsonify(access_token=access_token)


@bp.post("/devices/<device_id>/apple-music-token")
@require_internal_auth
def apple_music_token(device_id: str) -> ResponseReturnValue:
    """Answer the tokens Apple Music's web API takes for the screen's owner: a developer token and their user token.

    404 `not_linked` when the owner hasn't connected Apple Music (or Apple refused their token), and 404
    `not_configured` when this broker has no MusicKit key to sign a developer token with.
    """
    if not apple_music.configured():
        return jsonify(error="not_configured"), HTTPStatus.NOT_FOUND
    stored = apple_music.linked_token(device_id)
    if stored is None or (user_token := stored.token) is None:
        return _not_linked()
    return jsonify(developer_token=apple_music.developer_token(), user_token=user_token)


@bp.delete("/devices/<device_id>/apple-music-token")
@require_internal_auth
def forget_apple_music_token(device_id: str) -> ResponseReturnValue:
    """Forget the owner's Apple Music token, which Apple refused (401 or 403): their settings page then asks again.

    Their play log and where it got to stay. 404 `not_linked` when there's no token to forget.
    """
    stored = apple_music.linked_token(device_id)
    if stored is None:
        return _not_linked()
    apple_music.forget(stored)
    return "", HTTPStatus.NO_CONTENT


@bp.post("/devices/<device_id>/apple-music-plays")
@require_internal_auth
def apple_music_plays(device_id: str) -> ResponseReturnValue:
    """Log the new plays in Apple's recently played list, and answer the top lists counted from the log.

    The body is `{"songs": [...], "top": true}`: Apple's song resources as /me/recent/played/tracks handed them over,
    newest first, whose new plays are logged (apple_music.record_plays), and whether to answer the top lists, in the
    shape of Spotify's /me/top over each of TIME_RANGES (`{"top": null}` when not asked). 404 `not_linked` when the
    owner hasn't connected Apple Music.
    """
    body = request.get_json(silent=True)
    songs = body.get("songs") if isinstance(body, dict) else None
    want_top = body.get("top", True) if isinstance(body, dict) else None
    if not _are_songs(songs):
        return _bad_request("songs must be Apple Music's song resources")
    if not isinstance(want_top, bool):
        return _bad_request("top must be true or false")
    stored = apple_music.linked_token(device_id)
    if stored is None:
        return _not_linked()
    apple_music.record_plays(stored, songs)
    if not want_top:
        return jsonify(top=None)
    return jsonify(
        top={
            time_range: {type_: music.apple_music_top(device_id, type_, time_range, TOP_LIMIT) for type_ in TOP_TYPES}
            for time_range in TIME_RANGES
        }
    )


def _are_songs(songs: Any) -> TypeIs[list[dict]]:  # noqa: ANN401 -- any JSON value
    """Return whether `songs` is a list of song resources, as far as the log reads them: an id, and attributes."""
    return isinstance(songs, list) and all(
        isinstance(song, dict) and isinstance(song.get("id"), str) and isinstance(song.get("attributes", {}), dict)
        for song in songs
    )
