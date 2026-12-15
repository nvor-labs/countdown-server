"""The music provider's internal API (broker/routes/internal/music.py), at /internal/providers/music.

What the provider (broker/providers/music.py) reads and writes through the broker, so it never opens the database:
which screens show music, a Spotify access token for each (refreshed here: the refresh token never leaves the broker),
the Apple Music tokens (the developer token signed here: the MusicKit key never leaves either), and the Apple Music
plays it has seen, which the top lists are counted from.
"""

import threading
import time
import urllib.parse
from unittest.mock import Mock, patch

import fakeredis
import pytest
import requests
import responses
from countdown_api import fixtures
from flask import Flask

from broker.clients import apple_music, spotify
from broker.db import db
from broker.models import AppleMusicPlay, AppleMusicToken, Device, DeviceConfig, SpotifyToken
from broker.providers.internal_client import InternalClient
from broker.providers.music import MusicProvider, player_key, top_key
from tests.conftest import account_of, apple_song
from tests.fake_store import FakeStore
from tests.providers.test_music_provider import ART, COVERS, FETCHED_AT, PLAYER, FakeSpotify, _stored
from tests.routes.test_touchscreens import _auth, _paired

TOKEN = "internal-token"
PREFIX = "/internal/providers/music"
TOP = fixtures.load("music_top.json")
APPLE_SONGS = [apple_song("1", name="Efecto"), apple_song("2", name="Tití Me Preguntó")]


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

    def _make(*, spotify=True, apple_music=False, spotify_linked=True, apple_linked=False, expires_in=3600):
        device_id, _ = register_device(f"a-very-long-device-secret-{next(count)}")
        with app.app_context():
            config = db.session.get_one(DeviceConfig, device_id)
            config.spotify_enabled = spotify
            config.apple_music_enabled = apple_music
            if spotify_linked:
                _link_spotify(device_id, expires_in)
            if apple_linked:
                _link_apple(device_id)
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


def _link_apple(device_id, seen=()):
    stored = AppleMusicToken(user_id=account_of(device_id), seen_ids=list(seen))
    stored.token = "user-token"
    db.session.add(stored)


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
    ("POST", "/devices/some-device/apple-music-token"),
    ("DELETE", "/devices/some-device/apple-music-token"),
    ("POST", "/devices/some-device/apple-music-plays"),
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


