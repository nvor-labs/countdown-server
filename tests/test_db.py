import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event, Lock
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from broker import create_app
from broker import db as db_module
from broker.auth import hash_secret
from broker.db import db
from broker.models import Device, DeviceConfig, PairingCode, SpotifyToken
from tests.conftest import account_of

if TYPE_CHECKING:
    from sqlalchemy.pool import ConnectionPoolEntry


def _current_revision(app):
    with app.app_context(), db.engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _head_revision(app):
    with app.app_context():
        return ScriptDirectory.from_config(app.extensions["migrate"].migrate.get_config()).get_current_head()


def _schema_diff(app):
    with app.app_context(), db.engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn), db.metadata)


def _ddl(app):
    """Return each table's CREATE TABLE statement.

    SQLite quotes the name of a table it has renamed, as rebuilding a table does, so the name is
    unquoted to compare like with like.
    """
    with app.app_context(), db.engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type = 'table'").all()
    return {name: sql.replace(f'CREATE TABLE "{name}"', f"CREATE TABLE {name}") for name, sql in rows}


def test_schema_creates_expected_tables(app):
    with app.app_context():
        tables = set(inspect(db.engine).get_table_names())
    assert {"devices", "pairing_codes", "device_config", "spotify_tokens", "glowmarkt_credentials"} <= tables
    assert "frames" not in tables  # the frames are the render pool's, in Redis (0023)
    assert "github_app_tokens" not in tables  # the GitHub dashboard's sign-in, gone with it (0032)


def test_downgrading_past_0032_brings_back_the_dashboards_empty_token_table(app):
    with app.app_context():
        downgrade(revision="0031")
        assert "github_app_tokens" in inspect(db.engine).get_table_names()
        upgrade()
        assert "github_app_tokens" not in inspect(db.engine).get_table_names()


def test_0036_turns_the_dynamic_colour_into_forest_with_dynamic_on(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0035")
        with db.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE device_config SET theme_colour = 'dynamic' WHERE device_id = ?", (device_id,))
        upgrade()
        with db.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT theme_colour, theme_dynamic FROM device_config WHERE device_id = ?", (device_id,)
            ).one()
    assert tuple(row) == ("forest", 1)


def test_0037_shows_every_touchscreens_lyrics_at_medium_on_the_left(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0036")
        upgrade()
        with db.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT lyrics_size, lyrics_align FROM device_config WHERE device_id = ?", (device_id,)
            ).one()
    assert tuple(row) == ("medium", "left")


def test_0038_leaves_every_devices_arrivals_ungrouped(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0037")
        upgrade()
        with db.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT arrivals_group_by_route FROM device_config WHERE device_id = ?", (device_id,)
            ).one()
    assert tuple(row) == (0,)


def test_0040_leaves_every_device_at_full_brightness_with_quiet_hours_off(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0039")
        upgrade()
        with db.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT screen_brightness, quiet_hours_on, quiet_hours_start, quiet_hours_end FROM device_config "
                "WHERE device_id = ?",
                (device_id,),
            ).one()
    assert tuple(row) == (100, 0, 1320, 420)


def _downgrade(revision: str) -> None:
    """Downgrade to `revision` (needs an app context), giving every device a renderer secret on the way past 0023.

    0023's downgrade brings that column back empty, and 0006's makes it NOT NULL again.
    """
    downgrade(revision="0022")
    with db.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE devices SET renderer_secret_hash = 'renderer-' || device_id")
    if revision != "0022":
        downgrade(revision=revision)


def test_a_fresh_db_is_migrated_to_head(app):
    assert _current_revision(app) == _head_revision(app)


def test_migrations_match_the_models(app):
    """Fails when a model changes without a migration: run `flask --app wsgi db migrate -m "..."`."""
    assert _schema_diff(app) == []


def test_migrations_downgrade_and_upgrade_again(app):
    with app.app_context():
        downgrade(revision="base")
        assert set(inspect(db.engine).get_table_names()) == {"alembic_version"}
        upgrade()
    assert _current_revision(app) == _head_revision(app)


def test_concurrent_app_startup_serializes_migrations(app, monkeypatch):
    with app.app_context():
        _downgrade("0005")
        db.engine.dispose()

    first_upgrade_started = Event()
    second_lock_attempted = Event()
    second_upgrade_started = Event()
    release_first_upgrade = Event()
    call_lock = Lock()
    calls = 0
    lock_attempts = 0
    original_upgrade = db_module.command.upgrade
    original_flock = db_module.fcntl.flock

    def pause_first_upgrade(config, revision):
        nonlocal calls
        with call_lock:
            calls += 1
            call_number = calls
        if call_number == 1:
            first_upgrade_started.set()
            assert release_first_upgrade.wait(timeout=5)
        else:
            second_upgrade_started.set()
        return original_upgrade(config, revision)

    def track_flock(file_descriptor, operation):
        nonlocal lock_attempts
        with call_lock:
            lock_attempts += 1
            if lock_attempts == 2:
                second_lock_attempted.set()
        return original_flock(file_descriptor, operation)

    monkeypatch.setattr(db_module.command, "upgrade", pause_first_upgrade)
    monkeypatch.setattr(db_module.fcntl, "flock", track_flock)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(create_app)
        assert first_upgrade_started.wait(timeout=5)
        second = executor.submit(create_app)
        try:
            assert second_lock_attempted.wait(timeout=5)
            assert not second_upgrade_started.is_set()
        finally:
            release_first_upgrade.set()
        first_app = first.result(timeout=10)
        second_app = second.result(timeout=10)

    # The second start waited for the first's migrations, then found the DB at head and left it alone.
    assert calls == 1
    assert _current_revision(first_app) == _head_revision(first_app)
    assert _current_revision(second_app) == _head_revision(second_app)
    for started_app in (first_app, second_app):
        with started_app.app_context():
            db.engine.dispose()


def _alembic_messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name.startswith("alembic")]


def test_starting_on_a_db_at_head_logs_nothing_from_alembic(app, caplog):
    """Every `flask` command starts the app; its output shouldn't open with Alembic's "Context impl SQLiteImpl."."""
    caplog.set_level(logging.INFO)

    again = create_app()

    assert _alembic_messages(caplog) == []
    with again.app_context():
        db.engine.dispose()


