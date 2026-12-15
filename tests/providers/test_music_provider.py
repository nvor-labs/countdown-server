"""The music provider (broker/providers/music.py): what it writes to the store, and how it copes with failures.

The store contract's music_player.json and music_top.json (countdown_api.fixtures) are the stored values: countdown's
renderer tests read the same two files, so a change to either side that breaks the other shows up in both. So is
music_art.json, the covers stored for music_player.json (each music_art.jpg's bytes here); tests/test_album_art.py has
the rest of the covers' tests.

The provider never opens the database: it asks the broker's internal API (broker/routes/internal/music.py) for the
screens, the tokens and the Apple Music top lists. Here that's FakeBroker, standing in for its InternalClient; the
routes' own tests (tests/routes/test_internal_music.py) run it against the real ones too.
"""

import ast
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import fakeredis
import pytest
import requests
import responses
from countdown_api import fixtures
from flask import Flask

from broker import create_app
from broker.album_art import ART_TTL_S
from broker.clients import apple_music
from broker.providers import loop, music
from broker.providers.internal_client import InternalApiError
from broker.providers.music import (
    BURST_INTERVAL_S,
    INTERVAL_S,
    PACE_S,
    PACE_TTL_S,
    PLAYER_TTL_S,
    TOP_INTERVAL_S,
    TOP_TTL_S,
    MusicProvider,
    pace_key,
    player_key,
    top_key,
)
from broker.services import render_jobs
from broker.services.render_jobs import JOBS, SCREENS, queued_key
from tests.conftest import apple_song
from tests.fake_store import FakeStore

PLAYER = fixtures.load("music_player.json")
TOP = fixtures.load("music_top.json")
COVERS = fixtures.load("music_art.json")
ART = fixtures.read_bytes("music_art.jpg")
FETCHED_AT = datetime.fromisoformat(PLAYER["fetched_at"]).timestamp()
SPOTIFY_API = "https://api.spotify.com/v1"
APPLE_SONGS = [apple_song("1", name="Efecto"), apple_song("2", name="Tití Me Preguntó")]
API = "/internal/providers/music"
# What the broker hands over: distinct enough that a log carrying one would show.
ACCESS = "spotify-access-secret"
REFRESHED = f"refreshed-{ACCESS}"
USER_TOKEN = "apple-user-secret"
DEVELOPER_TOKEN = "apple-developer-secret"
EMPTY_TOP = {time_range: {"tracks": {"items": []}, "artists": {"items": []}} for time_range in TOP["apple_music"]}


def _response(body=None, status_code=200, headers=None):
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    response.content = b"" if body is None else json.dumps(body).encode()
    response.json.return_value = body
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status_code}", response=response)
    return response


def playback_answer(*, progress_ms=None, is_playing=None, item=None):
    """Return Spotify's /me/player/currently-playing answer for the fixture's player: its track and its position."""
    position = PLAYER["spotify_playback"]
    return {
        "item": PLAYER["spotify"]["currently_playing"] if item is None else item,
        "progress_ms": position["progress_ms"] if progress_ms is None else progress_ms,
        "is_playing": position["is_playing"] if is_playing is None else is_playing,
        "currently_playing_type": "track",
    }


class FakeSpotify:
    """Spotify's Web API, as far as the provider calls it, answering from the fixture."""

    def __init__(self, queue=None, *, playback=None, top_429=None, refused=frozenset()):
        self.queue = PLAYER["spotify"] if queue is None else queue
        # What /me/player/currently-playing answers: Spotify's own shape, the fixture's track and position by default.
        # "204" for nothing playing, "fail" for a server error.
        self.playback = playback_answer() if playback is None else playback
        # A 429 for the top lists, with these headers (e.g. {"Retry-After": "120"}), while set.
        self.top_429 = top_429
        # Access tokens Spotify answers 401 for (expired or revoked).
        self.refused = refused
        self.gets: list[tuple[str, dict | None]] = []
        self.tokens: list[str] = []

    def get(self, url, headers=None, params=None, timeout=None):  # noqa: ARG002
        assert headers is not None
        token = headers["Authorization"].removeprefix("Bearer ")
        self.gets.append((url, params))
        self.tokens.append(token)
        if token in self.refused:
            return _response({"error": {"status": 401, "message": "The access token expired"}}, 401)
        if url == f"{SPOTIFY_API}/me/player/queue":
            return _response(None, 204) if self.queue == "204" else _response(self.queue)
        if url == f"{SPOTIFY_API}/me/player/currently-playing":
            if self.playback == "fail":
                return _response({"error": {"status": 500}}, 500)
            return _response(None, 204) if self.playback == "204" else _response(self.playback)
        if self.top_429 is not None:
            return _response({"error": {"status": 429}}, 429, self.top_429)
        type_ = url.removeprefix(f"{SPOTIFY_API}/me/top/")
        assert params is not None
        return _response(TOP["spotify"][params["time_range"]][type_])


