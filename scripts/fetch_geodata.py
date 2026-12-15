"""Download the place data the settings and setup pages use: weather places, US ZIP codes, New York's and LA's stops.

The files land in the given directory and are read by broker/services/geoip.py (the IP database and the
places), broker/services/us_zips.py (the ZIP codes), broker/clients/mta.py (the subway's stations) and
broker/clients/lametro.py (LA Metro's rail stations and bus stops). Run
when the image is built; standard library only, as it runs before the app's dependencies are installed.

    fetch_geodata.py versions            each file's version, as `dbip=...`, `places=...`, `zctas=...`,
                                         `zcta_shapes=...`, `mta=...` and `lametro=...` lines
    fetch_geodata.py dbip DIR [VERSION]  the DB-IP database (VERSION, from `versions`, names its month)
    fetch_geodata.py places DIR          the GeoNames places
    fetch_geodata.py zctas DIR           the US Census ZIP Code Tabulation Areas' centres, counties and land
    fetch_geodata.py zcta_shapes DIR     the ZIP Code Tabulation Areas' boundaries
    fetch_geodata.py mta DIR             MTA New York City Transit's subway stations and lines
    fetch_geodata.py lametro DIR         LA Metro's rail stations and bus stops, and their lines

A version is the month and ETag of the file on the server, read with a HEAD request. The release and
test builds pass them in as build args, so the image's build cache keeps each file until it changes on
the server: DB-IP's about once a month, GeoNames' daily.

- dbip-city-lite.mmdb: DB-IP's IP to City Lite database, published monthly (https://db-ip.com, CC BY 4.0).
- places.tsv: GeoNames' towns and cities of over 15,000 people, as name, latitude, longitude and
  population (https://www.geonames.org, CC BY 4.0).
- zctas.tsv: each US ZIP Code Tabulation Area (a ZIP code's area, roughly) as its ZIP code, the latitude and
  longitude of its centre (the Census Gazetteer's internal point), the county most of its land is in
  (the Census's ZCTA to county relationship file) and its land area in square metres (the Gazetteer's ALAND),
  for the ZIP codes near a position (public domain).
- zcta_shapes.bin and zcta_shapes.tsv: each ZCTA's boundary, from the Census's 1:500,000 cartographic boundary
  file, for the ZIP code a position lies in (public domain). The .bin holds each ZCTA's rings one after
  another (encode_shape); the .tsv indexes it, a ZCTA a line: its ZIP code, its bounding box (south, west,
  north, east, in degrees) and where in the .bin its rings are (offset and length in bytes). About 20 MB,
  from a 66 MB download.
- mta_stations.tsv and mta_routes.tsv: the subway's stations from MTA's static GTFS, each as its parent
  stop id, name, latitude, longitude and the route ids of the trips stopping there; and each route as its
  id, short name, colour and text colour (https://new.mta.info/developers).
- lametro_rail.tsv and lametro_bus.tsv: LA Metro's rail stations and bus stops from its static GTFS
  (https://developer.metro.net; Metro is to be credited as the source). A rail station (a GTFS parent station)
  is its stop id, name, latitude, longitude and its lines' letters ("A,E"); a bus stop (one side of a street)
  its stop id, name, latitude, longitude, its lines' names ("2,4,754") and the way its buses leave it (N, E, S
  or W; empty if they go every way), which tells apart two stops of one name. About 650 kB, from 24 MB of
  downloads.
"""

import csv
import gzip
import io
import itertools
import math
import re
import shutil
import struct
import sys
import urllib.error
import urllib.request
import zipfile
import zlib

# Imported for real, not under TYPE_CHECKING: the release workflow runs `versions` on the runner's own Python (3.12),
# which evaluates annotations when it defines a function.
from collections.abc import Iterator  # noqa: TC003 -- see above
from datetime import UTC, datetime
from http import HTTPStatus
from http.client import HTTPResponse  # noqa: TC003 -- see above
from pathlib import Path

