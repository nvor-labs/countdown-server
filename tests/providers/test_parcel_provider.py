"""The parcel provider (broker/providers/parcel.py): Parcel faked, Redis faked (fakeredis), the broker faked.

The store contract's parcels.json (countdown_api.fixtures) is the stored shape. Parcel's own API is never called: the
provider is given a fake for it, and the client is tested against `responses`. Nor is the broker's internal API, which
lists the devices to poll (its route is tested in tests/routes/test_internal_parcel.py), and there is no database.
"""

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import responses
from countdown_api import fixtures
from countdown_api import models as store_models
from flask import Flask

from broker.clients import parcel as client
from broker.providers import parcel
from broker.providers.internal_client import InternalApiError
from broker.providers.loop import SUB_CHANGED
from broker.providers.parcel import (
    DELIVERED_KEPT_S,
    MIN_GAP_S,
    STATUS_TTL_S,
    TTL_S,
    ParcelProvider,
    parcels_key,
    status_key,
)
from broker.services import render_jobs
from broker.services.render_jobs import JOBS, SCREENS
from tests.fake_store import FakeStore

FIXTURE = fixtures.load("parcels.json")
DEVICE = FIXTURE["device_id"]
# 10:00 in London, in October (BST): a waking hour.
NOW = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)
KEY = "parcel-key-1234567890-secret"
CARRIERS = {"dhl": "DHL", "rmg": "Royal Mail"}


def delivery(number="JD1", status_code=2, **extra):
    return {
        "carrier_code": "dhl",
        "description": "Shoes",
        "status_code": status_code,
        "tracking_number": number,
        "events": [],
        **extra,
    }


class FakeParcel:
    """Parcel's view-deliveries, as a provider's `deliveries`: answers what it was given, or raises it."""

    def __init__(self, answer=None):
        self.answer = [delivery()] if answer is None else answer
        self.keys = []

    def __call__(self, api_key):
        self.keys.append(api_key)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FakeBroker:
    """The broker's internal API, as the provider's `client`: a target for each device in `keys`.

    `windows` has a device's (days_ahead, kept_hours) if not (None, 4). `error` is raised instead of answering, and
    `answer`, if set, is answered instead of the targets.
    """

    def __init__(self, keys):
        self.keys = keys
        self.windows = {}
        self.error = None
        self.answer = None
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        if self.answer is not None:
            return self.answer
        return {
            "targets": [
                {
                    "device_id": device_id,
                    "api_key": api_key,
                    "timezone": "Europe/London",
                    "days_ahead": self.windows.get(device_id, (None, 4))[0],
                    "kept_hours": self.windows.get(device_id, (None, 4))[1],
                }
                for device_id, api_key in sorted(self.keys.items())
            ]
        }


@pytest.fixture
def store():
    return FakeStore(decode_responses=True)


@pytest.fixture
def provider_app():
    # The provider runs in no app context: the broker reads the database for it.
    return Flask(__name__)


@pytest.fixture
def clock():
    class Clock:
        now = NOW.timestamp()

        def __call__(self):
            return self.now

    return Clock()


@pytest.fixture
def keys():
    """Return the decrypted Parcel keys by device id: the devices the broker lists, each with its owner's key."""
    return {DEVICE: KEY}


@pytest.fixture
def broker(keys):
    return FakeBroker(keys)


@pytest.fixture
def fake():
    return FakeParcel()


def make_provider(provider_app, store, clock, broker, fake, carrier_names=lambda: CARRIERS):
    return ParcelProvider(provider_app, store, clock=clock, client=broker, deliveries=fake, carrier_names=carrier_names)


@pytest.fixture
def provider(provider_app, store, clock, broker, fake):
    return make_provider(provider_app, store, clock, broker, fake)


def stored(store, key=None):
    value = store.get(key or parcels_key(DEVICE))
    return None if value is None else json.loads(value)