def _error(status, error=None):
    return InternalApiError(f"Internal API: answered {status}", status=status, error=error)


class FakeBroker:
    """The broker's internal API (broker/routes/internal/music.py), as an InternalClient calls it.

    Its screens are `targets`; each linked one has a Spotify access token and an Apple Music user token. A route
    named in `failing` ("targets", "spotify-token", "apple-music-token", "apple-music-plays") raises its error.
    """

    def __init__(self):
        self.targets: list[dict] = []
        self.spotify_tokens: dict[str, str] = {}
        # Screens whose refresh Spotify refuses: a revoked link.
        self.spotify_refused: set[str] = set()
        self.apple_tokens: dict[str, str] = {}
        self.musickit = True
        self.failing: dict[str, InternalApiError] = {}
        self.calls: list[tuple[str, str, object]] = []
        # The plays posted: (device id, the songs' ids, whether the top lists were asked for).
        self.plays: list[tuple[str, list[str], bool]] = []

    def _route(self, method, path, body=None):
        self.calls.append((method, path, body))
        assert path.startswith(f"{API}/")
        route = path.rsplit("/", 1)[1]
        if route in self.failing:
            raise self.failing[route]
        device_id = path.removeprefix(f"{API}/devices/").rsplit("/", 1)[0]
        return device_id, route

    def get_json(self, path):
        _, route = self._route("GET", path)
        assert route == "targets"
        return {"targets": self.targets}

    def post_json(self, path, body):
        device_id, route = self._route("POST", path, body)
        if route == "spotify-token":
            if device_id not in self.spotify_tokens:
                raise _error(404, "not_linked")
            if device_id in self.spotify_refused:
                raise _error(502, "spotify_unavailable")
            if body["force_refresh"]:
                self.spotify_tokens[device_id] = f"refreshed-{self.spotify_tokens[device_id]}"
            return {"access_token": self.spotify_tokens[device_id]}
        if route == "apple-music-token":
            if not self.musickit:
                raise _error(404, "not_configured")
            if device_id not in self.apple_tokens:
                raise _error(404, "not_linked")
            return {"developer_token": DEVELOPER_TOKEN, "user_token": self.apple_tokens[device_id]}
        assert route == "apple-music-plays"
        if device_id not in self.apple_tokens:
            raise _error(404, "not_linked")
        self.plays.append((device_id, [song["id"] for song in body["songs"]], body["top"]))
        return {"top": TOP["apple_music"] if body["top"] else None}

    def delete(self, path):
        device_id, route = self._route("DELETE", path)
        assert route == "apple-music-token"
        if self.apple_tokens.pop(device_id, None) is None:
            raise _error(404, "not_linked")

    def posts(self, route, device_id=None):
        """Return the bodies POSTed to `route` (for `device_id`, if given)."""
        return [
            body
            for method, path, body in self.calls
            if method == "POST" and path.endswith(f"/{route}") and (device_id is None or f"/{device_id}/" in path)
        ]

    def want(self, device_id, *services):
        """List the screen with these services, or not at all with none, as the targets route would."""
        self.targets = [t for t in self.targets if t["device_id"] != device_id]
        if services:
            self.targets.append({"device_id": device_id, "services": list(services)})
            self.targets.sort(key=lambda t: t["device_id"])


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def store(server):
    return FakeStore(server=server, decode_responses=True)


@pytest.fixture
def binary(server):
    """Return the same store as the renderer reads the covers: values as bytes."""
    return fakeredis.FakeRedis(server=server)


@pytest.fixture(autouse=True)
def image_host():
    """Mock the covers' hosts: music_art.jpg for the fixture's covers; any other request fails.

    Their calls go through the provider's own session, which the patched requests.get doesn't reach.
    """
    with responses.RequestsMock(assert_all_requests_are_fired=False) as host:
        for cover in COVERS.values():
            host.add(responses.GET, cover["url"], body=ART, content_type="image/jpeg")
        yield host


class Clock:
    """The provider's clock, which only moves when a test says."""

    def __init__(self, now=FETCHED_AT):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def provider(store, clock, broker):
    # An app with no database: the provider has no use for one.
    return MusicProvider(Flask(__name__), store, clock=clock, client=broker)


