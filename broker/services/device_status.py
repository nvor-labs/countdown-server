"""Each tablet's latest state in Redis, `v1:device-status`, which Devi shows live.

Devi (nvor-labs/devi) is another app, on another host, that reads this Redis as a user of its own, `devi`, which may
read this hash and follow this channel and nothing else (docker-compose.yml). So the layout below is between this server
and Devi. It is not in the store contract (countdown-api), which is what this server shares with countdown; countdown
neither reads nor writes it. Change it here and in Devi together.

- Hash `v1:device-status`: a field for each paired touchscreen that has reported its health
  (routes/kiosk_health.py), named by its device id, 12 hex digits. The value is a JSON object, always with all five
  keys (DeviceStatus):

      received_at  when the broker took the report, by its own clock: ISO 8601, UTC
      name         what its owner calls it (devices.device_name); null if they haven't said, or it's blank
      version      the version it runs
      status       what it is doing: the report's KioskStatus object as it is, or null if it sent none
      vitals       its Raspberry Pi: the report's KioskVitals object as it is, or null if it sent none

  Each report overwrites its tablet's field.
- Channel `v1:device-status:changed`: the message is a device id, as plain text, published after every write to that
  field, its deletion included. A reader that then finds no field drops the tablet.

The hash has no TTL, so nothing in it lapses by itself. A tablet's field is deleted when it's unpaired, gets another
owner or is forgotten (forget, which device_keys.forget calls), and the configs' rewrite, every minute, deletes any
that is no paired touchscreen's (sweep): one deleted from the database while Redis couldn't be asked would otherwise
stay. A Redis that restarts has lost the hash (it keeps nothing on disk), and has each tablet again from its next
report.

A Redis that can't be asked is logged by the error's type (never a failed command's text, which quotes what it was
storing) and not raised: a tablet's report is taken anyway.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from countdown_api.models import KioskStatus, KioskVitals  # noqa: TC002 -- pydantic reads the model's annotations
from flask import current_app
from pydantic import AwareDatetime, BaseModel, ValidationError
from redis import Redis, RedisError
from sqlalchemy import select

from broker.db import db
from broker.models import Device

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from countdown_api.models import KioskHealthReport

logger = logging.getLogger(__name__)

KEY = "v1:device-status"
CHANGED = "v1:device-status:changed"


class DeviceStatus(BaseModel):
    """A tablet's latest state, as its field in the hash has it."""

    received_at: AwareDatetime
    name: str | None
    version: str
    status: KioskStatus | None
    vitals: KioskVitals | None


@dataclass(frozen=True)
class ProblemChange:
    """What a tablet said was wrong (KioskStatus.problem) in the report before, and what it says now; None: nothing."""

    before: str | None
    now: str | None


def of(report: KioskHealthReport, *, name: str | None, received_at: datetime) -> DeviceStatus:
    """Return the state a health report gives of the tablet called `name`."""
    return DeviceStatus(
        received_at=received_at,
        name=name if name and name.strip() else None,
        version=report.version,
        status=report.status,
        vitals=report.vitals,
    )


def record(device_id: str, state: DeviceStatus) -> ProblemChange | None:
    """Make `state` the tablet's latest and announce it; return how its problem differs from the one stored before.

    None if it doesn't, if the report says nothing of one (it has no status), or if Redis can't be asked: then the state
    stored stays as it was, so the next report that gets through tells the change. Needs an app context.
    """
    redis = _redis()
    try:
        # A client with decode_responses, so text; redis-py types it as either.
        stored = cast("str | None", redis.hget(KEY, device_id))
        with redis.pipeline(transaction=True) as pipe:
            pipe.hset(KEY, device_id, state.model_dump_json())
            pipe.publish(CHANGED, device_id)
            pipe.execute()
    except RedisError as error:
        logger.warning("Couldn't write a tablet's state to Redis (%s)", type(error).__name__)
        return None
    if state.status is None:
        return None
    change = ProblemChange(before=_problem(stored), now=state.status.problem)
    return change if change.before != change.now else None


def forget(device_id: str) -> None:
    """Delete a device's state and announce it (a device with none too: its readers find no field either way)."""
    try:
        _delete([device_id])
    except RedisError as error:
        logger.warning("Couldn't delete a tablet's state from Redis (%s); sweep will", type(error).__name__)


def sweep() -> None:
    """Delete the states of devices that aren't paired touchscreens, by the database, and announce them."""
    try:
        stored = cast("list[str]", _redis().hkeys(KEY))
        if not stored:
            return
        paired = set(
            db.session.scalars(
                select(Device.device_id).where(Device.type == "touchscreen", Device.paired_at.is_not(None))
            )
        )
        _delete([device_id for device_id in stored if device_id not in paired])
    except RedisError as error:
        logger.warning("Couldn't check the tablets' states in Redis (%s)", type(error).__name__)


def _redis() -> Redis:
    return current_app.extensions["redis"]


def _delete(device_ids: Iterable[str]) -> None:
    with _redis().pipeline(transaction=True) as pipe:
        for device_id in device_ids:
            pipe.hdel(KEY, device_id)
            pipe.publish(CHANGED, device_id)
        pipe.execute()


def _problem(stored: str | None) -> str | None:
    """Return the problem in a stored state; None if it has none, or isn't one this release can read."""
    if stored is None:
        return None
    try:
        status = DeviceStatus.model_validate_json(stored).status
    except ValidationError:
        return None
    return status.problem if status is not None else None
