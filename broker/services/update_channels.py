"""Which releases each touchscreen installs (devices.update_channel), published over MQTT for Devi.

An admin moves a touchscreen between `stable` and `beta` on /admin, or in Devi (nvor-labs/devi), which calls the same
route (routes/admin.py). Devi shows which one each is on from here, beside the tablets' states
(services/device_status.py). As there, the layout below is between this server and Devi, so change it in both together:

Topic `v1/devices/<device id>/update-channel`, for each touchscreen, paired or not. MQTT 5, QoS 1, retained. The payload
is the JSON object {"update_channel": "stable" | "beta"}. All of them are published as the broker starts and every
minute, and at once when one changes. Each lapses after a day (EXPIRY_S), which is what removes that of a touchscreen
that is gone.
"""

import logging
import threading
from typing import TYPE_CHECKING

from countdown_api.models import UpdateChannelChange
from flask import current_app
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


def start(app: Flask) -> threading.Thread | None:
    """Publish every channel now and every minute, in a daemon thread. None where MQTT is off."""
    if app.extensions["mqtt"] is None:
        return None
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
