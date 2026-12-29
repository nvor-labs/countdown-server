"""The touchscreens' update channels over MQTT, for Devi (broker/services/update_channels.py).

The layout is this server's and Devi's, not the store contract's, so what these tests pin is what Devi was built
against. The admin's own routes are tests/routes/test_admin_devices.py's, and what Mosquitto lets each user do
tests/test_mosquitto.py's.
"""

import json
import threading

import pytest
from countdown_api import fixtures

from broker.services import update_channels

REGISTRATION = fixtures.load("touchscreen.json")["registration"]
DAY_S = 24 * 60 * 60


@pytest.fixture
def tablet(client):
    return client.post("/api/devices/register", json=REGISTRATION).get_json()["device_id"]


def _topic(device_id):
    return f"v1/devices/{device_id}/update-channel"


def _published(mqtt, device_id):
    return [json.loads(payload) for topic, payload, _ in mqtt.sent if topic == _topic(device_id)]


def test_publishes_every_touchscreens_channel_and_no_other_screens(app, mqtt, tablet, register_device):
    register_device()

    with app.app_context():
        update_channels.publish_all()

    [(topic, payload, expiry_s)] = mqtt.sent
    assert topic == _topic(tablet)
    assert json.loads(payload) == {"update_channel": "stable"}
    assert expiry_s == DAY_S


@pytest.mark.usefixtures("fake_redis")
def test_a_change_is_told_at_once(app, mqtt, tablet, client):
    app.config["ADMIN_GROUP"] = "admins"
    client.environ_base["HTTP_REMOTE_GROUPS"] = "admins"

    response = client.put(f"/api/admin/devices/{tablet}/update-channel", json={"update_channel": "beta"})

    assert response.status_code == 200
    assert _published(mqtt, tablet) == [{"update_channel": "beta"}]


def test_with_mqtt_off_there_is_nothing_to_start(app, tablet):
    assert update_channels.start(app) is None

    with app.app_context():
        update_channels.publish_all()


def test_publishing_goes_on_after_a_failure(app, mqtt, tablet, monkeypatch, caplog):
    stop = threading.Event()
    real, calls = update_channels.publish_all, []

    def failing_once():
        calls.append(1)
        if len(calls) == 1:
            msg = "no database"
            raise RuntimeError(msg)
        real()
        stop.set()

    monkeypatch.setattr(update_channels, "publish_all", failing_once)
    update_channels.republish_forever(app, stop, interval_s=0.01)

    assert "Couldn't publish the update channels" in caplog.text
    assert _published(mqtt, tablet)