def test_writes_the_parcels_in_the_stored_shape(provider, store, fake):
    fake.answer = [
        delivery("JD1", 4, date_expected="2026-10-17 00:00:00"),
        delivery("JD3", 8),
        delivery("JD2", 2, timestamp_expected=int(datetime(2026, 10, 16, 23, 30, tzinfo=UTC).timestamp())),
    ]

    assert provider.run_cycle() == 2

    value = stored(store)
    store_models.ParcelList.model_validate(value)
    assert value["fetched_at"].startswith("2026-10-17T09:00:00")
    # By expected date, undated last; 23:30 UTC on the 16th is the 17th in London (BST).
    assert [(p["tracking_number"], p["status"], p["expected_date"]) for p in value["parcels"]] == [
        ("JD1", "out_for_delivery", "2026-10-17"),
        ("JD2", "in_transit", "2026-10-17"),
        ("JD3", "ordered", None),
    ]
    assert value["parcels"][0]["carrier"] == "DHL"
    assert 0 < store.ttl(parcels_key(DEVICE)) <= TTL_S == FIXTURE["ttl_s"]
    assert store.get(status_key(DEVICE)) == "ok"
    assert 0 < store.ttl(status_key(DEVICE)) <= STATUS_TTL_S == FIXTURE["status_ttl_s"]


def test_the_key_goes_to_parcel_and_never_to_the_logs(provider, fake, caplog):
    caplog.set_level("DEBUG")
    fake.answer = client.InvalidKeyError("Parcel refused the key")

    provider.run_cycle()
    provider.clock.now += MIN_GAP_S
    provider.nudged = True
    provider.run_cycle()

    assert fake.keys[0] == KEY
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("code", "expected"),
    [(0, "delivered"), (1, "unknown"), (2, "in_transit"), (3, "exception"), (4, "out_for_delivery"), (5, "unknown"),
     (6, "exception"), (7, "exception"), (8, "ordered"), (99, "unknown"), (None, "unknown")],
)  # fmt: skip
def test_maps_every_status_code(provider, store, fake, code, expected):
    fake.answer = [delivery(status_code=code)]

    provider.run_cycle()

    assert stored(store)["parcels"][0]["status"] == expected


def test_a_parcel_that_leaves_the_active_list_stays_as_delivered_for_a_few_hours(provider, store, fake, clock):
    provider.run_cycle()
    fake.answer = []

    clock.now += parcel.INTERVAL_S
    provider.run_cycle()

    [kept] = stored(store)["parcels"]
    assert (kept["tracking_number"], kept["status"]) == ("JD1", "delivered")
    delivered_at = kept["updated_at"]

    clock.now += DELIVERED_KEPT_S - MIN_GAP_S - 60
    provider.run_cycle()
    assert stored(store)["parcels"][0]["updated_at"] == delivered_at

    clock.now += MIN_GAP_S + 120
    provider.run_cycle()
    assert stored(store)["parcels"] == []


def test_updated_at_moves_only_when_the_status_does(provider, store, fake, clock):
    provider.run_cycle()
    first = stored(store)["parcels"][0]["updated_at"]

    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    assert stored(store)["parcels"][0]["updated_at"] == first

    clock.now += parcel.INTERVAL_S
    fake.answer = [delivery(status_code=4)]
    provider.run_cycle()
    assert stored(store)["parcels"][0]["updated_at"] != first


def _pool(store):
    store.hset(SCREENS, DEVICE, "screen")


def test_a_status_change_queues_a_render_and_no_change_does_not(provider, store, fake, clock):
    _pool(store)

    provider.run_cycle()
    assert store.lrange(JOBS, 0, -1) == [DEVICE]
    store.delete(JOBS, render_jobs.queued_key(DEVICE))

    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    assert store.lrange(JOBS, 0, -1) == []

    clock.now += parcel.INTERVAL_S
    fake.answer = [delivery(status_code=4)]
    provider.run_cycle()
    assert store.lrange(JOBS, 0, -1) == [DEVICE]


def test_a_401_writes_invalid_key_and_stops_asking_until_a_config_is_saved(provider, store, fake, clock):
    fake.answer = client.InvalidKeyError("Parcel refused the key")

    provider.run_cycle()
    assert store.get(status_key(DEVICE)) == "invalid_key"
    assert stored(store) is None

    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    assert len(fake.keys) == 1

    # Someone else's config save leaves it alone: its status key is still there.
    provider.nudged = True
    provider.run_cycle()
    assert len(fake.keys) == 1

    # The owner saves the key again, which deletes the status (and parcels) keys: the nudge tries it afresh at once,
    # and a good answer clears the status.
    store.delete(status_key(DEVICE), parcels_key(DEVICE))
    fake.answer = [delivery()]
    provider.run_cycle()
    assert len(fake.keys) == 2
    assert store.get(status_key(DEVICE)) == "ok"


