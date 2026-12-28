"""Gunicorn's settings, read from the working directory (/app in the image).

Logs go to stdout as JSON, whatever the command line says about --access-logfile / --error-logfile.
"""

# At run time, not under TYPE_CHECKING: gunicorn checks each hook's arity with inspect.signature, which on Python 3.14
# evaluates the hook's annotations, so a name only imported for type checkers makes the broker fail to start.
from gunicorn.arbiter import Arbiter  # noqa: TC002
from gunicorn.workers.base import Worker  # noqa: TC002

# One process: the /pair and /register throttles (services/pair_throttle.py) count in memory, so a second
# worker would give every client a second allowance.
workers = 1
# Threads, so one slow answer doesn't hold up the rest: a touchscreen's live feed (services/feed.py) keeps its thread
# for up to ten minutes. Enough for every screen's poll and feed at once; the in-memory throttles lock (they're shared
# by the threads, as they would be by a second worker's requests, which is why there is only the one).
worker_class = "gthread"
threads = 32
# On SIGTERM (a deploy stopping the container), give requests this long, then exit: the live feeds above hold their
# threads for minutes, and the screens reconnect to the new container. Below the time the cluster gives a pod to stop
# (30 seconds by default), so gunicorn exits by itself before it would be killed.
graceful_timeout = 5

# No control socket (gunicornc): nothing here uses it, and the image's user has no home directory to keep it in.
control_socket_disable = True

logger_class = "broker.log_format.GunicornLogger"
logconfig_dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "broker.log_format.JsonFormatter"}},
    "handlers": {
        "stdout": {"class": "logging.StreamHandler", "stream": "ext://sys.stdout", "formatter": "json"},
    },
    "root": {"level": "INFO", "handlers": ["stdout"]},
    "loggers": {
        "gunicorn.error": {"level": "INFO", "handlers": ["stdout"], "propagate": False, "qualname": "gunicorn.error"},
        "gunicorn.access": {"level": "INFO", "handlers": ["stdout"], "propagate": False, "qualname": "gunicorn.access"},
    },
}


def post_worker_init(worker: Worker) -> None:
    """Once the broker has loaded, write the store from the database, then start the minute's resync.

    Redis keeps nothing on disk, so this puts back what the render pool and providers read, as `flask config publish`
    does; Redis being down is logged and the broker serves regardless. The resync thread (config_store.start_resync)
    brings back a Redis that restarts while the broker runs. The clips' purge thread (clips.start_purge) cleans up
    after the tablets' clips that are gone, every quarter of an hour. Another tells Devi each tablet's update channel,
    and the broker listens to what Devi asks of them (update_channels.start). Where the dev db-viewer runs, the broker
    copies the database for it now and every minute (db_viewer.start_snapshots), before the worker serves.
    """
    # Here, not at the top: gunicorn reads this file before it loads the app, and the app's own modules with it.
    from broker.cli import publish_store  # noqa: PLC0415
    from broker.services import clips, config_store, db_viewer, update_channels  # noqa: PLC0415

    with worker.wsgi.app_context():  # the app gunicorn loaded (wsgi:app)
        publish_store()
    config_store.start_resync(worker.wsgi)
    clips.start_purge(worker.wsgi)
    update_channels.start(worker.wsgi)
    db_viewer.start_snapshots(worker.wsgi)


def worker_exit(server: Arbiter, worker: Worker) -> None:  # noqa: ARG001 -- gunicorn's hook signature
    """Stop the db-viewer's copies (db_viewer.stop_snapshots), so a copy under way isn't cut short as the worker exits.

    The resync and purge threads are left to end with the process: each round of theirs is safe to cut short.
    """
    from broker.services import db_viewer  # noqa: PLC0415

    db_viewer.stop_snapshots()
