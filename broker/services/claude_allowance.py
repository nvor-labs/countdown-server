"""How often touchscreens may ask Claude (routes/devices.py), as each answer costs the server's owner money.

Each touchscreen someone owns has an allowance of its own. All those nobody owns yet share one, as anyone can register
a device: a new touchscreen's setup asks before it has an owner, but only a few times.

State lives in memory, so it's per process and starts again on restart. That fits the single gunicorn worker the broker
runs with; several workers would each keep their own. What the key may spend at all is set in the Claude Console.
"""

import threading
import time
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

WINDOW_SECONDS = 24 * 60 * 60.0
# A setup takes about twenty answers, so this is several setups a day.
PER_TOUCHSCREEN = 200
FOR_ALL_UNOWNED = 100
# Whose allowance it is while nobody owns the touchscreen. No device id: those are hex.
UNOWNED = "unowned"


class ClaudeAllowance:
    """The times each touchscreen asked in the last day, and all unowned ones together."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Count by `clock`, in seconds."""
        self._clock = clock
        self._asked: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def take(self, device_id: str, *, owned: bool) -> int | None:
        """Count one request; or return the seconds until there is one to spare, having counted nothing."""
        who, limit = (device_id, PER_TOUCHSCREEN) if owned else (UNOWNED, FOR_ALL_UNOWNED)
        with self._lock:
            now = self._clock()
            for key, times in list(self._asked.items()):
                while times and times[0] <= now - WINDOW_SECONDS:
                    times.popleft()
                if not times:
                    del self._asked[key]
            times = self._asked.setdefault(who, deque())
            if len(times) >= limit:
                return max(1, round(times[0] + WINDOW_SECONDS - now))
            times.append(now)
            return None
