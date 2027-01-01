"""Admin commands for the broker's devices, the configs in the store, the weather backgrounds and Redis itself.

Run them on the host, in the broker's pod: `kubectl -n countdown exec deploy/countdown-server --` and one of

flask --app wsgi devices list
flask --app wsgi devices code <device_id>
flask --app wsgi devices owner <device_id> <user id>
flask --app wsgi devices unpair <device_id> [--config]
flask --app wsgi devices forget <device_id>
flask --app wsgi devices seed-touchscreen <user id> [--width W] [--height H]
flask --app wsgi config publish
flask --app wsgi backgrounds refresh [weather_key]
flask --app wsgi redis subs [source]
flask --app wsgi redis keys [pattern] [--limit N]

Like any `flask` command it loads the app, so it needs the app's env vars (the container has them).
"""

import json
import secrets
from datetime import UTC, datetime
from itertools import islice

import click
from countdown_api import keys as store_keys
from flask import current_app
from flask.cli import AppGroup, with_appcontext
from redis import RedisError
from sqlalchemy import select

from .auth import hash_secret
from .db import db
from .models import Device, DeviceConfig
from .routes.pages import _write_subscriptions_to_redis
from .services import (
    assignments,
    config_store,
    device_keys,
    device_status,
    frame_record,
    oauth_clients,
    pairing,
    pairing_key,
    registration,
    soloist,
    spotify_login,
    touchscreen_setup,
)

devices = AppGroup("devices", help="Manual device admin for development.")
config = AppGroup("config", help="The screens' configs in the store.")
store = AppGroup("redis", help="Look at what the broker keeps in Redis.")
backgrounds = AppGroup("backgrounds", help="The weather panel's AI-made backgrounds.")


@devices.result_callback()
@with_appcontext
def wait_for_mosquitto(_result: object) -> None:
    """Give a removal (device_status.forget) the time to reach Mosquitto, before the command's process ends with it."""
    if not device_status.flush():
        click.echo(
            "Mosquitto couldn't be reached, so Devi may go on showing the device, for up to 30 days.",
            err=True,
        )


def publish_store() -> None:
    """Write the subscriptions and every screen's config to the store from the database.

    Run as the broker starts (gunicorn.conf.py) and by `flask config publish`. Needs an app context; an unreachable
    Redis is logged, not raised.
    """
    _write_subscriptions_to_redis()
    config_store.publish_all()


def _get_device(device_id: str) -> Device:
    device = db.session.get(Device, device_id)
    if device is None:
        msg = f"No device {device_id}."
        raise click.ClickException(msg)
    return device


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


@devices.command("list")
def list_devices() -> None:
    """Show every device and whether it's paired, and to whom."""
    all_devices = db.session.scalars(select(Device).order_by(Device.created_at)).all()
    if not all_devices:
        click.echo("No devices.")
    for device in all_devices:
        pairing_code = pairing.live_code(device.device_id)
        config = device.config
        name = device.device_name or "unnamed"
        paired = f"paired {_timestamp(device.paired_at)} owner={device.owner}" if device.paired_at else "NOT paired"
        code_field = f"  code {pairing_code}" if pairing_code else ""
        weather = (config.weather_location if config else "") or "-"
        stops = json.dumps(config.tfl_stop_ids) if config else None
        created = f"created {_timestamp(device.created_at)}"
        fields = [f"{name} ({device.device_id})", created, paired, f"weather={weather}", f"stops={stops}"]
        click.echo("  ".join(fields) + code_field)


