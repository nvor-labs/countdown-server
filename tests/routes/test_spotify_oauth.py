from unittest.mock import Mock, patch

import pytest
import requests

from broker.db import db
from broker.models import SpotifyToken
from tests.conftest import account_of


def _mock_response(json_data):
    response = Mock()
    response.status_code = 200
    response.json.return_value = json_data
    response.raise_for_status = Mock()
    return response


def test_login_requires_paired_session(client):
    response = client.get("/auth/spotify/login")
    assert response.status_code == 302
    assert response.headers["Location"] == "/pair/add"


def test_login_redirects_to_spotify_with_state(paired_client):
    client, _device_id, _ = paired_client
    response = client.get("/auth/spotify/login")
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("https://accounts.spotify.com/authorize?")
    assert "client_id=test-client-id" in location
    assert "state=" in location


def test_callback_rejects_state_mismatch(paired_client):
    client, _device_id, _ = paired_client
    response = client.get("/auth/spotify/callback?code=abc&state=wrong")
    assert response.status_code == 400


@pytest.mark.parametrize("state", [None, ""])
def test_callback_rejects_a_missing_state_when_no_login_was_started(paired_client, state):
    client, _device_id, _ = paired_client
    query = {"code": "abc"} if state is None else {"code": "abc", "state": state}
    with patch("broker.clients.spotify.requests.post") as post:
        response = client.get("/auth/spotify/callback", query_string=query)
    assert response.status_code == 400
    post.assert_not_called()


def _started_login(client) -> str:
    return client.get("/auth/spotify/login").headers["Location"].split("state=")[1]


@pytest.mark.parametrize("code", [None, ""])
def test_callback_rejects_a_missing_code(paired_client, code):
    client, _device_id, _ = paired_client
    state = _started_login(client)
    query = {"state": state} if code is None else {"state": state, "code": code}
    with patch("broker.clients.spotify.requests.post") as post:
        response = client.get("/auth/spotify/callback", query_string=query)
    assert response.status_code == 400
    post.assert_not_called()


def test_callback_answers_400_when_spotify_cannot_be_reached(app, paired_client):
    client, device_id, _ = paired_client
    state = _started_login(client)
    with patch("broker.clients.spotify.requests.post", side_effect=requests.ConnectionError("down")):
        response = client.get("/auth/spotify/callback", query_string={"code": "abc", "state": state})
    assert response.status_code == 400
    assert response.mimetype == "text/plain"
    with app.app_context():
        assert db.session.get(SpotifyToken, account_of(device_id)) is None


def test_callback_surfaces_spotify_error(paired_client):
    client, _device_id, _ = paired_client
    response = client.get("/auth/spotify/callback?error=access_denied")
    assert response.status_code == 400
    assert b"access_denied" in response.data


def test_callback_error_is_not_reflected_as_html(client):
    # No sign-in needed: anyone can be sent a link to the callback with any `error` in it.
    payload = "<script>alert(1)</script>"
    response = client.get("/auth/spotify/callback", query_string={"error": payload})
    assert response.status_code == 400
    assert response.mimetype == "text/plain"
    assert "text/html" not in response.content_type


def test_callback_exchanges_code_and_stores_tokens(app, paired_client):
    client, device_id, _ = paired_client

    login_response = client.get("/auth/spotify/login")
    state = login_response.headers["Location"].split("state=")[1]

    token_payload = {
        "access_token": "access-123",
        "refresh_token": "refresh-123",
        "expires_in": 3600,
    }
    with patch("broker.clients.spotify.requests.post", return_value=_mock_response(token_payload)):
        response = client.get(f"/auth/spotify/callback?code=abc123&state={state}")

    assert response.status_code == 302
    assert response.headers["Location"] == "/account"

    with app.app_context():
        token = db.session.get_one(SpotifyToken, account_of(device_id))
        assert token.refresh_token == "refresh-123"
        assert token.access_token == "access-123"