@pytest.fixture
def device(broker):
    """Make a screen with the given services switched on (and its owner's linked); return its id."""
    count = itertools.count(1)

    def _make(*, spotify=True, apple_music=False, linked=True):
        device_id = f"device-{next(count)}"
        broker.want(device_id, *(["spotify"] if spotify and linked else []), *(["apple_music"] if apple_music else []))
        if linked:
            broker.spotify_tokens[device_id] = ACCESS
            broker.apple_tokens[device_id] = USER_TOKEN
        return device_id

    return _make


def _run(provider, fake_spotify=None, apple_songs=APPLE_SONGS):
    fake_spotify = fake_spotify or FakeSpotify()
    with (
        patch("broker.clients.spotify.requests.get", side_effect=fake_spotify.get),
        # The refresh token is the broker's: the provider never asks Spotify for a token.
        patch("broker.clients.spotify.requests.post", side_effect=AssertionError("asked Spotify for a token")),
        patch("broker.clients.apple_music.recently_played", return_value=apple_songs),
    ):
        return provider.run_cycle()


def _stored(store, key):
    value = store.get(key)
    return None if value is None else json.loads(value)


def test_writes_the_player_and_the_top_lists_in_the_stored_shape(provider, store, device):
    """Each service's queue and top lists in Spotify's shapes, wrapped with when they were fetched.

    Spotify's are its own answers, asked for as the renderer shows them (each of TIME_RANGES, five of each); Apple
    Music's are made to look like them (broker/services/music.py), its top lists counted by the broker.
    """
    device_id = device(apple_music=True)
    fake = FakeSpotify()

    assert _run(provider, fake) == 2

    assert _stored(store, player_key(device_id)) == PLAYER
    assert _stored(store, top_key(device_id)) == TOP
    assert 0 < store.ttl(player_key(device_id)) <= PLAYER_TTL_S
    assert PLAYER_TTL_S < store.ttl(top_key(device_id)) <= TOP_TTL_S
    assert (f"{SPOTIFY_API}/me/top/tracks", {"time_range": "short_term", "limit": "5"}) in fake.gets


def test_the_covers_are_stored_under_the_keys_the_renderer_reads(provider, binary, device, image_host):
    """Each service's playing track's (Apple Music's last played), as the image's bytes, by its URL."""
    device(apple_music=True)

    _run(provider)

    for service in ("spotify", "apple_music"):
        assert binary.get(COVERS[service]["key"]) == ART
        assert PLAYER_TTL_S < binary.ttl(COVERS[service]["key"]) <= ART_TTL_S
    assert sorted(call.request.url for call in image_host.calls) == sorted(c["url"] for c in COVERS.values())


def test_the_covers_are_stored_before_the_player_key_that_shows_them(provider, store, device):
    """So a renderer never reads a track whose cover isn't there yet."""
    device_id = device()
    keep = provider.art.keep
    player_there = []

    def spy(urls):
        player_there.append(store.exists(player_key(device_id)))
        keep(urls)

    provider.art.keep = spy
    _run(provider)

    assert player_there == [0]
    assert store.exists(COVERS["spotify"]["key"], player_key(device_id)) == 2


def test_screens_playing_the_same_album_share_one_cover(provider, binary, device, image_host):
    device()
    device()

    assert _run(provider) == 4

    assert len(image_host.calls) == 1
    assert binary.keys("v1:art:*") == [COVERS["spotify"]["key"].encode()]


def test_a_cover_still_playing_is_renewed_each_minute_not_fetched_again(provider, clock, binary, device, image_host):
    device()
    _run(provider)
    binary.expire(COVERS["spotify"]["key"], 30)

    clock.advance(60)
    _run(provider)

    assert len(image_host.calls) == 1
    assert binary.ttl(COVERS["spotify"]["key"]) > ART_TTL_S - 5


def test_a_cover_that_cant_be_fetched_doesnt_cost_the_player(provider, clock, store, binary, device, image_host):
    """The renderer draws the page without it; it's tried again next cycle."""
    device_id = device()
    image_host.replace(responses.GET, COVERS["spotify"]["url"], status=500)

    assert _run(provider) == 2

    assert _stored(store, player_key(device_id))["spotify"] == PLAYER["spotify"]
    assert binary.get(COVERS["spotify"]["key"]) is None
    image_host.replace(responses.GET, COVERS["spotify"]["url"], body=ART, content_type="image/jpeg")
    clock.advance(INTERVAL_S)
    _run(provider)
    assert binary.get(COVERS["spotify"]["key"]) == ART


def test_a_failure_storing_the_covers_doesnt_cost_the_player(provider, store, device):
    device_id = device()

    with (
        patch.object(provider.art, "keep", side_effect=ValueError("boom")),
        patch.object(provider, "logger") as logger,
    ):
        assert _run(provider) == 2

    assert _stored(store, player_key(device_id))["spotify"] == PLAYER["spotify"]
    assert "covers" in logger.exception.call_args.args[0]


