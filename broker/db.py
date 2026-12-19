"""The broker's SQLite database: the SQLAlchemy and migration set-up, and bringing the schema up to date."""

import fcntl
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, override

from alembic import command
from alembic.script import ScriptDirectory
from flask import current_app
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import DateTime, event, inspect, text
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.engine import Dialect
    from sqlalchemy.pool import ConnectionPoolEntry


class Base(DeclarativeBase):
    """The declarative base of every model in models.py."""


class UTCDateTime(TypeDecorator):
    """A timezone-aware UTC datetime column.

    SQLite keeps no time zone, so a value is stored as naive UTC and comes back with tzinfo=UTC; a naive
    datetime is refused rather than guessed at.
    """

    impl = DateTime
    cache_ok = True

    @override
    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            msg = f"naive datetime {value!r}: pass a timezone-aware one, e.g. datetime.now(UTC)"
            raise ValueError(msg)
        return value.astimezone(UTC).replace(tzinfo=None)

    @override
    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


db = SQLAlchemy(model_class=Base)
# What every model subclasses. db.Model is built at runtime (Base plus Flask-SQLAlchemy's table naming and binds), so
# type checkers can't follow it as a base class; to them it is Base, which it extends.
Model = Base if TYPE_CHECKING else db.Model
migrate = Migrate(directory=str(Path(__file__).resolve().parent / "migrations"), render_as_batch=True)


def _db_path() -> Path:
    return Path(os.environ.get("BROKER_DB_PATH", Path(__file__).resolve().parent.parent / "data" / "broker.db"))


def _configure_sqlite(dbapi_conn: sqlite3.Connection, _record: ConnectionPoolEntry) -> None:
    """Set up each new connection: foreign keys enforced, up to 5s waited for a lock, and the write-ahead log.

    The broker is the only process that opens the file (the providers ask it over its internal API), so it can be in
    WAL mode, where every reader needs the -shm file beside it: a reader no longer blocks a writer, nor a writer
    readers, so only two writes wait for each other. The busy timeout covers that wait (Python's sqlite3 also waits 5s
    by default, its timeout argument, but that is the driver's default, so it is set here explicitly). WAL is the
    file's own mode, kept in it, so setting it again on each connection costs nothing; it is set before anything else
    reads, so the first connection to a database in rollback-journal mode converts it. synchronous = NORMAL is WAL's
    usual partner: a commit is synced at the next checkpoint rather than at once, so a power cut can lose the last
    commits but never corrupts the file.
    """
    dbapi_conn.execute("PRAGMA foreign_keys = ON")
    dbapi_conn.execute("PRAGMA busy_timeout = 5000")
    dbapi_conn.execute("PRAGMA journal_mode = WAL")
    dbapi_conn.execute("PRAGMA synchronous = NORMAL")


def _applied_revisions() -> set[str]:
    """Return the revisions the DB is at, read straight from alembic_version; needs an app context.

    Not through Alembic's MigrationContext, which logs two INFO lines ("Context impl SQLiteImpl.") each time it is
    built.
    """
    with db.engine.connect() as conn:
        if not inspect(conn).has_table("alembic_version"):
            return set()
        return set(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())


def copy_to(target: Path) -> None:
    """Copy the DB to `target`, a file of its own: SQLite's backup API, then out of WAL mode.

    The backup API reads the DB as one transaction, the -wal file's pages included, so the copy is consistent even
    while the broker writes; a plain copy of broker.db would miss whatever hasn't been checkpointed into it yet. The
    copy comes out in WAL mode too (it's in the file's header), so it is switched to the rollback journal: then it is
    the one file, which can be copied or restored by itself and read where nothing can be written (a read-only mount).
    """
    sidecars = [target.with_name(f"{target.name}{suffix}") for suffix in ("-wal", "-shm")]
    # A -wal left by a copy cut short would be read into this one.
    for sidecar in sidecars:
        sidecar.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(_db_path())) as source, closing(sqlite3.connect(target)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
    except BaseException:
        for sidecar in sidecars:
            sidecar.unlink(missing_ok=True)
        raise


def _has_tables() -> bool:
    """Return whether the DB has any table yet; needs an app context."""
    with db.engine.connect() as conn:
        return bool(inspect(conn).get_table_names())


def _back_up(applied: set[str]) -> None:
    """Copy the DB to `broker.db.bak-<revision it is at>` beside it, the only backup there is.

    The way back if a migration turns out wrong, until the next one makes a newer copy: a rollback is a redeploy, and an
    older image can't read a schema a newer one has changed. A consistent copy in one file (copy_to). A start that fails
    mid-migration is restarted, and must not replace the copy with the half-migrated DB, so a copy of this revision
    that exists is kept as it is. It is on the same disk, so it guards against a bad migration, not a lost disk. A DB
    with no file yet, or no tables (a new one: its first connection wrote the WAL mode into it), has nothing to lose.
    """
    path = _db_path()
    if not path.is_file() or not _has_tables():
        return
    backup = path.with_name(f"{path.name}.bak-{'-'.join(sorted(applied)) or 'unversioned'}")
    if not backup.exists():
        try:
            copy_to(backup)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
        current_app.logger.info("Backed up the database to %s before migrating it", backup.name)
    for other in path.parent.glob(f"{path.name}.bak-*"):
        if other != backup:
            other.unlink()
            current_app.logger.info("Removed the old backup %s", other.name)


def upgrade_db() -> None:
    """Bring the DB to the latest revision, under a file lock; needs an app context.

    Same as `flask db upgrade`, except it leaves logging alone: env.py's logging setup would silence the app's own
    logger. A DB already at head is left alone, so starting the app (every `flask` command does) logs nothing from
    Alembic unless a migration actually runs, and a copy of the DB is made (_back_up) only when one does.

    A DB at a revision this code doesn't have was migrated by a newer release. Alembic couldn't migrate it either, but
    it is refused here, before _back_up would remove the copy from before that migration: the only way back.
    """
    with Path(f"{_db_path()}.migrate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = current_app.extensions["migrate"].migrate.get_config()
        applied = _applied_revisions()
        scripts = ScriptDirectory.from_config(config)
        if applied == set(scripts.get_heads()):
            return
        if unknown := applied - {script.revision for script in scripts.walk_revisions()}:
            msg = (
                f"The database is at revision {', '.join(sorted(unknown))}, which this release doesn't know: a newer "
                f"one migrated it. Run that release, or restore {_db_path().name}.bak-<revision> first (see the README)."
            )
            raise RuntimeError(msg)
        _back_up(applied)
        config.attributes["app_startup"] = True
        command.upgrade(config, "head")


def init_app(app: Flask) -> None:
    """Point `app` at the broker's database and bring it to the latest revision."""
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{_db_path()}"
    db.init_app(app)
    migrate.init_app(app, db)

    from . import models  # noqa: F401, PLC0415 -- registers the models on db.metadata (models imports db)

    with app.app_context():
        event.listen(db.engine, "connect", _configure_sqlite)
        upgrade_db()
