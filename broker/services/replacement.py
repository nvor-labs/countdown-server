"""A touchscreen set up again, which replaces its earlier registration.

A Pi that is flashed again, reset or told to register again makes up a new secret, so it registers as a new device. Its
serial number says it is the same Pi (Device.serial): when its owner pairs it, the pairing page says it is registered
already and asks before it replaces that registration (routes/pages.pair_by_token, static/pair.js). Once the new one is
paired, the earlier one is forgotten with all of its config (take_over).

Anyone can register a device with any serial number, so only the same owner's registrations are ever named or replaced.

The earlier registration's node on the admin's tailnet is removed too, but only when the Pi isn't on it any more: a
touchscreen told to register again is still logged in to Tailscale, on the same node. So the node is kept as stale
(StaleTailscaleNode) until the new registration's Pi shows which it is on:

- it asks for a key to join with (POST /api/devices/tailscale/key), which it does only while logged out;
- or its health report says which node it is on.

A node that Tailscale won't remove is logged and stays stale, so each later health report tries again.
"""

import logging
from typing import TYPE_CHECKING

from flask import current_app
from sqlalchemy import delete, select, update

from broker.clients.tailscale import (
    TailscaleClient,
    TailscaleError,
    TailscaleNotAKioskError,
    TailscaleNotConfiguredError,
)
from broker.db import db
from broker.models import Device, StaleTailscaleNode
from broker.services import device_locks, registration

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)


def earlier(device: Device, user: str) -> Sequence[Device]:
    """Return the user's other registrations of the Pi this device says it is."""
    if device.serial is None or device.owner not in (None, user):
        return []
    return db.session.scalars(
        select(Device).where(Device.serial == device.serial, Device.device_id != device.device_id, Device.owner == user)
    ).all()


def take_over(device: Device, user: str) -> None:
    """Forget the user's earlier registrations of the device's Pi, now that it is paired. Commits."""
    device_id = device.device_id
    for old_id in [old.device_id for old in earlier(device, user)]:
        # Not while its config is being saved, which would then find it gone.
        with device_locks.held(old_id):
            old = db.session.get(Device, old_id, populate_existing=True)
            if old is None:
                continue
            # The nodes it hadn't seen removed yet, and its own: committed as it is forgotten.
            db.session.execute(
                update(StaleTailscaleNode).where(StaleTailscaleNode.device_id == old_id).values(device_id=device_id)
            )
            if old.tailscale_node_id is not None:
                db.session.merge(StaleTailscaleNode(node_id=old.tailscale_node_id, device_id=device_id))
            db.session.flush()
            registration.forget(old)
        logger.info("Touchscreen %s replaced its earlier registration %s", device_id, old_id)


def saw_pi(device: Device, serial: str | None, node_id: str | None) -> None:
    """Keep which Pi the device's health report says it is and the node it is on; then remove its stale nodes.

    A report that doesn't say a node may be from a Pi still on a stale one, so it removes none.
    """
    if serial is not None:
        device.serial = serial
    if node_id is not None:
        device.tailscale_node_id = node_id
    db.session.commit()
    if node_id is not None:
        remove_stale_nodes(device.device_id)


def remove_stale_nodes(device_id: str, client: TailscaleClient | None = None) -> None:
    """Take the nodes of the device's earlier registrations off the tailnet; its Pi is known not to be on them.

    One that some touchscreen says it is on is left. A failure is logged, not raised: the node stays stale.
    """
    nodes = db.session.scalars(
        select(StaleTailscaleNode.node_id).where(StaleTailscaleNode.device_id == device_id)
    ).all()
    for node_id in nodes:
        in_use = db.session.scalar(select(Device.device_id).where(Device.tailscale_node_id == node_id).limit(1))
        if in_use is None:
            try:
                client = client or tailscale_client()
                client.remove_node(node_id)
            except TailscaleNotConfiguredError:
                return
            except TailscaleNotAKioskError:
                logger.warning("A replaced touchscreen's node isn't tagged as a touchscreen's, so it was left")
            except TailscaleError as error:
                # Its text is safe to log (clients/tailscale.py).
                logger.warning("Tailscale didn't remove a replaced touchscreen's node, to be tried again: %s", error)
                return
        db.session.execute(delete(StaleTailscaleNode).where(StaleTailscaleNode.node_id == node_id))
        db.session.commit()


def tailscale_client() -> TailscaleClient:
    """Return a client of the admin's tailnet; TailscaleNotConfiguredError while it has no OAuth client."""
    config = current_app.config
    return TailscaleClient(
        config["TAILSCALE_OAUTH_CLIENT_ID"],
        config["TAILSCALE_OAUTH_CLIENT_SECRET"],
        config["TAILSCALE_KIOSK_TAG"],
        preauthorized=config["TAILSCALE_PREAUTHORIZED"],
        session=current_app.extensions.get("tailscale_session"),
    )
