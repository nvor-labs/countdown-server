"""The loop a provider runs in, and the Redis client and logging it runs with.

A cycle runs at once on start, then on every epoch-aligned tick of the provider's interval (which may change between
cycles), or early on a `v1:sub:changed` message (a config was saved). SIGINT and SIGTERM stop it between devices. A
failed cycle is logged and the next tick tries again; while Redis is unreachable the subscription is retried every
RESUBSCRIBE_S, so a missed message only delays a change until the next tick.

After each cycle a provider says how it is over MQTT (services/provider_state.py), where MQTT_HOST and MQTT_PASSWORD are
set. A cycle never waits for Mosquitto, and never fails because of it.

The bikes map provider, the one the broker's image runs, runs in it. It has none of the broker's database, its app or
its secrets: what it reads of the database, it asks the broker for over its internal API (InternalClient,
broker/routes/internal), so the broker is the only process that opens the file.
"""

import logging
import os
import signal
import sys
import threading
import time
from abc import ABC, abstractmethod
from contextlib import suppress
from typing import TYPE_CHECKING

import redis
from countdown_api import keys as store_keys
from redis.exceptions import RedisError

from broker.clients.mqtt import Publisher
from broker.providers.internal_client import InternalClient
from broker.services import provider_state

if TYPE_CHECKING:
    from collections.abc import Callable

SUB_CHANGED = store_keys.SUB_CHANGED
# How long each wait for a `v1:sub:changed` message lasts, so a stop is noticed within it.
LISTEN_S = 1.0
# How long to wait before subscribing again after losing Redis.
RESUBSCRIBE_S = 5.0
MQTT_PORT = 1883
# Every provider's user on Mosquitto, countdown's too, which may write their states and nothing else (nvor-labs/cluster,
# countdown/mosquitto.yaml).
MQTT_USERNAME = "providers"


