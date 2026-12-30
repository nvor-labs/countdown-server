"""How the bikes map provider says it is, after each cycle (services/provider_state.py, published by providers/loop.py).

The list of builds is answered by `responses` through the real latest_build, and the cuts by a fake pmtiles CLI, so
what is counted is what a call came to. What a real Mosquitto makes of the message is tests/test_mosquitto.py's.
"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
import requests
import responses
from countdown_api import fixtures
from countdown_api.models import ProviderState
from redis.exceptions import ConnectionError as RedisConnectionError

from broker.providers import loop
from broker.providers.bikes_map import INTERVAL_S, BikesMapProvider
from broker.providers.internal_client import InternalApiError
from broker.services import bikes_map
from tests.conftest import FakeMqtt
from tests.fake_store import FakeStore

NOW = datetime(2026, 12, 11, 12, 10, tzinfo=UTC)
NEXT_TICK = datetime(2026, 12, 11, 13, 0, tzinfo=UTC)
HOME, WORK = "40.7580,-73.9855", "51.5007,-0.1246"
BUILDS = [{"key": "20261211.pmtiles", "version": "4.15.2"}]


class Clock:
    def __init__(self):
        self.now = NOW.timestamp()

    def __call__(self):
        return self.now


class Cli:
    """subprocess.run as cut() calls it: each cut takes 2 seconds, and gives a map unless `error` is set."""

    def __init__(self, clock):
        self.clock = clock
        self.error: Exception | None = None

    def __call__(self, command, **_kwargs):
        self.clock.now += 2
        if self.error is not None:
            raise self.error
        Path(command[3]).write_bytes(bikes_map.MAGIC)
        return subprocess.CompletedProcess(command, 0)

    def says(self, text: str) -> None:
        """Have it exit with 1, saying `text` and where it was cutting."""
        self.error = subprocess.CalledProcessError(1, ["pmtiles", HOME], output=f"--bbox={HOME} {text}\n".encode())


class Positions:
    """InternalClient as the provider calls it: answers `positions`, or raises `error`."""

    def __init__(self):
        self.positions: list[str] = []
        self.error: Exception | None = None

    def get_json(self, _path):
        if self.error is not None:
            raise self.error
        return {"positions": self.positions}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cli(clock):
    return Cli(clock)


@pytest.fixture
def client():
    return Positions()


@pytest.fixture
def builds():
    """Answer the list of builds, with one to cut from until a test has it answer otherwise."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.get(bikes_map.BUILDS_URL, json=BUILDS)
        yield mock


@pytest.fixture
def provider(tmp_path, clock, cli, client, builds, monkeypatch):
    provider = BikesMapProvider(
        FakeStore(decode_responses=True),
        root=tmp_path / "maps",
        clock=clock,
        cut=partial(bikes_map.cut, run=cli),
        client=client,
    )
    monkeypatch.setattr(provider, "publisher", FakeMqtt())
    return provider


def _after_a_cycle(provider) -> ProviderState:
    """Run a cycle and return what it published."""
    before = len(provider.publisher.sent)
    provider._try_cycle()
    [(topic, payload, expiry_s)] = provider.publisher.sent[before:]
    assert topic == "v1/providers/bikes-map/state"
    assert expiry_s == 7 * 24 * 60 * 60
    # Every field is there, null or not: the contract requires them.
    return ProviderState.model_validate_json(payload)


def _calls(state: ProviderState) -> dict[str, int]:
    """Return the calls that were made, by how they ended."""
    return {outcome: number for outcome, number in state.calls if outcome != "since" and number}


def test_each_cycle_says_how_the_provider_is(provider, client):
    client.positions = [HOME, WORK]

    state = _after_a_cycle(provider)

    assert state == ProviderState.model_validate(
        {
            "provider": "bikes-map",
            "source": "bikes",
            "subscriptions": 2,
            "ran_at": NOW,
            "took_s": 4,
            "interval_s": INTERVAL_S,
            "api": "ok",
            "waiting_until": None,
            # The list of builds, and a cut for each position.
            "calls": {
                "since": NOW,
                "worked": 3,
                "throttled": 0,
                "refused": 0,
                "server_error": 0,
                "no_answer": 0,
            },
        }
    )


def test_the_message_has_the_fields_of_the_contracts_example(provider):
    provider._try_cycle()

    [(_, payload, _)] = provider.publisher.sent
    example = fixtures.load("provider_states.json")["ok"]
    assert json.loads(payload).keys() == example.keys()
    assert json.loads(payload)["calls"].keys() == example["calls"].keys()