def test_the_targets_are_the_screens_with_music_on_and_what_to_fetch_for_each(internal, device):
    """Spotify only when it's linked (there's nothing to fetch otherwise); Apple Music whenever it's switched on.

    A screen whose Apple Music isn't connected shows it as "nothing playing", so it is still fetched.
    """
    both = device(apple_music=True)
    spotify_only = device()
    apple_unlinked = device(spotify=False, apple_music=True, spotify_linked=False)
    device(spotify=True, spotify_linked=False)  # nothing to fetch
    device(spotify=False)  # music off

    response = internal.get(f"{PREFIX}/targets")

    assert response.status_code == 200
    assert response.get_json() == {
        "targets": sorted(
            [
                {"device_id": both, "services": ["spotify", "apple_music"]},
                {"device_id": spotify_only, "services": ["spotify"]},
                {"device_id": apple_unlinked, "services": ["apple_music"]},
            ],
            key=lambda target: target["device_id"],
        )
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


# --- Apple Music's tokens -------------------------------------------------------------------------


def test_a_connected_screen_gets_a_developer_token_and_its_owners_user_token(internal, device, musickit):
    """The developer token is signed here: the MusicKit key never leaves the broker."""
    device_id = device(spotify=False, apple_music=True, apple_linked=True)

    response = internal.post(f"{PREFIX}/devices/{device_id}/apple-music-token")

    assert response.status_code == 200
    body = response.get_json()
    assert body["user_token"] == "user-token"
    assert body["developer_token"].count(".") == 2
    assert "PRIVATE KEY" not in response.get_data(as_text=True)


def test_a_screen_not_connected_to_apple_music_gets_none(app, internal, device, musickit):
    never = device(spotify=False, apple_music=True)
    refused = device(spotify=False, apple_music=True, apple_linked=True)
    with app.app_context():
        db.session.get_one(AppleMusicToken, account_of(refused)).token = None
        db.session.commit()

    for device_id in (never, refused, "no-such-device"):
        response = internal.post(f"{PREFIX}/devices/{device_id}/apple-music-token")
        assert response.status_code == 404
        assert response.get_json() == {"error": "not_linked"}


def test_without_a_musickit_key_there_is_no_apple_music_token(internal, device):
    device_id = device(spotify=False, apple_music=True, apple_linked=True)

    response = internal.post(f"{PREFIX}/devices/{device_id}/apple-music-token")

    assert response.status_code == 404
    assert response.get_json() == {"error": "not_configured"}


def test_deleting_the_token_forgets_it_but_keeps_the_play_log(app, internal, device, musickit):
    """What the provider asks when Apple refuses the token (401 or 403): the settings page then asks to connect again.

    The log and where it got to stay, so connecting again carries on rather than counting the same plays twice.
    """
    device_id = device(spotify=False, apple_music=True, apple_linked=True)
    internal.post(f"{PREFIX}/devices/{device_id}/apple-music-plays", json={"songs": APPLE_SONGS})

    response = internal.delete(f"{PREFIX}/devices/{device_id}/apple-music-token")

    assert response.status_code == 204
    with app.app_context():
        stored = db.session.get_one(AppleMusicToken, account_of(device_id))
        assert stored.token is None
        assert stored.seen_ids == ["1", "2"]
        assert db.session.query(AppleMusicPlay).count() == 2
        assert not apple_music.linked(device_id)
    assert internal.post(f"{PREFIX}/devices/{device_id}/apple-music-token").status_code == 404


def test_deleting_a_token_that_isnt_there_is_not_linked(internal, device):
    device_id = device(spotify=False, apple_music=True)

    response = internal.delete(f"{PREFIX}/devices/{device_id}/apple-music-token")

    assert response.status_code == 404
    assert response.get_json() == {"error": "not_linked"}


# --- Apple Music's plays --------------------------------------------------------------------------


def _plays(app, device_id):
    with app.app_context():
        plays = db.session.query(AppleMusicPlay).filter_by(user_id=account_of(device_id)).order_by(AppleMusicPlay.id)
        return [play.song_id for play in plays]


def _post_plays(internal, device_id, songs, **extra):
    return internal.post(f"{PREFIX}/devices/{device_id}/apple-music-plays", json={"songs": songs, **extra})


def test_the_plays_answer_the_top_lists_in_the_stored_shape(internal, device):
    """Counted from the plays logged, in Spotify's /me/top shape: the store contract's music_top.json."""
    device_id = device(spotify=False, apple_music=True, apple_linked=True)

    response = _post_plays(internal, device_id, APPLE_SONGS)

    assert response.status_code == 200
    assert response.get_json() == {"top": TOP["apple_music"]}


def test_only_new_plays_are_logged_once_each(app, internal, device):
    """The recently played list has no times, so only the songs ahead of where the last read picks up are new.

    That's apple_music.new_plays: the same list read again logs nothing, and the same song played again straight
    after is a second play.
    """
    device_id = device(spotify=False, apple_music=True, apple_linked=True)
    one, two, three = (apple_song(song_id, name=f"Song {song_id}") for song_id in ("1", "2", "3"))

    _post_plays(internal, device_id, [one, two])
    assert _plays(app, device_id) == ["2", "1"]  # oldest first

    _post_plays(internal, device_id, [one, two])
    assert _plays(app, device_id) == ["2", "1"]

    top = _post_plays(internal, device_id, [three, three, one]).get_json()["top"]
    assert _plays(app, device_id) == ["2", "1", "3", "3"]
    with app.app_context():
        assert db.session.get_one(AppleMusicToken, account_of(device_id)).seen_ids == ["3", "3", "1"]
    tracks = top["short_term"]["tracks"]["items"]
    assert tracks[0]["name"] == "Song 3"
    assert sorted(track["name"] for track in tracks) == ["Song 1", "Song 2", "Song 3"]


def test_screens_of_one_owner_share_the_log(app, internal, device):
    """A screen polled after another finds no new plays."""
    first = device(spotify=False, apple_music=True, apple_linked=True)
    second = _another_screen_of(app, first)

    _post_plays(internal, first, APPLE_SONGS)
    _post_plays(internal, second, APPLE_SONGS)

    assert _plays(app, first) == ["2", "1"]


def _another_screen_of(app, device_id):
    """Register another screen and give it the same owner as `device_id`; return its id."""
    screen = app.test_client().post(
        "/api/devices/register",
        json={"secret": "another-very-long-device-secret", "width": 480, "height": 800, "format": "mono-1bpp-packed"},
    )
    other = screen.get_json()["device_id"]
    with app.app_context():
        db.session.get_one(Device, other).owner = account_of(device_id)
        db.session.commit()
    return other


def test_an_empty_list_is_read_as_such(app, internal, device):
    """As before: Apple's answer is where the next read picks up, even when it's empty."""
    device_id = device(spotify=False, apple_music=True, apple_linked=True)
    _post_plays(internal, device_id, APPLE_SONGS)

    assert _post_plays(internal, device_id, []).status_code == 200

    with app.app_context():
        assert db.session.get_one(AppleMusicToken, account_of(device_id)).seen_ids == []


def test_the_top_lists_are_left_out_unless_asked_for(app, internal, device):
    """The provider wants them twice an hour, not each minute it logs the plays."""
    device_id = device(spotify=False, apple_music=True, apple_linked=True)

    response = _post_plays(internal, device_id, APPLE_SONGS, top=False)

    assert response.get_json() == {"top": None}
    assert _plays(app, device_id) == ["2", "1"]


def test_plays_for_a_screen_not_connected_are_not_logged(app, internal, device):
    device_id = device(spotify=False, apple_music=True)

    response = _post_plays(internal, device_id, APPLE_SONGS)

    assert response.status_code == 404
    assert response.get_json() == {"error": "not_linked"}
    with app.app_context():
        assert db.session.query(AppleMusicPlay).count() == 0


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"songs": "1"},
        {"songs": [{"name": "no id"}]},
        {"songs": [{"id": 1}]},
        {"songs": ["1"]},
        {"songs": [{"id": "1", "attributes": "x"}]},
        {"songs": APPLE_SONGS, "top": "yes"},
    ],
)
def test_plays_that_arent_apples_songs_are_a_400(app, internal, device, body):
    device_id = device(spotify=False, apple_music=True, apple_linked=True)

    response = internal.post(f"{PREFIX}/devices/{device_id}/apple-music-plays", json=body)

    assert response.status_code == 400
    with app.app_context():
        assert db.session.query(AppleMusicPlay).count() == 0