def test_nothing_playing_has_no_cover(provider, store, device, image_host):
    device()

    _run(provider, FakeSpotify(queue="204"))

    assert len(image_host.calls) == 0
    assert store.keys("v1:art:*") == []


def test_nothing_playing_is_stored_as_such(provider, store, device):
    """Spotify's 204 (nothing playing) is a queue with nothing playing, not a missing key."""
    device_id = device()

    _run(provider, FakeSpotify(queue="204"))

    assert _stored(store, player_key(device_id))["spotify"] == {"currently_playing": None, "queue": []}


def test_only_the_services_switched_on_are_fetched(provider, store, device, broker):
    device_id = device()

    _run(provider)

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] == PLAYER["spotify"]
    assert stored["apple_music"] is None
    assert broker.posts("apple-music-token") == []


def test_only_the_screens_the_broker_lists_are_fetched(provider, store, device):
    """Music off, or Spotify alone and not linked: the targets route leaves them out (its own tests have which)."""
    device(spotify=False)
    device(linked=False)
    fake = FakeSpotify()

    assert _run(provider, fake) == 0

    assert store.keys() == []
    assert fake.gets == []


def test_apple_music_switched_on_but_not_connected_is_nothing_playing(provider, store, device, broker):
    """Its part is there, empty: null would mean its fetch failed. Apple isn't asked, and no plays are posted."""
    device_id = device(spotify=False, apple_music=True, linked=False)

    with patch("broker.clients.apple_music.recently_played") as played:
        provider.run_cycle()

    played.assert_not_called()
    assert broker.plays == []
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_apple_music_without_a_musickit_key_is_nothing_playing(provider, store, device, broker):
    device_id = device(spotify=False, apple_music=True)
    broker.musickit = False

    with patch("broker.clients.apple_music.recently_played") as played:
        provider.run_cycle()

    played.assert_not_called()
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_apple_music_is_read_with_the_tokens_the_broker_hands_over(provider, device, broker):
    """The developer token is signed by the broker: the MusicKit key never leaves it."""
    device(spotify=False, apple_music=True)

    with patch("broker.clients.apple_music.recently_played", return_value=APPLE_SONGS) as played:
        provider.run_cycle()

    played.assert_called_once_with(USER_TOKEN, DEVELOPER_TOKEN)


@pytest.mark.parametrize("tokens", [{"user_token": "", "developer_token": "x"}, {"user_token": "x"}])
def test_apple_music_tokens_missing_from_the_answer_skip_the_screen(provider, device, broker, tokens):
    """Never a developer token of the provider's own: only the broker has the MusicKit key."""
    device(spotify=False, apple_music=True)
    answer = broker.post_json

    def post_json(path, body):
        return tokens if path.endswith("/apple-music-token") else answer(path, body)

    broker.post_json = post_json
    with (
        patch("broker.clients.apple_music.recently_played") as played,
        patch.object(provider, "logger") as logger,
    ):
        assert provider.run_cycle() == 0

    played.assert_not_called()
    assert "skipping" in logger.warning.call_args.args[0]


def test_each_read_of_apple_music_is_posted_for_the_broker_to_log(provider, clock, device, broker):
    """The broker logs the new plays (the top lists are counted from them) and keeps where the reads got to.

    Each full cycle posts what it read, every song as Apple listed it; the top lists come back only when they're due.
    """
    device_id = device(spotify=False, apple_music=True)
    one, two, three = (apple_song(song_id, name=f"Song {song_id}") for song_id in ("1", "2", "3"))

    _run(provider, apple_songs=[one, two])
    clock.advance(INTERVAL_S)
    _run(provider, apple_songs=[three, three, one])
    clock.advance(TOP_INTERVAL_S)
    _run(provider, apple_songs=[])

    assert broker.plays == [
        (device_id, ["1", "2"], True),
        (device_id, ["3", "3", "1"], False),
        (device_id, [], True),
    ]
    assert broker.posts("apple-music-plays")[0]["songs"] == [one, two]


def test_apple_music_switched_off_is_not_read_or_logged(provider, device, broker):
    """Even with a token: plays are only logged while the screen shows Apple Music."""
    device(apple_music=False)

    with (
        patch("broker.clients.spotify.requests.get", side_effect=FakeSpotify().get),
        patch("broker.clients.apple_music.recently_played") as played,
    ):
        provider.run_cycle()

    played.assert_not_called()
    assert broker.plays == []


