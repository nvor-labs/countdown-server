"""The Bikes tab's map: a PMTiles archive of the streets round each bike-share position, kept on disk by that position.

Each is cut from Protomaps' daily planet build (https://build.protomaps.com/<YYYYMMDD>.pmtiles, the list of them at
BUILDS_URL) with the `pmtiles` CLI (protomaps/go-pmtiles, pinned in the Dockerfile): about HALF_SIDE_M each way round
the position, zoom MIN_ZOOM up to the build's own maximum (15 in the v4 builds; the kiosk overzooms past it). The bike
maps provider (providers/bikes_map.py) cuts them; the broker only reads them (getBikesMap, routes/devices.py).

A map's file is named by the SHA-256 of the position as bike_share.member() rounds it, the key v1:sub:bikes and
getBikes use, so a position never shows in a file's name, a path in an error or a listing of the volume. A cut is
written to a dot-name beside its place and renamed over it, so a reader never sees half of one: a reader that opened the
old one keeps reading the old one. A position says where someone lives: nothing here logs one, nor its file's name
(a 4-decimal position's hash can be found by trying every position in a city).
"""

import hashlib
import math
import os
import re
import secrets
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import requests

from broker.services.provider_state import outcome_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from broker.services.provider_state import Outcome

# Protomaps' daily planet builds: the list of them, and where each is.
BUILDS_URL = "https://build-metadata.protomaps.dev/builds.json"
BUILD_URL = "https://build.protomaps.com/{key}"
# A daily build's key, `20261211.pmtiles`; any other in the list isn't one.
BUILD_KEY = re.compile(r"^\d{8}\.pmtiles$")
# The basemap schema getBikesMap promises (BikesMap: Protomaps' basemap, version 4): a build's `version` is 4.x.y.
SCHEMA_MAJOR = "4"
BUILDS_TIMEOUT = (5, 15)

# How far the map reaches each way from the position, and what a degree of latitude is.
HALF_SIDE_M = 1500
METRES_PER_DEGREE = 111_320
# Web Mercator's limit: no tile reaches past it.
MAX_LATITUDE = 85.0511
# The lowest zoom cut; the highest is the build's own (`pmtiles extract` takes the source's maximum unless told).
MIN_ZOOM = 12

CLI = "pmtiles"
# A cut is a few MB read in ranges from the build: seconds. This is what is absurd, not what is expected.
CUT_TIMEOUT_S = 600
# The first bytes of a PMTiles archive of spec version 3, which BikesMap is.
MAGIC = b"PMTiles\x03"
# What the CLI says when the build's server answers with an error: `HTTP error: 503`, or `HTTP error indicates file has
# changed: 412`.
CLI_HTTP_ERROR = re.compile(rb"HTTP error[^:\n]*: (\d{3})\b")
SUFFIX = ".pmtiles"
MEDIA_TYPE = "application/vnd.pmtiles"


class BuildsUnavailableError(Exception):
    """Protomaps' list of builds couldn't be read, or has no build of the schema wanted; `str()` says why."""


class CutError(Exception):
    """A map couldn't be cut; `str()` says why, never where.

    `outcome` is how its call to the build's server ended, or None if it made none.
    """

    def __init__(self, message: str, outcome: Outcome | None = None) -> None:
        """See the class."""
        super().__init__(message)
        self.outcome = outcome


def file_name(member: str) -> str:
    """Return the name of the map for a position as bike_share.member() gives it: its SHA-256, and `.pmtiles`."""
    return hashlib.sha256(member.encode()).hexdigest() + SUFFIX


def path(root: Path, member: str) -> Path:
    """Return where the map for a position (bike_share.member()) is kept under `root`."""
    return root / file_name(member)


def bbox(member: str) -> tuple[float, float, float, float]:
    """Return the area to cut round a position (bike_share.member()): west, south, east, north, in degrees.

    HALF_SIDE_M each way: a degree of latitude is METRES_PER_DEGREE everywhere, one of longitude that times the
    cosine of the latitude. Clamped to Web Mercator's latitudes and to the antimeridian. CutError if it isn't a
    position.
    """
    try:
        latitude, longitude = (float(part) for part in member.split(","))
    except ValueError:
        msg = "not a position"
        raise CutError(msg) from None
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        msg = "not a position"
        raise CutError(msg)
    latitude = max(-MAX_LATITUDE, min(MAX_LATITUDE, latitude))
    half_lat = HALF_SIDE_M / METRES_PER_DEGREE
    half_lon = half_lat / math.cos(math.radians(latitude))
    return (
        round(max(-180.0, longitude - half_lon), 6),
        round(max(-MAX_LATITUDE, latitude - half_lat), 6),
        round(min(180.0, longitude + half_lon), 6),
        round(min(MAX_LATITUDE, latitude + half_lat), 6),
    )


