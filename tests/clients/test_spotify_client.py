"""Spotify's OAuth client (broker/clients/spotify.py): the tokens the broker keeps, and refreshing them.

The Web API calls, which take only an access token, are countdown's music provider's (nvor-labs/countdown).
"""

import time
from unittest.mock import Mock, patch

import pytest
import requests
from cryptography.fernet import Fernet
from sqlalchemy import text

from broker.clients import spotify as spotify_module
from broker.crypto import decrypt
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


def _link(device_id, **fields):
    db.session.add(SpotifyToken(user_id=account_of(device_id), refresh_token="refresh", **fields))
    db.session.commit()


def test_tokens_are_stored_encrypted(app, paired_client):
    _, device_id, _ = paired_client
    with app.app_context():
        _link(device_id, access_token="access", expires_at=time.time() + 3600)
        refresh, access = db.session.execute(
            text("SELECT refresh_token_encrypted, access_token_encrypted FROM spotify_tokens")
        ).one()

        assert (decrypt(refresh), decrypt(access)) == ("refresh", "access")
        assert spotify_module.provider_token(device_id) == "access"


def test_a_link_that_wont_decrypt_is_unlinked(app, paired_client, caplog):
    _, device_id, _ = paired_client
    with app.app_context():
        _link(device_id, access_token="access", expires_at=time.time() + 3600)
        # Saved under another CREDENTIAL_ENCRYPTION_KEY.
        db.session.execute(
            text("UPDATE spotify_tokens SET access_token_encrypted = :other"),
            {"other": Fernet(Fernet.generate_key()).encrypt(b"access").decode()},
        )
        db.session.commit()

        with patch("broker.clients.spotify.requests.post") as post:
            assert spotify_module.provider_token(device_id) is None

        post.assert_not_called()
        assert db.session.get(SpotifyToken, account_of(device_id)) is None
    assert "won't decrypt" in caplog.text


def test_refresh_locks_are_not_kept_once_released(app, paired_client):
    _, device_id, _ = paired_client
    with app.app_context():
        _link(device_id, access_token="access", expires_at=time.time() + 3600)
        spotify_module.provider_token(device_id)
    assert spotify_module._refresh_locks == {}


def test_a_code_exchange_without_a_refresh_token_stores_nothing(app, paired_client):
    _, device_id, _ = paired_client
    with app.app_context():
        _link(device_id, access_token="access", expires_at=time.time() + 3600)
        db.session.execute(
            text("UPDATE spotify_tokens SET refresh_token_encrypted = :other"),
            {"other": Fernet(Fernet.generate_key()).encrypt(b"refresh").decode()},
        )
        db.session.commit()

        with (
            patch(
                "broker.clients.spotify.requests.post",
                return_value=_mock_response({"access_token": "new-access", "expires_in": 3600}),
            ),
            pytest.raises(ValueError, match="no refresh token"),
        ):
            spotify_module.exchange_code(account_of(device_id), "code")
