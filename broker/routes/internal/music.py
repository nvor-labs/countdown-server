"""The internal API of the music provider (countdown's, countdown_providers/music), at /internal/providers/music.

What the provider needs from the database, so it never opens it: which screens show music (targets) and a Spotify
access token for each (spotify-token, refreshed here). The Spotify refresh token never leaves the broker.

Each route takes require_internal_auth (broker/internal_auth.py), as the music provider's. A screen whose owner hasn't
linked the service is a 404 with the error `not_linked`, which the provider tells apart from a route that isn't there
(a broker older than it). Nothing here logs a token or what Spotify answered.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import requests
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import select

from broker.clients import spotify
from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig, SpotifyToken

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("music", __name__, url_prefix="/music")

SPOTIFY = "spotify"


def _not_linked() -> ResponseReturnValue:
    return jsonify(error="not_linked"), HTTPStatus.NOT_FOUND


def _bad_request(message: str) -> ResponseReturnValue:
    return jsonify(error=message), HTTPStatus.BAD_REQUEST


@bp.get("/targets")
@require_internal_auth("music")
def targets() -> ResponseReturnValue:
    """Answer the screens to fetch, by device id: {"targets": [{"device_id": ..., "services": ["spotify"]}]}.

    The screens with Spotify switched on and linked to their owner's account (unlinked, there's nothing to fetch).
    """
    device_ids = db.session.scalars(
        select(DeviceConfig.device_id)
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .join(SpotifyToken, SpotifyToken.user_id == Device.owner)
        .where(DeviceConfig.spotify_enabled)
        .order_by(DeviceConfig.device_id)
    ).all()
    return jsonify(targets=[{"device_id": device_id, "services": [SPOTIFY]} for device_id in device_ids])


@bp.post("/devices/<device_id>/spotify-token")
@require_internal_auth("music")
def spotify_token(device_id: str) -> ResponseReturnValue:
    """Answer an access token for the screen's owner's Spotify, refreshed first if it's about to expire.

    The body may ask for `{"force_refresh": true}`, for when Spotify refused the token it was given. 404 `not_linked`
    when the owner hasn't linked Spotify, and 502 `spotify_unavailable` when Spotify won't refresh it (a revoked
    link, say).
    """
    body = request.get_json(silent=True) if request.get_data() else {}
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