def test_a_429_writes_rate_limited_and_backs_off(provider, store, fake, clock):
    fake.answer = client.RateLimitedError(None)

    provider.run_cycle()
    assert store.get(status_key(DEVICE)) == "rate_limited"

    clock.now += parcel.BACKOFF_S - 1
    provider.run_cycle()
    provider.nudged = True
    provider.run_cycle()
    assert len(fake.keys) == 1

    clock.now += 1
    fake.answer = [delivery()]
    provider.nudged = False
    provider.run_cycle()
    assert len(fake.keys) == 2
    assert store.get(status_key(DEVICE)) == "ok"


def test_retry_after_sets_the_backoff_within_a_cap(provider, fake, clock):
    fake.answer = client.RateLimitedError(10 * parcel.MAX_BACKOFF_S)

    provider.run_cycle()

    assert provider._backoff_until[DEVICE] == clock.now + parcel.MAX_BACKOFF_S


def test_other_failures_write_nothing(provider, store, fake):
    fake.answer = client.ParcelError("Parcel answered 500")

    assert provider.run_cycle() == 0

    assert store.keys("v1:parcels*") == []


def test_not_asked_overnight_but_asked_when_a_key_is_first_saved(provider, store, fake, clock):
    # 01:00 in London.
    clock.now = datetime(2026, 10, 18, 0, 0, tzinfo=UTC).timestamp()
    assert provider.run_cycle() == 0
    assert fake.keys == []

    provider.nudged = True
    assert provider.run_cycle() == 2
    assert len(fake.keys) == 1


def test_a_nudge_skips_keys_already_asked_and_the_gap_caps_the_rate(provider, fake, clock):
    provider.run_cycle()

    clock.now += MIN_GAP_S + 1
    provider.nudged = True
    provider.run_cycle()
    assert len(fake.keys) == 1

    # Even a tick right after another is held to the gap.
    provider.nudged = False
    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    provider.run_cycle()
    assert len(fake.keys) == 2


def test_a_saved_key_is_asked_at_once_even_right_after_a_poll(provider, store, keys, fake, clock):
    provider.run_cycle()

    # Saved again unchanged: the save deleted both keys, so the screen would show nothing until a tick.
    store.delete(status_key(DEVICE), parcels_key(DEVICE))
    clock.now += 30
    provider.nudged = True
    provider.run_cycle()
    assert len(fake.keys) == 2
    assert stored(store) is not None

    # A typo fixed a minute later is no different.
    keys[DEVICE] = "fixed-key-0987654321"
    clock.now += 30
    provider.run_cycle()
    assert fake.keys[-1] == "fixed-key-0987654321"


def test_a_changed_key_is_asked_on_the_nudge(provider, keys, fake, clock):
    provider.run_cycle()
    keys[DEVICE] = "another-key-0987654321"

    clock.now += MIN_GAP_S + 1
    provider.nudged = True
    provider.run_cycle()

    assert fake.keys == [KEY, "another-key-0987654321"]


def test_only_the_devices_the_broker_lists_are_asked(provider, store, broker, fake):
    # Subscribed, but the broker leaves it out: its parcels are off now, or its owner's key is gone or won't decrypt.
    store.sadd("v1:sub:parcel", DEVICE, "nokey000000")

    provider.run_cycle()

    assert broker.paths == ["/internal/providers/parcel/targets"]
    assert fake.keys == [KEY]


def test_the_cycle_is_a_provider_loop_tick(provider):
    assert provider.interval_s() == parcel.INTERVAL_S == 20 * 60
    assert provider.label == "Parcel"
    assert SUB_CHANGED == "v1:sub:changed"


def test_carriers_fall_back_to_the_code_and_are_asked_once_a_day(provider_app, store, broker, clock, fake):
    calls = []

    def names():
        calls.append(1)
        msg = "down"
        raise client.ParcelError(msg)

    provider = make_provider(provider_app, store, clock, broker, fake, carrier_names=names)
    provider.run_cycle()
    clock.now += parcel.INTERVAL_S
    provider.run_cycle()

    assert stored(store)["parcels"][0]["carrier"] == "DHL"
    assert len(calls) == 1


