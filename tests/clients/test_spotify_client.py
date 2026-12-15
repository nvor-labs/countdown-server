"""Spotify's client (broker/clients/spotify.py): the Web API calls, made with an access token, and its refresh.

The Web API calls need nothing but the token (no app, no database): the music provider makes them with the one the
broker hands it.
"""

import time
from unittest.mock import Mock, patch

import pytest
import requests

from broker.clients import spotify as spotify_module
from broker.db import db
from broker.models import SpotifyToken
from tests.conftest import account_of


def _mock_response(json_data=None, status_code=200, content=b"{}"):
    response = Mock()
    response.status_code = status_code
    response.content = content if json_data is None else b"non-empty"
    response.json.return_value = json_data or {}
    response.raise_for_status = Mock()
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status_code}", response=response)
    return response


def test_get_queue_passes_through_spotify_response():
    payload = {
        "currently_playing": {"name": "Now"},
        "queue": [
            {
                "type": "track",
                "name": "Song",
                "artists": [{"name": "A"}, {"name": "B"}],
                "album": {
                    "name": "Album",
                    "images": [{"height": 300, "url": "https://big"}, {"height": 64, "url": "https://small"}],
                },
            },
            {
                "type": "episode",
                "name": "Episode",
                "show": {"name": "Show", "publisher": "Pub", "images": [{"height": 64, "url": "https://show"}]},
                "images": [],
            },
        ],
    }

    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(payload)) as mocked:
        queue = spotify_module.get_queue("access")

    assert mocked.call_args.args[0] == "https://api.spotify.com/v1/me/player/queue"
    assert mocked.call_args.kwargs["headers"] == {"Authorization": "Bearer access"}
    assert queue == payload


def test_get_queue_returns_empty_on_204():
    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(status_code=204, content=b"")):
        assert spotify_module.get_queue("access") == {}


def test_get_currently_playing_passes_through_spotify_response():
    payload = {"is_playing": True, "progress_ms": 61234, "item": {"id": "tab01", "name": "Espresso"}}

    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(payload)) as mocked:
        playing = spotify_module.get_currently_playing("access")

    assert mocked.call_args.args[0] == "https://api.spotify.com/v1/me/player/currently-playing"
    assert mocked.call_args.kwargs["headers"] == {"Authorization": "Bearer access"}
    assert playing == payload


def test_get_currently_playing_returns_empty_on_204():
    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(status_code=204, content=b"")):
        assert spotify_module.get_currently_playing("access") == {}


def test_get_users_top_items_passes_type_and_params_and_returns_raw_response():
    payload = {"items": [{"name": "Song", "popularity": 50}], "total": 1}

    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(payload)) as mocked:
        result = spotify_module.get_users_top_items("access", "tracks", {"limit": "5"})

    assert mocked.call_args.args[0] == "https://api.spotify.com/v1/me/top/tracks"
    assert mocked.call_args.kwargs["headers"] == {"Authorization": "Bearer access"}
    assert mocked.call_args.kwargs["params"] == {"limit": "5"}
    assert result == payload


def test_get_users_top_items_returns_empty_on_204():
    with patch("broker.clients.spotify.requests.get", return_value=_mock_response(status_code=204, content=b"")):
        assert spotify_module.get_users_top_items("access", "artists", {}) == {}


def test_a_refused_token_raises_with_spotifys_status():
    """So the music provider can tell a 401 (ask the broker for a fresh token) from a 429 (wait)."""
    with (
        patch("broker.clients.spotify.requests.get", return_value=_mock_response({"error": {}}, 401)),
        pytest.raises(requests.HTTPError) as raised,
    ):
        spotify_module.get_queue("expired")

    assert raised.value.response is not None
    assert raised.value.response.status_code == 401


def test_provider_token_refreshes_an_expired_token_and_stores_it(app, paired_client):
    _, device_id, _ = paired_client

    with app.app_context():
        db.session.add(
            SpotifyToken(
                user_id=account_of(device_id),
                refresh_token="old-refresh",
                access_token="old-access",
                expires_at=time.time() - 100,
            )
        )
        db.session.commit()

        with patch(
            "broker.clients.spotify.requests.post",
            return_value=_mock_response({"access_token": "new-access", "expires_in": 3600}),
        ) as refresh:
            assert spotify_module.provider_token(device_id) == "new-access"

        assert refresh.call_args.args[0] == spotify_module.TOKEN_URL
        assert refresh.call_args.kwargs["data"]["grant_type"] == "refresh_token"
        assert refresh.call_args.kwargs["data"]["refresh_token"] == "old-refresh"
        row = db.session.get_one(SpotifyToken, account_of(device_id))
        assert row.access_token == "new-access"
        # Spotify didn't rotate the refresh token in this response - the old one must survive.
        assert row.refresh_token == "old-refresh"


def test_provider_token_is_none_when_not_linked(app, paired_client):
    _, device_id, _ = paired_client
    with app.app_context():
        assert spotify_module.provider_token(device_id) is None