def test_starting_on_a_db_behind_head_migrates_it_and_logs_the_migrations(app, caplog):
    # Through Alembic's own command, as the app's startup does: `flask db downgrade` would load alembic.ini's logging
    # config, which stops Alembic's loggers propagating to the root logger, where caplog listens.
    with app.app_context():
        config = app.extensions["migrate"].migrate.get_config()
        config.attributes["app_startup"] = True
        command.downgrade(config, "0023")
        db.engine.dispose()
    caplog.set_level(logging.INFO)
    caplog.clear()

    again = create_app()

    assert "Running upgrade 0023 -> 0024, " in "\n".join(_alembic_messages(caplog))
    assert _current_revision(again) == _head_revision(again)
    with again.app_context():
        db.engine.dispose()


def _backups(app):
    path = db_module._db_path()
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def _downgrade_to(app, revision):
    with app.app_context():
        config = app.extensions["migrate"].migrate.get_config()
        config.attributes["app_startup"] = True
        command.downgrade(config, revision)
        db.engine.dispose()


def test_starting_on_a_db_behind_head_first_backs_it_up_at_the_revision_it_was_at(app, register_device):
    register_device()
    _downgrade_to(app, "0023")

    again = create_app()

    (backup,) = _backups(app)
    assert backup.name.endswith(".bak-0023")
    # The copy is the database as it was before the migration: at 0023, with its data.
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT version_num FROM alembic_version").fetchall() == [("0023",)]
    assert copy.execute("SELECT count(*) FROM devices").fetchone() == (1,)
    # One file, not in WAL mode like the database: it can be copied back over broker.db by itself.
    assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    copy.close()
    assert _current_revision(again) == _head_revision(again)
    with again.app_context():
        db.engine.dispose()


def test_starting_on_a_db_at_head_makes_no_backup(app):
    again = create_app()

    assert _backups(app) == []
    with again.app_context():
        db.engine.dispose()


def test_starting_on_no_database_makes_no_backup(app, tmp_path, monkeypatch):
    path = tmp_path / "fresh" / "broker.db"
    monkeypatch.setenv("BROKER_DB_PATH", str(path))  # the app fixture set the rest of the environment

    fresh = create_app()

    assert list(path.parent.glob("broker.db.bak-*")) == []
    with fresh.app_context():
        db.engine.dispose()


def test_a_new_backup_replaces_every_older_one(app):
    path = db_module._db_path()
    for name in ("bak-v1.2.3", "bak-0005"):  # the deploy script's, and an earlier migration's
        path.with_name(f"{path.name}.{name}").write_bytes(b"old")
    _downgrade_to(app, "0023")

    again = create_app()

    assert [b.name for b in _backups(app)] == [f"{path.name}.bak-0023"]
    with again.app_context():
        db.engine.dispose()


def test_a_db_newer_than_the_code_is_refused_and_its_backup_kept(app):
    """An older image after a rollback: the copy from before the migration is the only way back, so it must survive."""
    path = db_module._db_path()
    backup = path.with_name(f"{path.name}.bak-0023")
    backup.write_bytes(b"before the migration")
    with app.app_context():
        db.session.execute(text("UPDATE alembic_version SET version_num = '9999'"))
        db.session.commit()
        db.engine.dispose()

    with pytest.raises(RuntimeError, match=r"revision 9999, which this release doesn't know"):
        create_app()

    assert _backups(app) == [backup]
    assert backup.read_bytes() == b"before the migration"
    assert _current_revision(app) == "9999"


def test_a_restarted_failed_migration_keeps_the_backup_from_before_it(app):
    """A broker that fails mid-migration is restarted: the copy must stay the DB as it was before the first try."""
    path = db_module._db_path()
    _downgrade_to(app, "0023")
    path.with_name(f"{path.name}.bak-0023").write_bytes(b"as it was")

    again = create_app()  # the restart

    assert path.with_name(f"{path.name}.bak-0023").read_bytes() == b"as it was"
    with again.app_context():
        db.engine.dispose()


class _CannotBackUp:
    """Stands in for sqlite3 where the database is copied: connections whose backup fails."""

    class OperationalError(Exception):
        pass

    def connect(self, _path):
        return self

    def backup(self, _target):
        raise self.OperationalError("disk full")  # noqa: EM101, TRY003

    def close(self):
        pass


def test_a_failed_backup_stops_the_migration_and_leaves_no_partial_copy(app, monkeypatch):
    _downgrade_to(app, "0023")
    monkeypatch.setattr(db_module, "sqlite3", _CannotBackUp())

    with pytest.raises(_CannotBackUp.OperationalError, match="disk full"):
        create_app()

    assert _backups(app) == []
    assert _current_revision(app) == "0023"


class _CannotOpenTheCopy:
    """Stands in for sqlite3 where the database is copied: the database opens, the copy doesn't."""

    def __init__(self):
        self.opened = []

    def connect(self, _path):
        if self.opened:
            raise sqlite3.OperationalError("unable to open database file")  # noqa: EM101, TRY003
        source = Mock()
        self.opened.append(source)
        return source


def test_a_copy_that_cant_be_opened_closes_the_database(app, tmp_path, monkeypatch):
    fake = _CannotOpenTheCopy()
    monkeypatch.setattr(db_module, "sqlite3", fake)

    with app.app_context(), pytest.raises(sqlite3.OperationalError):
        db_module.copy_to(tmp_path / "copy.db")

    fake.opened[0].close.assert_called_once()


@pytest.mark.parametrize("fails", [True, False])
def test_a_copy_leaves_no_wal_or_shm_beside_it_even_from_an_earlier_one(app, tmp_path, monkeypatch, fails):
    """A -wal left by a copy that was cut short (its process killed) must not be read into the next copy."""
    target = tmp_path / "copies" / "copy.db"
    target.parent.mkdir()
    for sidecar in ("copy.db-wal", "copy.db-shm"):
        (target.parent / sidecar).write_bytes(b"left over")
    if fails:
        monkeypatch.setattr(db_module, "sqlite3", _CannotBackUp())

    with app.app_context():
        if fails:
            with pytest.raises(_CannotBackUp.OperationalError):
                db_module.copy_to(target)
        else:
            db_module.copy_to(target)

    assert not [path.name for path in target.parent.iterdir() if path.name != "copy.db"]