DBIP_URL = "https://download.db-ip.com/free/dbip-city-lite-{month}.mmdb.gz"
GEONAMES_URL = "https://download.geonames.org/export/dump/cities15000.zip"
ZCTA_GAZETTEER_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_zcta_national.zip"
)
ZCTA_COUNTIES_URL = "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt"
# ZCTAs are drawn once a decade, so this is the only cartographic boundary file for them until the 2030 census's.
ZCTA_SHAPES_URL = "https://www2.census.gov/geo/tiger/GENZ2020/shp/cb_2020_us_zcta520_500k.zip"
# A boundary's points are kept to 1e-5 degrees, about a metre: finer than a phone's fix, and in small whole numbers.
SHAPE_SCALE = 100_000
# A shapefile record's type for a polygon, and a varint byte's flag that another byte follows.
POLYGON = 5
VARINT_MORE = 0x80
# Where web.mta.info/developers/data/nyct/subway/google_transit.zip redirects, over HTTPS.
MTA_GTFS_URL = "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip"
LAMETRO_RAIL_URL = "https://gitlab.com/LACMTA/gtfs_rail/raw/master/gtfs_rail.zip"
LAMETRO_BUS_URL = "https://gitlab.com/LACMTA/gtfs_bus/raw/master/gtfs_bus.zip"
# LA Metro's rail lines by GTFS route id: their routes have no short name, only "Metro A Line".
LAMETRO_RAIL_LETTERS = {"801": "A", "802": "B", "803": "C", "804": "E", "805": "D", "807": "K"}
# A bus stop's buses go one way if the mean of their directions is at least this long (1 if they all go one way).
LAMETRO_ONE_WAY = 0.5

# Parts of a bigger place (PPLX, e.g. a London neighbourhood), and places that are historical,
# abandoned or destroyed: none of them is what someone would call where they live.
SKIPPED_FEATURE_CODES = {"PPLX", "PPLH", "PPLQ", "PPLW", "PPLCH"}


# DB-IP answers 403 to urllib's default "Python-urllib" agent.
USER_AGENT = "countdown-server-build (+https://github.com/nvor-labs/countdown-server)"


def _open(url: str, method: str = "GET") -> HTTPResponse:
    if not url.startswith("https://"):
        msg = f"Refusing to fetch a non-HTTPS URL: {url}"
        raise ValueError(msg)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method=method)  # noqa: S310 -- scheme checked above
    return urllib.request.urlopen(request, timeout=120)  # noqa: S310 -- scheme checked above


def _etag(url: str) -> str | None:
    """Return the file's ETag (Last-Modified if it has none), cut down to a safe build arg; None if it isn't there."""
    try:
        with _open(url, method="HEAD") as response:
            tag = response.headers.get("ETag") or response.headers.get("Last-Modified") or ""
    except urllib.error.HTTPError as e:
        if e.code != HTTPStatus.NOT_FOUND:
            raise
        return None
    return re.sub(r"[^A-Za-z0-9.-]+", "-", tag).strip("-") or "unknown"


def _months(now: datetime) -> list[str]:
    """Return this month and last: a new month's file can take a day or two to appear."""
    last = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    return [f"{now.year}-{now.month:02d}", f"{last[0]}-{last[1]:02d}"]


def dbip_version(now: datetime | None = None) -> str:
    """Return the newest DB-IP City Lite file's month and ETag, as `month/etag`."""
    for month in _months(now or datetime.now(UTC)):
        tag = _etag(DBIP_URL.format(month=month))
        if tag is not None:
            return f"{month}/{tag}"
    msg = "No DB-IP City Lite file for this month or last"
    raise SystemExit(msg)


def places_version() -> str:
    """Return the GeoNames cities file's ETag."""
    return _etag(GEONAMES_URL) or "unknown"


def zctas_version() -> str:
    """Return the ZIP code files' ETags, the gazetteer's then the counties'."""
    return f"{_etag(ZCTA_GAZETTEER_URL) or 'unknown'}.{_etag(ZCTA_COUNTIES_URL) or 'unknown'}"


