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
"""

import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from broker.db import db
from broker.models import DeviceConfig

if TYPE_CHECKING:
    from collections.abc import Generator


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
    rolled back before the lock is let go.
    """
    with held(device_id):
        try:
            yield db.session.scalars(
                select(DeviceConfig)
                .where(DeviceConfig.device_id == device_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one()
        except BaseException:
            db.session.rollback()
            raise


def count() -> int:
    """Return how many devices' locks are kept: those held or waited for."""
    with _registry:
        return len(_locks)