def test_with_no_positions_its_asleep(provider):
    state = _after_a_cycle(provider)

    assert state.subscriptions == 0
    assert state.api == "ok"
    assert _calls(state) == {}


def test_the_calls_are_counted_from_the_start(provider, client, clock):
    client.positions = [HOME]
    _after_a_cycle(provider)
    clock.now += INTERVAL_S
    client.positions = [HOME, WORK]

    state = _after_a_cycle(provider)

    assert _calls(state) == {"worked": 4}
    assert state.calls.since == NOW
    assert state.ran_at == NOW + timedelta(seconds=INTERVAL_S + 2)


@pytest.mark.parametrize(
    ("answer", "counted"),
    [
        ({"status": 403}, "refused"),
        ({"status": 503}, "server_error"),
        ({"body": requests.ConnectionError("down")}, "no_answer"),
        ({"body": requests.ReadTimeout("slow")}, "no_answer"),
    ],
    ids=["403", "503", "unreachable", "timeout"],
)
def test_a_list_of_builds_that_cant_be_had_is_failing(provider, client, builds, answer, counted):
    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, **answer)

    state = _after_a_cycle(provider)

    assert (state.api, _calls(state), state.subscriptions) == ("failing", {counted: 1}, 1)


@pytest.mark.parametrize("answer", [{"status": 404}, {"body": "not json"}, {"json": []}])
def test_a_list_that_was_answered_worked_whatever_is_in_it(provider, client, builds, answer):
    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, **answer)

    state = _after_a_cycle(provider)

    assert (state.api, _calls(state)) == ("ok", {"worked": 1})


@pytest.mark.parametrize(
    ("said", "counted"),
    [
        ("Failed to extract, Failed to create range reader for 20261211.pmtiles, HTTP error: 500", "server_error"),
        ("Failed to extract, Failed to create range reader for 20261211.pmtiles, HTTP error: 403", "refused"),
        ("Failed to extract, HTTP error indicates file has changed: 412", "refused"),
        ("Failed to extract, unexpected EOF", "no_answer"),
    ],
)
def test_a_cut_that_failed_is_counted_by_the_status_the_cli_gives(provider, client, cli, said, counted):
    client.positions = [HOME]
    cli.says(said)

    state = _after_a_cycle(provider)

    # OK all the same, as the contract has it: one of its calls worked, the list of builds.
    assert (state.api, _calls(state)) == ("ok", {"worked": 1, counted: 1})


def test_a_cut_that_took_too_long_got_no_answer(provider, client, cli):
    client.positions = [HOME]
    cli.error = subprocess.TimeoutExpired(["pmtiles"], bikes_map.CUT_TIMEOUT_S)

    assert _calls(_after_a_cycle(provider)) == {"worked": 1, "no_answer": 1}


def test_a_cut_that_never_asked_isnt_counted(provider, client, cli):
    client.positions = [HOME]
    cli.error = FileNotFoundError(2, "No such file or directory", "pmtiles")

    assert _calls(_after_a_cycle(provider)) == {"worked": 1}


def test_a_cycle_with_no_calls_leaves_the_api_as_it_was(provider, client, builds, clock):
    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, status=503)
    assert _after_a_cycle(provider).api == "failing"

    client.positions = []
    clock.now += INTERVAL_S
    assert _after_a_cycle(provider).api == "failing"

    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, json=BUILDS)
    clock.now += INTERVAL_S
    assert _after_a_cycle(provider).api == "ok"


@pytest.mark.parametrize(
    ("retry_after", "until"),
    [
        ({}, NEXT_TICK),
        ({"Retry-After": "120"}, NOW + timedelta(seconds=120)),
        ({"Retry-After": "0"}, NEXT_TICK),
        ({"Retry-After": "Fri, 11 Dec 2026 12:30:00 GMT"}, NEXT_TICK),
        ({"Retry-After": "9" * 5000}, NOW + timedelta(days=7)),
    ],
    ids=["none", "seconds", "over-already", "a-date", "absurd"],
)
def test_a_list_that_asks_to_slow_down_is_backing_off(provider, client, builds, retry_after, until):
    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, status=429, headers=retry_after)

    state = _after_a_cycle(provider)

    assert (state.api, state.waiting_until, _calls(state)) == ("backing_off", until, {"throttled": 1})