def zcta_shapes_version() -> str:
    """Return the ZIP codes' boundary file's ETag."""
    return _etag(ZCTA_SHAPES_URL) or "unknown"


def mta_version() -> str:
    """Return the subway's static GTFS's ETag."""
    return _etag(MTA_GTFS_URL) or "unknown"


def lametro_version() -> str:
    """Return LA Metro's static GTFS's ETags, the rail's then the bus's."""
    return f"{_etag(LAMETRO_RAIL_URL) or 'unknown'}.{_etag(LAMETRO_BUS_URL) or 'unknown'}"


def fetch_dbip(out: Path, now: datetime | None = None, version: str = "") -> None:
    """Download the DB-IP City Lite database into `out`: the month `version` names, else the newest."""
    months = [version.split("/", maxsplit=1)[0]] if version else _months(now or datetime.now(UTC))
    for month in months:
        try:
            with (
                _open(DBIP_URL.format(month=month)) as response,
                gzip.open(response) as mmdb,
                (out / "dbip-city-lite.mmdb").open("wb") as f,
            ):
                shutil.copyfileobj(mmdb, f)
        except urllib.error.HTTPError as e:
            if e.code != HTTPStatus.NOT_FOUND:
                raise
        else:
            print(f"DB-IP City Lite {month}")
            return
    msg = "No DB-IP City Lite file for this month or last"
    raise SystemExit(msg)


def places_from_geonames(cities: Iterator[str]) -> Iterator[tuple[str, str, str, str]]:
    """Yield (name, latitude, longitude, population) for each place in a GeoNames cities file worth naming."""
    for line in cities:
        fields = line.rstrip("\n").split("\t")
        if fields[7] in SKIPPED_FEATURE_CODES:
            continue
        yield fields[1], fields[4], fields[5], fields[14]


def fetch_places(out: Path) -> None:
    """Download GeoNames' cities and write the ones worth naming to `out`/places.tsv."""
    with _open(GEONAMES_URL) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    with archive.open("cities15000.txt") as raw, (out / "places.tsv").open("w", encoding="utf-8") as f:
        count = 0
        for place in places_from_geonames(io.TextIOWrapper(raw, encoding="utf-8")):
            f.write("\t".join(place) + "\n")
            count += 1
    print(f"GeoNames: {count} places")


def zctas_from_gazetteer(gazetteer: Iterator[str]) -> Iterator[tuple[str, str, str, str]]:
    """Yield (ZIP code, latitude, longitude, land in m²) for each ZCTA in the Census Gazetteer's file (|-separated)."""
    rows = csv.DictReader(gazetteer, delimiter="|")
    for row in rows:
        fields = {key.strip(): (value or "").strip() for key, value in row.items() if key}
        if fields.get("GEOID") and fields.get("INTPTLAT") and fields.get("INTPTLONG"):
            yield fields["GEOID"], fields["INTPTLAT"], fields["INTPTLONG"], fields.get("ALAND") or "0"


def counties_of_zctas(relationships: Iterator[str]) -> dict[str, str]:
    """Return each ZCTA's county, the one most of its land is in, from the Census's ZCTA to county file."""
    best: dict[str, tuple[int, str]] = {}
    for row in csv.DictReader(relationships, delimiter="|"):
        fields = {key.strip(): (value or "").strip() for key, value in row.items() if key}
        zcta, county = fields.get("GEOID_ZCTA5_20"), fields.get("NAMELSAD_COUNTY_20")
        if not zcta or not county:
            continue
        land = int(fields.get("AREALAND_PART") or 0)
        if zcta not in best or land > best[zcta][0]:
            best[zcta] = (land, county)
    return {zcta: county for zcta, (_, county) in best.items()}


