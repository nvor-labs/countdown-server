"""The music provider's internal API (broker/routes/internal/music.py), at /internal/providers/music.

What the provider (countdown's, providers/src/countdown_providers/music in nvor-labs/countdown) reads and writes
through the broker, so it never opens the database: which screens show music, and a Spotify access token for each
(refreshed here: the refresh token never leaves the broker).
"""

import threading
import time
from unittest.mock import Mock, patch

import pytest
import requests

from broker.clients import spotify
from broker.db import db
from broker.models import DeviceConfig, SpotifyToken
from tests.conftest import account_of
from tests.routes.test_touchscreens import _auth, _paired

TOKEN = "internal-token"
PREFIX = "/internal/providers/music"


@pytest.fixture
def internal(app):
    """Return a client that calls the internal API with the token, as the provider does."""
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {TOKEN}"
    return client


@pytest.fixture
def device(app, register_device):
    """Make a screen with the given music switched on and its owner's services linked; return its id."""
    count = iter(range(1000))

    def _make(*, spotify=True, spotify_linked=True, expires_in=3600):
        device_id, _ = register_device(f"a-very-long-device-secret-{next(count)}")
        with app.app_context():
            config = db.session.get_one(DeviceConfig, device_id)
            config.spotify_enabled = spotify
            if spotify_linked:
                _link_spotify(device_id, expires_in)
            db.session.commit()
        return device_id

    return _make


def _link_spotify(device_id, expires_in):
    db.session.add(
        SpotifyToken(
            user_id=account_of(device_id),
            refresh_token="refresh-secret",
            access_token="access",
            expires_at=time.time() + expires_in,
        )
    )


def _renewed(refresh_token=None):
    """Return Spotify's answer to a refresh: a new access token, and a new refresh token if one is given."""
    response = Mock()
    body = {"access_token": "renewed", "token_type": "Bearer", "expires_in": 3600}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    response.json.return_value = body
    response.raise_for_status = Mock()
    return response


ROUTES = [
    ("GET", "/targets"),
    ("POST", "/devices/some-device/spotify-token"),
]


# --- the token ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_the_internal_token(app, method, path):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    client = app.test_client()

    assert client.open(PREFIX + path, method=method).status_code == 401
    assert client.open(PREFIX + path, method=method, headers={"Authorization": "Bearer wrong"}).status_code == 401


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_is_off_without_a_token_set(app, method, path):
    app.config["INTERNAL_API_TOKEN"] = ""

    response = app.test_client().open(PREFIX + path, method=method, headers={"Authorization": "Bearer "})

    assert response.status_code == 503


# --- the targets ----------------------------------------------------------------------------------


def test_the_targets_are_the_screens_with_spotify_on_and_linked(internal, device):
    """Spotify only when it's linked: there's nothing to fetch otherwise."""
    first = device()
    second = device()
    device(spotify=True, spotify_linked=False)  # nothing to fetch
    device(spotify=False)  # music off

    response = internal.get(f"{PREFIX}/targets")

    assert response.status_code == 200
    assert response.get_json() == {
        "targets": [{"device_id": device_id, "services": ["spotify"]} for device_id in sorted([first, second])]
    }


def test_no_screen_with_music_on_is_no_targets(internal, device):
    device(spotify=False)

    assert internal.get(f"{PREFIX}/targets").get_json() == {"targets": []}


# --- Spotify's access token -----------------------------------------------------------------------


def _spotify_token(internal, device_id, body=None):
    return internal.post(f"{PREFIX}/devices/{device_id}/spotify-token", json={} if body is None else body)


def test_a_linked_screen_gets_its_owners_access_token_and_never_the_refresh_token(internal, device):
    device_id = device()

    with patch("broker.clients.spotify.requests.post") as renew:
        response = _spotify_token(internal, device_id, {"force_refresh": False})

    assert response.status_code == 200
    assert response.get_json() == {"access_token": "access"}
    renew.assert_not_called()
    assert "refresh-secret" not in response.get_data(as_text=True)


def test_a_token_about_to_expire_is_refreshed_and_stored(app, internal, device):
    device_id = device(expires_in=10)

    with patch("broker.clients.spotify.requests.post", return_value=_renewed(refresh_token="rotated")) as renew:
        response = _spotify_token(internal, device_id)

    assert response.get_json() == {"access_token": "renewed"}
    assert renew.call_args.kwargs["data"] == {"grant_type": "refresh_token", "refresh_token": "refresh-secret"}
    with app.app_context():
        stored = db.session.get_one(SpotifyToken, account_of(device_id))
        assert (stored.access_token, stored.refresh_token) == ("renewed", "rotated")
        assert stored.expires_at is not None
        assert stored.expires_at > time.time() + 3000