def test_it_backs_off_until_then_and_is_then_as_it_was(provider, client, builds, clock):
    client.positions = [HOME]
    builds.replace(responses.GET, bikes_map.BUILDS_URL, status=429, headers={"Retry-After": "120"})
    _after_a_cycle(provider)
    client.positions = []

    clock.now += 60
    assert _after_a_cycle(provider).api == "backing_off"

    clock.now += 60
    state = _after_a_cycle(provider)
    assert (state.api, state.waiting_until) == ("ok", None)


def test_a_cut_that_is_told_to_slow_down_is_backing_off_until_one_works(provider, client, cli, clock):
    client.positions = [HOME]
    cli.says("Failed to extract, HTTP error: 429")

    state = _after_a_cycle(provider)
    assert (state.api, state.waiting_until) == ("backing_off", NEXT_TICK)
    assert _calls(state) == {"worked": 1, "throttled": 1}

    cli.error = None
    clock.now += INTERVAL_S
    state = _after_a_cycle(provider)
    assert (state.api, state.waiting_until) == ("ok", None)


def test_without_the_positions_what_it_said_last_stands(provider, client):
    client.error = InternalApiError("Internal API: GET answered 502", status=502)

    provider._try_cycle()

    assert provider.publisher.sent == []


@pytest.mark.parametrize("error", [RedisConnectionError("down"), RuntimeError("a bug")])
def test_a_cycle_that_failed_once_it_had_the_positions_says_how_it_is(provider, client, monkeypatch, error):
    client.positions = [HOME]

    def fail(*_args):
        raise error

    monkeypatch.setattr(bikes_map, "sweep", fail)

    assert _after_a_cycle(provider).subscriptions == 1


def test_a_clock_put_back_during_a_cycle_doesnt_make_it_take_less_than_nothing(provider, clock, monkeypatch):
    def put_back(*_args):
        clock.now -= 3600
        return 0

    monkeypatch.setattr(bikes_map, "sweep", put_back)

    assert _after_a_cycle(provider).took_s == 0


def test_neither_the_message_nor_the_logs_say_where(provider, client, cli, caplog):
    caplog.set_level("DEBUG")
    client.positions = [HOME, WORK]
    cli.says("Failed to extract, HTTP error: 500")

    provider._try_cycle()

    [(_, payload, _)] = provider.publisher.sent
    said = payload.decode() + caplog.text
    names = [bikes_map.file_name(member) for member in client.positions]
    for secret in ("40.75", "73.98", "51.50", "0.12", "protomaps", "http", *names):
        assert secret not in said


def test_a_publisher_that_fails_fails_no_cycle(provider, client, monkeypatch, caplog):
    client.positions = [HOME]

    def fail(*_args, **_kwargs):
        raise RuntimeError(HOME)

    monkeypatch.setattr(provider.publisher, "publish", fail)

    provider._try_cycle()

    assert len(bikes_map.maps(provider.root)) == 1
    assert "couldn't say how it is (RuntimeError)" in caplog.text
    assert HOME not in caplog.text


@pytest.fixture
def publishers(monkeypatch):
    """Stand in for Publisher, and return what each was made with."""
    made = []
    monkeypatch.setattr(loop, "Publisher", lambda *args, **kwargs: made.append((args, kwargs)) or FakeMqtt())
    return made


def test_it_signs_in_to_mosquitto_as_the_providers(monkeypatch, publishers):
    monkeypatch.setenv("MQTT_HOST", "mosquitto")
    monkeypatch.setenv("MQTT_PASSWORD", "pw")

    assert BikesMapProvider(FakeStore()).publisher is not None
    assert publishers == [(("mosquitto", 1883), {"username": "providers", "password": "pw"})]


@pytest.mark.parametrize(
    ("host", "password", "warnings"), [(None, "pw", 0), ("", "pw", 0), ("mosquitto", None, 1), ("mosquitto", "", 1)]
)
def test_without_a_mosquitto_or_a_password_it_runs_and_says_nothing(
    monkeypatch, publishers, tmp_path, cli, clock, client, builds, caplog, host, password, warnings
):
    for name, value in (("MQTT_HOST", host), ("MQTT_PASSWORD", password)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    client.positions = [HOME]
    provider = BikesMapProvider(
        FakeStore(), root=tmp_path, clock=clock, cut=partial(bikes_map.cut, run=cli), client=client
    )

    provider._try_cycle()

    assert (provider.publisher, publishers) == (None, [])
    assert len(bikes_map.maps(tmp_path)) == 1
    assert ["MQTT_PASSWORD" in record.message for record in caplog.records if record.levelname == "WARNING"] == (
        [True] * warnings
    )
