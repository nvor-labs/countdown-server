"""The developer provider (broker/providers/developer.py): what it writes to the store and the pace it asks for.

The store contract's developer.json (countdown_api.fixtures) is the stored value: countdown's renderer tests read the
same file, so a change to either side that breaks the other shows up in both. The devices to poll come from the
broker's internal API (tests/routes/test_internal_developer.py), here a fake client's: the provider reads no database.
"""

import itertools
import json
import shutil
import threading
import time
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import fakeredis
import pytest
import redis
import requests
from countdown_api import fixtures
from cryptography.fernet import Fernet
from flask import Flask
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from broker.db import db
from broker.providers import developer, loop
from broker.providers.developer import (
    BURST_INTERVAL_S,
    IDLE_INTERVAL_S,
    PACE_S,
    PACE_TTL_S,
    TARGETS_PATH,
    TTL_S,
    DeveloperProvider,
    pace_key,
    stored_key,
)
from broker.providers.internal_client import InternalApiError, InternalClient
from broker.providers.loop import SUB_CHANGED, next_tick
from broker.services import render_jobs
from broker.services.render_jobs import JOBS, SCREENS, queued_key
from tests.fake_store import FakeStore

FIXTURE = fixtures.load("developer.json")
FETCHED_AT = datetime.fromisoformat(FIXTURE["fetched_at"]).timestamp()
GITHUB = FIXTURE["github"]
# A release that just finished, still on the panel for github.SHOWN_AFTER.
JUST_DONE_GITHUB = GITHUB | {
    "releases": [{**GITHUB["releases"][0], "state": "done", "finished": "2026-10-17T11:59:00+00:00"}]
}
# No release on the panel: none running, and none finished within github.SHOWN_AFTER.
IDLE_GITHUB = GITHUB | {"releases": []}


class FakeClient:
    """The internal API as the provider sees it: the broker's list of devices to poll, or a failure to answer."""

    def __init__(self):
        self.targets = []
        self.error = None
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return {"targets": [dict(target) for target in self.targets]}


@pytest.fixture
def store():
    return FakeStore(decode_responses=True)


@pytest.fixture
def provider_app():
    """Return an app with no database: the provider needs none."""
    return Flask(__name__)


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def provider(provider_app, store, client):
    return DeveloperProvider(provider_app, store, clock=lambda: FETCHED_AT, client=client)


@pytest.fixture
def device(client):
    """Add a device to what the broker lists, as it lists one with the panel on: its id and its owner's token."""
    ids = (f"device-{n}" for n in itertools.count(1))

    def _make(*, enabled=True, token="github_pat_abc"):  # noqa: S107
        device_id = next(ids)
        if enabled:  # The broker lists only the devices with the panel on.
            client.targets.append({"device_id": device_id, "github_token": token})
        return device_id

    return _make


def _run(provider, github=GITHUB):
    with (
        patch("broker.clients.github.summary", return_value=github) as summary,
        patch("broker.clients.github.copilot_premium_requests", return_value=280),
        patch("broker.services.developer.ai_plans.plans", return_value=FIXTURE["plans"]),
    ):
        provider.run_cycle()
    return summary


def _stored(store, key):
    value = store.get(key)
    return None if value is None else json.loads(value)


def test_writes_the_panels_data_in_the_stored_shape(provider, store, device):
    device_id = device()

    _run(provider)

    assert _stored(store, stored_key(device_id)) == FIXTURE
    assert 0 < store.ttl(stored_key(device_id)) <= TTL_S


def test_a_running_release_asks_for_a_faster_refresh_that_lapses(provider, store, device):
    device_id = device()

    _run(provider)

    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert 0 < store.ttl(pace_key(device_id)) <= PACE_TTL_S


def test_a_release_just_finished_keeps_the_pace_while_it_shows(provider, store, device):
    device_id = device()
    _run(provider)

    _run(provider, JUST_DONE_GITHUB)

    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert _stored(store, stored_key(device_id))["github"]["releases"][0]["state"] == "done"