# --- the provider against these routes ------------------------------------------------------------


class _ThroughTheApp(requests.Session):
    """A requests.Session for InternalClient that sends its requests to the app's test client."""

    def __init__(self, app):
        super().__init__()
        self._client = app.test_client()

    def request(self, method, url, json=None, headers=None, **_kwargs):  # ty: ignore[incompatible-method-override] -- a test's stand-in
        answer = self._client.open(urllib.parse.urlsplit(url).path, method=method, json=json, headers=headers)
        response = requests.Response()
        response.status_code = answer.status_code
        response._content = answer.get_data()
        response.headers.update(dict(answer.headers))
        return response


def test_the_provider_writes_the_store_contracts_keys_through_these_routes(app, internal, device, musickit):
    """The provider (broker/providers/music.py) and these routes agree: paths, bodies and answers.

    Its own tests have a stand-in for the broker; this runs it against the real one.
    """
    device_id = device(apple_music=True, apple_linked=True, expires_in=10)
    store = FakeStore(server=fakeredis.FakeServer(), decode_responses=True)
    client = InternalClient("http://countdown-server:5000", TOKEN, session=_ThroughTheApp(app))
    provider = MusicProvider(Flask(__name__), store, clock=lambda: FETCHED_AT, client=client)
    spotify_api = FakeSpotify()

    with (
        responses.RequestsMock(assert_all_requests_are_fired=False) as covers,
        patch("broker.clients.spotify.requests.get", side_effect=spotify_api.get),
        patch("broker.clients.spotify.requests.post", return_value=_renewed()) as renew,
        patch("broker.clients.apple_music.recently_played", return_value=APPLE_SONGS) as played,
    ):
        for cover in COVERS.values():
            covers.add(responses.GET, cover["url"], body=ART, content_type="image/jpeg")
        assert provider.run_cycle() == 2

    assert _stored(store, player_key(device_id)) == PLAYER
    assert _stored(store, top_key(device_id)) == TOP
    # The broker refreshed the token about to expire, and the provider called Spotify with the new one.
    renew.assert_called_once()
    assert set(spotify_api.tokens) == {"renewed"}
    user_token, developer_token = played.call_args.args
    assert user_token == "user-token"
    assert developer_token.count(".") == 2
    assert _plays(app, device_id) == ["2", "1"]
