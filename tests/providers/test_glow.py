"""The glow-provider: Glowmarkt mocked (responses), Redis faked (fakeredis), the broker's internal API faked.

The store contract's glow_energy.json (countdown_api.fixtures), which countdown's tests read too: what Glowmarkt
answers, what the provider asks it, and the `v1:energy:<device id>` value that comes of it. The accounts come from the
broker's internal API (tests/routes/test_internal_glow.py has its side), here a fake, or the real client against a
mocked broker where how it fails matters.
"""

import json
from datetime import UTC, datetime

import fakeredis
import pytest
import redis
import requests
import responses
from countdown_api import fixtures
from flask import Flask

from broker.clients import glowmarkt
from broker.providers import glow, loop
from broker.providers.internal_client import InternalApiError, InternalClient

FIXTURE = fixtures.load("glow_energy.json")
DEVICE = FIXTURE["device_id"]
RESOURCE = FIXTURE["stored"]["resource_id"]
READINGS_URL = f"{glowmarkt.BASE_URL}/resource/{RESOURCE}/readings"
NOW = datetime.fromisoformat(FIXTURE["now"]).astimezone(UTC)
BROKER_URL = "http://broker.test"
TARGETS_URL = BROKER_URL + glow.TARGETS_PATH


def target(device_id, *, username="me@example.com", password="hunter2", timezone="Europe/London"):  # noqa: S107
    """Return a device's account, as the internal API gives it."""
    return {"device_id": device_id, "username": username, "password": password, "timezone": timezone}


class FakeBroker:
    """The broker's internal API: answers `targets`, or raises `error` if it's set."""

    def __init__(self):
        self.targets = []
        self.error = None
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return {"targets": [dict(t) for t in self.targets]}


class FakeGlowmarkt:
    """Glowmarkt answering as in the fixture, for any account but the ones told to fail."""

    def __init__(self, rsps):
        self.rsps = rsps
        self.wrong_usernames = set()
        self.tokens = []
        self.expired = set()
        rsps.add_callback(responses.POST, f"{glowmarkt.BASE_URL}/auth", callback=self.auth)
        rsps.add(responses.GET, f"{glowmarkt.BASE_URL}/virtualentity", json=FIXTURE["virtualentity"])
        rsps.add_callback(responses.GET, READINGS_URL, callback=self.readings)

    def auth(self, request):
        body = json.loads(request.body)
        if body["username"] in self.wrong_usernames:
            return 401, {}, json.dumps({"valid": False})
        token = self.tokens.pop(0) if self.tokens else FIXTURE["auth"]["token"]
        return 200, {}, json.dumps(FIXTURE["auth"] | {"token": token})

    def readings(self, request):
        if request.headers["token"] in self.expired:
            return 401, {}, json.dumps({"error": "token expired"})
        period = request.params["period"]
        if request.params != FIXTURE["requests"][period]:
            return 200, {}, json.dumps({"status": "OK", "data": []})  # another zone's, or another time's
        return 200, {}, json.dumps(FIXTURE["readings"][period])

    def calls_to(self, path):
        return [c for c in self.rsps.calls if c.request.url.split("?")[0].endswith(path)]