def next_tick(now: float, interval_s: float) -> float:
    """Return the first multiple of `interval_s` after `now` (epoch seconds): when the next cycle is due."""
    return (now // interval_s + 1) * interval_s


class ProviderLoop(ABC):
    """Runs cycles against `store` until stop().

    A provider says what a cycle does (run_cycle) and how far apart the ticks are (interval_s).
    """

    # What the provider is called in its logs: "Bikes map".
    label: str
    # Its ID, and the subscription source it reads: what it says it is over MQTT.
    provider: str
    source: str

    def __init__(
        self,
        store: redis.Redis,
        clock: Callable[[], float] = time.time,
        *,
        client: InternalClient | None = None,
    ) -> None:
        """`clock` gives the time in epoch seconds (a parameter for the tests).

        `client` calls the broker's internal API; unset, it's made from the environment (InternalClient.from_env),
        which needn't have its token for a provider that doesn't call it.
        """
        self.store = store
        self.clock = clock
        self.client = client if client is not None else InternalClient.from_env()
        self.publisher = connect_mqtt()
        # Its calls to the API it's for, which it counts itself.
        self.calls = provider_state.CallCounter(clock)
        # How many it has to fetch for, which run_cycle sets once it knows. None until then in each cycle.
        self.subscriptions: int | None = None
        self._stopping = threading.Event()
        self._pubsub: redis.client.PubSub | None = None
        # Set while Redis is unreachable: when to try subscribing again.
        self._resubscribe_at: float | None = None
        self.logger = logging.getLogger(f"broker.{self.label.lower()}_provider")

    @abstractmethod
    def run_cycle(self) -> int:
        """Fetch what is wanted and write it; return how many keys were written.

        Raises RedisError if Redis can't be written, ending the cycle; a failing device only loses its own keys.
        """

    @abstractmethod
    def interval_s(self) -> float:
        """Return how long the cycles are apart now, in seconds."""

    def stop(self) -> None:
        """Stop after the device being fetched (if any). Safe to call from a signal handler."""
        self._stopping.set()

    def run(self) -> None:
        """Run cycles until stop() is called."""
        self.logger.info("Starting the %s provider: every %ss", self.label.lower(), self.interval_s())
        try:
            while not self._stopping.is_set():
                self._try_cycle()
                self._wait_for_next_cycle()
        finally:
            self._close_pubsub()
        self.logger.info("Stopped the %s provider", self.label.lower())

    def _try_cycle(self) -> None:
        """Run a cycle, logging rather than raising if it fails (the next tick tries again)."""
        ran_at = self.clock()
        self.subscriptions = None
        try:
            self.run_cycle()
        except RedisError as e:
            # The error's type, not its text: a failed pipeline's text quotes its keys and values.
            self.logger.warning("%s: couldn't reach Redis (%s); trying again next tick", self.label, type(e).__name__)
        except Exception:
            # The internal API or a service it calls, say.
            self.logger.exception("%s: the cycle failed; trying again next tick", self.label)
        self._say_how_it_is(ran_at)

    def _say_how_it_is(self, ran_at: float) -> None:
        """Publish how the provider is after the cycle that began at `ran_at`. Never waits and never raises.

        Not after a cycle that couldn't learn what to fetch for: it did nothing, and what was said last stands.
        """
        if self.publisher is None or self.subscriptions is None:
            return
        try:
            ended = self.clock()
            interval_s = self.interval_s()
            state = provider_state.after_run(
                self.calls,
                provider=self.provider,
                source=self.source,
                subscriptions=self.subscriptions,
                ran_at=ran_at,
                ended=ended,
                interval_s=interval_s,
                next_run=next_tick(ended, interval_s),
            )
            provider_state.publish(self.publisher, state)
        except Exception as e:  # noqa: BLE001 -- the next cycle matters more
            self.logger.warning("%s: couldn't say how it is (%s)", self.label, type(e).__name__)

    def _wait_for_next_cycle(self) -> None:
        """Wait for the next tick, or a `v1:sub:changed` message or stop() if sooner."""
        due = next_tick(self.clock(), self.interval_s())
        while not self._stopping.is_set():
            remaining = due - self.clock()
            if remaining <= 0 or self._listen(min(remaining, LISTEN_S)):
                return

    def _listen(self, timeout: float) -> bool:
        """Wait up to `timeout` for a `v1:sub:changed` message; return whether one came.

        A message that came during a cycle is already waiting, so the next cycle starts at once.
        """
        if self._pubsub is None and self._resubscribe_at is not None and self.clock() < self._resubscribe_at:
            self._stopping.wait(timeout)
            return False
        try:
            if self._pubsub is None:
                pubsub = self.store.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(SUB_CHANGED)
                self._pubsub = pubsub
                if self._resubscribe_at is not None:
                    self.logger.info("%s: listening on %s again", self.label, SUB_CHANGED)
                    self._resubscribe_at = None
            message = self._pubsub.get_message(timeout=timeout)
        except RedisError as e:
            if self._resubscribe_at is None:
                self.logger.warning(
                    "%s: lost %s (%s); subscribing again every %ss",
                    self.label,
                    SUB_CHANGED,
                    type(e).__name__,
                    RESUBSCRIBE_S,
                )
            self._resubscribe_at = self.clock() + RESUBSCRIBE_S
            self._close_pubsub()
            self._stopping.wait(timeout)
            return False
        if message is None or message["type"] != "message":
            return False
        self.logger.debug("%s: subscriptions changed", self.label)
        return True

    def _close_pubsub(self) -> None:
        if self._pubsub is not None:
            with suppress(RedisError):
                self._pubsub.close()
            self._pubsub = None


def connect() -> redis.Redis:
    """Return a client for the store, from REDIS_URL and REDIS_PASSWORD."""
    return redis.Redis.from_url(
        os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
        password=os.environ.get("REDIS_PASSWORD") or None,
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=5,
    )


def connect_mqtt() -> Publisher | None:
    """Return a publisher to the Mosquitto at MQTT_HOST, or None without one or without MQTT_PASSWORD.

    It connects in the background, with the first message.
    """
    host, password = os.environ.get("MQTT_HOST"), os.environ.get("MQTT_PASSWORD")
    if not host:
        return None
    if not password:
        logging.getLogger(__name__).warning("No MQTT_PASSWORD: Mosquitto isn't told how the provider is")
        return None
    return Publisher(host, MQTT_PORT, username=MQTT_USERNAME, password=password)


def configure_logging() -> None:
    """Log JSON lines to stdout, as gunicorn does (gunicorn.conf.py), so Fluent Bit ships them the same way."""
    from broker.log_format import JsonFormatter  # noqa: PLC0415 -- it imports gunicorn, which only this needs here

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), handlers=[handler], force=True)


def serve(make_provider: Callable[[redis.Redis], ProviderLoop]) -> None:
    """Run the provider `make_provider` makes until SIGINT or SIGTERM, once logging is set up."""
    configure_logging()
    provider = make_provider(connect())
    # As a container's PID 1 nothing handles SIGTERM unless we do, and docker stop would have to kill us.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: provider.stop())
    provider.run()