def test_the_pace_is_withdrawn_once_the_release_is_off_the_panel(provider, store, device):
    device_id = device()
    _run(provider, JUST_DONE_GITHUB)

    _run(provider, IDLE_GITHUB)

    assert store.get(pace_key(device_id)) is None


def _pool(store, *device_ids):
    """Put screens in the render pool, as services/render_screens.py does."""
    store.hset(SCREENS, mapping={device_id: f"screen-{device_id}" for device_id in device_ids})


def _jobs(store):
    """Return the render pool's queue, and take its jobs as the pool's worker would (pop, then claim: the flag goes)."""
    jobs = store.lrange(JOBS, 0, -1)
    store.delete(JOBS, *(queued_key(device_id) for device_id in jobs))
    return jobs


def test_each_cycle_of_a_release_queues_a_render_of_the_screen(provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(provider)
    assert _jobs(store) == [device_id]

    _run(provider)
    assert _jobs(store) == [device_id]


def test_a_render_still_queued_is_not_queued_twice(provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(provider)
    _run(provider)

    assert store.lrange(JOBS, 0, -1) == [device_id]


def test_the_cycle_that_finds_the_release_gone_queues_one_last_render(provider, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(provider, JUST_DONE_GITHUB)
    assert _jobs(store) == [device_id]

    _run(provider, IDLE_GITHUB)
    assert _jobs(store) == [device_id]

    _run(provider, IDLE_GITHUB)
    assert _jobs(store) == []


def test_no_release_queues_nothing(provider, store, device):
    _pool(store, device())

    _run(provider, IDLE_GITHUB)

    assert store.exists(JOBS) == 0


def test_only_the_screens_with_a_release_are_queued(provider, store, device):
    busy = device(token="busy")
    idle = device(token="idle")
    _pool(store, busy, idle)

    with (
        patch(
            "broker.clients.github.summary",
            side_effect=lambda token, _cache: GITHUB if token == "busy" else IDLE_GITHUB,
        ),
        patch("broker.clients.github.copilot_premium_requests", return_value=280),
        patch("broker.services.developer.ai_plans.plans", return_value=FIXTURE["plans"]),
    ):
        provider.run_cycle()

    assert _jobs(store) == [busy]


def test_a_screen_with_its_own_renderer_is_not_queued(provider, store, device):
    device()

    _run(provider)

    assert store.exists(JOBS) == 0


def test_a_github_failure_mid_release_queues_nothing(provider, store, device):
    _pool(store, device())
    _run(provider)
    _jobs(store)

    with patch("broker.clients.github.summary", side_effect=requests.HTTPError("502")):
        provider.run_cycle()

    assert _jobs(store) == []


def test_a_job_that_cant_be_queued_is_logged_by_type_and_the_cycle_goes_on(provider, store, device):
    first = device()
    second = device()
    _pool(store, first, second)
    # Only the job fails (its text quoting a key, as a failed command's would); the data and the pace still go in.
    script = Mock(side_effect=redis.ConnectionError(queued_key(first)))
    failing = patch.object(store, "register_script", return_value=script)

    with failing, patch.object(render_jobs, "logger") as logger:
        _run(provider)

    for device_id in (first, second):
        assert _stored(store, stored_key(device_id)) == FIXTURE
        assert store.get(pace_key(device_id)) == str(PACE_S)
    assert logger.warning.call_count == 2
    assert "ConnectionError" in logger.warning.call_args.args
    assert first not in repr(logger.warning.call_args_list)


def test_it_polls_faster_while_a_release_runs_and_goes_back_after(provider, device):
    device()
    assert provider.interval_s() == IDLE_INTERVAL_S

    _run(provider)
    assert provider.interval_s() == BURST_INTERVAL_S

    _run(provider, JUST_DONE_GITHUB)
    assert provider.interval_s() == BURST_INTERVAL_S

    _run(provider, IDLE_GITHUB)
    assert provider.interval_s() == IDLE_INTERVAL_S


def test_a_device_without_a_token_still_gets_its_plans(provider, store, device):
    device_id = device(token=None)

    with (
        patch("broker.clients.github.summary") as summary,
        patch("broker.services.developer.ai_plans.plans", return_value=FIXTURE["plans"]) as plans,
    ):
        provider.run_cycle()

    summary.assert_not_called()
    assert plans.call_args.kwargs == {"has_copilot": False}
    assert _stored(store, stored_key(device_id)) == FIXTURE | {"github": None}
    assert store.get(pace_key(device_id)) is None


def test_asks_the_broker_for_the_devices_to_poll(provider, client, device):
    device()

    _run(provider)

    assert client.paths == [TARGETS_PATH]
    assert TARGETS_PATH == "/internal/providers/developer/targets"


def test_a_device_the_broker_doesnt_list_is_not_polled(provider, store, device):
    device(enabled=False)

    summary = _run(provider)

    summary.assert_not_called()
    assert store.keys("v1:*") == []


def test_polls_everything_each_cycle_whether_or_not_anyone_is_looking(provider, device):
    device()

    first = _run(provider)
    second = _run(provider)

    assert (first.call_count, second.call_count) == (1, 1)


def test_a_github_failure_writes_nothing_and_keeps_the_pace_of_a_running_release(provider, store, device):
    device_id = device()
    _run(provider)
    before = store.get(stored_key(device_id))

    with patch("broker.clients.github.summary", side_effect=requests.HTTPError("502")):
        provider.run_cycle()

    assert store.get(stored_key(device_id)) == before
    assert provider.interval_s() == BURST_INTERVAL_S


def test_one_failing_device_does_not_lose_the_others(provider, store, device):
    broken = device(token="bad")
    fine = device(token="good")

    def summary(token, _cache):
        if token == "bad":
            msg = "401"
            raise requests.HTTPError(msg)
        return GITHUB

    with (
        patch("broker.clients.github.summary", side_effect=summary),
        patch("broker.clients.github.copilot_premium_requests", return_value=280),
        patch("broker.services.developer.ai_plans.plans", return_value=FIXTURE["plans"]),
    ):
        provider.run_cycle()

    assert store.get(stored_key(broken)) is None
    assert _stored(store, stored_key(fine)) == FIXTURE


def test_a_device_switched_off_stops_the_fast_polls(provider, client, device):
    device()
    _run(provider)
    client.targets.clear()

    _run(provider)

    assert provider.interval_s() == IDLE_INTERVAL_S


def _published(store, *device_ids):
    return {key: (store.get(key), store.ttl(key)) for d in device_ids for key in (stored_key(d), pace_key(d))}


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: GET answered 502", status=502),
        InternalApiError("Internal API: GET failed (ReadTimeout)"),
        InternalApiError("Internal API: GET couldn't connect (ConnectionError)"),
    ],
)
def test_when_the_broker_cant_say_whats_wanted_the_cycle_is_skipped_and_the_store_left_alone(
    provider, store, client, device, error
):
    """A broker restarting behind a deploy: what's published stays until its TTL, and the burst goes on."""
    device_id = device(token="github_pat_secret")
    _pool(store, device_id)
    _run(provider)
    _jobs(store)
    before = _published(store, device_id)
    client.error = error

    with patch.object(provider, "logger") as logger:
        summary = _run(provider)

    summary.assert_not_called()
    assert _published(store, device_id) == before
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s() == BURST_INTERVAL_S
    assert _jobs(store) == []
    assert logger.warning.call_count == 1
    assert "github_pat" not in repr(logger.mock_calls)

    # Once the broker answers again, the device is polled as before.
    client.error = None
    assert _run(provider).call_count == 1


def _answer(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


@pytest.mark.parametrize(
    "failure",
    [
        Mock(return_value=_answer(502, {"error": "bad gateway", "targets": [{"github_token": "github_pat_leak"}]})),
        Mock(side_effect=requests.ReadTimeout("http://countdown-server:5000/internal/providers/developer/targets")),
    ],
)
def test_the_real_client_failing_on_a_502_or_a_timeout_skips_the_cycle(provider_app, store, failure):
    """Through InternalClient: its retries spent, the cycle ends with nothing written and no body or URL logged."""
    session = Mock(spec=requests.Session)
    session.request = failure
    client = InternalClient("http://countdown-server:5000", "internal-token", session=session, sleep=lambda _: None)
    provider = DeveloperProvider(provider_app, store, clock=lambda: FETCHED_AT, client=client)

    with patch.object(provider, "logger") as logger:
        summary = _run(provider)

    summary.assert_not_called()
    assert store.keys("*") == []
    logged = repr(logger.mock_calls)
    assert "github_pat" not in logged
    assert "/internal" not in logged
    assert "internal-token" not in logged


def test_the_broker_answering_without_its_targets_skips_the_cycle(provider, store, client, device):
    device()
    client.get_json = Mock(return_value={"error": "something else"})

    with patch.object(provider, "logger") as logger:
        summary = _run(provider)

    summary.assert_not_called()
    assert store.keys("*") == []
    assert logger.warning.call_count == 1


def test_main_runs_the_provider_on_the_read_only_database(tmp_path, migrated_db, monkeypatch):
    """With only CREDENTIAL_ENCRYPTION_KEY of the broker's secrets, and no migrations: nothing is added beside it."""
    data = tmp_path / "data"
    data.mkdir()
    shutil.copyfile(migrated_db, data / "broker.db")
    monkeypatch.setenv("BROKER_DB_PATH", str(data / "broker.db"))
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    for name in ("FLASK_SECRET_KEY", "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    ran = []

    def run(self):  # a method, so not list.append itself, which wouldn't be handed the provider
        ran.append(self)

    monkeypatch.setattr(loop, "configure_logging", lambda: None)
    monkeypatch.setattr(loop, "connect", lambda: fakeredis.FakeRedis(decode_responses=True))
    monkeypatch.setattr(loop.signal, "signal", lambda *_: None)
    monkeypatch.setattr(DeveloperProvider, "run", run)

    developer.main()

    (provider,) = ran
    assert isinstance(provider.client, InternalClient)
    # Until the providers stop mounting the database (the plan's wave 3), it still runs in the read-only app.
    with provider.app.app_context():
        try:
            with pytest.raises(OperationalError, match="readonly"):
                db.session.execute(text("DELETE FROM device_config"))
        finally:
            db.session.remove()
            db.engine.dispose()
    assert [file.name for file in data.iterdir()] == ["broker.db"]


def test_redis_down_is_logged_and_tried_next_tick(provider_app, client, device):
    device()
    server = fakeredis.FakeServer()
    server.connected = False  # every command raises ConnectionError
    provider = DeveloperProvider(
        provider_app, fakeredis.FakeRedis(server=server, decode_responses=True), clock=lambda: FETCHED_AT, client=client
    )

    # Patched rather than caplog: other tests (alembic's logging set-up) can leave loggers disabled.
    with (
        patch("broker.clients.github.summary", return_value=GITHUB),
        patch("broker.clients.github.copilot_premium_requests", return_value=280),
        patch.object(provider, "logger") as logger,
    ):
        provider._try_cycle()  # the loop's own error handling: it doesn't raise

    assert "couldn't reach Redis" in logger.warning.call_args.args[0]


def test_a_nudge_on_sub_changed_ends_the_wait_early(provider_app, store, client):
    provider = DeveloperProvider(provider_app, store, clock=lambda: FETCHED_AT, client=client)
    assert not provider._listen(0.01)  # subscribes; nothing published yet

    store.publish(SUB_CHANGED, "")

    assert provider._listen(0.5)


def test_stop_ends_the_wait(provider_app, store, client):
    """Within a second, though the next tick is most of a minute away."""
    provider = DeveloperProvider(provider_app, store, clock=lambda: FETCHED_AT + 1, client=client)
    threading.Timer(0.1, provider.stop).start()

    started = time.monotonic()
    assert provider._wait_for_next_cycle() is False

    assert time.monotonic() - started < 2


def test_the_wait_says_when_a_message_ended_it(provider_app, store, client):
    """So the next cycle knows it was nudged (loop.ProviderLoop.nudged)."""
    provider = DeveloperProvider(provider_app, store, clock=lambda: FETCHED_AT + 1, client=client)
    provider._listen(0.01)  # subscribes
    store.publish(SUB_CHANGED, "")

    assert provider._wait_for_next_cycle() is True


def test_ticks_are_epoch_aligned_at_the_current_interval():
    assert next_tick(FETCHED_AT + 1, BURST_INTERVAL_S) % BURST_INTERVAL_S == 0
    assert developer.IDLE_INTERVAL_S > developer.BURST_INTERVAL_S
    assert datetime.fromtimestamp(next_tick(FETCHED_AT + 1, 60), UTC).second == 0


def _rate_limited(status=429, headers=None, text=""):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = text.encode()
    return requests.HTTPError(f"{status}", response=response)


class Clock:
    def __init__(self, now=FETCHED_AT):
        self.now = now

    def __call__(self):
        return self.now


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (_rate_limited(429, {"Retry-After": "90"}), 90),
        (_rate_limited(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(FETCHED_AT) + 600)}), 600),
        (_rate_limited(403, text='{"message": "You have exceeded a secondary rate limit"}'), 60),
    ],
)
def test_a_rate_limited_token_is_left_alone_until_github_says(provider_app, store, client, device, error, wait):
    device_id = device()
    clock = Clock()
    provider = DeveloperProvider(provider_app, store, clock=clock, client=client)
    _run(provider)
    before = store.get(stored_key(device_id))

    with patch("broker.clients.github.summary", side_effect=error), patch.object(provider, "logger") as logger:
        provider.run_cycle()
    assert "rate-limiting" in logger.warning.call_args.args[0]
    assert store.get(stored_key(device_id)) == before

    clock.now += wait - 1
    assert _run(provider).call_count == 0  # still backing off: GitHub isn't asked

    clock.now += 1
    assert _run(provider).call_count == 1
    assert _stored(store, stored_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock.now, UTC).isoformat()


