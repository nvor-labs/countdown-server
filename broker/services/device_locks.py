"""A lock for each device, so one request at a time saves its config (routes/devices.py).

A save reads the config, checks the If-Match it was sent against it, and writes it. The broker is one process of many
threads (gunicorn.conf.py), so two saves of one version at once would both pass the check, and the second would save
over the first unseen. SQLite can't lock the row for the save (it has no SELECT ... FOR UPDATE), so the save holds its
device's lock here from the read to the commit. A lock in memory is enough only while there is the one process.

A device's lock is kept while a request holds it or waits for it, and dropped with the last one: there are never more
than there are saves at once.
"""

import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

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


def count() -> int:
    """Return how many devices' locks are kept: those held or waited for."""
    with _registry:
        return len(_locks)