def test_force_refresh_refreshes_a_token_that_isnt_due(internal, device):
    """What the provider asks for when Spotify refuses the token it was given (a 401)."""
    device_id = device()

    with patch("broker.clients.spotify.requests.post", return_value=_renewed()) as renew:
        response = _spotify_token(internal, device_id, {"force_refresh": True})

    assert response.get_json() == {"access_token": "renewed"}
    renew.assert_called_once()


def test_no_body_is_no_force_refresh(internal, device):
    device_id = device()

    with patch("broker.clients.spotify.requests.post") as renew:
        response = internal.post(f"{PREFIX}/devices/{device_id}/spotify-token")

    assert response.get_json() == {"access_token": "access"}
    renew.assert_not_called()


def test_a_body_that_isnt_json_is_a_400(internal, device):
    device_id = device()

    with patch("broker.clients.spotify.requests.post") as renew:
        response = internal.post(
            f"{PREFIX}/devices/{device_id}/spotify-token", data="{not json", content_type="application/json"
        )

    assert response.status_code == 400
    renew.assert_not_called()


@pytest.mark.parametrize("body", [{"force_refresh": "yes"}, {"force_refresh": 1}, ["force_refresh"]])
def test_a_force_refresh_that_isnt_a_bool_is_a_400(internal, device, body):
    device_id = device()

    assert _spotify_token(internal, device_id, body).status_code == 400


def test_an_owner_without_spotify_or_an_unknown_screen_is_not_linked(internal, device):
    unlinked = device(spotify_linked=False)

    for device_id in (unlinked, "no-such-device"):
        response = _spotify_token(internal, device_id)
        assert response.status_code == 404
        assert response.get_json() == {"error": "not_linked"}


def test_spotify_refusing_the_refresh_is_a_502_that_logs_no_token(internal, device, caplog):
    """A revoked link, say: invalid_grant. The provider skips Spotify on this screen and tries again next cycle."""
    device_id = device(expires_in=0)
    failed = requests.HTTPError("400 for https://accounts.spotify.com/api/token refresh_token=refresh-secret")

    with patch("broker.clients.spotify.requests.post", side_effect=failed):
        response = _spotify_token(internal, device_id)

    assert response.status_code == 502
    assert response.get_json() == {"error": "spotify_unavailable"}
    assert "refresh-secret" not in caplog.text
    assert "access" not in response.get_data(as_text=True)


@pytest.mark.usefixtures("internal")
def test_the_provider_and_a_touchscreen_never_refresh_the_same_token_at_once(app, client):
    """Spotify may rotate the refresh token on a refresh, so two at once could leave the stored one dead.

    One refresh at a time for each owner (a lock in clients/spotify.py), and the one that waited finds the token
    the other got rather than refreshing it again.
    """
    device_id = _paired(app, client)
    with app.app_context():
        _link_spotify(device_id, expires_in=0)
        token = db.session.get_one(SpotifyToken, account_of(device_id))
        token.scope = " ".join(sorted(spotify.TOUCHSCREEN_SCOPES))
        db.session.commit()
    entered = threading.Event()
    second_arrived = threading.Event()
    refreshes = []
    lock_for = spotify._refresh_lock
    lock_asks = []

    def refresh_lock(user_id):
        # The second caller has the lock in hand, and waits for it next.
        lock_asks.append(user_id)
        if len(lock_asks) == 2:
            second_arrived.set()
        return lock_for(user_id)

    def renew(*_args, **kwargs):
        refreshes.append(kwargs["data"]["refresh_token"])
        if len(refreshes) == 2:
            second_arrived.set()  # nothing stopped it
        entered.set()
        # Until the second caller is in, or waits for the lock.
        second_arrived.wait(5)
        return _renewed(refresh_token="rotated")

    answers = {}

    def provider():
        # A client of the thread's own: a test client isn't shared between threads.
        own = app.test_client()
        own.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {TOKEN}"
        answers["provider"] = _spotify_token(own, device_id).get_json()

    def touchscreen():
        answers["touchscreen"] = app.test_client().get("/api/devices/spotify/token", headers=_auth()).get_json()

    with (
        patch("broker.clients.spotify.requests.post", side_effect=renew),
        patch.object(spotify, "_refresh_lock", side_effect=refresh_lock),
    ):
        first = threading.Thread(target=provider)
        first.start()
        assert entered.wait(5)
        second = threading.Thread(target=touchscreen)
        second.start()
        first.join(10)
        second.join(10)

    assert refreshes == ["refresh-secret"]
    assert answers["provider"] == {"access_token": "renewed"}
    assert answers["touchscreen"]["access_token"] == "renewed"
