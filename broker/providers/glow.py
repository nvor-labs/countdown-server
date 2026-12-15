"""The glow-provider: every Glow device's energy readings, fetched from Glowmarkt and written to Redis.

    python -m broker.providers.glow

It runs on providers/loop.py's loop. The accounts, their passwords decrypted, come from the broker's internal API
(broker/routes/internal/glow.py), so the provider reads no database. Each device's readings go to
`v1:energy:<device id>`: Glowmarkt's own answers in a thin wrapper (countdown-api's StoredEnergy).

A cycle runs every INTERVAL_S; one started early by `v1:sub:changed` only fetches the accounts new or changed since the
last tick. A device that fails is logged and skipped (its key expires if it keeps failing). A cycle the internal API
can't answer (the broker restarting, say) is skipped whole: what's in Redis stays, and so do the Glowmarkt sign-ins.
"""

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis
from countdown_api import keys as store_keys

from broker.clients.glowmarkt import DAILY, HOURLY, MONTHLY, PERIODS, GlowmarktAccount, local_now, utc_offset_param
from broker.clients.glowmarkt import window_start as page_window_start
from broker.providers import loop
from broker.providers.internal_client import InternalApiError
from broker.providers.loop import ProviderLoop

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask import Flask

    from broker.providers.internal_client import InternalClient

# The name ProviderLoop gives the provider's own logger, so the module's lines and the loop's go under one name.
logger = logging.getLogger("broker.glow_provider")

# Glowmarkt has a new half-hour's reading at most every 30 minutes (DCC data often lags by hours): every 15 minutes
# keeps the open hour's bar within a quarter of an hour, at three readings requests per device.
INTERVAL_S = 15 * 60
# About a day (the store contract's): Glowmarkt failing for hours changes nothing on the screens, while after a day
# without a fetch the key is gone and the energy panel says it's not available. The renderers keep no copy, so this
# is the only expiry.
TTL_S = store_keys.ENERGY_TTL_S
# The renderer's default zone when its config has none (the countdown-api contract's).
DEFAULT_ZONE = "Europe/London"
# The internal API's list of the accounts to fetch with (broker/routes/internal/glow.py).
TARGETS_PATH = "/internal/providers/glow/targets"


def energy_key(device_id: str) -> str:
    """Return the key of a device's energy readings (the store contract's)."""
    return store_keys.energy(device_id)


@dataclass(frozen=True)
class Account:
    """A device's Glowmarkt account, decrypted, and the time zone its screen goes by."""

    device_id: str
    username: str
    password: str
    zone: str


def accounts(client: InternalClient) -> list[Account]:
    """Return the devices showing energy whose owner has a usable Glowmarkt account, from the broker's internal API.

    Raises InternalApiError if the broker can't answer, or answers with something that isn't a list of accounts.
    """
    answer = client.get_json(TARGETS_PATH)
    try:
        return [Account(t["device_id"], t["username"], t["password"], t["timezone"]) for t in answer["targets"]]
    except KeyError, TypeError:
        # Not the error's text, which could quote what was answered.
        msg = "Internal API: GET answered accounts of the wrong shape"
        raise InternalApiError(msg) from None


def stored_value(account: Account, glow: GlowmarktAccount, now: datetime) -> dict[str, Any]:
    """Fetch the device's three pages of readings, as of `now`, and return what's stored for it.

    Each page's window is the renderer's (GlowClient._page_config), in the screen's zone at today's offset, from the
    start of its first bucket to now, so the renderer can cut any page from it when it draws.
    """
    try:
        zone = ZoneInfo(account.zone)
    except ZoneInfoNotFoundError, ValueError:
        zone = ZoneInfo(DEFAULT_ZONE)
    local = local_now(zone, now)
    answers = {period: glow.readings(period, page_window_start(period, local), local) for period in PERIODS}
    return {
        "fetched_at": now.astimezone(UTC).isoformat(),
        "device_id": account.device_id,
        "offset": utc_offset_param(local),
        "resource_id": glow.electricity_resource_id(),
        "hourly": answers[HOURLY],
        "daily": answers[DAILY],
        "monthly": answers[MONTHLY],
    }