def test_a_token_apple_refuses_is_forgotten_and_shown_as_nothing_playing(provider, store, device, broker):
    """Apple's 401 or 403: the broker forgets it, so the settings page asks to connect again."""
    device_id = device(spotify=False, apple_music=True)

    with patch("broker.clients.apple_music.recently_played", side_effect=apple_music.AppleMusicRefusedError):
        provider.run_cycle()

    assert ("DELETE", f"{API}/devices/{device_id}/apple-music-token", None) in broker.calls
    assert device_id not in broker.apple_tokens
    assert broker.plays == []
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_one_devices_revoked_token_doesnt_stop_the_others(provider, store, device, broker):
    """Spotify won't refresh it (the broker's 502): logged, and tried again next cycle."""
    revoked = device()
    fine = device()
    broker.spotify_refused.add(revoked)

    assert _run(provider) == 2

    assert store.get(player_key(revoked)) is None
    assert store.get(top_key(revoked)) is None
    assert _stored(store, player_key(fine)) == {**PLAYER, "apple_music": None}
    # Only the player's token is asked for (the position's, then the queue's): the top lists would only fail the same.
    assert len(broker.posts("spotify-token", revoked)) == 2


def test_a_failing_service_leaves_the_other_ones_part(provider, store, device, broker):
    device_id = device(apple_music=True)
    broker.spotify_refused.add(device_id)

    _run(provider)

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] is None
    assert stored["apple_music"] == PLAYER["apple_music"]


def test_a_partial_top_fetch_doesnt_replace_a_full_one(provider, clock, store, device, broker):
    device_id = device(apple_music=True)
    _run(provider)
    assert _stored(store, top_key(device_id)) == TOP
    broker.spotify_refused.add(device_id)

    clock.advance(TOP_INTERVAL_S)
    _run(provider)

    assert _stored(store, top_key(device_id)) == TOP  # kept, not replaced by Apple Music's alone
    assert _stored(store, player_key(device_id))["spotify"] is None


def test_the_spotify_token_is_asked_for_once_a_cycle(provider, clock, device, broker):
    """And used for the position, the queue and the top lists; the broker refreshes it when it's due."""
    device_id = device()
    fake = FakeSpotify()

    _run(provider, fake)

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}]
    assert len(fake.gets) == 6  # the position, the queue, and two time ranges of tracks and artists
    assert set(fake.tokens) == {ACCESS}
    clock.advance(BURST_INTERVAL_S)
    _run(provider, fake)
    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}] * 2


def test_a_token_spotify_refuses_is_refreshed_once_and_the_call_tried_again(provider, store, device, broker):
    """Spotify's 401: the broker refreshes it at once (force_refresh), and the rest of the cycle uses the new one."""
    device_id = device()
    fake = FakeSpotify(refused={ACCESS})

    assert _run(provider, fake) == 2

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}, {"force_refresh": True}]
    assert fake.tokens == [ACCESS] + [REFRESHED] * 6
    assert _stored(store, player_key(device_id)) == {**PLAYER, "apple_music": None}


def test_a_refreshed_token_spotify_refuses_too_isnt_refreshed_again(provider, store, device, broker):
    """Once a cycle: a refused refresh is logged, and the next cycle tries again."""
    device_id = device()
    fake = FakeSpotify(refused={ACCESS, REFRESHED})

    with patch.object(provider, "logger") as logger:
        assert _run(provider, fake) == 0

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}, {"force_refresh": True}]
    assert logger.exception.called
    assert store.get(player_key(device_id)) is None


def test_the_top_lists_are_fetched_every_half_hour(provider, clock, store, device):
    device_id = device()
    fake = FakeSpotify()

    def top_calls():
        return sum(1 for url, _ in fake.gets if "/me/top/" in url)

    _run(provider, fake)
    assert top_calls() == 4  # two time ranges, tracks and artists
    clock.advance(60)
    _run(provider, fake)
    assert top_calls() == 4
    assert sum(1 for url, _ in fake.gets if url.endswith("/queue")) == 2
    clock.advance(TOP_INTERVAL_S)
    _run(provider, fake)
    assert top_calls() == 8
    assert store.get(top_key(device_id)) is not None


def test_switching_a_service_on_fetches_its_top_lists_at_once(provider, store, device, broker):
    device_id = device()
    _run(provider)
    broker.want(device_id, "spotify", "apple_music")

    _run(provider)

    assert _stored(store, top_key(device_id))["apple_music"] == TOP["apple_music"]


