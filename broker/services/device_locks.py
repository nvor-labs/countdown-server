"""A lock for each device, so one request at a time saves its config.

Every save of a device's config takes it (saving): the API's (routes/devices.py), the settings form's (routes/pages.py)
and the phone wizard's location (routes/setup_api.py). An API save reads the config, checks the If-Match it was sent
against it, and writes it. The broker is one process of many threads (gunicorn.conf.py), so two saves of one version at
once would both pass the check, and the second would save over the first unseen. SQLite can't lock the row for the save
(it has no SELECT ... FOR UPDATE), so the save holds its device's lock here from the read to the commit. A save without
an If-Match (the form's, the wizard's) takes it too: otherwise it could commit between an API save's check and its
write, which would then save over it from the version before and answer 200. A lock in memory is enough only while there
is the one process.

A device's lock is kept while a request holds it or waits for it, and dropped with the last one: there are never more
than there are saves at once.

The API's saves and the form's make their change without the lock (save), as they may ask another service first
(Open-Meteo for a weather place, Kartverket or Binable for an address), so a slow answer holds up no other save of the
device. The lock is then held from a fresh read to the commit, and what the change set is written only if no other save
has changed the settings since: if one has, the change is made again, its If-Match checked again.
"""

import copy
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import inspect, select

from broker.db import db
from broker.models import DeviceConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

# How many times save runs a change whose settings another save changed meanwhile.
ATTEMPTS = 3


class DeviceGoneError(Exception):
    """The device was deleted (forgotten) before its settings could be saved."""


class ChangedError(Exception):
    """Other saves kept changing the device's settings while a change to them was being made."""


@dataclass
class _Lock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0  # the requests holding it or waiting for it


_registry = threading.Lock()
_locks: dict[str, _Lock] = {}


@contextmanager
def held(device_id: str) -> Generator[None]:
    """Hold the device's lock for the block, waiting for any other request that holds it."""
    with _registry:
        entry = _locks.setdefault(device_id, _Lock())
        entry.users += 1
    try:
        with entry.lock:
            yield
    finally:
        with _registry:
            entry.users -= 1
            if not entry.users:
                del _locks[device_id]


@contextmanager
def saving(device_id: str) -> Generator[DeviceConfig]:
    """Hold the device's lock for the block, and give it the device's settings, read afresh.

    So two saves can't interleave: the second reads the config once the first has committed (or rolled back), and an
    If-Match it was sent is stale. The broker's one gunicorn worker runs requests in threads (gunicorn.conf.py), and
    SQLite has no FOR UPDATE (SQLAlchemy leaves it out), so the database doesn't keep them apart. A save that raises is
    rolled back before the lock is let go. DeviceGoneError if the device has been deleted.
    """
    with held(device_id):
        # What the session read before the lock (the device too) may have been saved over since.
        db.session.expire_all()
        config = db.session.scalars(
            select(DeviceConfig).where(DeviceConfig.device_id == device_id).with_for_update()
        ).one_or_none()
        if config is None:
            raise DeviceGoneError(device_id)
        try:
            yield config
        except BaseException:
            db.session.rollback()
            raise


def save[T](device_id: str, change: Callable[[DeviceConfig], T], *, keep: Callable[[T], bool]) -> T:
    """Make `change` to the device's settings, and commit what it set if keep(what it returned); return that.

    The change runs without the lock, on the settings as they are, and is rolled back; then, holding the lock, what it
    set is written to the settings read afresh, if no other save has changed them since, and committed. If one has, the
    change runs again on the new settings, up to ATTEMPTS times (then ChangedError). DeviceGoneError if the device is
    deleted. The session is rolled back first, so nothing else may be pending in it.
    """
    for _ in range(ATTEMPTS):
        db.session.rollback()
        config = db.session.get(DeviceConfig, device_id)
        if config is None:
            raise DeviceGoneError(device_id)
        before = _columns(config)
        try:
            # Nothing is written before the lock.
            with db.session.no_autoflush:
                result = change(config)
            after = _columns(config)
        finally:
            db.session.rollback()
        if not keep(result):
            return result
        with saving(device_id) as fresh:
            if _columns(fresh) != before:
                continue
            for name, value in after.items():
                if value != before[name]:
                    setattr(fresh, name, value)
            db.session.commit()
            return result
    raise ChangedError(device_id)


def _columns(config: DeviceConfig) -> dict[str, Any]:
    return {column.key: copy.deepcopy(getattr(config, column.key)) for column in inspect(DeviceConfig).column_attrs}


def count() -> int:
    """Return how many devices' locks are kept: those held or waited for."""
    with _registry:
        return len(_locks)
