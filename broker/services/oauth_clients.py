"""A screen's own OAuth client in Pocket ID: made when the screen asks, waited for by pairing, deleted with the screen.

A screen someone owns gets a client of its own, `screen-<device id>`, so that it can send a short-lived token from
Pocket ID where it sent its secret (auth.authenticate_device). The broker makes the client inside the screen's own
request for one (POST /api/devices/oauth-client, routes/devices.py), with the secret that request carries as the
client's secret: the broker keeps only the secret's hash, so no other request could. Pocket ID takes the ID it is
given, so making a client twice is the same as making it once, and a call that died halfway is finished by the next.
A screen that has a client asks again only when it can't use it, as one Pocket ID has lost (deleted there by hand, or
gone with a restored backup), so the same client is then made afresh, a minute (REMAKE_AFTER_S) after the last time.

The broker makes clients only where it takes their tokens (enabled): elsewhere no screen is made one, and pairing is
as it was.

Pairing waits for the client. A touchscreen that asks while no one owns it is waiting, on that route, to hear that it
is paired: once someone owns it, neither it nor its owner's phone is told so until its client is made (pairing_waits),
so that both setups start together, or neither does while Pocket ID can't make the client. A touchscreen that doesn't
ask, as every app from before the clients, pairs as it always did. So does one that was paired already when it first
asks, as every touchscreen in the field is after its update: it was never waiting, and a failure leaves it as it was,
to ask again. An e-paper screen is never waited for: it has no setup on a phone.

Which touchscreens are asking is kept in memory (_Asking), so it's per process and lost on restart. That fits the
single gunicorn worker the broker runs with, and a waiting touchscreen asks again within seconds.

Removing a screen (unlinking, unpairing or forgetting it, replacing its Pi) takes its client off it with the same
commit (forget) and then deletes the client from Pocket ID (delete). A client Pocket ID wouldn't delete opens nothing:
a token finds its device by the client, and no device has that one.

Nothing here logs a secret, and what Pocket ID's client raises is safe to log (clients/pocket_id.py).
"""

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from flask import current_app
from sqlalchemy import update
from sqlalchemy.orm.attributes import flag_modified

from broker.auth import hash_secret
from broker.clients import pocket_id
from broker.clients.pocket_id import PocketIdError
from broker.db import db
from broker.models import Device, DeviceType
from broker.oauth import OAuthError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

logger = logging.getLogger(__name__)

# What a screen's client ID starts with; the rest is its device id.
CLIENT_ID_PREFIX = "screen-"
# The longest name Pocket ID takes for a client.
NAME_MAX = 50
# What Pocket ID lists each type's clients as, before the device id.
_NAMES: dict[DeviceType, str] = {"epaper": "Countdown e-paper screen", "touchscreen": "Countdown touchscreen"}
# How long after a touchscreen last asked for a client its pairing still waits for one, in seconds. One that is
# waiting asks every few seconds, so a touchscreen that has asked nothing for this long, and has no request being
# answered, is off: it pairs as one that never asked.
ASKING_WINDOW_S = 60
# How long a request waits for another that is making the same device's client, in seconds, before it is told to ask
# again. Pocket ID may take far longer over a client, and each request that waits holds one of the broker's threads.
MAKING_WAIT_S = 5
# How long after a device's client was made it is taken to be there still, in seconds: a device that asks again within
# this (one that lost the answer, or asked twice at once) is answered without asking Pocket ID.
REMAKE_AFTER_S = 60
# Where an app keeps which touchscreens are asking, in its extensions.
_EXTENSION = "oauth_clients"
_extension_lock = threading.Lock()

# What Pocket ID's client raises when it can't make or delete a client: its own error, and the token fetcher's when
# the broker can't get a token to ask Pocket ID with.
FAILURES = (PocketIdError, OAuthError)

# How a pairing that waits for a client stands, as the pairing page is told (routes/pages.py): the touchscreen hasn't
# picked its client up yet, or Pocket ID couldn't make it and the touchscreen is trying again.
type Wait = Literal["finishing", "failing"]


class NotPairedError(Exception):
    """No one owns the device (yet), so it gets no client."""


class StillMakingError(Exception):
    """Another request has been making the device's client for longer than this one waits: it is to ask again."""


def enabled() -> bool:
    """Whether the broker makes screens their clients: it takes Pocket ID's tokens, and has an API to take them for.

    OAUTH_ISSUER says the first and OAUTH_DEVICE_AUDIENCE the second. Without both a client's token would open
    nothing, so none is made.
    """
    return bool(current_app.config["OAUTH_ISSUER"] and current_app.config["OAUTH_DEVICE_AUDIENCE"])


