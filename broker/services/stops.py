"""A screen's departure stops, London's, Norway's, New York's and Los Angeles's alike.

Which source each saved id is from, what the settings page shows for it, the stop search across all four, and London's,
New York's or Los Angeles's stops near a position.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from flask import current_app

from broker.clients import entur, lametro, mta, tfl

SOURCES = ("tfl", "entur", "mta", "lametro")
# The places of the sources whose stops are the server's own data, each a city's.
LOCAL_AREAS = {"mta": "New York", "lametro": lametro.AREA}
# The settings page's icon for a stop, by mode: its CSS class (mode-<class>) and symbol. A bus stop (or one of a mode
# not listed) shows its stop letter on a bus-coloured square instead.
MODE_ICONS = {
    "tube": ("tube", "🚇"),
    "subway": ("subway", "🚇"),
    # LA Metro's rail stations, by source and mode (the settings page looks for that first): Metro's M, not Oslo's T.
    "lametro:metro": ("lametro", "M"),
    "metro": ("metro", "T"),
    "tram": ("tram", "🚊"),
    "rail": ("rail", "🚆"),
    "water": ("water", "⛴"),
}
# What near() lists around a position: the Tube stations a walk away, the bus stops a short one.
NEAR_TUBE_METRES = 1500
NEAR_TUBE_STATIONS = 6
NEAR_BUS_METRES = 500
NEAR_RESULTS = 20


def source_of(stop_id: str) -> Literal["tfl", "entur", "mta", "lametro"]:
    """Return the source a stop id is from: by its prefix, a TfL NaPTAN id for none.

    Entur's ids are NSR:StopPlace:... or NSR:Quay:..., the MTA's MTA:<station>, LA Metro's LAMETRO:rail:<station> or
    LAMETRO:bus:<stop>.
    """
    if stop_id.startswith("NSR:"):
        return "entur"
    if stop_id.startswith(lametro.PREFIX):
        return "lametro"
    return "mta" if stop_id.startswith(mta.PREFIX) else "tfl"


def resolve(stop_ids: list[str]) -> list[dict[str, Any]]:
    """Return what the settings page shows for each saved stop, in order.

    A stop its source couldn't describe gets a placeholder.
    """
    entur_stops = entur.resolve_stops([s for s in stop_ids if source_of(s) == "entur"])
    tfl_stops = iter(tfl.resolve_stops([s for s in stop_ids if source_of(s) == "tfl"]))
    resolved = []
    for stop_id in stop_ids:
        if source_of(stop_id) == "tfl":
            resolved.append(next(tfl_stops) | {"source": "tfl"})
        elif source_of(stop_id) == "mta":
            resolved.append((mta.resolve_stop(stop_id) or _unresolved(stop_id, "mta")) | {"source": "mta"})
        elif source_of(stop_id) == "lametro":
            resolved.append((lametro.resolve_stop(stop_id) or _unresolved(stop_id, "lametro")) | {"source": "lametro"})
        else:
            resolved.append(entur_stops.get(stop_id) or _unresolved(stop_id, "entur"))
    return resolved


def _unresolved(stop_id: str, source: str) -> dict[str, Any]:
    return {"id": stop_id, "source": source, "name": stop_id, "mode": "unknown", "letter": "", "lines": []}


def _norwegian_first(query: str) -> bool:
    return any(letter in query.lower() for letter in "æøå")


def search(query: str) -> list[dict[str, Any]]:
    """Return stops matching the query from every source, asked at once, as the contract's StopSearchResult.

    A query with æ, ø or å lists Norway's first, any other London's; New York's and then Los Angeles's come after
    both. Raises only if TfL's and Entur's searches both fail and neither New York nor Los Angeles has a match.
    """
    # Flask's only way to unwrap the proxy for other threads (SLF001), which Flask types as the app itself (ty).
    app = current_app._get_current_object()  # noqa: SLF001 -- see above  # ty: ignore[missing-attribute]

    def run(source: str) -> list[dict[str, Any]]:
        with app.app_context():
            if source == "entur":
                return entur.search_stops(query)
            if source in LOCAL_AREAS:
                found = mta.search_stations(query) if source == "mta" else lametro.search_stops(query)
                return [result | {"source": source, "area": LOCAL_AREAS[source], "indent": False} for result in found]
            return [result | {"source": "tfl", "area": "London", "indent": False} for result in tfl.search_stops(query)]

    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        futures = {source: pool.submit(run, source) for source in SOURCES}
    results: dict[str, list[dict[str, Any]]] = {}
    for source, future in futures.items():
        try:
            results[source] = future.result()
        except Exception as error:  # noqa: BLE001 -- one source down leaves the others' stops
            # Its type only: its text can quote the URL, which has what was searched for.
            current_app.logger.warning("Stop search failed at %s: %s", source, type(error).__name__)
    # The MTA's and LA Metro's are local, so never fail: with nothing found there, the search failed if TfL's and
    # Entur's both did.
    if not any(results.get(source) for source in LOCAL_AREAS) and not results.keys() & {"tfl", "entur"}:
        msg = "Every stop search failed"
        raise RuntimeError(msg)
    order = ("entur", "tfl", "mta", "lametro") if _norwegian_first(query) else SOURCES
    # Each with what picking it saves: the stop as the config's arrivals has it (the contract's StopSearchResult).
    return [
        result | {"value": {"source": result["source"], "id": result["id"]}}
        for source in order
        for result in results.get(source, [])
    ]


def near(latitude: float, longitude: float) -> list[dict[str, Any]]:
    """Return the Tube stations and bus stops near a position, nearest first, as StopSearchResult with a `distance`.

    Up to NEAR_TUBE_STATIONS Tube stations within NEAR_TUBE_METRES, and the nearest bus stops within NEAR_BUS_METRES
    to make NEAR_RESULTS in all; each `distance` in whole metres. In New York, its subway stations near it instead
    (mta.stations_near); in Los Angeles, LA Metro's rail stations and bus stops, the same way (lametro.stops_near). []
    elsewhere. Raises if TfL fails.
    """
    if subway := mta.stations_near(latitude, longitude):
        return [_near_result(result, "mta") for result in subway]
    if metro := lametro.stops_near(latitude, longitude):
        return [_near_result(result, "lametro") for result in metro]
    by_distance = sorted(tfl.stops_near(latitude, longitude), key=lambda result: result["distance"])
    tube = [r for r in by_distance if r["mode"] == "tube" and r["distance"] <= NEAR_TUBE_METRES][:NEAR_TUBE_STATIONS]
    # The stations keep their places: in central London 20 bus stops are nearer than the nearest station.
    bus = [r for r in by_distance if r["mode"] != "tube" and r["distance"] <= NEAR_BUS_METRES]
    bus = bus[: NEAR_RESULTS - len(tube)]
    nearest = sorted(tube + bus, key=lambda result: result["distance"])
    return [_near_result(result, "tfl") for result in nearest]


def _near_result(result: dict[str, Any], source: Literal["tfl", "mta", "lametro"]) -> dict[str, Any]:
    """Return a stop near a position as near() answers it (NearbyStopResult): its source, area, value and distance."""
    return result | {
        "source": source,
        "area": LOCAL_AREAS.get(source, "London"),
        "indent": False,
        "value": {"source": source, "id": result["id"]},
        "distance": round(result["distance"]),
    }