def fetch_zctas(out: Path) -> None:
    """Download the Census's ZCTAs and their counties, and write each to `out`/zctas.tsv."""
    with _open(ZCTA_GAZETTEER_URL) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    name = next(member for member in archive.namelist() if member.endswith(".txt"))
    with archive.open(name) as raw:
        centres = list(zctas_from_gazetteer(io.TextIOWrapper(raw, encoding="utf-8-sig")))
    with _open(ZCTA_COUNTIES_URL) as response:
        counties = counties_of_zctas(io.TextIOWrapper(response, encoding="utf-8-sig"))
    with (out / "zctas.tsv").open("w", encoding="utf-8") as f:
        for zcta, latitude, longitude, land in centres:
            f.write("\t".join((zcta, latitude, longitude, counties.get(zcta, ""), land)) + "\n")
    print(f"Census: {len(centres)} ZCTAs")


def _dbf_column(dbf: bytes, column: str) -> list[str]:
    """Return a column of a dBase file (a shapefile's attributes): its value in each record, in the records' order."""
    count, header_length, record_length = struct.unpack("<IHH", dbf[4:12])
    start, width = 1, 0  # each record begins with its deletion flag
    for offset in range(32, header_length - 1, 32):
        name, width = dbf[offset : offset + 11].split(b"\0")[0].decode("ascii"), dbf[offset + 16]
        if name == column:
            break
        start += width
    else:
        msg = f"No {column} column in the shapefile's attributes"
        raise ValueError(msg)
    return [
        dbf[at + start : at + start + width].decode("ascii").strip()
        for at in range(header_length, header_length + count * record_length, record_length)
    ]


def zcta_shapes_from_shapefile(shp: bytes, dbf: bytes) -> Iterator[tuple[str, list[list[tuple[float, float]]]]]:
    """Yield (ZIP code, rings) for each ZCTA in the Census's boundary shapefile, a ring its (longitude, latitude)s.

    Outer rings and holes alike: a point is inside the ZCTA if it is inside an odd number of its rings.
    """
    position = 100  # past the file's header
    for zip_code in _dbf_column(dbf, "ZCTA5CE20"):
        (length,) = struct.unpack(">I", shp[position + 4 : position + 8])
        record = shp[position + 8 : position + 8 + length * 2]
        position += 8 + length * 2
        if struct.unpack("<i", record[:4])[0] != POLYGON:  # a null shape: no boundary
            continue
        parts, points = struct.unpack("<ii", record[36:44])
        starts = [*struct.unpack(f"<{parts}i", record[44 : 44 + 4 * parts]), points]
        coordinates = struct.unpack(f"<{2 * points}d", record[44 + 4 * parts : 44 + 4 * parts + 16 * points])
        rings = [
            [(coordinates[2 * i], coordinates[2 * i + 1]) for i in range(start, end)]
            for start, end in itertools.pairwise(starts)
        ]
        yield zip_code, rings


def _varints(numbers: list[int]) -> bytes:
    """Return whole numbers as zigzag varints: a small one, positive or negative, takes a byte."""
    out = bytearray()
    for number in numbers:
        value = number * 2 if number >= 0 else -number * 2 - 1
        while value >= VARINT_MORE:
            out.append((value & (VARINT_MORE - 1)) | VARINT_MORE)
            value >>= 7
        out.append(value)
    return bytes(out)


def encode_shape(rings: list[list[tuple[float, float]]]) -> bytes:
    """Return a ZCTA's rings as zcta_shapes.bin keeps them (broker/services/us_zips.py reads them back).

    zlib-compressed zigzag varints: the number of rings, then for each its number of points and each point's
    longitude and latitude in SHAPE_SCALE units, as the difference from the ring's previous point (from 0 for the
    first).
    """
    numbers = [len(rings)]
    for ring in rings:
        numbers.append(len(ring))
        previous_x = previous_y = 0
        for longitude, latitude in ring:
            x, y = round(longitude * SHAPE_SCALE), round(latitude * SHAPE_SCALE)
            numbers.extend((x - previous_x, y - previous_y))
            previous_x, previous_y = x, y
    return zlib.compress(_varints(numbers), 9)


