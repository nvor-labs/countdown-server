"""What the devices report: forwarded to VictoriaMetrics (numbers) and VictoriaLogs (log lines), best-effort.

An e-paper screen reports with its poll (routes/frames.py) and a touchscreen kiosk with its health report
(routes/kiosk_health.py). Both go through here, so a device's lines carry the same fields wherever they came from:
`service` (which kind of device), `host` and `device_id` (which one), `level` and `_msg`, all set by the broker from
the device it authenticated, so a device can't claim to be another.

Forwarding never makes a device wait or fail: each POST runs on a small thread pool, and one that fails is logged and
dropped, as is one that finds MAX_PENDING already waiting.
"""

import json
import logging
import math
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

# Where the reports go: VictoriaLogs' JSON lines endpoint and VictoriaMetrics' InfluxDB line protocol endpoint, both on
# the host's loopback by default (for running the broker on the host); the compose file points the broker at the two
# services by name with VICTORIA_LOGS_URL and VICTORIA_METRICS_URL.
FORWARD_TIMEOUT = 2
LOGS_URL_DEFAULT = "http://127.0.0.1:9428/insert/jsonline?_stream_fields=service,host&_msg_field=_msg&_time_field=_time"
METRICS_URL_DEFAULT = "http://127.0.0.1:8428/write"

# Names a device's log entry may carry its text under, in order of preference.
MESSAGE_KEYS = ("_msg", "log", "message", "msg")
# Set by the broker from what it knows, so a device can't claim them.
RESERVED_KEYS = {"service", "host", "device_id", "level", *MESSAGE_KEYS}
LEVELS = {"warning": "warn", "critical": "fatal", "err": "error", "trace": "debug"}
KNOWN_LEVELS = {"debug", "info", "warn", "error", "fatal"}

# A device's metrics as the broker forwards them: at most so many lines a report, each at most so long. A screen
# reports a few lines a poll.
MAX_METRIC_LINES = 500
MAX_METRIC_LINE_LENGTH = 2048
DEVICE_ID_TAG = "device_id"
# How many forwards may wait for the pool at once; more are dropped, so a destination that's down can't pile up
# reports in memory.
MAX_PENDING = 100

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="forward")
_pending = threading.BoundedSemaphore(MAX_PENDING)
_ESCAPED = re.compile(r"\\(.)")
# What means something in a tag's value.
_SEPARATOR = re.compile(r"[\\,= ]")


def log_record(entry: dict, *, service: str, device_id: str, at: datetime) -> dict:
    """Return a device's log entry as a VictoriaLogs record, dated `at` and stamped with who sent it.

    The entry's own fields are kept, but for those the broker sets (RESERVED_KEYS) and VictoriaLogs' own (`_...`).
    Its text is the first of MESSAGE_KEYS it has, and its level one of VictoriaLogs' (info if it has none it knows).
    """
    message = next((entry[k] for k in MESSAGE_KEYS if entry.get(k) not in (None, "")), "")
    level = str(entry.get("level", "info")).lower()
    level = LEVELS.get(level, level)
    return {
        **{k: v for k, v in entry.items() if k not in RESERVED_KEYS and not k.startswith("_")},
        "_time": at.isoformat(timespec="milliseconds"),
        "_msg": str(message),
        "level": level if level in KNOWN_LEVELS else "info",
        "service": service,
        "host": device_id,
        "device_id": device_id,
    }


def metric_line(measurement: str, *, tags: dict[str, str], fields: dict[str, float]) -> str:
    """Return a line of InfluxDB line protocol: the broker's own measurement, tag and field names, and any values.

    A tag's value can be a device's own text: what would end it (a comma, an equals sign, a space, or a backslash before
    the separator that follows) is escaped, and a run of line breaks and other control characters, which can't be, is a
    space. So it adds no tag, field or line. A tag left empty is left out. A field that is a bool is a 0 or a 1, and
    one that is no number (a NaN or an infinity), for which VictoriaMetrics would drop the line, is left out.
    """
    series = [measurement, *(f"{key}={escaped}" for key, value in tags.items() if (escaped := _tag_value(value)))]
    # The integers with the protocol's `i`.
    values = [
        f"{key}={value!r}" if isinstance(value, float) else f"{key}={int(value)}i"
        for key, value in fields.items()
        if not isinstance(value, float) or math.isfinite(value)
    ]
    return f"{','.join(series)} {','.join(values)}"


def _tag_value(text: str) -> str:
    printable = "".join(char if char.isprintable() else " " for char in text)
    return _SEPARATOR.sub(r"\\\g<0>", " ".join(printable.split()))