@devices.command()
@click.argument("device_id")
def code(device_id: str) -> None:
    """Issue a fresh pairing code, e.g. to hand a device to a different user."""
    _get_device(device_id)
    new_code = pairing.issue_code(device_id)
    # The render pool shows the code (its pairing key); the config's copy goes from the store while it's live.
    config_store.publish(device_id)
    minutes = int(pairing.CODE_TTL.total_seconds() // 60)
    click.echo(f"{new_code}: enter it at /pair within {minutes} minutes (the device shows it too).")


@devices.command()
@click.argument("device_id")
@click.argument("user")
def owner(device_id: str, user: str) -> None:
    """Make a user (their Pocket ID user id) the owner of a device."""
    device = _get_device(device_id)
    previous = device.owner
    device.owner = user
    if previous != user:
        # Its Soloist key was its last owner's.
        soloist.forget(device)
    if device.paired_at is None:
        device.paired_at = datetime.now(UTC)
    # As pairing does: named, so the render pool draws it, and no code left to show.
    assignments.auto_name(device)
    device.pairing_codes.clear()
    db.session.commit()
    if previous != user:
        # Nothing the store has from before is the new owner's to see (its pairing code's key included).
        device_keys.forget(device_id)
    else:
        pairing_key.delete(device_id)
    config_store.publish(device_id)
    click.echo(f"{device_id} now belongs to {user}.")


@devices.command()
@click.argument("device_id")
@click.option("--config", "wipe_config", is_flag=True, help="Also reset its settings.")
def unpair(device_id: str, *, wipe_config: bool) -> None:
    """Make a device show a pairing code again. Its owner's linked services stay with their account.

    Whoever pairs with it next is pairing with it for the first time, so it takes the settings they saved for new
    screens, over the settings it kept. Its OAuth client is deleted from Pocket ID, as no one owns it: it is made one
    again when it asks after it is next paired.
    """
    device = _get_device(device_id)
    device.paired_at = None
    device.owner = None
    soloist.forget(device)
    spotify_login.forget(device)
    touchscreen_setup.forget_requests(device)
    client_id = oauth_clients.forget(device)
    device.pairing_codes.clear()
    if wipe_config:
        # Reset to the model's defaults by replacing the row. The flush matters: without it SQLAlchemy
        # turns the delete + insert of the same key into one UPDATE, which leaves the old values in place.
        device.config = None
        db.session.flush()
        device.config = DeviceConfig()
    db.session.commit()
    oauth_clients.delete([client_id])
    # Its data in the store, so the next owner never sees the last one's. The services it showed are its last owner's
    # account's and stay with them; the providers write its keys again from its next owner's.
    device_keys.forget(device_id)
    if wipe_config:
        frame_record.forget(device_id)
    # A code for the pool to draw, as an unpaired device has no config in the store to draw.
    new_code = pairing.issue_code(device_id)
    config_store.publish(device_id)
    minutes = int(pairing.CODE_TTL.total_seconds() // 60)
    click.echo(
        f"{device_id} is unpaired; it shows the pairing code {new_code} for {minutes} minutes "
        "(`devices code` for another), or pair it by its token."
    )


@devices.command()
@click.argument("device_id")
def forget(device_id: str) -> None:
    """Delete a device entirely (it must register again)."""
    registration.forget(_get_device(device_id))
    click.echo(f"{device_id} forgotten; delete its credentials file so it registers again.")


# A tablet's size in pixels, landscape, for a seeded touchscreen that isn't given one.
SEEDED_TOUCHSCREEN_SIZE = (1280, 800)


@devices.command("seed-touchscreen")
@click.argument("user")
@click.option("--width", type=click.IntRange(min=1), default=SEEDED_TOUCHSCREEN_SIZE[0], show_default=True)
@click.option("--height", type=click.IntRange(min=1), default=SEEDED_TOUCHSCREEN_SIZE[1], show_default=True)
def seed_touchscreen(user: str, width: int, height: int) -> None:
    """Add a test touchscreen, paired with a user (their Pocket ID user id), to set up on the settings site.

    For trying a touchscreen's page before a touchscreen can pair itself: it registers as one would, with a new random
    secret, and is paired at once. The secret is printed once, for calling the device API as it (GET
    /api/devices/config). Refused in prod.
    """
    if not current_app.config["ENVIRONMENT_LABEL"]:
        msg = "Test devices are only for dev: this is prod."
        raise click.ClickException(msg)
    secret = secrets.token_urlsafe(24)
    screen = registration.Screen("touchscreen", width, height)
    found = registration.register_screen(hash_secret(secret), screen)
    if found is None:
        msg = "Too many devices are waiting to be paired; try again later."
        raise click.ClickException(msg)
    device = _get_device(found.device_id)
    # As `devices owner` pairs it.
    device.owner = user
    device.paired_at = datetime.now(UTC)
    device.device_name = "Test touchscreen"
    assignments.auto_name(device)
    db.session.commit()
    config_store.publish(device.device_id)
    _write_subscriptions_to_redis()
    click.echo(f"{device.device_id}: a {width}x{height} touchscreen, paired with {user}.")
    click.echo(f"Its secret, shown only now: {secret}")


@config.command()
def publish() -> None:
    """Write every screen's config, and the subscriptions, to the store from the database.

    The broker does this on every config save and as it starts, and rewrites the configs every minute; this restores
    the subscriptions at once after Redis has lost them (it keeps nothing on disk). Safe to run at any time: only the
    screens whose config changed are drawn again.
    """
    publish_store()
    click.echo("Wrote the configs and the subscriptions to the store (the log warns if Redis couldn't be reached).")


@backgrounds.command()
@click.argument("weather_key", required=False)
def refresh(weather_key: str | None) -> None:
    """Have a place's backgrounds (WEATHER_KEY), or every subscribed place's, made again.

    Clears the place's list and wakes countdown's background provider, which makes, and pays for, a new picture: for
    every place when none is given. A picture already being made as this runs can overwrite the reset, so run it again
    if the old one comes back. If the model is down, the curated picture stands in until a retry works.
    """
    redis = current_app.extensions["redis"]
    try:
        subscribed = sorted(redis.smembers(store_keys.subscription(store_keys.BACKGROUND)))
        if weather_key is not None and weather_key not in subscribed:
            msg = f"{weather_key} isn't a subscribed background place: see `redis subs background`."
            raise click.ClickException(msg)
        places = [weather_key] if weather_key is not None else subscribed
        if not places:
            click.echo("No subscribed background places.")
            return
        with redis.pipeline(transaction=True) as pipe:
            pipe.delete(*(store_keys.background(place) for place in places))
            pipe.publish(store_keys.SUB_CHANGED, "")
            pipe.execute()
    except RedisError as error:
        msg = f"Couldn't ask Redis ({type(error).__name__})."
        raise click.ClickException(msg) from None
    for place in places:
        click.echo(f"Cleared {place}.")


@store.command("subs")
@click.argument("source", required=False, type=click.Choice(store_keys.SOURCES))
def subs(source: str | None) -> None:
    """Show how many ids each subscription set holds, or, given a source, the ids in its set.

    A source's set is what its provider fetches for. The postcodes, addresses and bike-share positions are only counted,
    never shown: they are never logged.
    """
    redis = current_app.extensions["redis"]
    try:
        if source is None:
            for name in store_keys.SOURCES:
                click.echo(f"{name}: {redis.scard(store_keys.subscription(name))}")
        elif source in {store_keys.POSTCODE, store_keys.ADDRESS, store_keys.BIKES}:
            click.echo(f"{source}: {redis.scard(store_keys.subscription(source))} (not shown)")
        else:
            members = sorted(redis.smembers(store_keys.subscription(source)))
            click.echo(f"{source}: {len(members)}")
            for member in members:
                click.echo(f"  {member}")
    except RedisError as error:
        msg = f"Couldn't ask Redis ({type(error).__name__})."
        raise click.ClickException(msg) from None


@store.command("keys")
@click.argument("pattern", default=f"{store_keys.PREFIX}:*")
@click.option("--limit", default=200, show_default=True, help="Stop after this many keys.")
def keys(pattern: str, limit: int) -> None:
    """List the keys matching PATTERN with their type and time to live, never their values.

    Some values are secrets, or a pairing code that is live. A pattern is Redis's glob, e.g. 'v1:sub:*'.
    """
    redis = current_app.extensions["redis"]
    try:
        found = list(islice(redis.scan_iter(match=pattern, count=1000), limit + 1))
        for name in sorted(found[:limit]):
            ttl = redis.ttl(name)
            click.echo(f"{name}  {redis.type(name)}  {'no TTL' if ttl < 0 else f'{ttl}s'}")
    except RedisError as error:
        msg = f"Couldn't ask Redis ({type(error).__name__})."
        raise click.ClickException(msg) from None
    click.echo(f"{min(len(found), limit)} keys" + (f" (stopped at --limit {limit})" if len(found) > limit else ""))