# The client, against Parcel's documented API.


@responses.activate
def test_the_client_sends_the_key_in_a_header_only_and_asks_for_active():
    responses.get(client.DELIVERIES_URL, json={"success": True, "deliveries": [delivery()]})

    assert client.deliveries(KEY) == [delivery()]

    [call] = responses.calls
    assert call.request.headers["api-key"] == KEY
    url = call.request.url or ""
    assert parse_qs(urlsplit(url).query) == {"filter_mode": ["active"]}
    assert KEY not in url


@responses.activate
def test_the_client_raises_the_matching_error_and_none_carries_the_key():
    for status, error in ((401, client.InvalidKeyError), (429, client.RateLimitedError), (500, client.ParcelError)):
        responses.upsert(responses.GET, client.DELIVERIES_URL, status=status, headers={"Retry-After": "90"})
        with pytest.raises(error) as raised:
            client.deliveries(KEY)
        assert KEY not in str(raised.value)
        if isinstance(raised.value, client.RateLimitedError):
            assert raised.value.retry_after_s == 90


@responses.activate
def test_the_client_wraps_network_errors_and_bad_bodies():
    responses.get(client.DELIVERIES_URL, body=requests.ConnectionError(f"https://x/?api-key={KEY}"))
    with pytest.raises(client.ParcelError) as raised:
        client.deliveries(KEY)
    assert KEY not in str(raised.value)
    assert raised.value.__cause__ is None

    for body in ("not json", json.dumps({"success": False, "error_message": KEY}), json.dumps([1])):
        responses.upsert(responses.GET, client.DELIVERIES_URL, body=body)
        with pytest.raises(client.ParcelError) as raised:
            client.deliveries(KEY)
        assert KEY not in str(raised.value)


@responses.activate
def test_the_client_reads_carrier_names():
    responses.get(client.CARRIERS_URL, json={"dhl": {"name": "DHL"}, "odd": 1})

    assert client.carrier_names() == {"dhl": "DHL"}


def test_screens_of_one_account_share_one_ask_each_tick(provider, store, clock, fake, keys):
    """The key is the account's, so a second screen of the same owner reuses the first one's answer."""
    keys["second"] = KEY

    provider.run_cycle()

    assert fake.keys == [KEY]
    assert stored(store) is not None
    assert stored(store, parcels_key("second")) == stored(store)

    # A save asks afresh, whatever the other screen asked a moment ago.
    clock.now += 30
    provider.nudged = True
    store.delete(status_key("second"), parcels_key("second"))
    provider.run_cycle()
    assert len(fake.keys) == 2


def _window(broker, days_ahead, kept_hours=4):
    broker.windows[DEVICE] = (days_ahead, kept_hours)


def test_a_window_shows_only_the_parcels_expected_by_then(broker, provider, store, fake):
    # NOW is the 17th; London.
    fake.answer = [
        delivery("LATE", date_expected="2026-10-16"),
        delivery("TODAY", date_expected="2026-10-17"),
        delivery("TOMORROW", date_expected="2026-10-18"),
        delivery("LATER", date_expected="2026-10-20"),
        delivery("UNDATED"),
        delivery("OUT", status_code=4, date_expected="2026-10-25"),
        delivery("HELD", status_code=3),
    ]
    _window(broker, 1)

    provider.run_cycle()

    shown = {p["tracking_number"] for p in stored(store)["parcels"]}
    assert shown == {"LATE", "TODAY", "TOMORROW", "OUT", "HELD"}


def test_any_day_shows_every_parcel(broker, provider, store, fake):
    fake.answer = [delivery("LATER", date_expected="2026-11-20"), delivery("UNDATED")]
    _window(broker, None)

    provider.run_cycle()

    assert len(stored(store)["parcels"]) == 2


def test_the_window_goes_by_the_screens_day(broker, provider, store, fake, clock):
    # 23:30 UTC on the 17th is 00:30 on the 18th in London: tomorrow's parcel is today's. (A nudge asks overnight.)
    clock.now = datetime(2026, 10, 17, 23, 30, tzinfo=UTC).timestamp()
    fake.answer = [delivery("D", date_expected="2026-10-18")]
    _window(broker, 0)

    provider.nudged = True
    provider.run_cycle()

    assert [p["tracking_number"] for p in stored(store)["parcels"]] == ["D"]