def test_a_failed_top_fetch_is_tried_again_next_cycle(provider, store, clock, device):
    """Any failure but a 429 (which waits for Retry-After, see below) is tried again on the next cycle."""
    device_id = device()
    failing = FakeSpotify()
    original = failing.get

    def get(url, **kwargs):
        if "/me/top/" in url:
            return _response({"error": "server error"}, 500)
        return original(url, **kwargs)

    failing.get = get  # ty: ignore[invalid-assignment] -- a plain function for the method, as monkeypatching does
    _run(provider, failing)
    assert store.get(top_key(device_id)) is None

    clock.advance(INTERVAL_S)
    _run(provider)

    assert _stored(store, top_key(device_id))["spotify"] == TOP["spotify"]


def test_redis_down_is_logged_and_tried_next_tick(device, broker):
    device_id = device()
    server = fakeredis.FakeServer()
    server.connected = False  # every command raises ConnectionError
    store = fakeredis.FakeRedis(server=server, decode_responses=True)
    provider = MusicProvider(Flask(__name__), store, clock=lambda: FETCHED_AT, client=broker)

    # Patched rather than caplog: other tests (alembic's logging set-up) can leave loggers disabled.
    with (
        patch("broker.clients.spotify.requests.get", side_effect=FakeSpotify().get),
        patch.object(provider, "logger") as logger,
    ):
        provider._try_cycle()  # the loop's own error handling: it doesn't raise

    assert "couldn't reach Redis" in logger.warning.call_args.args[0]
    server.connected = True
    with patch("broker.clients.spotify.requests.get", side_effect=FakeSpotify().get):
        provider._try_cycle()
    # The top lists weren't counted as fetched while they couldn't be written.
    assert provider.store.get(top_key(device_id)) is not None


def test_main_runs_the_provider_in_the_brokers_own_app(monkeypatch):
    """Still, until Wave 3 drops the data volume's writable mount (docker-compose.yml, tests/test_compose.py).

    The provider itself never reads or writes the database (see below).
    """
    served = []
    monkeypatch.setattr(loop, "serve", lambda *args: served.append(args))

    music.main()

    assert served == [(MusicProvider, create_app)]


def test_the_provider_never_imports_the_database():
    """Its reads and writes go through the broker's internal API; the database is the broker's alone.

    create_app is only main's, for the app loop.serve starts it in.
    """
    tree = ast.parse(Path(music.__file__).read_text())
    imported = {
        alias.name if isinstance(node, ast.Import) else f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }

    assert not {name for name in imported if name.startswith(("broker.db", "broker.models", "sqlalchemy"))}
    assert "db" not in vars(music)


@pytest.mark.parametrize(("headers", "wait"), [({"Retry-After": "120"}, 120), ({}, music.DEFAULT_BACKOFF_S)])
def test_a_429_stops_all_spotify_calls_until_retry_after(provider, clock, device, broker, headers, wait):
    """Spotify's limit is the app's: once it says 429, no device's Spotify is asked again until it said to."""
    device_id = device()
    throttled = FakeSpotify(top_429=headers)

    with patch.object(provider, "logger") as logger:
        _run(provider, throttled)
    logger.warning.assert_called_once_with(
        "Music: %s is rate-limiting the app (429); calling it again in %ds", "spotify", wait
    )
    logger.exception.assert_not_called()  # a warning, not a stack trace each time
    assert sum("/me/top/" in url for url, _ in throttled.gets) == 1  # it stopped at the first 429

    clock.advance(wait - 1)
    waiting = FakeSpotify()
    asked = len(broker.posts("spotify-token", device_id))
    _run(provider, waiting)
    assert waiting.gets == []  # neither the player nor the top lists
    assert len(broker.posts("spotify-token", device_id)) == asked  # nor a token to call it with

    clock.advance(1)
    recovered = FakeSpotify()
    _run(provider, recovered)
    assert any("/me/top/" in url for url, _ in recovered.gets)


def test_other_errors_are_not_treated_as_rate_limits():
    retry_after = music.retry_after
    assert retry_after(requests.HTTPError("500", response=_response(None, 500))) is None
    assert retry_after(ValueError("boom")) is None
    unreadable = requests.HTTPError("429", response=_response(None, 429, {"Retry-After": "soon"}))
    assert retry_after(unreadable) == music.DEFAULT_BACKOFF_S


# --- when the broker's internal API fails ----------------------------------------------------------


def _publish(provider, clock, device):
    """Run a full cycle with Spotify playing, then move to the next burst cycle; return (device id, its keys)."""
    device_id = device(apple_music=True)
    _run(provider)
    clock.advance(INTERVAL_S)
    return device_id, {key: provider.store.get(key) for key in (player_key(device_id), top_key(device_id))}