def device_metrics(lines: str, device_id: str) -> str:
    """Return a device's InfluxDB line protocol with each line's device_id tag the device's own.

    Each line is parsed and rebuilt: its device_id tag (or the first, if it has several) set to `device_id`, or added
    after its other tags if it has none. Lines that aren't line protocol, or are over MAX_METRIC_LINE_LENGTH, are
    dropped, and only the first MAX_METRIC_LINES are kept.
    """
    rebuilt: list[str] = []
    for line in lines.splitlines():
        if len(rebuilt) == MAX_METRIC_LINES:
            break
        if len(line) <= MAX_METRIC_LINE_LENGTH and (tagged := _tagged_line(line.strip(), device_id)) is not None:
            rebuilt.append(tagged)
    return "\n".join(rebuilt)


def _tagged_line(line: str, device_id: str) -> str | None:
    """Return a line of line protocol with its device_id tag set to `device_id`, or None if it isn't one."""
    if not line or line.startswith("#"):
        return None
    # Quotes mean something only in field values, after the measurement and tags.
    series, *rest = _split(line, " ", first_only=True)
    after = _split(rest[0], " ", quoted=True) if rest else []
    if not after or len(after) > 2:  # noqa: PLR2004 -- the fields, and a timestamp
        return None
    fields, *timestamp = after
    measurement, *tags = _split(series, ",")
    fieldset = _split(fields, ",", quoted=True)
    if (
        not measurement
        or not all(_is_pair(tag) for tag in tags)
        or not fields
        or not all(_is_pair(field) for field in fieldset)
        or (timestamp and not timestamp[0].removeprefix("-").isdigit())
    ):
        return None
    own = f"{DEVICE_ID_TAG}={device_id}"
    kept = [own if _tag_key(tag) == DEVICE_ID_TAG else tag for tag in tags]
    kept = [tag for index, tag in enumerate(kept) if tag != own or own not in kept[:index]]
    if own not in kept:
        kept.append(own)
    return " ".join([",".join([measurement, *kept]), fields, *timestamp])


def _tag_key(tag: str) -> str:
    return _ESCAPED.sub(r"\1", _split(tag, "=")[0])


def _is_pair(text: str) -> bool:
    """Whether a tag or field is a key=value, each not empty."""
    pair = _split(text, "=", first_only=True, quoted=True)
    return len(pair) == 2 and all(pair)  # noqa: PLR2004 -- a key and a value


def _split(text: str, separator: str, *, quoted: bool = False, first_only: bool = False) -> list[str]:
    """Split `text` at each `separator` that isn't escaped (a backslash before it), or only at the first.

    With `quoted`, not in a quoted field value either, and none at all for a quote left open.
    """
    parts, current, in_quotes, escaped = [], [], False, False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif quoted and char == '"':
            in_quotes = not in_quotes
        elif char == separator and not in_quotes:
            parts.append("".join(current))
            if first_only:
                return [*parts, text[index + 1 :]]
            current = []
            continue
        current.append(char)
    if in_quotes:
        return []
    parts.append("".join(current))
    return parts


def forward_metrics(lines: str) -> None:
    """Send InfluxDB line protocol to VictoriaMetrics, in the background."""
    _forward(
        os.environ.get("VICTORIA_METRICS_URL", METRICS_URL_DEFAULT),
        data=lines.encode(),
        headers={"Content-Type": "text/plain"},
    )


def forward_logs(records: Iterable[dict[str, Any]]) -> None:
    """Send log records (log_record's) to VictoriaLogs as JSON lines, in the background.

    A record that isn't JSON (a NaN or an infinity in it) is dropped.
    """
    lines = []
    for record in records:
        try:
            lines.append(json.dumps(record, allow_nan=False))
        except ValueError:
            logger.warning("dropped a log record that isn't JSON")
    if lines:
        _forward(
            os.environ.get("VICTORIA_LOGS_URL", LOGS_URL_DEFAULT),
            data="\n".join(lines).encode(),
            headers={"Content-Type": "application/json"},
        )


def _forward(url: str, **request_kwargs: object) -> None:
    if not _pending.acquire(blocking=False):
        logger.warning("dropped a report for %s: %d are waiting to be forwarded", url, MAX_PENDING)
        return
    _executor.submit(_post, url, request_kwargs)


def _post(url: str, request_kwargs: dict[str, Any]) -> None:
    # Best-effort: a destination that's down or unhappy must never fail or slow a device's request.
    try:
        requests.post(url, timeout=FORWARD_TIMEOUT, **request_kwargs).raise_for_status()
    except requests.RequestException:
        logger.warning("could not forward to %s", url, exc_info=True)
    finally:
        _pending.release()