@pytest.mark.parametrize("kept_hours", [0, 1, 24])
def test_a_delivered_parcel_stays_as_long_as_the_screen_says(broker, provider, store, fake, clock, kept_hours):
    _window(broker, None, kept_hours)
    provider.run_cycle()
    fake.answer = []

    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    assert len(stored(store)["parcels"]) == (1 if kept_hours else 0)

    clock.now += kept_hours * 60 * 60
    provider.run_cycle()
    assert stored(store)["parcels"] == []


def test_a_changed_window_is_redrawn_on_the_nudge_from_the_last_answer(broker, provider, store, fake, clock):
    fake.answer = [delivery("TODAY", date_expected="2026-10-17"), delivery("LATER", date_expected="2026-10-20")]
    provider.run_cycle()
    assert len(stored(store)["parcels"]) == 2

    _window(broker, 0)
    clock.now += 30
    provider.nudged = True
    provider.run_cycle()

    assert [p["tracking_number"] for p in stored(store)["parcels"]] == ["TODAY"]
    assert len(fake.keys) == 1


# When the broker can't say which devices to poll.

BROKER_FAILURES = [
    pytest.param(InternalApiError("Internal API: GET answered 502", status=502, error="bad_gateway"), id="502"),
    pytest.param(InternalApiError("Internal API: GET failed (ReadTimeout)"), id="timeout"),
    pytest.param(InternalApiError("Internal API: GET couldn't connect (ConnectionError)"), id="unreachable"),
]


@pytest.mark.parametrize("error", BROKER_FAILURES)
def test_a_broker_failure_skips_the_cycle_and_leaves_the_stored_parcels(provider, store, broker, fake, clock, error):
    provider.run_cycle()
    before = (stored(store), store.get(status_key(DEVICE)))

    broker.error = error
    clock.now += parcel.INTERVAL_S
    assert provider.run_cycle() == 0

    assert len(fake.keys) == 1
    assert (stored(store), store.get(status_key(DEVICE))) == before


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({}, id="no targets"),
        pytest.param({"targets": None}, id="targets not a list"),
        pytest.param({"targets": [{"device_id": DEVICE}]}, id="no key"),
        pytest.param({"targets": [{"device_id": DEVICE, "api_key": KEY, "timezone": "Europe/London",
                                   "days_ahead": None, "kept_hours": "4"}]}, id="hours not a number"),
        pytest.param({"targets": ["device"]}, id="target not an object"),
    ],
)  # fmt: skip
def test_an_answer_not_in_the_expected_shape_skips_the_cycle(provider, store, broker, fake, clock, caplog, answer):
    provider.run_cycle()
    before = stored(store)

    broker.answer = answer
    clock.now += parcel.INTERVAL_S
    assert provider.run_cycle() == 0

    assert len(fake.keys) == 1
    assert stored(store) == before
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        (client.InvalidKeyError("Parcel refused the key"), "invalid_key"),
        (client.RateLimitedError(None), "rate_limited"),
    ],
)
def test_a_broker_failure_forgets_no_refused_or_backed_off_key(provider, store, broker, fake, clock, refusal, status):
    """An empty cycle must not forget them, or the next tick asks Parcel with a key it refused or rate-limited."""
    fake.answer = refusal
    provider.run_cycle()
    assert store.get(status_key(DEVICE)) == status

    broker.error = InternalApiError("Internal API: GET answered 503", status=503)
    clock.now += parcel.INTERVAL_S
    provider.run_cycle()

    broker.error = None
    fake.answer = [delivery()]
    clock.now += parcel.INTERVAL_S
    provider.run_cycle()
    assert len(fake.keys) == 1
    assert store.get(status_key(DEVICE)) == status


def test_a_broker_failure_is_logged_without_the_key_or_the_answer(provider, broker, caplog):
    caplog.set_level("DEBUG")
    provider.run_cycle()
    broker.error = InternalApiError("Internal API: GET answered 502", status=502)
    provider.clock.now += parcel.INTERVAL_S

    provider.run_cycle()

    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "502" in warning.getMessage()
    assert KEY not in caplog.text
    assert "/internal/" not in caplog.text