def test_foreign_keys_are_enforced_after_migrating(app):
    with app.app_context():
        db.session.add(
            PairingCode(code="ABC234", device_id="no-such-device", expires_at=datetime(2026, 1, 1, tzinfo=UTC))
        )
        with pytest.raises(Exception, match="FOREIGN KEY"):
            db.session.commit()


PRAGMAS = ("foreign_keys", "busy_timeout", "journal_mode", "synchronous")
# synchronous = NORMAL: in WAL mode a commit is durable once the WAL is synced at a checkpoint, not at every commit. A
# power cut can lose the last commits, never corrupt the file.
CONFIGURED = {"foreign_keys": 1, "busy_timeout": 5000, "journal_mode": "wal", "synchronous": 1}


def _pragmas(app):
    with app.app_context(), db.engine.connect() as conn:
        return {name: conn.exec_driver_sql(f"PRAGMA {name}").scalar() for name in PRAGMAS}


def test_every_connection_enforces_foreign_keys_waits_for_a_lock_and_uses_the_wal(app):
    """The broker's threads share the file, so one that finds it locked waits up to 5s for the lock."""
    assert _pragmas(app) == CONFIGURED


def test_the_busy_timeout_is_set_whatever_the_drivers_default(tmp_path):
    """Python's sqlite3 waits 5s by default (its timeout argument); the hook doesn't rely on that."""
    conn = sqlite3.connect(tmp_path / "x.db", timeout=0)
    try:
        db_module._configure_sqlite(conn, cast("ConnectionPoolEntry", None))
        assert {name: conn.execute(f"PRAGMA {name}").fetchone()[0] for name in PRAGMAS} == CONFIGURED
    finally:
        conn.close()


def test_a_write_does_not_wait_for_a_reader(app, register_device):
    """WAL: a reader reads the database as it was when it began, while a writer appends to the -wal file.

    In rollback-journal mode the commit would wait for the reader's shared lock to go (busy_timeout), then fail with
    "database is locked".
    """
    reader = sqlite3.connect(db_module._db_path(), timeout=0)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM devices").fetchone() == (0,)

        started = time.monotonic()
        register_device()

        assert time.monotonic() - started < 1
        assert reader.execute("SELECT count(*) FROM devices").fetchone() == (0,)  # its snapshot, still
    finally:
        reader.close()


def test_session_is_reused_within_app_context(app):
    with app.app_context():
        assert db.session() is db.session()


# --- Adopting a DB from before Alembic ------------------------------------------------------------

# The schema as the last pre-Alembic release left it.
LEGACY_SCHEMA = """
CREATE TABLE devices (device_id TEXT PRIMARY KEY, device_secret_hash TEXT NOT NULL, created_at TEXT NOT NULL,
                      paired_at TEXT, device_name TEXT);
CREATE TABLE pairing_codes (code TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(device_id),
                            expires_at TEXT NOT NULL);
CREATE TABLE device_config (device_id TEXT PRIMARY KEY REFERENCES devices(device_id),
                            interval INTEGER NOT NULL DEFAULT 15, weather_location TEXT NOT NULL DEFAULT '',
                            postcode TEXT NOT NULL DEFAULT '', spotify_enabled INTEGER NOT NULL DEFAULT 0,
                            tfl_stop_ids TEXT NOT NULL DEFAULT '[]');
CREATE TABLE spotify_tokens (device_id TEXT PRIMARY KEY REFERENCES devices(device_id), refresh_token TEXT NOT NULL,
                             access_token TEXT, expires_at TEXT);
CREATE TABLE glowmarkt_credentials (device_id TEXT PRIMARY KEY REFERENCES devices(device_id),
                                    username TEXT NOT NULL DEFAULT '', password_encrypted TEXT);
CREATE TABLE frames (device_id TEXT PRIMARY KEY REFERENCES devices(device_id), frame BLOB NOT NULL,
                     etag TEXT NOT NULL, rendered_at TEXT NOT NULL);
"""

# An early release's schema: before paired_at, device_name, device_config.postcode and several tables.
OLD_DEVICES_SCHEMA = """
CREATE TABLE devices (device_id TEXT PRIMARY KEY, device_secret_hash TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE pairing_codes (code TEXT PRIMARY KEY, device_id TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE device_config (device_id TEXT PRIMARY KEY REFERENCES devices(device_id),
                            interval INTEGER NOT NULL DEFAULT 15, weather_location TEXT NOT NULL DEFAULT '',
                            spotify_enabled INTEGER NOT NULL DEFAULT 0, tfl_stop_ids TEXT NOT NULL DEFAULT '[]');
"""


@pytest.fixture
def adopt(app, tmp_path, monkeypatch):
    """Write a pre-Alembic DB with `scripts`, then start an app on it (as a deploy would)."""
    started = []

    def _adopt(*scripts: str):
        path = tmp_path / "legacy.db"
        conn = sqlite3.connect(path)
        for script in scripts:
            conn.executescript(script)
        conn.commit()
        conn.close()

        monkeypatch.setenv("BROKER_DB_PATH", str(path))
        started.append(create_app())
        return started[-1]

    yield _adopt
    for started_app in started:
        with started_app.app_context():
            db.engine.dispose()


def test_a_legacy_db_keeps_its_data(adopt):
    legacy_app = adopt(
        LEGACY_SCHEMA,
        """
        INSERT INTO devices VALUES ('d', 'hash', '2026-01-01', '2026-01-02', 'kitchen');
        INSERT INTO device_config (device_id, tfl_stop_ids, spotify_enabled) VALUES ('d', '["S1"]', 1);
        INSERT INTO frames VALUES ('d', x'AA55', 'etag', '2026-01-03T00:00:00Z');
        """,
    )

    with legacy_app.app_context():
        device = db.session.get_one(Device, "d")
        assert (device.created_at, device.paired_at, device.device_name) == (
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            "kitchen",
        )
        config = db.session.get_one(DeviceConfig, "d")
        assert (config.tfl_stop_ids, config.spotify_enabled) == (["S1"], True)
        assert config.clock_format == "24h"
        # Its frame went with the frames table (0023): the render pool draws it again.
        assert "frames" not in inspect(db.engine).get_table_names()