@pytest.mark.parametrize(
    "error",
    [_error(502), _error(503), InternalApiError("Internal API: GET failed (ReadTimeout)"), _error(401)],
)
def test_no_targets_skips_the_cycle_and_keeps_whats_published(provider, clock, store, device, broker, error):
    """The broker restarting behind a deploy, say: the keys stay (they lapse on their own), and so does the burst."""
    device_id, published = _publish(provider, clock, device)
    broker.failing["targets"] = error
    fake = FakeSpotify()

    with patch.object(provider, "logger") as logger:
        assert _run(provider, fake) == 0

    assert fake.gets == []
    assert {key: store.get(key) for key in published} == published
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s() == BURST_INTERVAL_S
    assert "trying again next tick" in logger.warning.call_args.args[0]
    logger.exception.assert_not_called()
    # And the next cycle goes on from where it was: the minute's full fetch.
    del broker.failing["targets"]
    clock.advance(INTERVAL_S)
    _run(provider)
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


@pytest.mark.parametrize("route", ["spotify-token", "apple-music-token", "apple-music-plays"])
@pytest.mark.parametrize(
    "error",
    [
        _error(500),
        _error(503),
        InternalApiError("Internal API: POST failed (ReadTimeout)"),
        # No such route: a broker older than the provider, which isn't "not linked".
        _error(404),
    ],
)
def test_a_screen_the_broker_cant_answer_for_is_skipped_and_keeps_its_keys(
    provider, clock, store, device, broker, route, error
):
    """Only that screen, and only this cycle: nothing of its is written or deleted, and the others carry on."""
    device_id, published = _publish(provider, clock, device)
    other = device()
    broker.failing[route] = error

    with patch.object(provider, "logger") as logger:
        _run(provider)

    assert {key: store.get(key) for key in published} == published
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert "skipping" in logger.warning.call_args.args[0]
    if route != "spotify-token":
        assert _stored(store, player_key(other))["spotify"] == PLAYER["spotify"]
    del broker.failing[route]
    clock.advance(INTERVAL_S)
    _run(provider)
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


def test_the_logs_carry_no_tokens_or_listening(provider, device, broker, caplog):
    """Not the tokens the broker hands over, nor what anyone played, nor what any of them answered."""
    caplog.set_level("DEBUG")
    refused = device()  # Spotify won't renew its token
    broker.spotify_refused.add(refused)
    retried = device()  # Spotify refuses its token once
    skipped = device(spotify=False, apple_music=True)  # the broker can't take its plays
    broker.failing["apple-music-plays"] = _error(500)

    _run(provider, FakeSpotify(refused={ACCESS}))
    del broker.failing["apple-music-plays"]
    with (
        patch("broker.clients.spotify.requests.get", side_effect=FakeSpotify().get),
        patch("broker.clients.apple_music.recently_played", side_effect=apple_music.AppleMusicRefusedError),
    ):
        provider.run_cycle()

    assert f"couldn't fetch device {refused}'s spotify" in caplog.text
    assert "SpotifyRefreshError" in caplog.text
    assert f"skipping device {skipped}" in caplog.text
    assert broker.posts("spotify-token", retried)[1] == {"force_refresh": True}
    assert ("DELETE", f"{API}/devices/{skipped}/apple-music-token", None) in broker.calls
    for secret in (ACCESS, REFRESHED, USER_TOKEN, DEVELOPER_TOKEN, "Efecto", "Tití", "Bad Bunny", "Espresso"):
        assert secret not in caplog.text


# --- while Spotify plays: the position, every BURST_INTERVAL_S ---------------------------------------------------


def _pool(store, *device_ids):
    """Put screens in the render pool, as services/render_screens.py does."""
    store.hset(SCREENS, mapping={device_id: f"screen-{device_id}" for device_id in device_ids})


def _jobs(store):
    """Return the render pool's queue, and take its jobs as the pool's worker would (pop, then claim: the flag goes)."""
    jobs = store.lrange(JOBS, 0, -1)
    store.delete(JOBS, *(queued_key(device_id) for device_id in jobs))
    return jobs


def _urls(fake):
    return [url.removeprefix(SPOTIFY_API) for url, _ in fake.gets]


def test_the_position_is_stored_with_the_time_it_was_fetched(provider, store, device):
    device_id = device()

    _run(provider)

    assert _stored(store, player_key(device_id))["spotify_playback"] == PLAYER["spotify_playback"]


