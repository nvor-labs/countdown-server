"""The dev db-viewer's copy of the database: sqlite-web (docker-compose.yml's `db-viewer`) reads it, not the database.

The database is the broker's alone and in WAL mode (db.py), and every reader of a WAL database writes the -shm file
beside it, which sqlite-web (a user of its own, on a read-only mount) can't. So where DB_VIEWER is on (settings.env:
dev/QA), the broker copies it to DB_VIEWER_SNAPSHOT every SNAPSHOT_S, in a volume of its own that the viewer mounts
read-only: the viewer can't write the database, nor even see it. It shows the database as it was up to a minute ago.
"""

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from broker import db

if TYPE_CHECKING:
    from flask import Flask

logger = logging.getLogger(__name__)

# How often the copy is made again.
SNAPSHOT_S = 60.0
# How long stop_snapshots() waits for a copy under way to finish.
STOP_WAIT_S = 3.0

_running: tuple[threading.Thread, threading.Event] | None = None


def snapshot(target: Path) -> None:
    """Replace `target` with a copy of the database (db.copy_to), in one step.

    Made beside it and renamed over it, so the viewer opens the last copy or the new one, never half of one; sqlite-web
    opens the file again on each request, so the next page shows the new copy. Readable by everyone, as sqlite-web
    isn't root. A copy that fails leaves the last one as it was. Raises what the copy raised.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.partial")
    partial.unlink(missing_ok=True)
    try:
        db.copy_to(partial)
        partial.chmod(0o644)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def snapshot_forever(target: Path, stop: threading.Event, interval_s: float = SNAPSHOT_S) -> None:
    """Every `interval_s`, until `stop` is set, snapshot() the database to `target`; a failure is logged and retried."""
    while not stop.wait(interval_s):
        try:
            snapshot(target)
        except Exception:
            # The disk, say: the thread must outlive it, or the viewer would show an old copy until a restart.
            logger.exception("Couldn't copy the database for the db-viewer; trying again in %ss", interval_s)


def start_snapshots(app: Flask, stop: threading.Event | None = None) -> threading.Thread | None:
    """Copy the database for the db-viewer now, then every SNAPSHOT_S in a daemon thread, which is returned.

    Nothing (None) where the viewer is off (DB_VIEWER_SNAPSHOT empty, as in production). The first copy is made before
    gunicorn.conf.py lets the worker serve: the viewer starts once the broker is healthy, and sqlite-web won't start
    without the file. `stop` ends the thread (the tests'); unset, stop_snapshots() does.
    """
    global _running  # noqa: PLW0603
    if not app.config["DB_VIEWER_SNAPSHOT"]:
        return None
    target = Path(app.config["DB_VIEWER_SNAPSHOT"])
    try:
        snapshot(target)
    except Exception:
        logger.exception("Couldn't copy the database for the db-viewer; trying again in %ss", SNAPSHOT_S)
    stop = stop or threading.Event()
    thread = threading.Thread(target=snapshot_forever, args=(target, stop), name="db-viewer-snapshot", daemon=True)
    thread.start()
    _running = (thread, stop)
    return thread


def stop_snapshots() -> None:
    """End the thread start_snapshots() started, letting a copy under way finish (for up to STOP_WAIT_S)."""
    global _running  # noqa: PLW0603
    if _running is None:
        return
    thread, stop = _running
    _running = None
    stop.set()
    thread.join(timeout=STOP_WAIT_S)