def test_a_legacy_db_ends_up_with_the_same_schema_as_a_fresh_one(app, adopt):
    legacy_app = adopt(LEGACY_SCHEMA)

    assert _current_revision(legacy_app) == _head_revision(legacy_app)
    assert _schema_diff(legacy_app) == []
    assert _ddl(legacy_app) == _ddl(app)


def test_an_early_legacy_db_gets_the_missing_columns_and_tables(app, adopt):
    legacy_app = adopt(OLD_DEVICES_SCHEMA, "INSERT INTO device_config (device_id) VALUES ('d');")

    assert _ddl(legacy_app) == _ddl(app)


def test_adopting_an_early_legacy_db_marks_existing_devices_paired(adopt):
    legacy_app = adopt(
        OLD_DEVICES_SCHEMA,
        """
        INSERT INTO devices VALUES ('paired', 'hash1', '2026-01-01T00:00:00'), ('mid-pairing', 'hash2', '2026-02-01');
        INSERT INTO pairing_codes VALUES ('ABC234', 'mid-pairing', '2026-02-01T00:10:00');
        """,
    )

    with legacy_app.app_context():
        assert db.session.get_one(Device, "paired").paired_at == datetime(2026, 1, 1, tzinfo=UTC)
        assert db.session.get_one(Device, "mid-pairing").paired_at is None
        assert db.session.get_one(Device, "paired").device_name is None


def test_adopting_an_early_legacy_db_defaults_the_postcode(adopt):
    legacy_app = adopt(OLD_DEVICES_SCHEMA, "INSERT INTO devices VALUES ('d', 'hash', '2026-01-01');")

    with legacy_app.app_context():
        db.session.add(DeviceConfig(device_id="d"))
        db.session.commit()
        assert db.session.get_one(DeviceConfig, "d").postcode == ""


def test_a_legacy_db_with_paired_at_but_no_device_name_gets_device_name(adopt):
    """paired_at and device_name were added in different releases, so a DB can have one and not the other."""
    legacy_app = adopt(
        LEGACY_SCHEMA.replace(",\n                      paired_at TEXT, device_name TEXT", ", paired_at TEXT"),
        "INSERT INTO devices VALUES ('d', 'hash', '2026-01-01', NULL);",
    )

    with legacy_app.app_context():
        device = db.session.get_one(Device, "d")
        assert (device.paired_at, device.device_name) == (None, None)


def test_starting_twice_leaves_an_adopted_db_alone(adopt, monkeypatch):
    legacy_app = adopt(LEGACY_SCHEMA, "INSERT INTO devices VALUES ('d', 'hash', '2026-01-01', NULL, NULL);")
    again = create_app()

    assert _ddl(again) == _ddl(legacy_app)
    with again.app_context():
        assert db.session.get_one(Device, "d").paired_at is None
        db.session.remove()
        db.engine.dispose()


# --- 0002: string timestamps to datetimes -------------------------------------------------------


def _at_0001_with(app, statements: str) -> None:
    """Take the DB back to 0001, where timestamps were strings, and insert rows there."""
    with app.app_context():
        _downgrade("0001")
        with db.engine.begin() as conn:
            for statement in filter(str.strip, statements.split(";")):
                conn.exec_driver_sql(statement)


def test_0002_converts_every_string_timestamp_shape_to_utc(app):
    _at_0001_with(
        app,
        """
        INSERT INTO devices VALUES
            ('offset', 'h1', '2026-03-01T12:00:00.123456+00:00', '2026-03-01T13:30:00+01:00', NULL);
        INSERT INTO devices VALUES ('zulu', 'h2', '2026-03-02T08:00:00Z', NULL, NULL);
        INSERT INTO devices VALUES ('date-only', 'h3', '2026-01-01', '2026-01-01T09:15:00', NULL);
        INSERT INTO pairing_codes VALUES ('ABC234', 'zulu', '2026-03-02T08:10:00+00:00');
        INSERT INTO frames VALUES ('zulu', x'00', 'etag', '2026-03-02T08:05:00Z');
        INSERT INTO spotify_tokens VALUES ('offset', 'refresh', 'access', '1793865600.5');
        INSERT INTO spotify_tokens VALUES ('zulu', 'refresh', NULL, NULL);
        """,
    )

    with app.app_context():
        upgrade(revision="0028")

        # Only the columns 0028 has, read as the model's types: later migrations add more to devices.
        times = {
            row.device_id: (row.created_at, row.paired_at)
            for row in db.session.execute(select(Device.device_id, Device.created_at, Device.paired_at))
        }
        assert times["offset"] == (
            datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC),
            datetime(2026, 3, 1, 12, 30, tzinfo=UTC),  # +01:00 moved to UTC
        )
        assert times["zulu"] == (datetime(2026, 3, 2, 8, tzinfo=UTC), None)
        # No zone: taken as UTC.
        assert times["date-only"] == (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 9, 15, tzinfo=UTC))

        assert db.session.get_one(PairingCode, "ABC234").expires_at == datetime(2026, 3, 2, 8, 10, tzinfo=UTC)
        # Read at 0028, before 0029 rekeys them by owner (and drops these, as nobody owns their screens).
        expires = dict(db.session.execute(text("SELECT device_id, expires_at FROM spotify_tokens")).all())
        assert expires == {"offset": 1793865600.5, "zulu": None}


def test_0002_converted_timestamps_compare_correctly_in_queries(app):
    """Expiry is checked in SQL, so stored values must compare as times, not as their old strings."""
    _at_0001_with(
        app,
        """
        INSERT INTO devices VALUES ('d', 'h', '2026-01-01', NULL, NULL);
        INSERT INTO pairing_codes VALUES ('EARLY2', 'd', '2026-03-02T09:30:00+01:00');
        INSERT INTO pairing_codes VALUES ('LATER3', 'd', '2026-03-02T08:45:00Z');
        """,
    )

    with app.app_context():
        upgrade()
        cutoff = datetime(2026, 3, 2, 8, 40, tzinfo=UTC)
        # As strings, '...09:30:00+01:00' sorts after '...08:45:00Z'; as times it is 08:30 UTC, before the cutoff.
        live = db.session.scalars(select(PairingCode.code).where(PairingCode.expires_at > cutoff)).all()
        assert live == ["LATER3"]


