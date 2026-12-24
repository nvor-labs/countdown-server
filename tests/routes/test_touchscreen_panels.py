"""Test a device's panels from the store (GET /api/devices/weather, /arrivals, /notices and /bikes).

A touchscreen draws its own weather, arrivals and notices, from the values countdown's providers keep in Redis for the
render pool: the store contract's departures, weather and notices keys. The broker reads them for the device's config
as it published it there, and answers them as stored; device_panels.json is what each route answers for its config,
and device_notices_norway.json what getNotices answers an Oslo one (MET Norway's warnings narrowed to its place).
device_bikes.json is what getBikes answers for a bike share's config, from bikes.json's stored positions.
"""

import json
import logging

import pytest
from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_api.models import DeviceArrivals, DeviceBikes, DeviceNotices, DeviceWeather

from tests.routes.test_touchscreens import _auth, _paired, _registered

PANELS = fixtures.load("device_panels.json")
# Its London device has no address, so no bins: the broker answers null, which the example leaves to the default.
PANELS["notices"] = {"bins": None, **PANELS["notices"]}
DEPARTURES = fixtures.load("departures.json")
WEATHER = fixtures.load("weather.json")
BACKGROUND = fixtures.load("background.json")
TFL = fixtures.load("tfl_notices.json")
MET_OFFICE = fixtures.load("met_office.json")
BANK_HOLIDAYS = fixtures.load("bank_holidays.json")
NETWORK = fixtures.load("tfl_network.json")
PARCELS = fixtures.load("parcels.json")
SITUATIONS = fixtures.load("entur_situations.json")
FLOODS = fixtures.load("floods.json")
LOCATIONS = {place["postcode"]: place for place in fixtures.load("location.json")["locations"]}
METALERTS = fixtures.load("metalerts.json")
NORWAY = fixtures.load("device_notices_norway.json")
BINS = fixtures.load("bins.json")
BIKES = fixtures.load("bikes.json")
DEVICE_BIKES = fixtures.load("device_bikes.json")
EPAPER = fixtures.load("config_store.json")["value"]
# touchscreen.json's Oslo board's household, whose stored bins device_notices_norway.json answers.
OSLO_ADDRESS = fixtures.load("touchscreen.json")["config"]["notice_board"]["address"]


def _stored(app, device_id: str, config: dict | None = None) -> dict[str, str]:
    """Put the example's config (as the device's, or `config`) and every provider's example value in the store."""
    store = app.extensions["redis"].strings
    store[store_keys.config(device_id)] = json.dumps({**(config or PANELS["config"]), "device_id": device_id})
    for stop in DEPARTURES["stops"]:
        store[stop["key"]] = json.dumps(stop["value"])
    store[WEATHER["key"]] = json.dumps(WEATHER["value"])
    store[BACKGROUND["key"]] = json.dumps(BACKGROUND["value"])
    for kind in ("lines", "stations", "roads"):
        store[TFL[kind]["key"]] = json.dumps(TFL[kind]["value"])
    store[MET_OFFICE["key"]] = json.dumps(MET_OFFICE["value"])
    store[BANK_HOLIDAYS["key"]] = json.dumps(BANK_HOLIDAYS["value"])
    store[NETWORK["key"]] = json.dumps(NETWORK["value"])
    store[store_keys.parcels(device_id)] = json.dumps(PARCELS["value"])
    for place in [*FLOODS["places"], *LOCATIONS.values()]:
        store[place["key"]] = json.dumps(place["value"])
    store[METALERTS["key"]] = json.dumps(METALERTS["value"])
    for household in BINS["addresses"]:
        store[household["key"]] = json.dumps(household["value"])
    for position in BIKES["positions"]:
        store[position["key"]] = json.dumps(position["value"])
    return store


def _oslo(**changes) -> dict:
    """Return device_notices_norway.json's Oslo touchscreen's config: 0150 and its address, one stop, no parcels."""
    stops = [{"source": "entur", "id": stop["stop_id"]} for stop in NORWAY["notices"]["entur_stops"]]
    return {
        **PANELS["config"],
        "arrivals": {"stops": stops},
        "notice_board": {"postcode": NORWAY["postcode"], "country": "NO", "address": OSLO_ADDRESS},
        "parcels": {"enabled": False},
        **changes,
    }


@pytest.fixture
def device(app, client):
    """Return a paired touchscreen's id, with the example's config and every provider's value in the store."""
    device_id = _paired(app, client)
    _stored(app, device_id)
    return device_id


@pytest.mark.parametrize(
    ("route", "model"), [("weather", DeviceWeather), ("arrivals", DeviceArrivals), ("notices", DeviceNotices)]
)
def test_each_route_answers_the_contracts_example_from_the_store(client, device, route, model):
    response = client.get(f"/api/devices/{route}", headers=_auth())

    assert response.status_code == 200
    assert response.get_json() == PANELS[route]
    model.model_validate(response.get_json())