def test_a_playing_track_asks_for_a_faster_refresh_and_queues_a_render(provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(provider)

    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert 0 < store.ttl(pace_key(device_id)) <= PACE_TTL_S
    assert _jobs(store) == [device_id]
    assert provider.interval_s() == BURST_INTERVAL_S


def test_between_minutes_only_the_position_is_fetched_and_written(provider, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(provider)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify(playback=playback_answer(progress_ms=81234))

    assert _run(provider, fake) == 1

    assert _urls(fake) == ["/me/player/currently-playing"]
    stored = _stored(store, player_key(device_id))
    # The queue is the last full cycle's, with its time; the position is new.
    assert stored["fetched_at"] == PLAYER["fetched_at"]
    assert stored["spotify"] == PLAYER["spotify"]
    assert stored["spotify_playback"] == {
        "fetched_at": datetime.fromtimestamp(clock(), UTC).isoformat(),
        "is_playing": True,
        "progress_ms": 81234,
        "track_id": "tab01",
    }
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert _jobs(store) == [device_id]


def test_the_minute_fetches_everything_again(provider, clock, store, device):
    device_id = device()
    _run(provider)
    clock.advance(BURST_INTERVAL_S)
    _run(provider)
    clock.advance(BURST_INTERVAL_S)
    _run(provider)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify()

    _run(provider, fake)

    assert _urls(fake)[:2] == ["/me/player/currently-playing", "/me/player/queue"]
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


def test_a_new_track_fetches_the_queue_at_once(provider, clock, store, device):
    device_id = device()
    _run(provider)
    clock.advance(BURST_INTERVAL_S)
    other = {**PLAYER["spotify"]["currently_playing"], "id": "tab02", "name": "Please Please Please"}
    fake = FakeSpotify(
        queue={"currently_playing": other, "queue": []}, playback=playback_answer(item=other, progress_ms=900)
    )

    _run(provider, fake)

    assert "/me/player/queue" in _urls(fake)
    stored = _stored(store, player_key(device_id))
    assert stored["spotify"]["currently_playing"]["id"] == "tab02"
    assert stored["spotify_playback"]["track_id"] == "tab02"


def test_paused_ends_the_burst_with_one_last_render(provider, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(provider)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)

    _run(provider, FakeSpotify(playback=playback_answer(is_playing=False)))

    stored = _stored(store, player_key(device_id))
    assert stored["spotify_playback"]["is_playing"] is False
    assert store.get(pace_key(device_id)) is None
    assert _jobs(store) == [device_id]
    assert provider.interval_s() == INTERVAL_S
    # And no more renders from this provider while it stays paused.
    clock.advance(INTERVAL_S)
    _run(provider, FakeSpotify(playback=playback_answer(is_playing=False)))
    assert _jobs(store) == []


def test_nothing_playing_has_no_position_and_no_pace(provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(provider, FakeSpotify(queue="204", playback="204"))

    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None
    assert _jobs(store) == []
    assert provider.interval_s() == INTERVAL_S


def test_stopping_between_minutes_fetches_the_queue_and_queues_a_last_render(provider, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(provider)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)

    _run(provider, FakeSpotify(queue="204", playback="204"))

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] == {"currently_playing": None, "queue": []}
    assert stored["spotify_playback"] is None
    assert _jobs(store) == [device_id]
    assert provider.interval_s() == INTERVAL_S


def test_a_position_that_cant_be_fetched_leaves_the_last_one_and_the_pace(provider, clock, store, device):
    device_id = device()
    _run(provider)
    before = store.get(player_key(device_id))
    clock.advance(BURST_INTERVAL_S)

    assert _run(provider, FakeSpotify(playback="fail")) == 0

    assert store.get(player_key(device_id)) == before
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s() == BURST_INTERVAL_S


def test_an_episode_has_no_position_to_show(provider, store, device):
    device_id = device()

    _run(provider, FakeSpotify(playback={"item": None, "progress_ms": 5000, "is_playing": True}))

    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None


def test_a_device_no_longer_wanted_stops_the_burst(provider, clock, device, broker):
    device_id = device()
    _run(provider)
    assert provider.interval_s() == BURST_INTERVAL_S
    broker.want(device_id)
    clock.advance(BURST_INTERVAL_S)

    _run(provider)

    assert provider.interval_s() == INTERVAL_S


def test_apple_music_alone_never_bursts_and_is_fetched_once_a_minute(provider, clock, store, device):
    device_id = device(spotify=False, apple_music=True)
    _run(provider)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify()

    assert _run(provider, fake) == 0

    assert fake.gets == []
    assert provider.interval_s() == INTERVAL_S
    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None


def test_a_render_job_that_cant_be_queued_doesnt_cost_the_position(provider, store, device):
    device_id = device()
    _pool(store, device_id)
    with patch.object(render_jobs, "enqueue", side_effect=lambda *_: 0):
        _run(provider)

    assert _stored(store, player_key(device_id))["spotify_playback"] is not None