def latest_build(get: Callable[..., requests.Response] = requests.get) -> str:
    """Return the address of Protomaps' newest daily planet build of the basemap schema SCHEMA_MAJOR.

    Raises BuildsUnavailableError when the list can't be read or has none.
    """
    try:
        response = get(BUILDS_URL, timeout=BUILDS_TIMEOUT)
        response.raise_for_status()
        builds = response.json()
    except (requests.RequestException, ValueError) as error:
        msg = f"the list of builds couldn't be read ({type(error).__name__})"
        raise BuildsUnavailableError(msg) from None
    keys = [
        build["key"]
        for build in (builds if isinstance(builds, list) else [])
        if isinstance(build, dict)
        and isinstance(build.get("key"), str)
        and BUILD_KEY.fullmatch(build["key"])
        and str(build.get("version", "")).split(".")[0] == SCHEMA_MAJOR
    ]
    if not keys:
        msg = f"the list of builds has no daily build of schema version {SCHEMA_MAJOR}"
        raise BuildsUnavailableError(msg)
    # YYYYMMDD sorts by date.
    return BUILD_URL.format(key=max(keys))


def cut(root: Path, member: str, build: str, run: Callable[..., object] = subprocess.run) -> None:
    """Cut the map round a position (bike_share.member()) from the build at `build`, and put it in its place.

    The CLI writes a dot-name beside the map's place, which is renamed over it once it is a whole PMTiles archive; a
    cut that fails leaves the map that was there. Raises CutError, whose text never says where.
    """
    root.mkdir(parents=True, exist_ok=True)
    final = path(root, member)
    staging = root / f".{secrets.token_hex(8)}{SUFFIX}"
    west, south, east, north = bbox(member)
    command = [
        CLI,
        "extract",
        build,
        str(staging),
        f"--bbox={west},{south},{east},{north}",
        f"--minzoom={MIN_ZOOM}",
    ]
    # No --quiet: it would keep back the status the build's server answered with (_outcome_in).
    outcome: Outcome | None = None
    try:
        # Its arguments are the build's address and the area: never logged, as the area is where the position is.
        run(command, check=True, timeout=CUT_TIMEOUT_S, capture_output=True)
        outcome = "worked"
        with staging.open("rb") as archive:
            if archive.read(len(MAGIC)) != MAGIC:
                msg = "the CLI didn't write a PMTiles archive of spec version 3"
                raise CutError(msg, outcome)
        staging.replace(final)
    except subprocess.CalledProcessError as error:
        # Not its text, its command or its output: they hold the area.
        msg = f"the CLI exited with {error.returncode}"
        raise CutError(msg, _outcome_in(error.stdout)) from None
    except subprocess.TimeoutExpired:
        msg = f"the CLI took longer than {CUT_TIMEOUT_S}s"
        raise CutError(msg, "no_answer") from None
    except OSError as error:
        msg = f"the map couldn't be written ({type(error).__name__})"
        raise CutError(msg, outcome) from None
    finally:
        staging.unlink(missing_ok=True)


def _outcome_in(said: bytes | None) -> Outcome:
    """Return how the call of a cut that failed ended, from what the CLI said (it logs to stdout).

    Without a status in it there was no answer: it couldn't connect, or was cut off.
    """
    status = CLI_HTTP_ERROR.search(said or b"")
    return outcome_of(int(status[1])) if status else "no_answer"


def cli_version(run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> str:
    """Return what the pmtiles CLI says its version is; CutError if it can't be run."""
    try:
        result = run([CLI, "version"], check=True, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        msg = f"the pmtiles CLI can't be run ({type(error).__name__})"
        raise CutError(msg) from None
    lines = result.stdout.strip().splitlines()
    return lines[0] if lines else CLI


def maps(root: Path) -> dict[str, float]:
    """Return the maps kept under `root`, by file name, with when each was cut (its mtime, epoch seconds)."""
    if not root.is_dir():
        return {}
    with os.scandir(root) as entries:
        return {
            entry.name: entry.stat().st_mtime
            for entry in entries
            if entry.name.endswith(SUFFIX) and not entry.name.startswith(".") and entry.is_file()
        }


def sweep(root: Path, wanted: set[str], now: float) -> int:
    """Delete the maps whose file names aren't in `wanted`, and cuts left half-done; return how many maps went.

    A dot-name is a cut under way or one whose process died: those older than CUT_TIMEOUT_S are the latter.
    """
    if not root.is_dir():
        return 0
    removed = 0
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.name.startswith("."):
                if now - entry.stat().st_mtime > CUT_TIMEOUT_S:
                    Path(entry.path).unlink(missing_ok=True)
            elif entry.name.endswith(SUFFIX) and entry.name not in wanted:
                Path(entry.path).unlink(missing_ok=True)
                removed += 1
    return removed
