"""Each tablet's latest state over MQTT, `v1/devices/<device id>/status` (broker/services/device_status.py).

The layout is this server's and Devi's, not the store contract's (countdown-api): Devi subscribes to the topics, so what
these tests pin is what it was built against. That a health report publishes the state is
tests/routes/test_kiosk_health.py's, and what takes it away tests/routes/test_device_keys.py's. What Mosquitto makes of
it all is tests/test_mosquitto.py's.
"""

import json
from datetime import UTC, datetime

import pytest
from countdown_api import fixtures
from countdown_api.models import KioskHealthReport

from broker import create_app
from broker.services import device_status

REPORT = fixtures.load("kiosk_health.json")["status_report"]
NOW = datetime(2026, 12, 22, 9, 15, 0, 250_000, tzinfo=UTC)
TABLET = "a1b2c3d4e5f6"
DAY_S = 24 * 60 * 60


def _state(**changes):
    report = KioskHealthReport.model_validate({**REPORT, **changes})
    return device_status.of(report, name="Kitchen", received_at=NOW, shows_tfl=True)


def test_the_state_is_the_layout_devi_reads_and_lapses_after_a_month(app, mqtt):
    with app.app_context():
        device_status.publish(TABLET, _state())

    [(topic, payload, expiry_s)] = mqtt.sent
    assert topic == "v1/devices/a1b2c3d4e5f6/status"
    assert expiry_s == 30 * DAY_S
    assert json.loads(payload) == {
        "received_at": "2026-12-22T09:15:00.250000Z",
        "name": "Kitchen",
        "version": "2026.12.3",
        "status": REPORT["status"],
        "vitals": REPORT["vitals"],
        "tailscale_name": "the-max-mix-2.example.ts.net",
        "registry_device_id": "a1b2c3d4e5f6",
        "shows_tfl": True,
    }


def test_a_vital_an_older_tablet_doesnt_send_is_null(app, mqtt):
    vitals = {key: value for key, value in REPORT["vitals"].items() if key not in ("cpu_percent", "memory_total_mb")}

    with app.app_context():
        device_status.publish(TABLET, _state(vitals=vitals))

    [(_, payload, _)] = mqtt.sent
    assert json.loads(payload)["vitals"] == {**vitals, "cpu_percent": None, "memory_total_mb": None}


def test_an_empty_message_removes_the_tablet_and_never_lapses(app, mqtt):
    with app.app_context():
        device_status.forget(TABLET)

    assert mqtt.sent == [("v1/devices/a1b2c3d4e5f6/status", b"", None)]


def test_with_mqtt_off_nothing_is_published(app):
    assert app.extensions["mqtt"] is None

    with app.app_context():
        device_status.publish(TABLET, _state())
        device_status.forget(TABLET)
        assert device_status.flush()


@pytest.mark.parametrize(("setting", "is_on"), [("true", True), ("false", False), (None, False)])
def test_the_setting_turns_the_publishing_on(app, monkeypatch, setting, is_on):
    if setting is None:
        monkeypatch.delenv("MQTT", raising=False)
    else:
        monkeypatch.setenv("MQTT", setting)
    # As the cluster has it in every environment.
    monkeypatch.setenv("MQTT_HOST", "mosquitto")

    assert (create_app().extensions["mqtt"] is not None) == is_on