def test_the_config_is_the_one_in_the_store_not_the_database(app, client, device):
    elsewhere = {**PANELS["config"], "weather": {"location": "Somewhere", "key": None}}
    _stored(app, device, elsewhere)

    response = client.get("/api/devices/weather", headers=_auth())

    assert response.get_json() == {"location": "Somewhere", "key": None, "forecast": None, "background": None}


def test_whatever_isnt_stored_is_null(app, client, device):
    store = app.extensions["redis"].strings
    gone = (
        WEATHER["key"],
        BACKGROUND["key"],
        DEPARTURES["stops"][0]["key"],
        TFL["lines"]["key"],
        MET_OFFICE["key"],
        NETWORK["key"],
        FLOODS["places"][0]["key"],
    )
    for key in gone:
        del store[key]

    weather = client.get("/api/devices/weather", headers=_auth()).get_json()
    arrivals = client.get("/api/devices/arrivals", headers=_auth()).get_json()
    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert weather["forecast"] is None
    assert weather["background"] is None
    stops = {stop["id"]: stop["departures"] for stop in arrivals["stops"]}
    assert stops[DEPARTURES["stops"][0]["value"]["stop_id"]] is None
    assert len(arrivals["stops"]) == len(PANELS["config"]["arrivals"]["stops"])  # the stop is still listed
    assert notices["tfl_stops"][0]["lines"] is None
    assert notices["tfl_stops"][0]["stations"] == TFL["stations"]["value"]
    assert notices["met_office"] is None
    assert notices["bank_holidays"] == BANK_HOLIDAYS["value"]
    assert notices["tfl_network"] is None
    assert notices["floods"] is None


def test_a_value_the_contract_wont_read_is_null_and_logged_without_the_value(app, client, device, caplog):
    app.extensions["redis"].strings[TFL["roads"]["key"]] = json.dumps({"postcode": "SE17 3LL", "fetched_at": "never"})

    with caplog.at_level(logging.WARNING):
        notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["tfl_roads"] is None
    assert notices["met_office"] == MET_OFFICE["value"]
    assert f"{TFL['roads']['key']} isn't the contract's StoredRoadDisruptions" in caplog.text
    assert "SE17 3LL" not in caplog.text.replace(TFL["roads"]["key"], "")


def test_a_norwegian_postcode_has_no_uk_notices_and_the_store_isnt_asked_for_them(app, client, device):
    oslo = {**PANELS["config"], "notice_board": {"postcode": "0150", "country": "NO"}}
    store = _stored(app, device, oslo)
    store[store_keys.met_office("0150")] = json.dumps(MET_OFFICE["value"])
    store[store_keys.floods("0150")] = json.dumps(FLOODS["places"][0]["value"])

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert (notices["postcode"], notices["country"]) == ("0150", "NO")
    assert (notices["tfl_roads"], notices["met_office"], notices["bank_holidays"]) == (None, None, None)
    assert notices["floods"] is None
    # Its TfL stops are still its own, and so is the Tube's status.
    assert notices["tfl_stops"][0]["lines"] == TFL["lines"]["value"]
    assert notices["tfl_network"] == NETWORK["value"]


def test_a_uk_postcode_without_tfl_stops_still_has_the_tubes_status(app, client, device):
    _stored(app, device, {**PANELS["config"], "arrivals": {"stops": []}})

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["tfl_stops"] == []
    assert notices["tfl_network"] == NETWORK["value"]


def test_each_entur_stop_has_its_stored_situations_in_the_owners_order(app, client, device):
    jernbanetorget = SITUATIONS["value"]["stop_id"]
    oslo = {
        **PANELS["config"],
        "arrivals": {"stops": [{"source": "entur", "id": jernbanetorget}, {"source": "entur", "id": "NSR:Quay:7333"}]},
        "notice_board": {"postcode": "0150", "country": "NO"},
    }
    store = _stored(app, device, oslo)
    store[SITUATIONS["key"]] = json.dumps(SITUATIONS["value"])

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["entur_stops"] == [
        {"stop_id": jernbanetorget, "situations": SITUATIONS["value"]},
        {"stop_id": "NSR:Quay:7333", "situations": None},  # none stored yet
    ]
    assert notices["tfl_stops"] == []
    assert notices["tfl_network"] is None
    assert DeviceNotices.model_validate(notices).entur_stops


def test_a_uk_postcode_has_its_flood_warnings_and_no_norwegian_ones(app, client, device):
    york = FLOODS["places"][1]
    _stored(app, device, {**PANELS["config"], "notice_board": {"postcode": york["postcode"], "country": "GB"}})

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["floods"] == york["value"]
    assert notices["metalerts"] is None