@pytest.fixture
def glow_api():
    """Fake Glowmarkt; anything else asked of the network fails the test."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        yield FakeGlowmarkt(rsps)


@pytest.fixture
def store():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def broker():
    return FakeBroker()


def bare_app():
    """Return the app the loop still takes: the provider needs none of it, its database least of all."""
    return Flask(__name__)


@pytest.fixture
def provider(store, broker):
    return glow.GlowProvider(bare_app(), store, now=lambda: NOW, client=broker)


def test_writes_glowmarkts_answers_under_the_devices_key_with_a_ttl(provider, broker, store, glow_api):
    broker.targets = [target(DEVICE)]

    assert provider.run_cycle() == 1

    assert broker.paths == ["/internal/providers/glow/targets"]
    assert json.loads(store.get(f"v1:energy:{DEVICE}")) == FIXTURE["stored"]
    assert 23 * 60 * 60 < store.ttl(f"v1:energy:{DEVICE}") <= glow.TTL_S
    sign_in = json.loads(glow_api.calls_to("/auth")[0].request.body)
    assert sign_in == {"username": "me@example.com", "password": "hunter2", "applicationId": glowmarkt.APPLICATION_ID}
    readings = glow_api.calls_to("/readings")
    assert len(readings) == 3
    assert all(c.request.headers["token"] == FIXTURE["auth"]["token"] for c in readings)


def test_asks_for_the_screens_own_zone(provider, broker, store, glow_api):
    """A Norwegian screen's days are Oslo's: in September, two hours ahead of UTC, so offset=-120."""
    broker.targets = [target("oslo", timezone="Europe/Oslo")]

    assert provider.run_cycle() == 1

    stored = json.loads(store.get("v1:energy:oslo"))
    assert stored["offset"] == "-120"
    hourly = glow_api.calls_to("/readings")[0].request.params
    assert (hourly["from"], hourly["to"]) == ("2026-09-24T07:00:00", "2026-09-25T07:10:00")


def test_a_zone_it_doesnt_know_is_londons(provider, broker, store, glow_api):
    broker.targets = [target(DEVICE, timezone="Nowhere/At_All")]

    assert provider.run_cycle() == 1

    assert json.loads(store.get(f"v1:energy:{DEVICE}")) == FIXTURE["stored"]


def test_a_device_that_cant_sign_in_doesnt_stop_the_others(provider, broker, store, glow_api):
    broker.targets = [target("a-wrong", username="wrong@example.com"), target(DEVICE)]
    glow_api.wrong_usernames.add("wrong@example.com")

    assert provider.run_cycle() == 1

    assert store.get("v1:energy:a-wrong") is None
    assert store.get(f"v1:energy:{DEVICE}") is not None


def test_keeps_its_token_between_cycles(provider, broker, glow_api):
    broker.targets = [target(DEVICE)]

    provider.run_cycle()
    provider.run_cycle()

    assert len(glow_api.calls_to("/auth")) == 1
    assert len(glow_api.calls_to("/virtualentity")) == 1
    assert len(glow_api.calls_to("/readings")) == 6


def test_signs_in_again_when_the_token_has_expired(provider, broker, store, glow_api):
    broker.targets = [target(DEVICE)]
    provider.run_cycle()
    store.flushall()
    glow_api.expired.add(FIXTURE["auth"]["token"])
    glow_api.tokens.append("glow-token-2")

    provider.run_cycle()

    assert json.loads(store.get(f"v1:energy:{DEVICE}")) == FIXTURE["stored"]
    assert len(glow_api.calls_to("/auth")) == 2
    assert glow_api.calls_to("/readings")[-1].request.headers["token"] == "glow-token-2"


def test_a_change_of_password_signs_in_afresh(provider, broker, glow_api):
    broker.targets = [target(DEVICE)]
    provider.run_cycle()
    broker.targets = [target(DEVICE, password="new-password")]

    provider.run_cycle()

    sign_ins = [json.loads(c.request.body)["password"] for c in glow_api.calls_to("/auth")]
    assert sign_ins == ["hunter2", "new-password"]


def test_a_nudge_only_fetches_accounts_new_since_the_last_tick(provider, broker, store, glow_api):
    broker.targets = [target(DEVICE)]
    provider.run_cycle()
    broker.targets = [target(DEVICE), target("new-device")]
    provider.nudged = True

    assert provider.run_cycle() == 1

    assert store.get("v1:energy:new-device") is not None
    assert len(glow_api.calls_to("/readings")) == 6


def test_an_unreachable_redis_is_logged_and_retried_next_tick(provider, broker, store, glow_api, caplog):
    broker.targets = [target(DEVICE)]
    working = provider.store
    provider.store = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.1)

    assert provider.run_cycle() == 0
    assert "Couldn't write" in caplog.text

    provider.store = working
    provider.nudged = True
    assert provider.run_cycle() == 1
    assert store.get(f"v1:energy:{DEVICE}") is not None


# --- The broker's internal API failing ------------------------------------------------------


@pytest.fixture
def real_client():
    """Return the real client, at a broker the test mocks (glow_api's responses), not waiting between its tries."""
    return InternalClient(BROKER_URL, "internal-token", sleep=lambda _: None)


@pytest.mark.parametrize(
    "failure",
    [{"status": 502}, {"status": 503}, {"body": requests.exceptions.ReadTimeout()}, {"status": 401}],
    ids=["bad-gateway", "unavailable", "timeout", "refused"],
)
def test_a_cycle_the_broker_cant_answer_keeps_whats_in_redis_and_signed_in(
    store, real_client, glow_api, caplog, failure
):
    """A broker restarting behind a deploy, say: the cycle is skipped, the readings stay, nothing signs in again."""
    provider = glow.GlowProvider(bare_app(), store, now=lambda: NOW, client=real_client)
    glow_api.rsps.add(responses.GET, TARGETS_URL, json={"targets": [target(DEVICE)]})
    assert provider.run_cycle() == 1
    written = store.get(f"v1:energy:{DEVICE}")

    glow_api.rsps.replace(responses.GET, TARGETS_URL, **failure)
    assert provider.run_cycle() == 0

    assert store.get(f"v1:energy:{DEVICE}") == written
    assert store.ttl(f"v1:energy:{DEVICE}") > 23 * 60 * 60
    assert len(glow_api.calls_to("/readings")) == 3
    assert "Couldn't read the Glowmarkt accounts" in caplog.text
    for secret in ("me@example.com", "hunter2", "internal-token", BROKER_URL, RESOURCE):
        assert secret not in caplog.text

    glow_api.rsps.replace(responses.GET, TARGETS_URL, json={"targets": [target(DEVICE)]})
    assert provider.run_cycle() == 1
    assert len(glow_api.calls_to("/auth")) == 1


def test_a_nudged_cycle_the_broker_cant_answer_forgets_nothing(provider, broker, store, glow_api):
    broker.targets = [target(DEVICE)]
    provider.run_cycle()
    broker.error = InternalApiError("Internal API: GET answered 502", status=502)
    provider.nudged = True
    assert provider.run_cycle() == 0

    broker.error = None

    assert provider.run_cycle() == 0  # still nudged: what was written since the tick isn't fetched again
    assert len(glow_api.calls_to("/readings")) == 3


@pytest.mark.parametrize(
    "answer",
    [{}, {"targets": None}, {"targets": [{"device_id": DEVICE}]}, {"targets": ["not-an-object"]}],
    ids=["no-targets", "null", "missing-fields", "not-objects"],
)
def test_an_answer_of_the_wrong_shape_skips_the_cycle(store, real_client, glow_api, caplog, answer):
    provider = glow.GlowProvider(bare_app(), store, now=lambda: NOW, client=real_client)
    store.set(f"v1:energy:{DEVICE}", "kept", ex=glow.TTL_S)
    glow_api.rsps.add(responses.GET, TARGETS_URL, json=answer)

    assert provider.run_cycle() == 0

    assert store.get(f"v1:energy:{DEVICE}") == "kept"
    assert "Couldn't read the Glowmarkt accounts" in caplog.text
    assert "not-an-object" not in caplog.text


# --- The loop ------------------------------------------------------------------------------


def test_a_tick_after_a_nudge_fetches_every_account_again(provider, broker, glow_api):
    broker.targets = [target(DEVICE)]
    provider.run_cycle()
    provider.nudged = True
    assert provider.run_cycle() == 0

    provider.nudged = False

    assert provider.run_cycle() == 1


def test_the_loop_tells_the_cycle_after_a_nudge_it_was_nudged(store, broker, monkeypatch):
    """Loop runs it: a nudge only fetches what's new (above), a tick everything."""
    provider = glow.GlowProvider(bare_app(), store, client=broker)
    cycles = []
    waits = iter([True, False])

    def wait():
        try:
            return next(waits)
        except StopIteration:
            provider.stop()
            return False

    monkeypatch.setattr(provider, "run_cycle", lambda: cycles.append(provider.nudged))
    monkeypatch.setattr(provider, "_wait_for_next_cycle", wait)
    provider.run()

    assert cycles == [False, True, False]


def test_main_runs_the_provider_in_the_loop(monkeypatch):
    served = []
    monkeypatch.setattr(loop, "serve", lambda *args: served.append(args))

    glow.main()

    assert served == [(glow.GlowProvider,)]


def test_the_provider_makes_its_client_from_the_environment(store, monkeypatch):
    monkeypatch.setenv("BROKER_INTERNAL_URL", BROKER_URL)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")

    provider = glow.GlowProvider(bare_app(), store)

    assert provider.client.base_url == BROKER_URL
    assert provider.client.has_token
