"""How a provider this image runs is after a cycle, over MQTT, for Devi (nvor-labs/devi).

The message is the store contract's ProviderState, on `v1/providers/<provider>/state`. countdown's providers say the
same of themselves (nvor-labs/countdown, countdown_providers/state.py), so what each field means is the same there and
here. It says how the provider is and never what it fetches: no position or URL.

CallCounter counts the calls to the API the provider is for by how each ended, and says from them how that API is.
Calls to the broker's internal API aren't counted.
"""

from collections import Counter
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

import requests
from countdown_api.models import ApiCalls, ProviderState

if TYPE_CHECKING:
    from collections.abc import Callable

    from broker.clients.mqtt import Publisher

type Outcome = Literal["worked", "throttled", "refused", "server_error", "no_answer"]

# How long Mosquitto keeps a state: one of a provider that's gone doesn't stay for good.
EXPIRY_S = 7 * 24 * 60 * 60
# The longest wait taken from a Retry-After, so that no header is too long for a date.
MAX_WAIT_S = 7 * 24 * 60 * 60


def topic(provider: str) -> str:
    """Return the topic a provider's state is on."""
    return f"v1/providers/{provider}/state"


def publish(publisher: Publisher, state: ProviderState) -> None:
    """Make `state` its provider's latest. Never waits for Mosquitto."""
    publisher.publish(topic(state.provider), state.model_dump_json().encode(), expiry_s=EXPIRY_S)


def outcome_of(status: int) -> Outcome:
    """Return how a call that was answered with `status` ended. A 404 worked: it says there is no such thing."""
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return "throttled"
    if status < HTTPStatus.BAD_REQUEST or status == HTTPStatus.NOT_FOUND:
        return "worked"
    return "refused" if status < HTTPStatus.INTERNAL_SERVER_ERROR else "server_error"


class CallCounter:
    """A provider's calls to its API since it started, and until when it leaves the API alone."""

    def __init__(self, clock: Callable[[], float]) -> None:
        """Count from now, by `clock` (epoch seconds, as every time here)."""
        self._clock = clock
        self._since = clock()
        self._ended: Counter[Outcome] = Counter()
        self._ended_in_run: Counter[Outcome] = Counter()
        # Until when the API is left alone, if it asked for that and said until when.
        self._waiting_until: float | None = None
        # Whether the API asked for it in this run, and hasn't answered a call since.
        self._asked_to_wait = False
        # How the API was after the last run that made calls, but for any wait.
        self._api: Literal["ok", "failing"] = "ok"

    def watch(self, get: Callable[..., requests.Response]) -> Callable[..., requests.Response]:
        """Return `get` (requests.get, say) with each call counted. It returns or raises what it did."""

        def counted(*args: Any, **kwargs: Any) -> requests.Response:  # noqa: ANN401 -- whatever `get` takes
            try:
                response = get(*args, **kwargs)
            except requests.RequestException:
                self.count("no_answer")
                raise
            self.count(outcome_of(response.status_code), response.headers.get("Retry-After", ""))
            return response

        return counted

    def count(self, outcome: Outcome, retry_after: str = "") -> None:
        """Count a call that ended so. A throttled one starts a wait, and one that works ends it.

        `retry_after` is the answer's header, of which only seconds are read.
        """
        self._ended[outcome] += 1
        self._ended_in_run[outcome] += 1
        if outcome == "worked":
            self._waiting_until = None
            self._asked_to_wait = False
        elif outcome == "throttled":
            self._asked_to_wait = True
            # The length is checked as int() refuses a number of thousands of digits.
            seconds = int(retry_after[:10]) if retry_after.isascii() and retry_after.isdigit() else None
            self._waiting_until = None if seconds is None else self._clock() + min(seconds, MAX_WAIT_S)

    def end_run(self, ended: float, next_run: float) -> tuple[Literal["ok", "backing_off", "failing"], float | None]:
        """End a run at `ended`, with the next at `next_run`; return how the API is, and until when it's left alone.

        It's the first of these that fits: backing off while it's left alone (until the next run, if it didn't say for
        how long); as it was, if the run made no calls; failing if none of them worked; and otherwise ok.
        """
        in_run, self._ended_in_run = self._ended_in_run, Counter()
        if self._asked_to_wait and (self._waiting_until is None or self._waiting_until <= ended):
            self._waiting_until = next_run
        self._asked_to_wait = False
        if self._waiting_until is not None and self._waiting_until > ended:
            return "backing_off", self._waiting_until
        self._waiting_until = None
        if in_run:
            self._api = "ok" if in_run["worked"] else "failing"
        return self._api, None

    def counts(self) -> ApiCalls:
        """Return the calls since the start, as the contract has them."""
        ended = self._ended
        return ApiCalls(
            since=_utc(self._since),
            worked=ended["worked"],
            throttled=ended["throttled"],
            refused=ended["refused"],
            server_error=ended["server_error"],
            no_answer=ended["no_answer"],
        )


def after_run(  # noqa: PLR0913 -- what the provider is and what its run was, each by name
    calls: CallCounter,
    *,
    provider: str,
    source: str,
    subscriptions: int,
    ran_at: float,
    ended: float,
    interval_s: float,
    next_run: float,
) -> ProviderState:
    """Return how `provider` is after its run from `ran_at` to `ended`, with the next due at `next_run`."""
    api, waiting_until = calls.end_run(ended, next_run)
    return ProviderState(
        provider=provider,
        source=source,
        subscriptions=subscriptions,
        ran_at=_utc(ran_at),
        # Never less than 0, should the clock be put back during the run.
        took_s=max(round(ended - ran_at, 3), 0),
        interval_s=interval_s,
        api=api,
        waiting_until=None if waiting_until is None else _utc(waiting_until),
        calls=calls.counts(),
    )


def _utc(epoch_s: float) -> datetime:
    return datetime.fromtimestamp(epoch_s, UTC)