def test_a_norwegian_postcode_has_the_weather_warnings_covering_its_place(app, client, device):
    store = _stored(app, device, _oslo())
    store[SITUATIONS["key"]] = json.dumps(SITUATIONS["value"])

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices == NORWAY["notices"]
    warnings = DeviceNotices.model_validate(notices).metalerts
    assert warnings is not None
    everywhere = METALERTS["value"]
    assert 0 < len(warnings.no["features"]) == len(warnings.en["features"]) < len(everywhere["en"]["features"])
    assert notices["metalerts"]["fetched_at"] == everywhere["fetched_at"]


@pytest.mark.parametrize("missing", ["its location", "not a postcode", "the warnings", "a country"])
def test_norwegian_warnings_are_null_without_a_place_to_narrow_them_to(app, client, device, missing):
    store = _stored(app, device, _oslo())
    match missing:
        case "its location":
            del store[store_keys.location(NORWAY["postcode"])]  # provider-locations hasn't looked it up yet
        case "not a postcode":
            # Kartverket doesn't know it: it's stored as not found, without a location.
            _stored(app, device, _oslo(notice_board={"postcode": "0001", "country": "NO"}))
        case "the warnings":
            del store[METALERTS["key"]]
        case "a country":
            _stored(app, device, _oslo(notice_board={"postcode": NORWAY["postcode"], "country": None}))

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["metalerts"] is None
    assert notices["floods"] is None


def test_a_norwegian_address_has_its_households_stored_bin_collection_days(app, client, device):
    thorvald_meyers_gate = BINS["addresses"][0]
    street, house_number, postcode, city = thorvald_meyers_gate["address"].split("|")
    address = {"street": street, "house_number": house_number, "city": city}
    _stored(app, device, _oslo(notice_board={"postcode": postcode, "country": "NO", "address": address}))

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["bins"] == thorvald_meyers_gate["value"]
    bins = DeviceNotices.model_validate(notices).bins
    assert bins is not None
    assert bins.found


def test_a_uk_address_has_its_households_stored_bin_collection_days(app, client, device):
    # The Shard, a public landmark where no one lives, with days made up in the shape of bins.json's.
    address = {"street": "London Bridge Street", "house_number": "32", "city": "London"}
    days = {
        **BINS["addresses"][0]["value"],
        "provider": "London Borough of Southwark",
        "collections": [{"fraction": "residualWaste", "dates": ["2026-12-28", "2027-01-04"]}],
    }
    board = {"postcode": "SE1 9SG", "country": "GB", "address": address}
    store = _stored(app, device, {**PANELS["config"], "notice_board": board})
    store[store_keys.bins("London Bridge Street|32|SE1 9SG|London")] = json.dumps(days)

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["bins"] == days
    bins = DeviceNotices.model_validate(notices).bins
    assert bins is not None
    assert bins.found


@pytest.mark.parametrize("missing", ["an address", "its postcode", "a postcode", "stored days"])
def test_bins_are_null_without_an_address_in_its_postcode_or_its_stored_days(app, client, device, missing):
    store = _stored(app, device, _oslo())
    match missing:
        case "an address":
            _stored(app, device, _oslo(notice_board={"postcode": NORWAY["postcode"], "country": "NO", "address": None}))
        case "its postcode":
            # The days are kept by the address in its notice board's postcode: in another, they're another home's.
            board = {"postcode": "SW1A 1AA", "country": "GB", "address": OSLO_ADDRESS}
            _stored(app, device, _oslo(notice_board=board))
        case "a postcode":
            _stored(app, device, _oslo(notice_board={"postcode": None, "country": None, "address": OSLO_ADDRESS}))
        case "stored days":
            del store[BINS["addresses"][1]["key"]]  # the bins provider hasn't got to it yet

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["bins"] is None


def test_a_device_with_no_stops_or_postcode_has_empty_panels(app, client, device):
    bare = {
        **PANELS["config"],
        "arrivals": {"stops": []},
        "notice_board": {"postcode": None, "country": None},
        "parcels": {"enabled": False},
    }
    _stored(app, device, bare)

    assert client.get("/api/devices/arrivals", headers=_auth()).get_json() == {"stops": []}
    notices = client.get("/api/devices/notices", headers=_auth()).get_json()
    assert notices == {
        "postcode": None,
        "country": None,
        "tfl_stops": [],
        "tfl_roads": None,
        "floods": None,
        "met_office": None,
        "bank_holidays": None,
        "tfl_network": None,
        "entur_stops": [],
        "metalerts": None,
        "parcels": None,
        "bins": None,
    }


def test_parcels_are_the_devices_stored_ones_while_switched_on(app, client, device):
    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["parcels"] == PARCELS["value"]