def test_0002_downgrade_gives_back_iso_strings(app):
    with app.app_context():
        db.session.add(Device(device_id="d", created_at=datetime(2026, 3, 1, 12, tzinfo=UTC)))
        db.session.add(SpotifyToken(user_id=account_of("d"), refresh_token="r", expires_at=1793865600.5))
        db.session.commit()
        db.session.remove()

        _downgrade("0001")
        with db.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT created_at, paired_at FROM devices").one() == (
                "2026-03-01T12:00:00+00:00",
                None,
            )
            assert conn.exec_driver_sql("SELECT expires_at FROM spotify_tokens").scalar() == "1793865600.5"
        upgrade()


def test_0002_fails_on_a_timestamp_it_cannot_read_and_changes_nothing(app):
    _at_0001_with(app, "INSERT INTO devices VALUES ('d', 'h', 'last tuesday', NULL, NULL)")

    with app.app_context():
        with pytest.raises(ValueError, match="last tuesday"):
            upgrade()
        assert _current_revision(app) == "0001"
        with db.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT created_at FROM devices").scalar() == "last tuesday"


def test_utc_datetime_refuses_a_naive_datetime(app):
    with app.app_context():
        naive = datetime(2026, 1, 1)  # noqa: DTZ001 -- the naive datetime is what is under test
        db.session.add(Device(device_id="d", created_at=naive))
        with pytest.raises(Exception, match="naive datetime"):
            db.session.commit()


# --- 0004: a secret per role ----------------------------------------------------------------------


def test_0004_keeps_existing_devices_and_their_secret_as_the_renderer(app):
    secret = "a-pi-secret-from-before-roles"
    with app.app_context():
        _downgrade("0003")
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO devices (device_id, device_secret_hash, created_at, paired_at) VALUES (?, ?, ?, ?)",
                ("old-pi", hash_secret(secret), "2026-03-01 12:00:00", "2026-03-01 12:05:00"),
            )
            conn.exec_driver_sql("INSERT INTO device_config (device_id) VALUES ('old-pi')")
        upgrade(revision="0004")

        with db.engine.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT renderer_secret_hash, display_secret_hash, paired_at FROM devices WHERE device_id = 'old-pi'"
            ).one()
        assert row[:2] == (hash_secret(secret), None)
        assert row[2].startswith("2026-03-01 12:05:00")
        upgrade()


def test_0004_downgrade_and_upgrade_keep_devices(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        _downgrade("0003")
        upgrade()
        assert db.session.get_one(Device, device_id).display_secret_hash is None  # the column went away and back


def test_0008_backfills_existing_devices_with_a_480_by_800_screen(app):
    with app.app_context():
        _downgrade("0007")
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO devices (device_id, created_at, renderer_secret_hash) VALUES (?, ?, ?)",
                ("old-pi", "2026-03-01 12:00:00", "hash"),
            )
            conn.exec_driver_sql("INSERT INTO device_config (device_id) VALUES ('old-pi')")
        upgrade()

        config = db.session.get_one(DeviceConfig, "old-pi")
        assert (config.width, config.height) == (480, 800)


