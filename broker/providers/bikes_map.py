"""The bikes map provider: the Bikes tab's map round each bike-share position, cut and kept on disk.

    python -m broker.providers.bikes_map

It runs on providers/loop.py's loop. Every INTERVAL_S, and at once when a config is saved (`v1:sub:changed`), it asks
the broker's internal API for the positions the paired touchscreens with bike share on are around (POSITIONS_PATH,
bike_share_members.members() there: what the broker writes to v1:sub:bikes) and, in BIKES_MAP_ROOT (the volume the
broker serves getBikesMap from):

- cuts the map of each position that has none yet, so a new position's map follows a few minutes after its save;
- cuts again each map older than RECUT_S, from Protomaps' newest build (services/bikes_map.py);
- deletes the maps of positions no touchscreen is around any more, and cuts left half-done.

The broker reads them from its database, not v1:sub:bikes: Redis keeps nothing on disk, and an empty set after a
restart would delete every map. For the same reason a cycle whose positions can't be had (the broker restarting, a
wrong token, an answer that isn't a list of them) ends before it deletes anything. A cut that fails keeps the map there
was (if any), and is tried again after RETRY_S rather than on every save. A position says where someone lives: the logs
only ever count them.

After each cycle it says how it is (services/provider_state.py). The API it's for is Protomaps: asking for the list of
builds is one call, and so is each cut, however many ranges of the build that reads.
"""

import math
import os
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import requests
from countdown_api import keys as store_keys

from broker.providers import loop
from broker.providers.internal_client import InternalApiError
from broker.providers.loop import ProviderLoop
from broker.services import bikes_map

if TYPE_CHECKING:
    from collections.abc import Callable

    import redis

    from broker.providers.internal_client import InternalClient

# Hourly: a cut that failed is tried again within one, and a month's re-cut is due within an hour of its day.
INTERVAL_S = 60 * 60
# Monthly: streets change slowly, and a cut is cheap.
RECUT_S = 30 * 24 * 60 * 60
# How long a position whose cut failed waits before another try, however many saves nudge the provider.
RETRY_S = 30 * 60
DEFAULT_ROOT = "/srv/bikes-map"
# The internal API's list of the positions (broker/routes/internal/bikes_map.py).
POSITIONS_PATH = "/internal/providers/bikes-map/positions"


class BikesMapProvider(ProviderLoop):
    """Keeps a map on disk for every bike-share position, and none for any other."""

    label = "Bikes map"
    provider = "bikes-map"
    source = store_keys.BIKES

    def __init__(  # noqa: PLR0913 -- the clock, the build list and the cut are there for the tests
        self,
        store: redis.Redis,
        *,
        root: Path | None = None,
        interval_s: int = INTERVAL_S,
        clock: Callable[[], float] = time.time,
        latest_build: Callable[[], str] | None = None,
        cut: Callable[[Path, str, str], None] = bikes_map.cut,
        cli_version: Callable[[], str] = bikes_map.cli_version,
        client: InternalClient | None = None,
    ) -> None:
        """`root` is where the maps are kept (BIKES_MAP_ROOT); the rest are parameters for the tests."""
        super().__init__(store, clock=clock, client=client)
        self.root = root or Path(os.environ.get("BIKES_MAP_ROOT", DEFAULT_ROOT))
        self._interval_s = interval_s
        self._latest_build = latest_build or partial(bikes_map.latest_build, self.calls.watch(requests.get))
        self._cut = cut
        self._cli_version = cli_version
        # When each position's last cut failed, by position: those within RETRY_S wait.
        self._failed: dict[str, float] = {}

    def run(self) -> None:
        """Say which pmtiles CLI cuts the maps (an error if there's none to run), then run the cycles."""
        self.check_cli()
        super().run()

    def check_cli(self) -> bool:
        """Log the pmtiles CLI's version, or an error if it can't be run (the image's check fails on one)."""
        try:
            version = self._cli_version()
        except bikes_map.CutError as error:
            self.logger.error("Bikes map: %s; no map can be cut", error)  # noqa: TRY400 -- no traceback: the error says what failed
            return False
        self.logger.info("Bikes map: cutting with %s", version)
        return True

    def interval_s(self) -> float:
        """Return how long the cycles are apart."""
        return self._interval_s

    def run_cycle(self) -> int:
        """Cut the maps that are missing or due, delete those no one is around; return how many were cut."""
        members = self._positions()
        if members is None:
            return 0
        wanted = {bikes_map.file_name(member): member for member in members}
        self.subscriptions = len(wanted)
        now = self.clock()
        try:
            removed = bikes_map.sweep(self.root, set(wanted), now)
            kept = bikes_map.maps(self.root)
        except OSError as error:
            # Its type only: its text would name a map's file.
            self.logger.warning("Bikes map: the maps' folder couldn't be read (%s)", type(error).__name__)
            return 0
        for gone in set(self._failed) - set(wanted.values()):
            del self._failed[gone]
        due = [
            member
            for name, member in sorted(wanted.items())
            if (name not in kept or now - kept[name] >= RECUT_S)
            and now - self._failed.get(member, -math.inf) >= RETRY_S
        ]
        cut = failed = 0
        if due:
            try:
                build = self._latest_build()
            except bikes_map.BuildsUnavailableError as error:
                self.logger.warning("Bikes map: no build to cut %d maps from: %s", len(due), error)
                return 0
            cut, failed = self._cut_all(due, build)
        if cut or failed or removed:
            self.logger.info(
                "Bikes map: cut %d, %d failed, removed %d; %d positions", cut, failed, removed, len(wanted)
            )
        return cut

    def _cut_all(self, due: list[str], build: str) -> tuple[int, int]:
        """Cut each of `due` from `build` until stop(); return how many were cut and how many failed."""
        cut = failed = 0
        for member in due:
            if self._stopping.is_set():
                break
            try:
                self._cut(self.root, member, build)
            except bikes_map.CutError as error:
                failed += 1
                self._failed[member] = self.clock()
                if error.outcome is not None:
                    self.calls.count(error.outcome)
                self.logger.warning("Bikes map: a map couldn't be cut: %s", error)
            else:
                cut += 1
                self.calls.count("worked")
                self._failed.pop(member, None)
        return cut, failed

    def _positions(self) -> list[str] | None:
        """Return the positions from the internal API, or None (and say why) if there's no list of them to trust.

        None keeps every map: only a list the broker gave may delete one.
        """
        try:
            body = self.client.get_json(POSITIONS_PATH)
        except InternalApiError as error:
            # Its text has only the method and the status.
            self.logger.warning("Bikes map: no positions (%s); keeping every map", error)
            return None
        positions = body.get("positions")
        if not isinstance(positions, list) or not all(isinstance(member, str) for member in positions):
            # Not the answer: it may be a position.
            self.logger.warning("Bikes map: the positions weren't a list of them; keeping every map")
            return None
        return positions


def main() -> None:
    """Run the provider until SIGINT or SIGTERM."""
    loop.serve(BikesMapProvider)


if __name__ == "__main__":
    main()