def test_a_rate_limited_device_does_not_hold_up_the_others(provider_app, store, client, device):
    limited = device(token="limited")
    fine = device(token="fine")
    provider = DeveloperProvider(provider_app, store, clock=Clock(), client=client)

    def summary(token, _cache):
        if token == "limited":
            raise _rate_limited(429, {"Retry-After": "300"})
        return GITHUB

    for _ in range(2):
        with (
            patch("broker.clients.github.summary", side_effect=summary) as called,
            patch("broker.clients.github.copilot_premium_requests", return_value=280),
            patch("broker.services.developer.ai_plans.plans", return_value=FIXTURE["plans"]),
        ):
            provider.run_cycle()

    # The limited token was tried once, then left alone; the other was polled both times.
    assert [call.args[0] for call in called.call_args_list] == ["fine"]
    assert store.get(stored_key(limited)) is None
    assert _stored(store, stored_key(fine)) == FIXTURE


def test_a_403_that_isnt_a_rate_limit_does_not_back_off(provider_app, store, client, device):
    device()
    provider = DeveloperProvider(provider_app, store, clock=Clock(), client=client)

    with patch("broker.clients.github.summary", side_effect=_rate_limited(403, text='{"message": "Bad credentials"}')):
        provider.run_cycle()

    assert _run(provider).call_count == 1