def client_id_of(device_id: str) -> str:
    """Return the ID of a device's client in Pocket ID: always the same, so making it again makes nothing new."""
    return f"{CLIENT_ID_PREFIX}{device_id}"


def name_of(device: Device) -> str:
    """Return what Pocket ID lists the device's client as: its type and id, never the name its owner gave it."""
    return f"{_NAMES[device.type]} {device.device_id}"[:NAME_MAX]


@dataclass
class _Asked:
    """A touchscreen that asks for a client: when it last did, by the monotonic clock, and whether making one failed."""

    at: float
    failed: bool = False


@dataclass
class _Lock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0  # the requests holding it or waiting for it


class _Asking:
    """Which touchscreens are asking for a client since before they had an owner, and each device's lock for making one.

    A touchscreen is listed from an ask made while no one owns it, and stays listed while it goes on asking: each ask
    within ASKING_WINDOW_S of its last keeps it, and so does a request of its own that is still being answered,
    however long Pocket ID takes over it. It is dropped when its client is made or it is removed. When each device's
    client was last made is kept here too, for as long as that answers it (REMAKE_AFTER_S).
    """

    def __init__(self) -> None:
        """List none."""
        self._asked: dict[str, _Asked] = {}
        self._made: dict[str, float] = {}
        self._locks: dict[str, _Lock] = {}
        self._lock = threading.Lock()

    def waiting(self, device_id: str) -> None:
        """List a touchscreen that asked while no one owns it, or note that it has asked again."""
        now = time.monotonic()
        with self._lock:
            self._asked = {device: asked for device, asked in self._asked.items() if self._live(device, asked, now)}
            self._asked[device_id] = _Asked(now)

    def asked_again(self, device_id: str, *, failed: bool = False) -> None:
        """Note that a listed touchscreen is asking still; with `failed`, that Pocket ID couldn't make its client.

        A failure stays noted through the tries that follow, until one makes the client (drop). A touchscreen that
        isn't listed stays unlisted: it wasn't waiting to be paired when it first asked.
        """
        now = time.monotonic()
        with self._lock:
            asked = self._asked.get(device_id)
            if asked is not None and self._live(device_id, asked, now):
                self._asked[device_id] = _Asked(now, failed=failed or asked.failed)

    def state(self, device_id: str) -> _Asked | None:
        """Return a listed touchscreen's entry, or None for one that isn't listed (any more)."""
        with self._lock:
            asked = self._asked.get(device_id)
            return asked if asked is not None and self._live(device_id, asked, time.monotonic()) else None

    def drop(self, device_id: str) -> None:
        """Take a touchscreen off the list: it has its client, or is removed."""
        with self._lock:
            self._asked.pop(device_id, None)

    def made(self, device_id: str) -> None:
        """Note that a device's client has just been made, and take the device off the list."""
        now = time.monotonic()
        with self._lock:
            self._asked.pop(device_id, None)
            self._made = {device: at for device, at in self._made.items() if now - at < REMAKE_AFTER_S}
            self._made[device_id] = now

    def just_made(self, device_id: str) -> bool:
        """Whether the device's client was made within REMAKE_AFTER_S."""
        with self._lock:
            at = self._made.get(device_id)
            return at is not None and time.monotonic() - at < REMAKE_AFTER_S

    @contextmanager
    def one_at_a_time(self, device_id: str) -> Generator[None]:
        """Hold the device's lock for the block, as device_locks.held does, but wait only so long for it.

        Raises StillMakingError if another request still holds it after MAKING_WAIT_S.
        """
        with self._lock:
            asked = self._asked.get(device_id)
            if asked is not None and not self._live(device_id, asked, time.monotonic()):
                # It had stopped asking, and was told it is paired meanwhile: this request doesn't list it again.
                del self._asked[device_id]
            entry = self._locks.setdefault(device_id, _Lock())
            entry.users += 1
        try:
            if not entry.lock.acquire(timeout=MAKING_WAIT_S):
                raise StillMakingError
            try:
                yield
            finally:
                entry.lock.release()
        finally:
            with self._lock:
                entry.users -= 1
                if not entry.users:
                    del self._locks[device_id]

    def _live(self, device_id: str, asked: _Asked, now: float) -> bool:
        """Whether a listed touchscreen is asking still: it asked lately, or is being answered now (with _lock held)."""
        return now - asked.at < ASKING_WINDOW_S or device_id in self._locks


def _asking() -> _Asking:
    """Return the app's list of the touchscreens that are asking, made once and shared by every thread."""
    with _extension_lock:
        return current_app.extensions.setdefault(_EXTENSION, _Asking())