def write_zcta_shapes(out: Path, shapes: Iterator[tuple[str, list[list[tuple[float, float]]]]]) -> int:
    """Write ZCTAs' rings to `out`/zcta_shapes.bin and their index to `out`/zcta_shapes.tsv; return how many."""
    count = offset = 0
    with (out / "zcta_shapes.bin").open("wb") as data, (out / "zcta_shapes.tsv").open("w", encoding="utf-8") as index:
        for zip_code, rings in shapes:
            longitudes = [longitude for ring in rings for longitude, _ in ring]
            latitudes = [latitude for ring in rings for _, latitude in ring]
            if not longitudes:
                continue
            blob = encode_shape(rings)
            box = (min(latitudes), min(longitudes), max(latitudes), max(longitudes))
            index.write("\t".join((zip_code, *(f"{edge:.5f}" for edge in box), str(offset), str(len(blob)))) + "\n")
            data.write(blob)
            offset += len(blob)
            count += 1
    return count


def fetch_zcta_shapes(out: Path) -> None:
    """Download the Census's ZCTA boundaries and write them to `out`/zcta_shapes.bin and its index."""
    with _open(ZCTA_SHAPES_URL) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    shp = archive.read(next(name for name in archive.namelist() if name.endswith(".shp")))
    dbf = archive.read(next(name for name in archive.namelist() if name.endswith(".dbf")))
    count = write_zcta_shapes(out, zcta_shapes_from_shapefile(shp, dbf))
    print(f"Census: {count} ZCTA boundaries")


def _csv(archive: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    with archive.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))


def subway_from_gtfs(archive: zipfile.ZipFile) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """Return the subway's stations and routes from its static GTFS, as mta_stations.tsv's and mta_routes.tsv's rows.

    A station is a stop of location_type 1 (a parent station), with the route ids of every trip stopping at its
    platforms, in the routes' own order (route_sort_order); a route its id, short name and #-colours.
    """
    routes = sorted(_csv(archive, "routes.txt"), key=lambda route: int(route.get("route_sort_order") or 0))
    order = {route["route_id"]: index for index, route in enumerate(routes)}
    route_of = {trip["trip_id"]: trip["route_id"] for trip in _csv(archive, "trips.txt")}
    stations: dict[str, dict[str, str]] = {}
    parent_of: dict[str, str] = {}
    for stop in _csv(archive, "stops.txt"):
        if stop.get("location_type") == "1":
            stations[stop["stop_id"]] = stop
        elif stop.get("parent_station"):
            parent_of[stop["stop_id"]] = stop["parent_station"]
    served: dict[str, set[str]] = {station: set() for station in stations}
    for stop_time in _csv(archive, "stop_times.txt"):
        station = parent_of.get(stop_time["stop_id"], stop_time["stop_id"])
        route = route_of.get(stop_time["trip_id"])
        if route is not None and station in served:
            served[station].add(route)
    station_rows: list[tuple[str, ...]] = [
        (
            station_id,
            stop["stop_name"],
            stop["stop_lat"],
            stop["stop_lon"],
            ",".join(sorted(served[station_id], key=lambda route: order.get(route, len(order)))),
        )
        for station_id, stop in stations.items()
    ]
    route_rows: list[tuple[str, ...]] = [
        (
            route["route_id"],
            route.get("route_short_name") or route["route_id"],
            f"#{route.get('route_color') or '808183'}",
            f"#{route.get('route_text_color') or 'FFFFFF'}",
        )
        for route in routes
    ]
    return station_rows, route_rows


def fetch_mta(out: Path) -> None:
    """Download the subway's static GTFS and write its stations and routes to `out`."""
    with _open(MTA_GTFS_URL) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    station_rows, route_rows = subway_from_gtfs(archive)
    for name, rows in (("mta_stations.tsv", station_rows), ("mta_routes.tsv", route_rows)):
        with (out / name).open("w", encoding="utf-8") as f:
            f.writelines("\t".join(row) + "\n" for row in rows)
    print(f"MTA: {len(station_rows)} stations, {len(route_rows)} routes")


