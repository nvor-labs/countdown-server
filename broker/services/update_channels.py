"""Which releases each touchscreen installs (devices.update_channel), and Devi's say in it over MQTT.

An admin moves a touchscreen between `stable` and `beta` on /admin (routes/admin.py), or in Devi (nvor-labs/devi), which
does it over the connection its tablets' states come on (services/device_status.py). As there, the layout below is
between this server and Devi, so change it in both together:

Topic `v1/devices/<device id>/update-channel`, for each touchscreen, paired or not. MQTT 5, QoS 1, retained. The payload
is the JSON object {"update_channel": "stable" | "beta"}. All of them are published as the broker starts and every
minute, and at once when one changes. Each lapses after a day (EXPIRY_S), which is what removes that of a touchscreen
that is gone.

Topic `v1/devices/<device id>/update-channel/set`, on which Devi asks for a channel with the same payload, not retained.
The answer is the new state on the topic above. One that can't be done, for a device that is gone or an e-paper screen,
is logged and has no answer.

Only Devi may write to the second (nvor-labs/cluster, countdown/mosquitto.yaml): Mosquitto's word for that is all there
is, as it is for who reads the states.
"""

import logging
import threading
from typing import TYPE_CHECKING

from countdown_api.models import UpdateChannelChange
from flask import current_app
from pydantic import ValidationError
from sqlalchemy import select

from broker.db import db
from broker.models import Device
from broker.services import config_store

if TYPE_CHECKING:
    from flask import Flask

    from broker.clients.mqtt import Publisher
    from broker.models import UpdateChannel

logger = logging.getLogger(__name__)

EXPIRY_S = 24 * 60 * 60
REPUBLISH_S = 60
SET_TOPICS = "v1/devices/+/update-channel/set"


def topic(device_id: str) -> str:
    """Return the topic a touchscreen's channel is on."""
    return f"v1/devices/{device_id}/update-channel"


def change(device: Device, channel: UpdateChannel) -> None:
    """Move a touchscreen to `channel`, if it isn't on it, and tell Devi. Commits. Needs an app context."""
    if device.update_channel != channel:
        device.update_channel = channel
        db.session.commit()
        # The store's copy of its config, which carries the channel too.
        config_store.publish_all()
    _publish(device)


def publish_all() -> None:
    """Publish every touchscreen's channel. Needs an app context; never waits for Mosquitto."""
    for device in db.session.scalars(select(Device).where(Device.type == "touchscreen")):
        _publish(device)


def handle(set_topic: str, payload: bytes) -> None:
    """Do what a message on `set_topic` asks. Needs an app context. What it can't do is logged, and changes nothing."""
    device_id = set_topic.split("/")[2]
    try:
        channel = UpdateChannelChange.model_validate_json(payload).update_channel
    except ValidationError:
        logger.warning("Devi asked for no update channel there is, for %s", device_id)
        return
    device = db.session.get(Device, device_id)
    if device is None or device.type != "touchscreen":
        logger.warning("Devi asked for the update channel of %s, which is no touchscreen", device_id)
        return
    logger.info("Devi has %s follow the %s channel", device_id, channel)
    change(device, channel)


def start(app: Flask) -> threading.Thread | None:
    """Listen to Devi, and publish every channel now and every minute, in a daemon thread. None where MQTT is off."""
    mqtt: Publisher | None = app.extensions["mqtt"]
    if mqtt is None:
        return None

    def on_message(set_topic: str, payload: bytes) -> None:
        with app.app_context():
            handle(set_topic, payload)

    mqtt.listen(SET_TOPICS, on_message)
    thread = threading.Thread(
        target=republish_forever, args=(app, threading.Event()), name="update-channels", daemon=True
    )
    thread.start()
    return thread


def republish_forever(app: Flask, stop: threading.Event, interval_s: float = REPUBLISH_S) -> None:
    """Publish every channel now and then every `interval_s`, until `stop` is set. A failure is logged."""
    while True:
        try:
            with app.app_context():
                publish_all()
        except Exception:
            # The database, say: the thread must outlive it.
            logger.exception("Couldn't publish the update channels; trying again in %ss", interval_s)
        if stop.wait(interval_s):
            return


def _publish(device: Device) -> None:
    mqtt: Publisher | None = current_app.extensions["mqtt"]
    if mqtt is not None:
        state = UpdateChannelChange(update_channel=device.update_channel)
        mqtt.publish(topic(device.device_id), state.model_dump_json().encode(), expiry_s=EXPIRY_S)
