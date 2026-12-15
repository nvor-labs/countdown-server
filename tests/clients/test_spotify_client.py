"""Spotify's OAuth client (broker/clients/spotify.py): the tokens the broker keeps, and refreshing them.

The Web API calls, which take only an access token, are countdown's music provider's (nvor-labs/countdown).
"""

import time
from unittest.mock import Mock, patch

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