@pytest.mark.parametrize("parcels", [{"enabled": False}, None, "left out"], ids=["off", "null", "left-out"])
def test_parcels_switched_off_or_from_an_older_config_are_null(app, client, device, parcels):
    config = {key: value for key, value in PANELS["config"].items() if key != "parcels"}
    if parcels != "left out":
        config["parcels"] = parcels
    _stored(app, device, config)

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["parcels"] is None


def test_parcels_not_stored_yet_are_null(app, client, device):
    del app.extensions["redis"].strings[store_keys.parcels(device)]

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices["parcels"] is None
    assert notices["met_office"] == MET_OFFICE["value"]


@pytest.mark.parametrize("route", ["weather", "arrivals", "notices", "bikes", "feed"])
def test_a_device_not_paired_has_no_config_in_the_store_so_no_panels(app, client, route):
    device_id = _registered(app, client)
    assert store_keys.config(device_id) not in app.extensions["redis"].strings

    response = client.get(f"/api/devices/{route}", headers=_auth())

    assert response.status_code == 409


@pytest.mark.parametrize("route", ["weather", "arrivals", "notices", "bikes", "feed"])
def test_redis_down_is_a_503_to_try_again(app, client, device, route):
    app.extensions["redis"].fail = True

    response = client.get(f"/api/devices/{route}", headers=_auth())

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"


@pytest.mark.parametrize("route", ["weather", "arrivals", "notices", "bikes", "feed"])
def test_the_panels_need_the_devices_secret(client, device, route):
    assert client.get(f"/api/devices/{route}").status_code == 401
    assert client.get(f"/api/devices/{route}", headers=_auth("not-the-secret-at-all")).status_code == 401


def _with_bikes(app, device: str, bikes) -> None:
    """Store the example's config for the device with `bikes` as its bike share (TouchscreenBikes, or None)."""
    _stored(app, device, {**PANELS["config"], "bikes": bikes})


@pytest.mark.parametrize("example", DEVICE_BIKES["devices"], ids=lambda example: example["device_id"])
def test_bikes_are_whats_stored_at_the_rounded_position_as_the_contracts_example(app, client, device, example):
    _with_bikes(app, device, example["bikes_config"])

    response = client.get("/api/devices/bikes", headers=_auth())

    assert response.status_code == 200
    assert response.get_json() == example["answer"]
    DeviceBikes.model_validate(response.get_json())


@pytest.mark.parametrize(
    "bikes",
    [
        None,
        {"enabled": False, "position": DEVICE_BIKES["devices"][0]["bikes_config"]["position"]},
        {"enabled": True, "position": None},
        "left out",
    ],
    ids=["off", "switched-off", "no-position", "left-out"],
)
def test_bikes_are_null_with_bike_share_off_or_no_position(app, client, device, bikes):
    if bikes == "left out":
        _stored(app, device)
    else:
        _with_bikes(app, device, bikes)

    response = client.get("/api/devices/bikes", headers=_auth())

    assert (response.status_code, response.get_json()) == (200, {"bikes": None})


def test_bikes_not_stored_yet_are_null(app, client, device):
    # Somewhere the provider hasn't got to yet: nothing at its position.
    _with_bikes(app, device, {"enabled": True, "position": {"latitude": 48.8566, "longitude": 2.3522}})

    response = client.get("/api/devices/bikes", headers=_auth())

    assert (response.status_code, response.get_json()) == (200, {"bikes": None})


def test_bikes_with_nothing_near_are_the_empty_value_stored(app, client, device):
    kennington = next(position for position in BIKES["positions"] if not position["value"]["systems"])
    _with_bikes(app, device, {"enabled": True, "position": kennington["value"]["position"]})

    response = client.get("/api/devices/bikes", headers=_auth())

    assert response.get_json() == {"bikes": kennington["value"]}


def test_bikes_the_contract_wont_read_are_null_and_logged_without_the_position(app, client, device, caplog):
    midtown = DEVICE_BIKES["devices"][0]
    _with_bikes(app, device, midtown["bikes_config"])
    app.extensions["redis"].strings[store_keys.bikes("40.7580,-73.9855")] = json.dumps({"fetched_at": "never"})

    with caplog.at_level(logging.WARNING):
        response = client.get("/api/devices/bikes", headers=_auth())

    assert response.get_json() == {"bikes": None}
    assert "v1:bikes:<position> isn't the contract's StoredBikes" in caplog.text
    assert "40.75" not in caplog.text
    assert "73.98" not in caplog.text


def test_an_epaper_screen_has_no_bike_share(app, client, device):
    _stored(app, device, EPAPER)

    response = client.get("/api/devices/bikes", headers=_auth())

    assert (response.status_code, response.get_json()) == (200, {"bikes": None})