def _lametro_line(route: dict[str, str]) -> str:
    """Return the name LA Metro shows for a route: its short name ("754", "10/48"), its letter for a lettered line.

    The G and J Lines (buses on their own roads) have none, only "Metro G Line (Orange) 901"; a game day's express
    has a long one ("LAX / Metro Transit Center -  SoFi Stadium Express"), cut to what it is ("SoFi Stadium Express").
    """
    if route["route_id"] in LAMETRO_RAIL_LETTERS:
        return LAMETRO_RAIL_LETTERS[route["route_id"]]
    name = " ".join((route.get("route_short_name") or "").split())
    if not name and (letter := re.search(r"\b([A-Z]) Line\b", route.get("route_long_name") or "")):
        return letter[1]
    return name.rsplit(" - ", 1)[-1] or route["route_id"].split("-")[0]


def _natural(name: str) -> tuple[int, str]:
    """Sort lines as people read them: 2, 4, 10/48, 754, then lettered and named ones."""
    number = re.match(r"\d+", name)
    return (int(number[0]), name) if number else (1_000_000, name)


def lametro_rail_from_gtfs(archive: zipfile.ZipFile) -> list[tuple[str, ...]]:
    """Return LA Metro's rail stations from its rail GTFS, as lametro_rail.tsv's rows.

    A station is a stop of location_type 1 (a parent station, "80122S"), with the letters of every line whose trips
    stop at its platforms, in alphabetical order.
    """
    line_of_route = {route["route_id"]: _lametro_line(route) for route in _csv(archive, "routes.txt")}
    line_of_trip = {trip["trip_id"]: line_of_route.get(trip["route_id"]) for trip in _csv(archive, "trips.txt")}
    stations: dict[str, dict[str, str]] = {}
    parent_of: dict[str, str] = {}
    for stop in _csv(archive, "stops.txt"):
        if stop.get("location_type") == "1":
            stations[stop["stop_id"]] = stop
        elif stop.get("parent_station"):
            parent_of[stop["stop_id"]] = stop["parent_station"]
    served: dict[str, set[str]] = {station: set() for station in stations}
    for stop_time in _csv(archive, "stop_times.txt"):
        station = parent_of.get(stop_time["stop_id"], stop_time["stop_id"])
        line = line_of_trip.get(stop_time["trip_id"])
        if line is not None and station in served:
            served[station].add(line)
    return [
        (
            station_id,
            " ".join(stop["stop_name"].split()),
            stop["stop_lat"].strip(),
            stop["stop_lon"].strip(),
            ",".join(sorted(served[station_id])),
        )
        for station_id, stop in stations.items()
    ]


def _direction(here: dict[str, str], there: dict[str, str]) -> tuple[float, float] | None:
    """Return the unit vector (east, north) from one stop to another, or None if they are in the same place."""
    latitude = math.radians(float(here["stop_lat"]))
    east = (float(there["stop_lon"]) - float(here["stop_lon"])) * math.cos(latitude)
    north = float(there["stop_lat"]) - float(here["stop_lat"])
    length = math.hypot(east, north)
    return (east / length, north / length) if length else None


def _heading(steps: list[tuple[float, float]]) -> str:
    """Return the compass point (N, E, S or W) nearest the mean of directions (east, north), or "" for no one way."""
    if not steps:
        return ""
    east, north = sum(e for e, _ in steps) / len(steps), sum(n for _, n in steps) / len(steps)
    if math.hypot(east, north) < LAMETRO_ONE_WAY:
        return ""
    return "NESW"[round(math.degrees(math.atan2(east, north)) / 90) % 4]