def test_0012_backfills_clock_format_and_keeps_existing_settings(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        config.weather_location, config.style = "London", "card"
        db.session.commit()
        db.session.remove()

        _downgrade("0011")
        assert "clock_format" not in {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        upgrade()

        config = db.session.get_one(DeviceConfig, device_id)
        assert config.clock_format == "24h"
        assert (config.weather_location, config.style) == ("London", "card")


def test_clock_format_defaults_to_24_hour_for_orm_and_raw_inserts(app):
    with app.app_context():
        for device_id in ("orm", "raw"):
            db.session.add(Device(device_id=device_id, created_at=datetime.now(UTC)))
        db.session.flush()
        db.session.add(DeviceConfig(device_id="orm"))
        db.session.execute(db.text("INSERT INTO device_config (device_id) VALUES ('raw')"))
        db.session.commit()

        for device_id in ("orm", "raw"):
            assert db.session.get_one(DeviceConfig, device_id).clock_format == "24h"
        column = next(
            column for column in inspect(db.engine).get_columns("device_config") if column["name"] == "clock_format"
        )
        assert column["nullable"] is False


def test_0013_backfills_english_and_keeps_existing_settings(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        config.clock_format, config.tfl_stop_ids = "12h", ["940GZZLUKNG", "NSR:Quay:7333"]
        db.session.commit()
        db.session.remove()

        _downgrade("0012")
        assert "language" not in {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        upgrade()

        config = db.session.get_one(DeviceConfig, device_id)
        assert config.language == "en"
        assert (config.clock_format, config.tfl_stop_ids) == ("12h", ["940GZZLUKNG", "NSR:Quay:7333"])


# --- 0015: classic retired --------------------------------------------------------------------------


def _styles(columns):
    """Return every device's values of `columns`, read with SQL: the models don't have the old style columns."""
    with db.engine.begin() as conn:
        rows = conn.exec_driver_sql(f"SELECT device_id, {', '.join(columns)} FROM device_config").all()  # noqa: S608
    return {row[0]: tuple(row[1:]) for row in rows}


def _insert_device(conn, device_id, **columns):
    conn.exec_driver_sql("INSERT INTO devices (device_id, created_at) VALUES (?, '2026-10-01 12:00:00')", (device_id,))
    names = ", ".join(["device_id", *columns])
    marks = ", ".join("?" * (len(columns) + 1))
    conn.exec_driver_sql(f"INSERT INTO device_config ({names}) VALUES ({marks})", (device_id, *columns.values()))  # noqa: S608


def test_0015_moves_classic_devices_to_hero_and_keeps_the_others(app):
    with app.app_context():
        _downgrade("0014")
        with db.engine.begin() as conn:
            _insert_device(conn, "old", tfl_style="classic", spotify_style="classic")
            _insert_device(conn, "picked", tfl_style="card", spotify_style="airy")
        upgrade(revision="0015")

        assert _styles(("tfl_style", "spotify_style")) == {"old": ("hero", "hero"), "picked": ("card", "airy")}


# --- 0016: the notice board style ------------------------------------------------------------------


def test_0016_starts_every_device_on_the_hero_notices_style(app):
    with app.app_context():
        _downgrade("0015")
        assert "notices_style" not in {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        with db.engine.begin() as conn:
            _insert_device(conn, "screen", postcode="SW1A 1AA", spotify_style="card")
        upgrade(revision="0016")

        assert _styles(("notices_style", "postcode", "spotify_style")) == {"screen": ("hero", "SW1A 1AA", "card")}


# --- 0017: one style for every panel ----------------------------------------------------------------


def test_0017_gives_each_device_the_style_of_its_departures(app):
    """Grouped is airy's old name; the Spotify and notice board styles give way to the departures'."""
    with app.app_context():
        _downgrade("0016")
        with db.engine.begin() as conn:
            _insert_device(conn, "grouped", tfl_style="grouped", spotify_style="card", notices_style="hero")
            _insert_device(conn, "card", tfl_style="card", spotify_style="airy", notices_style="boxed")
            _insert_device(conn, "hero", tfl_style="hero", spotify_style="airy", notices_style="airy")
        upgrade()

        styles = {c.device_id: c.style for c in db.session.scalars(select(DeviceConfig))}
        assert styles == {"grouped": "airy", "card": "card", "hero": "hero"}
        columns = {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        assert not columns & {"tfl_style", "spotify_style", "notices_style"}


def test_0017_downgrade_gives_every_panel_the_one_style(app, register_device):
    airy, _ = register_device()
    with app.app_context():
        db.session.get_one(DeviceConfig, airy).style = "airy"
        db.session.commit()
        db.session.remove()

        _downgrade("0016")

        assert _styles(("tfl_style", "spotify_style", "notices_style")) == {airy: ("grouped", "airy", "airy")}


# --- 0018: airy by default --------------------------------------------------------------------------


def test_0018_starts_new_devices_on_airy_and_keeps_the_others(app):
    with app.app_context():
        _downgrade("0017")
        with db.engine.begin() as conn:
            _insert_device(conn, "before")
            _insert_device(conn, "picked", style="card")
        upgrade()
        with db.engine.begin() as conn:
            _insert_device(conn, "after")

        assert _styles(("style",)) == {"before": ("hero",), "picked": ("card",), "after": ("airy",)}


# --- 0021: the picked weather place ---------------------------------------------------------------------------------


def test_0021_keeps_existing_weather_locations_and_leaves_their_place_to_the_backfill(app):
    with app.app_context():
        _downgrade("0020")
        assert "weather_place_id" not in {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        with db.engine.begin() as conn:
            _insert_device(conn, "old", weather_location="Tromsø", postcode="9008")
        upgrade()

        config = db.session.get_one(DeviceConfig, "old")
        assert (config.weather_location, config.postcode) == ("Tromsø", "9008")
        assert (config.weather_place_id, config.weather_place_name, config.weather_lat) == (None, None, None)


# --- 0023: the per-screen renderers retired --------------------------------------------------------------------------


def test_0023_keeps_each_screen_and_its_name_and_drops_the_rest(app):
    with app.app_context():
        downgrade(revision="0022")
        with db.engine.begin() as conn:
            for device_id, renderer in (("named", "r1"), ("gone", None)):
                conn.exec_driver_sql(
                    "INSERT INTO devices (device_id, renderer_secret_hash, created_at, display_secret_hash) "
                    "VALUES (?, ?, '2026-10-01 12:00:00', ?)",
                    (device_id, renderer, f"display-{device_id}"),
                )
            conn.exec_driver_sql(
                "INSERT INTO renderer_assignments (id, device_id, slug, claim_token, status, detail, created_at) "
                "VALUES ('a1', 'named', 'nvorkinn-kitchen', NULL, 'provisioned', '', '2026-10-01 12:00:00'), "
                "('a2', NULL, 'nvorkinn-old', NULL, 'deleting', '', '2026-10-01 12:00:00')"
            )
            conn.exec_driver_sql(
                "INSERT INTO frames (device_id, frame, etag, rendered_at) VALUES ('named', x'00', 'e', '2026-10-01')"
            )
        upgrade()

        device = db.session.get_one(Device, "named")
        assert device.assignment is not None
        assert (device.display_secret_hash, device.assignment.slug) == ("display-named", "nvorkinn-kitchen")
        # A forgotten device's assignment was only waiting for the orchestrator to remove its renderer.
        assert db.session.scalars(select(text("slug")).select_from(text("renderer_assignments"))).all() == [
            "nvorkinn-kitchen"
        ]
        tables = set(inspect(db.engine).get_table_names())
        assert "frames" not in tables
        assert "renderer_secret_hash" not in {c["name"] for c in inspect(db.engine).get_columns("devices")}
        assert {c["name"] for c in inspect(db.engine).get_columns("renderer_assignments")} == {
            "id",
            "device_id",
            "slug",
            "created_at",
        }


def test_0023_downgrade_gives_each_named_screen_a_pending_assignment(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        assignment = db.session.get_one(Device, device_id).assignment
        assert assignment is not None
        slug = assignment.slug
        db.session.remove()

        downgrade(revision="0022")

        with db.engine.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT slug, status, claim_token, detail FROM renderer_assignments WHERE device_id = ?", (device_id,)
            ).one()
        assert tuple(row) == (slug, "pending", None, "")
        upgrade()


def test_0025_backfills_existing_screens_with_the_mono_1bpp_packed_frame_format(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0024")
        assert "format" not in {column["name"] for column in inspect(db.engine).get_columns("device_config")}
        upgrade()

        config = db.session.get_one(DeviceConfig, device_id)
        assert (config.width, config.height, config.format) == (480, 800, "mono-1bpp-packed")


# --- 0029: logins move from each screen to its owner's account ----------------------------------------------------


def _at_0028_with_screens(conn) -> None:
    """Insert, at 0028, two screens of one owner with a login each, one of another owner's, and one nobody owns."""
    for device_id, owner, paired in (
        ("old", "nikolai", "2026-10-01 12:00:00"),
        ("new", "nikolai", "2026-10-20 12:00:00"),
        ("other", "someone", "2026-10-05 12:00:00"),
        ("unowned", None, None),
    ):
        conn.exec_driver_sql(
            "INSERT INTO devices (device_id, owner, created_at, paired_at) VALUES (?, ?, '2026-10-01 12:00:00', ?)",
            (device_id, owner, paired),
        )
        conn.exec_driver_sql("INSERT INTO device_config (device_id) VALUES (?)", (device_id,))
    for device_id in ("old", "new", "other", "unowned"):
        conn.exec_driver_sql(
            "INSERT INTO spotify_tokens (device_id, refresh_token) VALUES (?, ?)", (device_id, f"refresh-{device_id}")
        )
        conn.exec_driver_sql("INSERT INTO parcel_keys (device_id, key_encrypted) VALUES (?, ?)", (device_id, device_id))
    # Glowmarkt on the older screen only, and an Apple Music log on each of Nikolai's.
    conn.exec_driver_sql(
        "INSERT INTO glowmarkt_credentials (device_id, username, password_encrypted) VALUES ('old', 'me', 'x')"
    )
    for device_id in ("old", "new"):
        conn.exec_driver_sql(
            "INSERT INTO apple_music_tokens (device_id, token_encrypted, seen_ids) VALUES (?, ?, '[]')",
            (device_id, device_id),
        )
        conn.exec_driver_sql(
            "INSERT INTO apple_music_plays (device_id, played_at, song_id, artist, track) "
            "VALUES (?, '2026-10-20 12:00:00', ?, '', '{}')",
            (device_id, f"song-{device_id}"),
        )


def test_0029_keys_each_login_by_owner_keeping_their_newest_screens(app):
    with app.app_context():
        downgrade(revision="0028")
        with db.engine.begin() as conn:
            _at_0028_with_screens(conn)
        upgrade(revision="0029")

        with db.engine.begin() as conn:
            refresh = dict(conn.exec_driver_sql("SELECT user_id, refresh_token FROM spotify_tokens").all())
            parcel = dict(conn.exec_driver_sql("SELECT user_id, key_encrypted FROM parcel_keys").all())
            glow = conn.exec_driver_sql("SELECT user_id, username FROM glowmarkt_credentials").all()
            apple = conn.exec_driver_sql("SELECT user_id, token_encrypted FROM apple_music_tokens").all()
            plays = conn.exec_driver_sql("SELECT user_id, song_id FROM apple_music_plays").all()
            energy = dict(conn.exec_driver_sql("SELECT device_id, energy_enabled FROM device_config").all())

    # The newest screen's login wins; the one of a screen nobody owns goes.
    assert refresh == {"nikolai": "refresh-new", "someone": "refresh-other"}
    assert parcel == {"nikolai": "new", "someone": "other"}
    # The only one there was, though it's the older screen's; and energy stays on just where it was.
    assert [tuple(row) for row in glow] == [("nikolai", "me")]
    assert energy == {"old": 1, "new": 0, "other": 0, "unowned": 0}
    # Apple Music's log goes with the token kept.
    assert [tuple(row) for row in apple] == [("nikolai", "new")]
    assert [tuple(row) for row in plays] == [("nikolai", "song-new")]


def test_0029_downgrade_gives_each_of_the_owners_screens_their_login(app):
    with app.app_context():
        downgrade(revision="0028")
        with db.engine.begin() as conn:
            _at_0028_with_screens(conn)
        upgrade(revision="0029")
        downgrade(revision="0028")

        with db.engine.begin() as conn:
            refresh = dict(conn.exec_driver_sql("SELECT device_id, refresh_token FROM spotify_tokens").all())
            plays = conn.exec_driver_sql("SELECT device_id, song_id FROM apple_music_plays").all()

    assert refresh == {"old": "refresh-new", "new": "refresh-new", "other": "refresh-other"}
    assert [tuple(row) for row in plays] == [("new", "song-new")]


def _pending_pairings(conn):
    """Return the pending pairings, and what deleting their device does to them."""
    rows = [tuple(row) for row in conn.exec_driver_sql("SELECT * FROM pending_pairings").all()]
    ondelete = conn.exec_driver_sql("SELECT on_delete FROM pragma_foreign_key_list('pending_pairings')").scalar_one()
    return rows, ondelete


def test_0057_keeps_each_pending_pairing_and_has_the_database_delete_them_with_their_device(app, register_device):
    device_id, _ = register_device()
    hold = ("signup-1", device_id, "2026-01-01 00:00:00", "v1.2.3")
    with app.app_context():
        downgrade(revision="0056")
        with db.engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO pending_pairings VALUES (?, ?, ?, ?)", hold)
        upgrade(revision="0057")
        with db.engine.begin() as conn:
            upgraded = _pending_pairings(conn)
        downgrade(revision="0056")
        with db.engine.begin() as conn:
            downgraded = _pending_pairings(conn)

    assert upgraded == ([hold], "CASCADE")
    assert downgraded == ([hold], "NO ACTION")


# --- 0058: Apple Music goes ---------------------------------------------------------------------------------------

APPLE_MUSIC_TABLES = ("apple_music_plays", "apple_music_tokens")


def _apple_music_schema(conn):
    """Return Apple Music's tables (their columns and indexes, as SQLite has them) and device_config's switch.

    By column rather than by CREATE TABLE statement: a table rebuilt by a batch has its name quoted and a default
    such as '' written ('').
    """
    schema = {}
    for table in APPLE_MUSIC_TABLES:
        columns = conn.exec_driver_sql("SELECT * FROM pragma_table_info(?)", (table,)).all()
        indexes = conn.exec_driver_sql('SELECT name, "unique" FROM pragma_index_list(?)', (table,)).all()
        if columns:
            schema[table] = (
                [(name, kind, null, (default or "").strip("()"), pk) for _, name, kind, null, default, pk in columns],
                sorted(
                    (name, unique, conn.exec_driver_sql("SELECT name FROM pragma_index_info(?)", (name,)).all())
                    for name, unique in indexes
                ),
            )
    switch = conn.exec_driver_sql(
        'SELECT type, "notnull", dflt_value FROM pragma_table_info(?) WHERE name = ?',
        ("device_config", "apple_music_enabled"),
    ).all()
    return schema, [tuple(row) for row in switch]


def test_0058_drops_apple_music_and_its_downgrade_brings_it_back_as_0057_had_it(app):
    with app.app_context():
        downgrade(revision="base")
        upgrade(revision="0057")
        with db.engine.begin() as conn:
            before = _apple_music_schema(conn)
        upgrade()
        with db.engine.begin() as conn:
            after = _apple_music_schema(conn)
        downgrade(revision="0057")
        with db.engine.begin() as conn:
            downgraded = _apple_music_schema(conn)
        upgrade()

    assert after == ({}, [])
    assert downgraded == before
    assert before[1] == [("BOOLEAN", 1, "0")]
    assert [index for index, _, _ in before[0]["apple_music_plays"][1]] == [
        "ix_apple_music_plays_played_at",
        "ix_apple_music_plays_user_id",
    ]


def test_0058_keeps_each_screens_config(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0057")
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE device_config SET apple_music_enabled = 1, spotify_enabled = 1 WHERE device_id = ?",
                (device_id,),
            )
        upgrade()
        config = db.session.get_one(DeviceConfig, device_id)
        assert config.spotify_enabled


def _at_0058_with_spotify_links(conn) -> None:
    conn.exec_driver_sql(
        "INSERT INTO spotify_tokens (user_id, refresh_token, access_token, expires_at, scope) "
        "VALUES ('linked', 'refresh-1', 'access-1', 1793865600.5, 'streaming')"
    )
    conn.exec_driver_sql("INSERT INTO spotify_tokens (user_id, refresh_token) VALUES ('refresh-only', 'refresh-2')")


def test_0059_encrypts_each_spotify_link(app):
    with app.app_context():
        downgrade(revision="0058")
        with db.engine.begin() as conn:
            _at_0058_with_spotify_links(conn)
        upgrade()

        with db.engine.begin() as conn:
            rows = {
                row[0]: tuple(row[1:])
                for row in conn.exec_driver_sql(
                    "SELECT user_id, refresh_token_encrypted, access_token_encrypted, expires_at, scope "
                    "FROM spotify_tokens"
                ).all()
            }
        linked = db.session.get_one(SpotifyToken, "linked")
        refresh_only = db.session.get_one(SpotifyToken, "refresh-only")

        assert "refresh-1" not in rows["linked"]
        assert "access-1" not in rows["linked"]
        assert rows["linked"][2:] == (1793865600.5, "streaming")
        assert rows["refresh-only"][1] is None
        assert (linked.refresh_token, linked.access_token) == ("refresh-1", "access-1")
        assert (refresh_only.refresh_token, refresh_only.access_token) == ("refresh-2", None)


def test_0059_refuses_to_run_without_the_key_while_there_are_links(app):
    with app.app_context():
        downgrade(revision="0058")
        with db.engine.begin() as conn:
            _at_0058_with_spotify_links(conn)
        key = app.config.pop("CREDENTIAL_ENCRYPTION_KEY")
        try:
            # Through Alembic: flask_migrate's upgrade turns the error into an exit.
            with pytest.raises(RuntimeError, match="CREDENTIAL_ENCRYPTION_KEY"):
                command.upgrade(app.extensions["migrate"].migrate.get_config(), "head")
        finally:
            app.config["CREDENTIAL_ENCRYPTION_KEY"] = key
        with db.engine.begin() as conn:
            refresh = conn.exec_driver_sql("SELECT refresh_token FROM spotify_tokens ORDER BY user_id").scalars().all()

    assert refresh == ["refresh-1", "refresh-2"]


def test_0059_needs_no_key_without_links(app):
    with app.app_context():
        downgrade(revision="0058")
        key = app.config.pop("CREDENTIAL_ENCRYPTION_KEY")
        try:
            upgrade()
        finally:
            app.config["CREDENTIAL_ENCRYPTION_KEY"] = key
    assert _current_revision(app) == _head_revision(app)


def test_0059_downgrade_gives_back_the_plaintext_tokens(app):
    with app.app_context():
        downgrade(revision="0058")
        with db.engine.begin() as conn:
            _at_0058_with_spotify_links(conn)
        upgrade()
        downgrade(revision="0058")
        with db.engine.begin() as conn:
            rows = conn.exec_driver_sql(
                "SELECT user_id, refresh_token, access_token FROM spotify_tokens ORDER BY user_id"
            ).all()
        upgrade()

    assert [tuple(row) for row in rows] == [("linked", "refresh-1", "access-1"), ("refresh-only", "refresh-2", None)]


# --- 0060: sign-ups go --------------------------------------------------------------------------------------------


def _pending_pairings_schema(conn):
    """Return the columns of pending_pairings, and what deleting their device does to its rows."""
    columns = [tuple(row)[1:] for row in conn.exec_driver_sql("PRAGMA table_info(pending_pairings)").all()]
    return columns, _pending_pairings(conn)[1]


def test_0060_drops_the_held_sign_ups_and_its_downgrade_brings_the_table_back_empty(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        downgrade(revision="0059")
        with db.engine.begin() as conn:
            hold = ("signup-1", device_id, "2026-01-01 00:00:00", "v1.2.3")
            conn.exec_driver_sql("INSERT INTO pending_pairings VALUES (?, ?, ?, ?)", hold)
        downgrade(revision="0057")
        with db.engine.begin() as conn:
            before = _pending_pairings_schema(conn)
        upgrade()
        assert "pending_pairings" not in inspect(db.engine).get_table_names()
        downgrade(revision="0059")
        with db.engine.begin() as conn:
            assert _pending_pairings_schema(conn) == before
            assert _pending_pairings(conn)[0] == []


# --- 0062: a device's OAuth client ------------------------------------------------------------------------------------


def test_0062_starts_every_device_without_an_oauth_client_and_no_two_can_share_one(app, register_device):
    first, _ = register_device("the-first-screens-very-long-secret")
    second, _ = register_device("the-second-screens-very-long-secret")
    with app.app_context():
        downgrade(revision="0061")
        assert "oauth_client_id" not in {column["name"] for column in inspect(db.engine).get_columns("devices")}
        upgrade()
        assert db.session.scalars(select(Device.oauth_client_id)).all() == [None, None]

        db.session.get_one(Device, first).oauth_client_id = f"screen-{first}"
        db.session.commit()
        db.session.get_one(Device, second).oauth_client_id = f"screen-{first}"
        with pytest.raises(IntegrityError, match=r"devices\.oauth_client_id"):
            db.session.commit()
        db.session.rollback()

        found = db.session.scalars(select(Device).where(Device.oauth_client_id == f"screen-{first}")).all()
        assert [device.device_id for device in found] == [first]
