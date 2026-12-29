"""Registering screens: e-paper screens and touchscreens, which are paired, named and set up alike.

A screen becomes a device straight away: it exists from its first call, so its owner can pair with it, with a code
it shows the moment it registers (services/pairing.py), and name it (services/assignments.py). The render pool
draws an e-paper screen from then on: its pairing screen first, then its dashboard. A touchscreen draws itself, from
the same config (GET /api/devices/config), and gets no pairing code.

Secrets arrive already hashed (auth.hash_secret); the hash is what identifies the caller here.

A new screen's weather place starts as Open-Meteo's place for the town or city its IP places it in (services/geoip.py),
as one picked on the settings page would be, so its dashboard has weather before its owner ever opens the settings
page, under the same weather key (and with it the same weather and backgrounds) as another screen's that picked that
place. It's left without one when the IP can't be placed or Open-Meteo finds nothing for it.
"""

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from broker.db import db
from broker.models import Device, DeviceConfig, DeviceType, FrameFormat

from . import config_store, device_keys, frame_record, geoip, oauth_clients, pairing, weather_place


class TakenError(Exception):
    """A secret whose device someone else already owns: register_and_claim never hands it to another user."""


# Bound on what anyone can add: how many screens may sit unpaired at once, and for how long before
# they have to register again.
MAX_UNPAIRED_SCREENS = 20
UNPAIRED_TTL = timedelta(hours=24)


@dataclass(frozen=True)
class Registered:
    """The device a secret belongs to; `created` is whether this call registered it, rather than repeating it."""

    device_id: str
    created: bool = False


@dataclass(frozen=True)
class Screen:
    """What a device says of itself when it registers: its type, its size in pixels and its frame format.

    The format is None for a touchscreen, which draws itself. Only a touchscreen says whether it can set its screen's
    brightness. `name` is the name it was given where it was made (a friend's touchscreen's own, such as The
    Norbeats), which a new device starts with as its device_name; None for none. `serial` is which Pi a touchscreen
    says it is; None when it doesn't.
    """

    type: DeviceType
    width: int
    height: int
    format: FrameFormat | None = None
    brightness_control: bool = False
    name: str | None = None
    serial: str | None = None


def _device_with(secret_hash: str) -> Device | None:
    return db.session.scalar(select(Device).where(Device.display_secret_hash == secret_hash))


def register_screen(secret_hash: str, screen: Screen, ip: str | None = None) -> Registered | None:
    """Make the screen a device at once, so its owner can pair with it and name it.

    A repeat of a registered secret finds its device, and leaves its config alone. Returns None when too many screens
    are already waiting to be paired. `ip` is the screen's, for its weather location.
    """
    device = _device_with(secret_hash)
    if device is not None:
        return Registered(device_id=device.device_id)

    # Asked before anything is written, so Open-Meteo is never waited on while the database is being written to.
    weather = _suggested_weather(ip)
    dropped, clients = _drop_stale_screens(datetime.now(UTC))
    device_id = None if _unpaired_screens() >= MAX_UNPAIRED_SCREENS else _new_device(secret_hash, screen, weather)
    db.session.commit()
    _forget_in_store(dropped)
    oauth_clients.delete(clients)
    if device_id is None:
        return None
    # So an e-paper screen shows a code to pair with by hand right away, if its owner isn't sent to /pair by WiFi
    # setup. A touchscreen gets no code: it's paired by its pairing token (/pair/token).
    if screen.type != "touchscreen":
        pairing.issue_code(device_id)
    return Registered(device_id=device_id, created=True)