def lametro_bus_from_gtfs(archive: zipfile.ZipFile) -> list[tuple[str, ...]]:
    """Return LA Metro's bus stops from its bus GTFS, as lametro_bus.tsv's rows: each stop some trip stops at.

    A stop has the names of the lines whose trips stop there, in number order, and the way they leave it: the mean of
    the directions to each trip's next stop (from the one before, at its last), a trip for each route's shape, as a
    compass point.
    """
    routes = {route["route_id"]: _lametro_line(route) for route in _csv(archive, "routes.txt")}
    line_of_trip: dict[str, str] = {}
    # A trip of each route's shape: every trip of that shape stops at its stops, in its order.
    shapes: set[tuple[str, str]] = set()
    sampled: set[str] = set()
    for trip in _csv(archive, "trips.txt"):
        line_of_trip[trip["trip_id"]] = routes.get(trip["route_id"], trip["route_id"].split("-")[0])
        shape = (trip["route_id"], trip.get("shape_id") or trip["trip_id"])
        if shape not in shapes:
            shapes.add(shape)
            sampled.add(trip["trip_id"])
    stops = {stop["stop_id"]: stop for stop in _csv(archive, "stops.txt")}
    lines: dict[str, set[str]] = {}
    patterns: dict[str, list[tuple[int, str]]] = {}
    for stop_time in _csv(archive, "stop_times.txt"):
        if (line := line_of_trip.get(stop_time["trip_id"])) is not None:
            lines.setdefault(stop_time["stop_id"], set()).add(line)
        if stop_time["trip_id"] in sampled:
            patterns.setdefault(stop_time["trip_id"], []).append(
                (int(stop_time["stop_sequence"]), stop_time["stop_id"])
            )
    steps: dict[str, list[tuple[float, float]]] = {}
    for pattern in patterns.values():
        ids = [stop_id for _, stop_id in sorted(pattern) if stop_id in stops]
        for index, stop_id in enumerate(ids):
            here, there = (stop_id, ids[index + 1]) if index + 1 < len(ids) else (ids[index - 1], stop_id)
            if (step := _direction(stops[here], stops[there])) is not None:
                steps.setdefault(stop_id, []).append(step)
    return [
        (
            stop_id,
            " ".join(stop["stop_name"].split()),
            stop["stop_lat"].strip(),
            stop["stop_lon"].strip(),
            ",".join(sorted(lines[stop_id], key=_natural)),
            _heading(steps.get(stop_id, [])),
        )
        for stop_id, stop in stops.items()
        if stop_id in lines
    ]


def fetch_lametro(out: Path) -> None:
    """Download LA Metro's rail and bus GTFS and write its stations and stops to `out`."""
    for url, name, rows_of in (
        (LAMETRO_RAIL_URL, "lametro_rail.tsv", lametro_rail_from_gtfs),
        (LAMETRO_BUS_URL, "lametro_bus.tsv", lametro_bus_from_gtfs),
    ):
        with _open(url) as response:
            archive = zipfile.ZipFile(io.BytesIO(response.read()))
        rows = rows_of(archive)
        with (out / name).open("w", encoding="utf-8") as f:
            f.writelines("\t".join(row) + "\n" for row in rows)
        print(f"LA Metro: {len(rows)} in {name}")


def main(args: list[str]) -> None:
    """Run the command `args` names (see the module's docstring)."""
    match args:
        case ["versions"]:
            print(f"dbip={dbip_version()}")
            print(f"places={places_version()}")
            print(f"zctas={zctas_version()}")
            print(f"zcta_shapes={zcta_shapes_version()}")
            print(f"mta={mta_version()}")
            print(f"lametro={lametro_version()}")
        case ["dbip", directory, *version] if len(version) <= 1:
            out = Path(directory)
            out.mkdir(parents=True, exist_ok=True)
            fetch_dbip(out, version="".join(version))
        case ["places", directory]:
            out = Path(directory)
            out.mkdir(parents=True, exist_ok=True)
            fetch_places(out)
        case ["zctas" | "zcta_shapes" | "mta" | "lametro" as kind, directory]:
            out = Path(directory)
            out.mkdir(parents=True, exist_ok=True)
            fetches = {
                "zctas": fetch_zctas,
                "zcta_shapes": fetch_zcta_shapes,
                "mta": fetch_mta,
                "lametro": fetch_lametro,
            }
            fetches[kind](out)
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
