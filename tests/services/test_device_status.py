"""Each tablet's latest state in Redis, `v1:device-status` (broker/services/device_status.py).

The layout is this server's and Devi's, not the store contract's (countdown-api): Devi reads the hash and follows the
channel, so what these tests pin is what it was built against. That a health report writes the state is
tests/routes/test_kiosk_health.py's; what Devi's Redis user may do, tests/test_redis_devi_user.py's.
"""

import json
from datetime import UTC, datetime

import fakeredis
import pytest
from countdown_api import fixtures
from countdown_api.models import KioskHealthReport

from broker.db import db
from broker.models import Device
from broker.services import config_store, device_keys, device_status

REPORT = fixtures.load("kiosk_health.json")["status_report"]
NOW = datetime(2026, 12, 22, 9, 15, 0, 250_000, tzinfo=UTC)
TABLET = "a1b2c3d4e5f6"


@pytest.fixture
def store(app):
    """Make the broker's Redis a fakeredis, and return it."""
    app.extensions["redis"] = fakeredis.FakeRedis(decode_responses=True)
    return app.extensions["redis"]


@pytest.fixture
def announced(store):
    """Return a function giving the device ids announced since it was last called."""
    listener = store.pubsub(ignore_subscribe_messages=True)
    listener.subscribe("v1:device-status:changed")
    listener.get_message()

    def _announced() -> list[str]:
        return [message["data"] for message in iter(listener.get_message, None)]

    return _announced


def _record(device_id=TABLET, *, name="Kitchen", problem=None):
    report = KioskHealthReport.model_validate({**REPORT, "status": {**REPORT["status"], "problem": problem}})
    return device_status.record(device_id, device_status.of(report, name=name, received_at=NOW))


def _add(device_id, *, kind="touchscreen", paired=True):
    db.session.add(Device(device_id=device_id, type=kind, created_at=NOW, paired_at=NOW if paired else None))
    db.session.commit()


def test_the_state_is_the_layout_devi_reads(app, store, announced):
    with app.app_context():
        _record(problem="No sound")

    assert store.hgetall("v1:device-status").keys() == {TABLET}
    assert json.loads(store.hget("v1:device-status", TABLET)) == {
        "received_at": "2026-12-22T09:15:00.250000Z",
        "name": "Kitchen",
        "version": "2026.12.3",
        "status": {**REPORT["status"], "problem": "No sound"},
        "vitals": REPORT["vitals"],
    }
    assert store.ttl("v1:device-status") == -1
    assert announced() == [TABLET]


def test_each_report_overwrites_the_last_and_is_announced(app, store, announced):
    with app.app_context():
        _record(name="Kitchen")
        _record(name="Hall")

    assert json.loads(store.hget("v1:device-status", TABLET))["name"] == "Hall"
    assert announced() == [TABLET, TABLET]


def test_a_new_problem_is_told_from_the_one_stored(app, store):
    change = device_status.ProblemChange
    with app.app_context():
        assert _record(problem="No sound") == change(before=None, now="No sound")
        assert _record(problem="No sound") is None
        assert _record(problem=None) == change(before="No sound", now=None)


@pytest.mark.parametrize("stored", ["not JSON", "[]", '{"status": {"problem": "No sound"}}'])
def test_a_stored_state_that_cant_be_read_is_none(app, store, stored):
    # Another release's, say, whose layout differed.
    store.hset("v1:device-status", TABLET, stored)

    with app.app_context():
        assert _record(problem="No sound") == device_status.ProblemChange(before=None, now="No sound")


def test_forgetting_a_devices_data_deletes_its_state_and_announces_it(app, store, announced):
    with app.app_context():
        _record(TABLET)
        _record("0f9e8d7c6b5a")
        announced()

        device_keys.forget(TABLET)

    assert store.hkeys("v1:device-status") == ["0f9e8d7c6b5a"]
    assert announced() == [TABLET]


def test_the_minutes_rewrite_deletes_the_states_redis_was_away_for(app, store, announced):
    # The hash has no TTL: without this, a tablet unpaired or forgotten while Redis couldn't be asked would stay.
    with app.app_context():
        _add("aaaaaaaaaaaa")
        _add("bbbbbbbbbbbb", paired=False)
        for device_id in ("aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"):
            _record(device_id)
        announced()

        config_store.publish_all()

        assert store.hkeys("v1:device-status") == ["aaaaaaaaaaaa"]
        assert sorted(announced()) == ["bbbbbbbbbbbb", "cccccccccccc"]

        config_store.publish_all()
        assert announced() == []


def test_redis_being_down_is_logged_by_type_and_not_raised(app, fake_redis, caplog):
    fake_redis.fail = True

    with app.app_context():
        assert _record(problem="No sound") is None
        device_status.forget(TABLET)
        device_status.sweep()

    assert caplog.text.count("(ConnectionError)") == 3
    assert "No sound" not in caplog.text