class GlowProvider(ProviderLoop):
    """Fetches every account's readings each cycle and writes them with a TTL."""

    label = "Glow"

    def __init__(  # noqa: PLR0913 -- the clocks and the Glowmarkt client are there for the tests
        self,
        app: Flask,
        store: redis.Redis,
        *,
        interval_s: int = INTERVAL_S,
        ttl_s: int = TTL_S,
        clock: Callable[[], float] = time.time,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_account: Callable[[str, str], GlowmarktAccount] = GlowmarktAccount,
        client: InternalClient | None = None,
    ) -> None:
        """See ProviderLoop; `now` dates the data, and `new_account` signs in to Glowmarkt."""
        super().__init__(app, store, clock, client=client)
        self._interval_s = interval_s
        self.ttl_s = ttl_s
        self.now = now
        self.new_account = new_account
        # Kept between cycles, so a token is reused until Glowmarkt refuses it. By device id.
        self._glow: dict[str, GlowmarktAccount] = {}
        # The accounts written since the last tick, which a nudge needn't fetch again.
        self._written: set[Account] = set()

    def interval_s(self) -> float:
        """Return how far apart the ticks are: INTERVAL_S unless the tests say otherwise."""
        return self._interval_s

    def run_cycle(self) -> int:
        """Fetch and write every account's readings, and return how many were written.

        A nudged cycle (a config was saved) only fetches accounts that are new or changed since the last tick.
        """
        if not self.nudged:
            self._written.clear()
        try:
            wanted = accounts(self.client)
        except InternalApiError as e:
            # Before the sign-ins and what's written are pruned below: a broker restarting forgets nothing. The keys
            # in Redis stay until their TTL. The error's text has only the method and status.
            logger.warning("Couldn't read the Glowmarkt accounts (%s); trying again next tick", e)
            return 0
        # Forget devices that are gone, and accounts whose credentials changed.
        self._glow = {a.device_id: self._glow[a.device_id] for a in wanted if self._is_current(a)}
        self._written &= set(wanted)

        values, written = self._fetch(wanted)
        if not values:
            return 0
        try:
            with self.store.pipeline(transaction=False) as pipe:
                for key, value in values.items():
                    pipe.set(key, value, ex=self.ttl_s)
                pipe.execute()
        except redis.RedisError:
            logger.warning("Couldn't write %d devices' energy to Redis; trying again next tick", len(values))
            return 0
        self._written.update(written)
        logger.info("Wrote the energy of %d of %d devices", len(values), len(wanted))
        return len(values)

    def _fetch(self, wanted: list[Account]) -> tuple[dict[str, str], list[Account]]:
        """Fetch the readings of the accounts this cycle wants; return them by key, and the accounts they're of.

        Stops at stop(). A nudged cycle skips the accounts written since the last tick.
        """
        values = {}
        written = []
        for account in wanted:
            if self._stopping.is_set():
                break
            if self.nudged and account in self._written:
                continue
            glow = self._glow.get(account.device_id)
            if glow is None:
                glow = self._glow[account.device_id] = self.new_account(account.username, account.password)
            try:
                values[energy_key(account.device_id)] = json.dumps(stored_value(account, glow, self.now()))
            except Exception:  # one device's failure, whatever it is, mustn't stop the others
                logger.warning("Couldn't fetch the energy readings of device %s", account.device_id, exc_info=True)
                continue
            written.append(account)
        return values, written

    def _is_current(self, account: Account) -> bool:
        glow = self._glow.get(account.device_id)
        return glow is not None and (glow.username, glow.password) == (account.username, account.password)


def main() -> None:
    """Run the glow-provider until SIGTERM or SIGINT."""
    loop.serve(GlowProvider)


if __name__ == "__main__":
    main()