def client_for(device_id: str, secret: str) -> str:
    """Return the ID of the device's client, made in Pocket ID with `secret` as its secret.

    `secret` is the device's own, which the request was let in by. Raises NotPairedError while no one owns the device,
    and one of FAILURES when Pocket ID couldn't make the client: nothing is saved then, and the next call tries
    again. A device whose client was made just now is answered without asking Pocket ID; one that asks later than that
    can't use the client it has, so it is made afresh, under the same ID.

    One call at a time for a device (the broker is one process of many threads): a second waits for the first, and
    finds the client it made, or is told to ask again (StillMakingError) if the first is still at it after
    MAKING_WAIT_S. The device's lock for saving its config isn't held, as Pocket ID may take its time. The
    device may be unlinked, unpaired or forgotten meanwhile, so the client is saved only to a device that still has
    that secret and an owner; otherwise it is deleted again.
    """
    asking = _asking()
    with asking.one_at_a_time(device_id):
        # Read afresh: a call that held the lock before this one may have made the client.
        device = db.session.get(Device, device_id, populate_existing=True)
        if device is None or device.owner is None:
            if device is not None and device.type == "touchscreen":
                asking.waiting(device_id)
            raise NotPairedError
        if device.oauth_client_id is not None and asking.just_made(device_id):
            return device.oauth_client_id
        client_id, name = client_id_of(device_id), name_of(device)
        audience = current_app.config["OAUTH_DEVICE_AUDIENCE"]
        asking.asked_again(device_id)
        # Nothing is held in the database while Pocket ID is asked.
        db.session.rollback()
        try:
            pocket_id.create_oauth_client(client_id, name, secret, audience)
        except FAILURES:
            asking.asked_again(device_id, failed=True)
            raise
        saved = db.session.scalar(
            update(Device)
            .where(
                Device.device_id == device_id,
                Device.display_secret_hash == hash_secret(secret),
                Device.owner.is_not(None),
            )
            .values(oauth_client_id=client_id)
            .returning(Device.device_id)
            .execution_options(synchronize_session=False)
        )
        db.session.commit()
        if saved is None:
            logger.info("Device %s was removed while its OAuth client was being made, so the client is too", device_id)
            asking.drop(device_id)
            delete([client_id])
            raise NotPairedError
        asking.made(device_id)
        logger.info("Made the OAuth client %s for device %s", client_id, device_id)
        return client_id


def pairing_waits(device: Device) -> Wait | None:
    """Return how the device's pairing waits for its client, or None if it doesn't: it is paired, or no one owns it.

    It waits while the broker makes clients (enabled) and the device is a touchscreen someone owns, with no client yet,
    that has been asking for one since before it had an owner (_Asking). `failing` once Pocket ID couldn't make the
    client, until a later try does; `finishing` otherwise.
    """
    if not enabled() or device.type != "touchscreen" or device.owner is None or device.oauth_client_id is not None:
        return None
    asked = _asking().state(device.device_id)
    if asked is None:
        return None
    return "failing" if asked.failed else "finishing"


def forget(device: Device) -> str | None:
    """Take the device's client off it (not committed), for a device that is removed; return the client's ID, if any.

    The caller commits, then deletes the client from Pocket ID (delete). A token for the client finds no device from
    the commit on, whatever becomes of the client.

    The client is the one the database has now, which `device` may have been loaded before: another request may have
    saved one since (client_for). Left on an unlinked screen, it would go on opening the API with the tokens the
    screen's secret still gets it.
    """
    _asking().drop(device.device_id)
    # Read with a write, though one that changes nothing: from it to the caller's commit the database's write lock is
    # this transaction's, so no client is saved in between, and one saved before it is the one read here.
    client_id = db.session.scalar(
        update(Device)
        .where(Device.device_id == device.device_id)
        .values(oauth_client_id=Device.oauth_client_id)
        .returning(Device.oauth_client_id)
        .execution_options(synchronize_session=False)
    )
    device.oauth_client_id = None
    # Written by the commit whatever `device` was loaded with: None over a None it was loaded with would be left out.
    flag_modified(device, "oauth_client_id")
    return client_id


def delete(client_ids: Iterable[str | None]) -> None:
    """Delete removed devices' clients from Pocket ID, once the commit that took them off their devices is made.

    A None among them is a device that had no client. A failure is logged, not raised: the device is removed all the
    same, and its client opens nothing.
    """
    for client_id in client_ids:
        if client_id is None:
            continue
        try:
            pocket_id.delete_oauth_client(client_id)
        except FAILURES as error:
            logger.warning("Pocket ID didn't delete the OAuth client %s, which opens nothing now: %s", client_id, error)
        else:
            logger.info("Deleted the OAuth client %s", client_id)
