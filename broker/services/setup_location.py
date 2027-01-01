"""Where a touchscreen is, as its owner says on their phone during its setup (routes/setup_api.py).

The owner picks a postcode near where the phone is, or types one, and then the stops they use. From the postcode come
the touchscreen's local notices (the notice board) and its weather (the town at the postcode's position); the stops
are its arrivals. Its bike share is around the phone's own position when the postcode was offered near it, else the
postcode's. A postcode and a position say where someone lives: nothing here logs one.
"""

from typing import TYPE_CHECKING, Any

from countdown_api.models import Arrivals, BikePosition, NoticeBoard, TouchscreenBikes
from flask import current_app

from broker.clients import kartverket, postcodes_io, zippopotam
from broker.services import config_sections, stops, us_zips, weather_place
from broker.services.postcodes import normalize_postcode, postcode_country

if TYPE_CHECKING:
    from countdown_api.models import DepartureStop

    from broker.models import DeviceConfig

# The longest postcode taken as typed: "SW1A  1AA" with a space or two to spare (the contract's lookupPostcode).
MAX_TYPED = 10
# The most stations and bus stops offered, so the page stays short: the rest are for the settings.
MOST_STATIONS = 5
MOST_BUS_STOPS = 5
# The modes offered as stations: London's Tube, New York's subway and Los Angeles's Metro Rail.
STATION_MODES = ("tube", "subway", "metro")
# How many stops one save takes: every one a page offers, and no more.
MOST_STOPS = MOST_STATIONS + MOST_BUS_STOPS


class NotAPostcodeError(ValueError):
    """What was typed is neither a UK nor a Norwegian postcode, nor a US ZIP code."""


class LookupUnavailableError(Exception):
    """The postcode's source (postcodes.io, Kartverket, Zippopotam.us) couldn't be asked."""


class NotStopsError(ValueError):
    """The stops to save aren't ones the config takes (a stop's source isn't its id's); its text says why."""


def postcode_place(postcode: str) -> dict[str, Any] | None:
    """Return where a postcode in its canonical form is, as the contract's Postcode; None for one no source knows.

    A UK postcode is postcodes.io's, a Norwegian one Kartverket's (its municipality as the district), and a US ZIP
    code Zippopotam.us's, with its county (the Census's, us_zips). Raises the source's own error if it couldn't be
    asked: postcodes_io.PostcodesUnavailableError, kartverket.AddressLookupUnavailableError or
    zippopotam.ZipLookupUnavailableError.
    """
    country = postcode_country(postcode)
    if country == "NO":
        found = kartverket.postcode_position(postcode)
        return _place(postcode, found, "Norway", None, found["municipality"]) if found is not None else None
    if country == "US":
        found = zippopotam.lookup(postcode)
        if found is None:
            return None
        return _place(postcode, found, "United States", None, us_zips.county(postcode))
    found = postcodes_io.lookup(postcode)
    if found is None:
        return None
    return _place(
        found["postcode"], found, found.get("country") or "", found.get("region"), found.get("admin_district")
    )


def _place(
    postcode: str, found: dict[str, Any], country: str, region: str | None, admin_district: str | None
) -> dict[str, Any]:
    return {
        "postcode": postcode,
        "latitude": found["latitude"],
        "longitude": found["longitude"],
        "country": country,
        "region": region,
        "admin_district": admin_district,
    }


def find_postcode(typed: str) -> dict[str, Any] | None:
    """Return where the postcode or ZIP code typed is (postcode_place), or None for one its source doesn't know.

    Raises NotAPostcodeError for anything that isn't one's shape, and LookupUnavailableError if its source couldn't
    be asked.
    """
    postcode = normalize_postcode(typed) if len(typed) <= MAX_TYPED else None
    if not postcode:
        raise NotAPostcodeError
    try:
        return postcode_place(postcode)
    except (
        kartverket.AddressLookupUnavailableError,
        postcodes_io.PostcodesUnavailableError,
        zippopotam.ZipLookupUnavailableError,
    ) as error:
        raise LookupUnavailableError from error


def stops_near(latitude: float, longitude: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the stations and the bus stops near a position to offer, nearest first: (stations, bus stops).

    At most MOST_STATIONS and MOST_BUS_STOPS, each as stops.near answers a stop: the Tube's, New York's subway's or
    LA Metro's rail stations. None of either outside TfL's area, New York and Los Angeles, or when TfL can't be asked:
    the step goes on without them.
    """
    try:
        near = stops.near(latitude, longitude)
    except Exception as error:  # noqa: BLE001 -- any failure is TfL's, and the step goes on without stops
        # Its type only: the error's text quotes the URL, with the position and the TfL key.
        current_app.logger.warning("Couldn't list the stops near a setup's postcode: %s", type(error).__name__)
        return [], []
    stations = [stop for stop in near if stop["mode"] in STATION_MODES][:MOST_STATIONS]
    bus_stops = [stop for stop in near if stop["mode"] not in STATION_MODES][:MOST_BUS_STOPS]
    return stations, bus_stops


def near_saved(config: DeviceConfig) -> dict[str, Any]:
    """Return roughly where the touchscreen is, and the stops near it to offer: the contract's SetupStops.

    For Claude, which is told neither the position nor a whole UK postcode. Raises LookupUnavailableError when the saved
    postcode's source can't say where it is.
    """
    found = find_postcode(config.postcode)
    if found is None:
        raise LookupUnavailableError
    stations, bus_stops = stops_near(found["latitude"], found["longitude"])
    return {
        "area": found["admin_district"] or config.weather_place_name or None,
        "postcode_area": found["postcode"].split()[0],
        "stations": stations,
        "bus_stops": bus_stops,
    }


def save(
    config: DeviceConfig,
    postcode: str,
    place: dict[str, Any] | None,
    ticked: list[DepartureStop],
    bikes_position: tuple[float, float] | None = None,
) -> str | None:
    """Write where the touchscreen is to its settings (not committed); return why the postcode can't be, or None.

    The postcode is its notice board's. `place` is its weather's (as Open-Meteo has a place), kept as it was with
    none. The stops ticked are its arrivals, as they were sent (the first MOST_STOPS of them), kept as they were with
    none ticked. `bikes_position` is its bike share's, replacing any it had, with the bike share on or off as it was
    (on with none yet); kept as it was with none. Raises NotStopsError for stops the arrivals don't take, and
    config_sections.SectionUnavailableError when the postcode can't be checked just now.
    """
    normalized = normalize_postcode(postcode)
    if not normalized:
        return "the postcode must be a UK or a Norwegian one, or a US ZIP code"
    board = NoticeBoard(postcode=normalized, country=postcode_country(normalized))
    if (reason := config_sections.set_section(config, "notice_board", board)) is not None:
        return reason
    if place is not None:
        weather_place.store(config, place)
    if ticked:
        arrivals = Arrivals(stops=ticked[:MOST_STOPS], group_by_route=None)
        if (reason := config_sections.set_section(config, "arrivals", arrivals)) is not None:
            raise NotStopsError(reason)
    if bikes_position is not None:
        enabled = TouchscreenBikes.model_validate(config.bikes).enabled if config.bikes is not None else True
        latitude, longitude = bikes_position
        position = BikePosition(latitude=latitude, longitude=longitude)
        config_sections.set_section(config, "bikes", TouchscreenBikes(enabled=enabled, position=position))
    return None