def register_and_claim(secret_hash: str, screen: Screen, user: str, ip: str | None = None) -> Registered:
    """Register a device and make the signed-in `user` its owner, in one transaction.

    For a touchscreen that registers through the login (routes/register.py): the person signing in on it is its
    owner, so it never waits unpaired, gets no code, and isn't held to MAX_UNPAIRED_SCREENS. A repeat of a registered
    secret finds its device and leaves its config alone; one of the same user's is fine, and one someone else owns
    raises TakenError, with nothing changed. `ip` is the device's, for its weather location.
    """
    device = _device_with(secret_hash)
    created = device is None
    if device is None:
        device = db.session.get_one(Device, _new_device(secret_hash, screen, _suggested_weather(ip)))
    elif device.owner not in (None, user):
        raise TakenError
    previous = pairing.claim(device, user)
    db.session.commit()
    pairing.after_claim(device.device_id, previous, user)
    return Registered(device_id=device.device_id, created=created)


def _unpaired_screens() -> int:
    return db.session.execute(
        select(func.count()).select_from(Device).where(Device.paired_at.is_(None), ~Device.assignment.has())
    ).scalar_one()


def _drop_stale_screens(now: datetime) -> tuple[list[str], list[str | None]]:
    """Delete screens that registered, were never paired and have waited longer than allowed (not committed).

    Returns their ids, for _forget_in_store once the delete is committed, and the OAuth client of each that has one
    (none should: a screen no one owns has had its client taken off it), for oauth_clients.delete then. They register
    again with their next call (a 401 tells them to).
    """
    stale = db.session.scalars(
        select(Device).where(
            Device.paired_at.is_(None),
            ~Device.assignment.has(),
            Device.created_at < now - UNPAIRED_TTL,
        )
    ).all()
    clients = [oauth_clients.forget(device) for device in stale]
    for device in stale:
        db.session.delete(device)
    return [device.device_id for device in stale], clients


def forget(device: Device) -> None:
    """Delete a device entirely, and what the store holds for it: it must register again, as a new device.

    What `flask devices forget` does, dev's "Forget this screen" on the settings page, and what becomes of a Pi's
    earlier registration once it is replaced (replacement.take_over). The relationships cascade, so its codes, config,
    tokens and name go with it. Its OAuth client is deleted from Pocket ID once it is gone; where that fails it is
    logged, and the client opens nothing, as no device has it. Commits.
    """
    device_id = device.device_id
    client_id = oauth_clients.forget(device)
    db.session.delete(device)
    db.session.commit()
    _forget_in_store([device_id])
    oauth_clients.delete([client_id])


def _forget_in_store(device_ids: list[str]) -> None:
    """After the commit: remove what the store holds for devices that are gone, as `flask devices forget` does.

    Their frame, provider keys and pairing code are deleted, and publishing each takes its config copy out and the
    device out of the render pool's screens. A Redis that can't be asked is logged by those, never raised.
    """
    for device_id in device_ids:
        frame_record.forget(device_id)
        device_keys.forget(device_id)
        config_store.publish(device_id)


def _suggested_weather(ip: str | None) -> dict[str, Any] | None:
    """Return Open-Meteo's place for the town or city a new screen's IP suggests; None if there's none."""
    return weather_place.suggested(geoip.suggest_weather_location(ip))


def _new_device(display_secret_hash: str, screen: Screen, weather: dict[str, Any] | None) -> str:
    device_id = secrets.token_hex(6)
    config = DeviceConfig(
        width=screen.width,
        height=screen.height,
        brightness_control=screen.brightness_control,
    )
    # The place Open-Meteo found for the name its IP suggests, or none until one is picked.
    weather_place.store(config, weather)
    if screen.format is not None:
        # A touchscreen's is left at the column's default: the contract's config has a screen format either way.
        config.format = screen.format
    # A screen's secret makes the token that sends its owner's browser to /pair.
    device = Device(
        device_id=device_id,
        type=screen.type,
        created_at=datetime.now(UTC),
        config=config,
        pairing_token=pairing.token_for(display_secret_hash),
        display_secret_hash=display_secret_hash,
        device_name=screen.name,
        serial=screen.serial,
    )
    db.session.add(device)
    return device_id
