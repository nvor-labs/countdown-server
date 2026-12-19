"""A touchscreen's NRK podcasts: NRK's answers read into the contract's shapes, and the stored list a device reads.

Countdown's NRK provider writes each touchscreen's list to `v1:podcasts:<device id>` (StoredPodcasts),
which getPodcasts and getFeed's `podcasts` event answer from the store alone (stored()); getPodcastPlayback reads NRK
as it's asked (playback()), and the settings site's picker searches NRK (search_results()). Here is what makes the
contract's shapes of NRK's: search results, an episode's manifest and the owner's progress on it, and positions, which
NRK gives as ISO 8601 durations (PT57M7S), or as "finished".
"""

import json
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

from countdown_api import keys as store_keys
from countdown_api.models import (
    PodcastPlayback,
    PodcastPlaybackReport,
    PodcastProgress,
    StoredPodcasts,
    TouchscreenConfig,
)
from pydantic import ValidationError

from broker.services import panels

if TYPE_CHECKING:
    from redis import Redis

logger = logging.getLogger(__name__)

EMPTY: dict[str, Any] = {"fetched_at": None, "shows": []}
# The contract's ids: a show's (NrkPodcastId) and an episode's.
PODCAST_ID = re.compile(r"^[a-z0-9_-]{1,80}$")
EPISODE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# The width of the pictures picked, in pixels.
IMAGE_WIDTH = 600
# radio.nrk.no's cadence for reporting the position, when NRK doesn't say: 5 s in, then every 30 s.
REPORT_FIRST_AFTER_S = 5
REPORT_EVERY_S = 30
FINISHED = frozenset({"finished", "completed", "done"})
_DURATION = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:[.,]\d+)?)S)?)?$"
)


def stored(store: Redis, device_id: str) -> dict[str, Any]:
    """Return the device's StoredPodcasts as stored: EMPTY with none, or while its podcasts are off.

    Raises panels.NotPairedError for a device with no config in the store, and RedisError.
    """
    config = panels.config(store, device_id)
    if not isinstance(config, TouchscreenConfig) or (config.podcasts is not None and not config.podcasts.enabled):
        return EMPTY
    name = store_keys.podcasts(device_id)
    value = store.get(name)
    if value is None:
        return EMPTY
    try:
        StoredPodcasts.model_validate_json(value)
    except ValidationError as error:
        logger.warning("%s isn't the contract's StoredPodcasts (%d errors)", name, error.error_count())
        return EMPTY
    return json.loads(value)


def duration_s(value: object) -> int | None:
    """Return an ISO 8601 duration (PT57M7S) as whole seconds, or a number of seconds as one; None for neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return max(0, int(value))
    if not isinstance(value, str):
        return None
    match = _DURATION.match(value.strip().upper())
    if match is None or value.strip().upper() in {"P", "PT"}:
        return None
    parts = {name: float((part or "0").replace(",", ".")) for name, part in match.groupdict().items()}
    return int(parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"])


def iso_duration(seconds: int) -> str:
    """Return whole seconds as the ISO 8601 duration NRK takes a position in (PT57M7S, PT0S)."""
    hours, rest = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(rest, 60)
    text = "".join(f"{n}{unit}" for n, unit in ((hours, "H"), (minutes, "M")) if n)
    return f"PT{text}{secs}S" if secs or not text else f"PT{text}"


def image_url(images: object) -> str | None:
    """Return the picture about IMAGE_WIDTH wide of NRK's list of sizes ({url or uri, width}); None without one."""
    sizes = []
    for image in images if isinstance(images, list) else []:
        if not isinstance(image, dict):
            continue
        url = image.get("url") or image.get("uri")
        width = image.get("width")
        if isinstance(url, str) and url.startswith("https://") and isinstance(width, int):
            sizes.append((width, url))
    if not sizes:
        return None
    # The narrowest that's wide enough, or else the widest.
    wide_enough = [size for size in sizes if size[0] >= IMAGE_WIDTH]
    return min(wide_enough)[1] if wide_enough else max(sizes)[1]


def progress_of(value: object) -> PodcastProgress | None:
    """Return the progress NRK's answer says, or None for not started (or one this can't read).

    "finished" (as the value, or as its `progress`, `status` or `state`, or `finished: true`) is finished, at 0;
    otherwise a position, as an ISO 8601 duration, at the value itself or under `position`, `time`, `inProgress` or
    `progress`.
    """
    if isinstance(value, str):
        if value.strip().lower() in FINISHED:
            return PodcastProgress(position_s=0, finished=True)
        seconds = duration_s(value) if value.strip().upper().startswith("P") else None
        return PodcastProgress(position_s=seconds, finished=False) if seconds is not None else None
    if not isinstance(value, dict):
        return None
    if value.get("finished") is True or any(
        isinstance(value.get(key), str) and value[key].strip().lower() in FINISHED
        for key in ("progress", "status", "state")
    ):
        return PodcastProgress(position_s=0, finished=True)
    for key in ("position", "time", "inProgress", "progress", "playbackPosition"):
        if key in value and (found := progress_of(value[key])) is not None:
            return found
    return None


def _dict(value: object) -> dict[str, Any]:
    """Return `value` if it's an object of NRK's, else an empty one."""
    return value if isinstance(value, dict) else {}


def search_results(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the podcasts NRK's search found, best first, each its id, title and picture."""
    results = _dict(answer.get("results"))
    series = _dict(results.get("series"))
    found = []
    for item in series.get("results") or []:
        if not isinstance(item, dict) or item.get("type") != "podcast":
            continue
        podcast_id, title = item.get("seriesId"), item.get("title")
        if isinstance(podcast_id, str) and PODCAST_ID.match(podcast_id) and isinstance(title, str):
            found.append(
                {"id": podcast_id, "title": title, "image_url": image_url(item.get("images_1_1") or item.get("images"))}
            )
    return found


def playback(manifest: dict[str, Any], progress: object) -> PodcastPlayback | None:
    """Return the PodcastPlayback of an episode's manifest and the owner's progress on it; None if it can't be played.

    The audio is the manifest's first asset of a format the contract has (MP3, or an HLS playlist), and the cadence
    the progress answer's `reportInterval` (`notBefore`, `interval`), or radio.nrk.no's when it has none.
    """
    if manifest.get("playability") != "playable":
        return None
    playable = _dict(manifest.get("playable"))
    formats: dict[str, Literal["mp3", "hls"]] = {"MP3": "mp3", "HLS": "hls"}
    asset = next(
        (
            asset
            for asset in playable.get("assets") or []
            if isinstance(asset, dict)
            and isinstance(asset.get("url"), str)
            and asset["url"].startswith("https://")
            and str(asset.get("format", "")).upper() in formats
        ),
        None,
    )
    if asset is None:
        return None
    interval = _dict(_dict(progress).get("reportInterval"))
    first_after = duration_s(interval.get("notBefore"))
    every = duration_s(interval.get("interval"))
    return PodcastPlayback(
        url=asset["url"],
        format=formats[str(asset["format"]).upper()],
        duration_s=duration_s(playable.get("duration")) or 0,
        progress=progress_of(progress) if progress is not None else None,
        report=PodcastPlaybackReport(
            first_after_s=REPORT_FIRST_AFTER_S if first_after is None else first_after,
            every_s=every or REPORT_EVERY_S,
        ),
    )
