"""The dev db-viewer's copy of the database (broker/services/db_viewer.py), which the broker refreshes every minute.

The database is in WAL mode, which sqlite-web can't read on a read-only mount: it reads this copy instead.
"""

import sqlite3
import stat
import threading

import pytest
from flask import Flask

from broker import config
from broker import db as db_module
from broker.services import db_viewer


def _devices(path):
    """Return how many devices the file at `path` has, opened as sqlite-web opens it: read-only."""
    copy = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return copy.execute("SELECT count(*) FROM devices").fetchone()[0]
    finally:
        copy.close()


def test_the_copy_is_one_file_readable_on_a_read_only_mount(app, register_device, tmp_path):
    """Out of WAL mode (it would need a -shm file beside it), and readable by sqlite-web's user, which isn't root."""
    register_device()
    target = tmp_path / "viewer" / "broker.db"

    db_viewer.snapshot(target)

    assert sorted(path.name for path in target.parent.iterdir()) == ["broker.db"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    target.parent.chmod(0o555)  # as the viewer's mount is: nothing can be made beside the file
    try:
        assert _devices(target) == 1
        copy = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        copy.close()
    finally:
        target.parent.chmod(0o755)


def test_the_copy_has_what_is_still_in_the_wal(app, register_device, tmp_path):
    """A commit sits in broker.db-wal until a checkpoint: a plain copy of broker.db would miss it."""
    register_device()
    assert db_module._db_path().with_name("broker.db-wal").stat().st_size > 0
    target = tmp_path / "viewer" / "broker.db"

    db_viewer.snapshot(target)

    assert _devices(target) == 1


def test_a_new_copy_replaces_the_last_in_one_step(app, register_device, tmp_path):
    """The viewer reads the last copy or the new one, never half of one, and a reader of the last keeps it."""
    target = tmp_path / "viewer" / "broker.db"
    db_viewer.snapshot(target)
    reader = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    register_device()

    db_viewer.snapshot(target)

    assert reader.execute("SELECT count(*) FROM devices").fetchone() == (0,)
    reader.close()
    assert _devices(target) == 1
    assert sorted(path.name for path in target.parent.iterdir()) == ["broker.db"]


def test_a_failed_copy_keeps_the_last_and_leaves_nothing_half_made(app, tmp_path, monkeypatch):
    target = tmp_path / "viewer" / "broker.db"
    db_viewer.snapshot(target)
    last = target.read_bytes()

    def fail(partial):
        partial.write_bytes(b"half")
        raise sqlite3.OperationalError("disk full")  # noqa: EM101, TRY003

    monkeypatch.setattr(db_module, "copy_to", fail)

    with pytest.raises(sqlite3.OperationalError):
        db_viewer.snapshot(target)

    assert target.read_bytes() == last
    assert [path.name for path in target.parent.iterdir()] == ["broker.db"]


def test_no_copy_is_made_where_the_viewer_is_off(app):
    app.config["DB_VIEWER_SNAPSHOT"] = ""

    assert db_viewer.start_snapshots(app) is None


def test_the_first_copy_is_made_before_the_broker_serves(app, tmp_path):
    """The viewer starts once the broker is healthy, and sqlite-web won't start without the file."""
    target = tmp_path / "viewer" / "broker.db"
    app.config["DB_VIEWER_SNAPSHOT"] = str(target)
    stop = threading.Event()

    thread = db_viewer.start_snapshots(app, stop)
    try:
        assert target.is_file()
        assert thread is not None
        assert thread.daemon
        assert thread.is_alive()
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=5)


def test_stopping_the_copies_ends_the_thread(app, tmp_path):
    app.config["DB_VIEWER_SNAPSHOT"] = str(tmp_path / "viewer" / "broker.db")
    thread = db_viewer.start_snapshots(app)
    assert thread is not None

    db_viewer.stop_snapshots()

    assert not thread.is_alive()


def test_stopping_the_copies_where_none_run_does_nothing():
    db_viewer.stop_snapshots()


def test_a_failed_copy_is_logged_and_tried_again(app, tmp_path, monkeypatch):
    calls = []
    stop = threading.Event()

    def snapshot(target):
        calls.append(target)
        if len(calls) == 2:
            stop.set()
        raise sqlite3.OperationalError("disk full")  # noqa: EM101, TRY003

    monkeypatch.setattr(db_viewer, "snapshot", snapshot)

    with monkeypatch.context() as patched:
        logged = []
        patched.setattr(db_viewer.logger, "exception", lambda *args: logged.append(args))
        db_viewer.snapshot_forever(tmp_path / "broker.db", stop, interval_s=0)

    assert len(calls) == 2
    assert len(logged) == 2


@pytest.mark.parametrize(
    ("db_viewer_on", "snapshot"), [("true", "/app/db-viewer/broker.db"), ("false", ""), (None, "")]
)
def test_the_copy_is_made_only_where_db_viewer_is_on(app, monkeypatch, db_viewer_on, snapshot):
    """DB_VIEWER is settings.env's: on in dev/QA, where the viewer runs, and off in production."""
    if db_viewer_on is None:
        monkeypatch.delenv("DB_VIEWER", raising=False)
    else:
        monkeypatch.setenv("DB_VIEWER", db_viewer_on)
    monkeypatch.delenv("DB_VIEWER_SNAPSHOT", raising=False)
    loaded = Flask(__name__)

    config.load(loaded)

    assert loaded.config["DB_VIEWER_SNAPSHOT"] == snapshot
