"""Test the location step of the phone wizard's API (/device/<id>/setup/api/location/...).

The phone posts where it is, picks or types a postcode, ticks the stops near it, and the save sets the touchscreen's
notice board, weather, arrivals and bike share and ends the step. Positions are posted, never in an address, and
nothing is logged.
The Spotify and Soloist key calls are in test_touchscreen_setup_status.py, with the steps they belong to.

What each route takes and answers is the store contract's, whose examples are its fixture setup_wizard.json (and
locate.json's for the postcodes near): the answers here are checked against its models and those examples.
"""

import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pytest
import responses
from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_api.models import (
    NearbyPostcode,
    NearPostcodesRequest,
    SetupError,
    SetupLocated,
    SetupPostcodeAnswer,
    SetupPostcodeRequest,
    SetupSaved,
    SetupSaveRequest,
)

from broker.clients.kartverket import ADDRESS_SEARCH_URL as KARTVERKET
from broker.clients.postcodes_io import API_BASE as POSTCODES_IO
from broker.clients.tfl import API_BASE as TFL
from broker.db import db
from broker.models import DeviceConfig, TouchscreenSetup
from broker.routes import setup_api
from broker.services import bike_share, geoip, setup_location
from tests.routes.test_touchscreen_setup_status import _api, _following, _key_saved, _report, _status
from tests.routes.test_touchscreen_soloist import _save
from tests.routes.test_touchscreens import _auth, _paired

EXAMPLE = fixtures.load("locate.json")
WIZARD = fixtures.load("setup_wizard.json")
CONFIG_URL = "/api/devices/config"
POSITION = EXAMPLE["near_postcodes_request"]
POSTCODE = EXAMPLE["postcode"]
LONDON = WIZARD["london_stops"]
TICKED = WIZARD["save_request"]["stops"]
# The phone's own position, sent with a postcode offered near it: the touchscreen's bike share is around it.
PHONE = WIZARD["save_request"]["phone_position"]
SUB_BIKES = store_keys.subscription(store_keys.BIKES)
PLACE = {
    "id": 2643743,
    "name": "London",
    "label": "London, England, United Kingdom",
    "country_code": "GB",
    "latitude": 51.50853,
    "longitude": -0.12574,
}


@pytest.fixture
def set_up(app, client, anonymous_client):
    """Return the id of a touchscreen that has finished its setup, the location step skipped, with its owner's phone."""
    device_id = _following(app, client)
    _key_saved(client, anonymous_client, device_id)
    _report(client, {"soloist_signed_in": True})
    assert _api(client, device_id, "location/skip").status_code == 204
    assert _report(client, {"phone_paired": True, "finished": True}).step == "done"
    return device_id


@pytest.fixture
def at_location(app, client, anonymous_client):
    """Return the id of a touchscreen whose setup is at the location step, with the client its owner's phone."""
    device_id = _following(app, client)
    _key_saved(client, anonymous_client, device_id)
    assert _report(client, {"soloist_signed_in": True}).step == "location"
    return device_id


def _post(client, device_id, call, body=None, status=200):
    """Call one of the location step's routes; return its answer, which nothing may keep.

    A refusal the wizard words (a 409 or a 422) is the contract's SetupError, as its example of that error is.
    """
    response = _api(client, device_id, f"location/{call}", body)
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    answer = response.get_json()
    if status in {409, 422}:
        _refused_as_the_contract_says(status, answer)
    return answer


def _refused_as_the_contract_says(status, answer):
    """Check a refusal is the contract's SetupError, with the status and no field its example of that error lacks."""
    SetupError.model_validate(answer)
    example = WIZARD["errors"][answer["error"]]
    assert status == example["status"]
    assert answer.keys() <= example["body"].keys()


def _same_fields(answer, example):
    """Whether an answer has an example's fields, all the way down; their types are for the contract's models."""
    if isinstance(answer, dict) and isinstance(example, dict):
        return answer.keys() == example.keys() and all(_same_fields(answer[key], example[key]) for key in example)
    if isinstance(answer, list) and isinstance(example, list) and example:
        return all(_same_fields(item, example[0]) for item in answer)
    return True


def _is_the_contracts(answer, model, example):
    """Check an answer is one the contract's model allows, with every field its example of it has, and no other."""
    model.model_validate(answer)
    assert _same_fields(answer, example), answer


def _postcodes_io_finds(*postcodes):
    responses.get(f"{POSTCODES_IO}/postcodes", json={"status": 200, "result": list(postcodes) or None})


def _postcodes_io_knows(postcode=POSTCODE):
    responses.get(
        f"{POSTCODES_IO}/postcodes/{postcode['postcode'].replace(' ', '%20')}",
        json={"status": 200, "result": postcode | {"quality": 1}},
    )


def _tfl_finds(*stop_points):
    responses.get(f"{TFL}/StopPoint", json={"stopPoints": list(stop_points)})


def _tfl_has(stops):
    """Have TfL find the contract's stops (NearbyStopResult each) near a position, a station by TfL's own name."""
    _tfl_finds(
        *(
            _tube(stop["id"], f"{stop['name']} Underground Station", stop["distance"], *stop["lines"])
            if stop["mode"] == "tube"
            else _bus(stop["id"], stop["name"], stop["letter"], stop["distance"], *stop["lines"])
            for stop in stops
        )
    )


def _tube(naptan_id, name, distance, *lines):
    return {
        "naptanId": naptan_id,
        "commonName": name,
        "stopType": "NaptanMetroStation",
        "modes": ["tube"],
        "lines": [{"id": line.lower(), "name": line} for line in lines],
        "distance": distance,
    }


def _bus(naptan_id, name, letter, distance, *routes):
    return {
        "naptanId": naptan_id,
        "commonName": name,
        "stopType": "NaptanPublicBusCoachTram",
        "modes": ["bus"],
        "stopLetter": letter,
        "lines": [{"id": route.lower(), "name": route} for route in routes],
        "distance": distance,
    }


def _weather_is(monkeypatch, place=PLACE):
    """Have the position be in `place`, as the place data and Open-Meteo would say; None for a place neither knows."""
    located = geoip.Located("London", 51.50853, -0.12574) if place else None
    monkeypatch.setattr(geoip, "place_near", lambda *_: located)
    monkeypatch.setattr(setup_api.weather, "search_places", lambda _: [place] if place else [])


# --- the step, and leaving it -----------------------------------------------------------------------


def test_the_step_says_whether_a_postcode_is_a_zip_code(app, client, at_location):
    url = f"/device/{at_location}/setup/api/location"

    outside = client.get(url)
    assert (outside.status_code, outside.get_json()) == (200, WIZARD["located"])
    SetupLocated.model_validate(outside.get_json())
    assert outside.headers["Cache-Control"] == "no-store"
    _in_us(app, at_location)
    assert client.get(url).get_json() == {"us": True}


@pytest.mark.parametrize("call", ["near", "postcode", "save"])
@responses.activate
def test_away_from_the_step_nothing_is_looked_up_or_saved(app, client, call):
    device_id = _following(app, client)

    answer = _post(client, device_id, call, {"postcode": "SE17 2PU"} | POSITION, status=409)

    assert answer == WIZARD["errors"]["not_at_step"]["body"]
    located = client.get(f"/device/{device_id}/setup/api/location")
    assert (located.status_code, located.get_json()) == (409, answer)
    assert len(responses.calls) == 0


@pytest.mark.parametrize("step", ["spotify", "presence"])
@responses.activate
def test_a_setup_under_way_at_another_step_is_refused(app, client, anonymous_client, step):
    device_id = _following(app, client)
    if step == "presence":
        _key_saved(client, anonymous_client, device_id)
        _report(client, {"soloist_signed_in": True})
        assert _api(client, device_id, "location/skip").status_code == 204
    assert _status(client).step == step

    answer = _post(client, device_id, "save", WIZARD["save_request"], status=409)

    assert answer == WIZARD["errors"]["not_at_step"]["body"]
    assert client.get(f"/device/{device_id}/setup/api/location").status_code == 409
    with app.app_context():
        assert not db.session.get_one(DeviceConfig, device_id).postcode
    assert len(responses.calls) == 0


def test_skipping_ends_the_step_and_saves_nothing(app, client, at_location):
    response = _api(client, at_location, "location/skip")

    assert (response.status_code, response.get_data()) == (204, b"")
    assert _status(client).step == "presence"
    with app.app_context():
        assert not db.session.get_one(DeviceConfig, at_location).postcode


# --- the postcodes near the phone ------------------------------------------------------------------


@responses.activate
def test_the_phones_position_gets_the_postcodes_nearest_it_nearest_first(client, at_location):
    NearPostcodesRequest.model_validate(POSITION)
    found = [{**postcode, "country": "England"} for postcode in EXAMPLE["near_postcodes"]]
    _postcodes_io_finds(*found)

    answer = _post(client, at_location, "near", POSITION)

    # What POST /api/postcodes/near answers (test_near_postcodes.py): the contract's example, not sorted again.
    assert answer == EXAMPLE["near_postcodes"]
    for postcode in answer:
        NearbyPostcode.model_validate(postcode)
    # Asked of postcodes.io, as far out as the phone is unsure.
    assert len(responses.calls) == 1
    asked = dict(parse_qsl(urlsplit(str(responses.calls[0].request.url)).query))
    assert asked == {
        "lon": str(POSITION["longitude"]),
        "lat": str(POSITION["latitude"]),
        "limit": "10",
        "radius": "200",
    }


@pytest.mark.parametrize(
    "position",
    [
        {},
        {"latitude": 51.5},
        {"latitude": "51.5", "longitude": "-0.1"},
        {"latitude": True, "longitude": 0},
        {"latitude": 91, "longitude": 0},
        {"latitude": 51.5, "longitude": 181},
        {"latitude": None, "longitude": 0},
    ],
)
@responses.activate
def test_a_position_that_isnt_one_is_refused(client, at_location, position):
    assert _post(client, at_location, "near", position, status=422) == WIZARD["errors"]["no_position"]["body"]
    assert len(responses.calls) == 0


@responses.activate
def test_with_no_postcode_near_there_are_none_to_offer(client, at_location):
    _postcodes_io_finds()

    assert _post(client, at_location, "near", {"latitude": 59.91, "longitude": 10.75}) == []


@responses.activate
def test_when_postcodes_io_fails_there_are_none_and_no_position_is_logged(client, at_location, caplog):
    responses.get(f"{POSTCODES_IO}/postcodes", status=503)

    with caplog.at_level(logging.DEBUG):
        answer = _post(client, at_location, "near", POSITION | {"accuracy": -5})

    assert answer == []
    assert str(POSITION["latitude"]) not in caplog.text


# --- a postcode picked or typed, and its stops ------------------------------------------------------


@responses.activate
def test_a_postcode_answers_where_it_is_and_the_stations_and_bus_stops_near_it(client, at_location):
    SetupPostcodeRequest.model_validate(WIZARD["postcode_request"])
    _postcodes_io_knows()
    _tfl_has(EXAMPLE["stops_near"])

    answer = _post(client, at_location, "postcode", WIZARD["postcode_request"])

    # The contract's example: the postcode as GET /api/postcodes/lookup answers it, and the stops as GET
    # /api/stops/near does, the stations apart from the bus stops and each nearest first. Nothing is saved yet.
    SetupPostcodeAnswer.model_validate(answer)
    assert answer == LONDON
    assert _status(client).step == "location"


@responses.activate
def test_a_postcodes_stops_are_the_ones_the_stops_near_it_route_answers(client, at_location):
    _postcodes_io_knows()
    _tfl_has(EXAMPLE["stops_near"])

    answer = _post(client, at_location, "postcode", {"postcode": " se17  2pu "})

    near = client.get("/api/stops/near", query_string=EXAMPLE["near_query"]).get_json()
    assert answer["postcode"] == POSTCODE
    assert answer["stations"] == [stop for stop in near if stop["mode"] == "tube"]
    assert answer["bus_stops"] == [stop for stop in near if stop["mode"] == "bus"]


@responses.activate
def test_only_so_many_stations_and_bus_stops_are_offered(client, at_location):
    _postcodes_io_knows()
    _tfl_finds(
        *(_tube(f"940GZZLU{n}", f"Station {n} Underground Station", 300 + n, "Victoria") for n in range(7)),
        *(_bus(f"49000000{n}A", f"Stop {n}", "A", 100 + n, "1") for n in range(8)),
    )

    answer = _post(client, at_location, "postcode", {"postcode": POSTCODE["postcode"]})

    assert (len(answer["stations"]), len(answer["bus_stops"])) == (5, 5)
    # The nearest of each.
    assert [stop["distance"] for stop in answer["stations"]] == [300, 301, 302, 303, 304]
    assert [stop["distance"] for stop in answer["bus_stops"]] == [100, 101, 102, 103, 104]
    SetupPostcodeAnswer.model_validate(answer)


@pytest.mark.parametrize("typed", ["", "nowhere", "SE17", "SW1A 1AA and more"])
@responses.activate
def test_what_isnt_a_postcode_is_refused(client, at_location, typed):
    answer = _post(client, at_location, "postcode", {"postcode": typed}, status=422)

    assert answer == WIZARD["errors"]["not_a_postcode"]["body"]
    assert len(responses.calls) == 0


def test_a_request_with_no_postcode_is_one_that_isnt_a_postcode(client, at_location):
    assert _post(client, at_location, "postcode", {}, status=422) == WIZARD["errors"]["not_a_postcode"]["body"]
    assert "postcode" in _post(client, at_location, "postcode", {"postcode": 5}, status=400)["error"]


@responses.activate
def test_a_postcode_no_one_knows_is_unknown(client, at_location):
    responses.get(f"{POSTCODES_IO}/postcodes/ZZ9%209ZZ", status=404, json={"status": 404})

    assert _post(client, at_location, "postcode", {"postcode": "zz99zz"}, status=422) == {
        "error": "unknown",
        "us": False,
    }


@responses.activate
def test_a_postcode_that_cant_be_looked_up_can_be_tried_again(client, at_location):
    responses.get(f"{POSTCODES_IO}/postcodes/SE17%202PU", status=503)

    answer = _post(client, at_location, "postcode", {"postcode": "SE17 2PU"}, status=422)

    assert answer == WIZARD["errors"]["unavailable"]["body"]
    assert _status(client).step == "location"


# --- the save ---------------------------------------------------------------------------------------


@responses.activate
def test_the_save_sets_the_postcode_the_weather_and_the_stops_and_ends_the_step(app, client, at_location, monkeypatch):
    _weather_is(monkeypatch)
    # The contract's example: the postcode as it was answered, its position, the phone's (the postcode was offered near
    # it), and the values of two of its results.
    body = WIZARD["save_request"]
    SetupSaveRequest.model_validate(body)
    assert body == {key: POSTCODE[key] for key in ("postcode", "latitude", "longitude")} | {
        "phone_position": PHONE,
        "stops": TICKED,
    }
    assert {key: POSITION[key] for key in ("latitude", "longitude")} == PHONE
    assert all(stop in [found["value"] for found in LONDON["stations"] + LONDON["bus_stops"]] for stop in TICKED)

    answer = _post(client, at_location, "save", body)

    assert answer == WIZARD["saved"]
    SetupSaved.model_validate(answer)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, at_location)
        assert config.postcode == POSTCODE["postcode"]
        assert (config.weather_place_id, config.weather_location) == (PLACE["id"], "London")
        assert config.tfl_stop_ids == ["940GZZLUKNG", "490014501K"]
        assert config.bikes == {"enabled": True, "position": PHONE}
        assert db.session.get_one(TouchscreenSetup, at_location).location_done_at is not None
    # Both screens move on, and the touchscreen reads what was saved in its config.
    assert _status(client).step == "presence"
    saved = client.get("/api/devices/config", headers=_auth()).get_json()
    assert saved["notice_board"]["postcode"] == POSTCODE["postcode"]
    assert [stop["id"] for stop in saved["arrivals"]["stops"]] == ["940GZZLUKNG", "490014501K"]
    assert saved["bikes"] == {"enabled": True, "position": PHONE}
    # The bike-share provider is told of it, rounded.
    redis = app.extensions["redis"]
    assert redis.sets[SUB_BIKES] == {bike_share.member(PHONE["latitude"], PHONE["longitude"])}
    assert ("v1:sub:changed", "") in redis.published


@responses.activate
def test_with_no_stops_ticked_the_arrivals_stay_as_they_were(app, client, at_location, monkeypatch):
    _weather_is(monkeypatch)
    with app.app_context():
        db.session.get_one(DeviceConfig, at_location).tfl_stop_ids = ["940GZZLUOVL"]
        db.session.commit()
    body = {"postcode": POSTCODE["postcode"], "latitude": 51.48, "longitude": -0.09, "stops": []}

    assert _post(client, at_location, "save", body)["stop_count"] == 0
    with app.app_context():
        assert db.session.get_one(DeviceConfig, at_location).tfl_stop_ids == ["940GZZLUOVL"]


@responses.activate
def test_a_weather_place_that_cant_be_found_doesnt_stop_the_save(app, client, at_location, monkeypatch):
    _weather_is(monkeypatch, place=None)
    with app.app_context():
        before = db.session.get_one(DeviceConfig, at_location).weather_location
    body = {"postcode": POSTCODE["postcode"], "latitude": 51.48, "longitude": -0.09, "stops": TICKED[:1]}

    answer = _post(client, at_location, "save", body)

    assert answer == {"postcode": POSTCODE["postcode"], "place": None, "stop_count": 1}
    SetupSaved.model_validate(answer)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, at_location)
        assert config.postcode == POSTCODE["postcode"]
        assert config.weather_location == before


@responses.activate
def test_the_weather_stays_as_it_was_when_open_meteo_cant_be_asked(app, client, at_location, monkeypatch):
    monkeypatch.setattr(geoip, "place_near", lambda *position: geoip.Located("London", *position))

    def unavailable(_):
        raise setup_api.weather.GeocodingUnavailableError

    monkeypatch.setattr(setup_api.weather, "search_places", unavailable)
    body = {"postcode": POSTCODE["postcode"], "latitude": 51.48, "longitude": -0.09}

    assert _post(client, at_location, "save", body)["place"] is None
    assert _status(client).step == "presence"


@pytest.mark.parametrize("position", [{}, {"latitude": None, "longitude": None}, {"latitude": "x", "longitude": 1}])
@responses.activate
def test_a_save_without_a_position_sets_the_postcode_alone(app, client, at_location, position):
    answer = _post(client, at_location, "save", {"postcode": POSTCODE["postcode"]} | position)

    assert answer == {"postcode": POSTCODE["postcode"], "place": None, "stop_count": 0}
    with app.app_context():
        assert db.session.get_one(DeviceConfig, at_location).postcode == POSTCODE["postcode"]


@pytest.mark.parametrize("postcode", [{"postcode": "nowhere"}, {"postcode": ""}, {}])
@responses.activate
def test_a_save_of_what_isnt_a_postcode_saves_nothing(app, client, at_location, postcode):
    body = postcode | {"stops": TICKED}

    assert _post(client, at_location, "save", body, status=422) == {"error": "not_a_postcode"}
    assert _status(client).step == "location"
    with app.app_context():
        config = db.session.get_one(DeviceConfig, at_location)
        assert not config.postcode
        assert not config.tfl_stop_ids


@pytest.mark.parametrize(
    ("stops", "named"),
    [
        ("all", "stops"),
        (["940GZZLUKNG"], "stops.0"),
        ([{"id": "940GZZLUKNG"}], "stops.0.source"),
        ([{"source": "bus", "id": "940GZZLUKNG"}], "stops.0.source"),
    ],
)
def test_a_save_whose_stops_arent_results_values_is_a_400(client, at_location, stops, named):
    answer = _post(client, at_location, "save", {"postcode": POSTCODE["postcode"], "stops": stops}, status=400)

    assert named in answer["error"]
    assert _status(client).step == "location"


@responses.activate
def test_a_save_of_a_stop_that_isnt_its_sources_saves_nothing(app, client, at_location):
    # A New York station's id, said to be TfL's: not the value of any result.
    body = {"postcode": POSTCODE["postcode"], "stops": [*TICKED, {"source": "tfl", "id": "MTA:127"}]}

    answer = _post(client, at_location, "save", body, status=400)

    assert "source" in answer["error"]
    assert _status(client).step == "location"
    with app.app_context():
        config = db.session.get_one(DeviceConfig, at_location)
        assert not config.postcode
        assert not config.tfl_stop_ids


@responses.activate
def test_a_save_takes_no_more_stops_than_are_offered(app, client, at_location):
    stops = [{"source": "tfl", "id": f"49000000{n}A"} for n in range(12)]

    assert _post(client, at_location, "save", {"postcode": POSTCODE["postcode"], "stops": stops})["stop_count"] == 10
    with app.app_context():
        assert db.session.get_one(DeviceConfig, at_location).tfl_stop_ids == [stop["id"] for stop in stops[:10]]


@responses.activate
def test_what_else_a_wizard_sends_is_ignored(client, at_location):
    # A field this server doesn't know, as a later wizard's might be: the rest is taken as it is.
    _postcodes_io_finds()

    assert _post(client, at_location, "near", POSITION | {"heading": 90}) == []
    assert _post(client, at_location, "save", {"postcode": POSTCODE["postcode"], "floor": 2}) == {
        "postcode": POSTCODE["postcode"],
        "place": None,
        "stop_count": 0,
    }


@responses.activate
def test_a_postcode_with_no_stops_near_is_saved_at_once(app, client, at_location, monkeypatch):
    _weather_is(monkeypatch)
    _postcodes_io_knows()
    _tfl_finds()

    answer = _post(client, at_location, "postcode", {"postcode": POSTCODE["postcode"]})

    assert answer == {
        "postcode": POSTCODE,
        "stations": [],
        "bus_stops": [],
        "saved": {"postcode": POSTCODE["postcode"], "place": "London", "stop_count": 0},
    }
    assert _status(client).step == "presence"


@responses.activate
def test_a_norwegian_postcode_has_no_stops_to_offer_and_is_saved_at_once(app, client, at_location, monkeypatch):
    # The contract's example of it: Oslo's 0150, where Kartverket has its first address.
    example = WIZARD["saved_at_once"]
    oslo = example["postcode"]
    address = {
        "representasjonspunkt": {"lat": oslo["latitude"], "lon": oslo["longitude"]},
        "kommunenavn": oslo["admin_district"].upper(),
    }
    responses.get(KARTVERKET, json={"adresser": [address]})
    _weather_is(monkeypatch, PLACE | {"name": example["saved"]["place"]})

    answer = _post(client, at_location, "postcode", {"postcode": oslo["postcode"]})

    assert answer == example
    SetupPostcodeAnswer.model_validate(answer)
    assert _status(client).step == "presence"
    with app.app_context():
        assert db.session.get_one(DeviceConfig, at_location).postcode == oslo["postcode"]


@responses.activate
def test_when_tfl_fails_the_postcode_is_saved_without_stops_logging_no_position(
    app, client, at_location, monkeypatch, caplog
):
    _weather_is(monkeypatch)
    _postcodes_io_knows()
    responses.get(f"{TFL}/StopPoint", status=500)

    with caplog.at_level(logging.DEBUG):
        answer = _post(client, at_location, "postcode", {"postcode": POSTCODE["postcode"]})

    assert (answer["stations"], answer["bus_stops"], answer["saved"]["stop_count"]) == ([], [], 0)
    assert str(POSTCODE["latitude"]) not in caplog.text


# --- the bike share ---------------------------------------------------------------------------------

POSTCODES_POSITION = {"latitude": POSTCODE["latitude"], "longitude": POSTCODE["longitude"]}
MIDTOWN = {"latitude": 40.758031, "longitude": -73.985469}
NOT_POSITIONS = [
    None,
    {"latitude": PHONE["latitude"]},
    {"latitude": PHONE["latitude"], "longitude": None},
    f"{PHONE['latitude']},{PHONE['longitude']}",
    [PHONE["latitude"], PHONE["longitude"]],
    {"latitude": 91, "longitude": PHONE["longitude"]},
    {"latitude": PHONE["latitude"], "longitude": -180.5},
    {"latitude": True, "longitude": PHONE["longitude"]},
    {"latitude": str(PHONE["latitude"]), "longitude": str(PHONE["longitude"])},
]


def _bikes_saved(app, device_id, bikes):
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).bikes = bikes
        db.session.commit()


def _bikes(app, device_id):
    with app.app_context():
        return db.session.get_one(DeviceConfig, device_id).bikes


def _subscribed(app):
    return app.extensions["redis"].sets.get(SUB_BIKES, set())


def _member(position):
    return bike_share.member(position["latitude"], position["longitude"])


def _no_stops_near(monkeypatch):
    _weather_is(monkeypatch)
    _postcodes_io_knows()
    _tfl_finds()


@responses.activate
def test_a_postcode_typed_puts_the_bike_share_at_its_position(app, client, at_location):
    body = {key: value for key, value in WIZARD["save_request"].items() if key != "phone_position"}

    _post(client, at_location, "save", body)

    assert _bikes(app, at_location) == {"enabled": True, "position": POSTCODES_POSITION}
    assert _subscribed(app) == {_member(POSTCODES_POSITION)}


@pytest.mark.parametrize("bikes", [None, {"enabled": False, "position": MIDTOWN}])
@responses.activate
def test_with_no_position_at_all_the_bike_share_stays_as_it_was(app, client, at_location, bikes):
    _bikes_saved(app, at_location, bikes)

    _post(client, at_location, "save", {"postcode": POSTCODE["postcode"], "stops": TICKED})

    assert _bikes(app, at_location) == bikes
    assert not _subscribed(app)


@pytest.mark.parametrize("call", ["save", "postcode"])
@pytest.mark.parametrize("phone", NOT_POSITIONS)
@responses.activate
def test_a_phone_position_that_isnt_one_is_none(app, client, at_location, monkeypatch, caplog, call, phone):
    _no_stops_near(monkeypatch)
    body = (
        WIZARD["save_request"] | {"phone_position": phone}
        if call == "save"
        else {"postcode": POSTCODE["postcode"], "phone_position": phone}
    )

    with caplog.at_level(logging.DEBUG):
        response = _api(client, at_location, f"location/{call}", body)

    assert response.status_code == 200, response.get_data(as_text=True)
    assert _bikes(app, at_location) == {"enabled": True, "position": POSTCODES_POSITION}
    for degree in (PHONE["latitude"], PHONE["longitude"]):
        assert str(degree) not in caplog.text
        assert str(degree) not in response.get_data(as_text=True)


@pytest.mark.parametrize("enabled", [True, False])
@responses.activate
def test_the_save_moves_the_bike_share_and_keeps_it_on_or_off(app, client, at_location, enabled):
    _bikes_saved(app, at_location, {"enabled": enabled, "position": MIDTOWN})

    _post(client, at_location, "save", WIZARD["save_request"])

    assert _bikes(app, at_location) == {"enabled": enabled, "position": PHONE}
    assert _subscribed(app) == ({_member(PHONE)} if enabled else set())


@pytest.mark.parametrize(("phone", "around"), [(PHONE, PHONE), (None, POSTCODES_POSITION)])
@responses.activate
def test_a_postcode_saved_at_once_puts_the_bike_share_around_the_phone_else_the_postcode(
    app, client, at_location, monkeypatch, phone, around
):
    _no_stops_near(monkeypatch)
    body = {"postcode": POSTCODE["postcode"]} | ({"phone_position": phone} if phone else {})
    SetupPostcodeRequest.model_validate(body)

    assert _post(client, at_location, "postcode", body)["saved"] is not None

    assert _bikes(app, at_location) == {"enabled": True, "position": around}
    assert _subscribed(app) == {_member(around)}
    assert ("v1:sub:changed", "") in app.extensions["redis"].published


@responses.activate
def test_the_save_holds_the_devices_lock_from_its_read_to_its_write(app, client, at_location):
    """A section's save while the location is saved waits for it, so it doesn't turn the bike share off unseen.

    Without the lock the location's save writes the bike share on again, as it read it before the section's save,
    though that save had been answered 200.
    """
    etag = client.get(CONFIG_URL, query_string={"device_id": at_location}).headers["ETag"]
    reading, go_on = threading.Event(), threading.Event()
    real = setup_location.save

    def read_then_saved(*args, **kwargs):
        reading.set()
        go_on.wait(timeout=5)
        return real(*args, **kwargs)

    def save_location():
        saver = app.test_client()
        saver.environ_base.update(client.environ_base)
        return _api(saver, at_location, "location/save", WIZARD["save_request"])

    def turn_bikes_off():
        saver = app.test_client()
        saver.environ_base.update(client.environ_base)
        return saver.put(
            f"{CONFIG_URL}/bikes",
            json={"enabled": False, "position": MIDTOWN},
            headers={"If-Match": etag},
            query_string={"device_id": at_location},
        )

    with patch.object(setup_location, "save", side_effect=read_then_saved), ThreadPoolExecutor(2) as pool:
        location = pool.submit(save_location)
        assert reading.wait(timeout=5)
        off = pool.submit(turn_bikes_off)
        # It waits for the location's save to commit; without the lock it would be done by now.
        with contextlib.suppress(TimeoutError):
            off.result(timeout=0.5)
        go_on.set()

    # The section's save reads the config the location's save made: its If-Match is stale.
    assert (location.result().status_code, off.result().status_code) == (200, 409)
    assert _bikes(app, at_location) == {"enabled": True, "position": PHONE}


@responses.activate
def test_a_refused_save_leaves_the_bike_share_and_says_nothing_of_the_phones_position(app, client, at_location, caplog):
    with caplog.at_level(logging.DEBUG):
        refused = _api(client, at_location, "location/save", WIZARD["save_request"] | {"postcode": "nowhere"})
        malformed = _api(client, at_location, "location/save", WIZARD["save_request"] | {"stops": ["940GZZLUKNG"]})

    assert (refused.status_code, malformed.status_code) == (422, 400)
    assert _bikes(app, at_location) is None
    for degree in (PHONE["latitude"], PHONE["longitude"]):
        assert str(degree) not in caplog.text
        assert str(degree) not in refused.get_data(as_text=True) + malformed.get_data(as_text=True)


# --- a ZIP code in the US -------------------------------------------------------------------------


def _in_us(app, device_id):
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).weather_country_code = "US"
        db.session.commit()


def test_zip_codes_found_near_the_phone_are_answered_as_they_were_found(client, at_location, monkeypatch):
    # The ZIP code the phone is in first, though the next one's centre is nearer (us_zips).
    found = [
        {"postcode": "10036", "latitude": 40.76, "longitude": -73.99, "distance": 420, "country": "US"},
        {"postcode": "10018", "latitude": 40.755, "longitude": -73.993, "distance": 120, "country": "US"},
    ]
    monkeypatch.setattr(setup_api, "_postcodes_near", lambda *_: found)

    assert _post(client, at_location, "near", POSITION) == found


def test_with_none_near_a_screen_whose_weather_is_in_the_us_is_still_answered_none(
    app, client, at_location, monkeypatch
):
    # What to call a postcode there is the step's own answer (GET location), not this one's.
    _in_us(app, at_location)
    monkeypatch.setattr(setup_api, "_postcodes_near", lambda *_: [])

    assert _post(client, at_location, "near", POSITION) == []
    assert client.get(f"/device/{at_location}/setup/api/location").get_json() == {"us": True}


def test_a_typed_zip_code_is_called_one_and_a_typed_postcode_a_postcode(app, client, at_location, monkeypatch):
    # Whatever the screen's weather says, what was typed tells.
    _in_us(app, at_location)
    monkeypatch.setattr(setup_api.setup_location, "find_postcode", lambda _: None)

    zip_code = _post(client, at_location, "postcode", {"postcode": "10036"}, status=422)
    postcode = _post(client, at_location, "postcode", {"postcode": "SE17 2PU"}, status=422)

    assert zip_code == WIZARD["errors"]["unknown"]["body"]
    assert postcode == {"error": "unknown", "us": False}


# --- after the setup: moving the touchscreen --------------------------------------------------------


@responses.activate
def test_after_the_setup_the_location_step_saves_the_same_and_the_setup_stays_done(app, client, set_up, monkeypatch):
    _weather_is(monkeypatch)
    _postcodes_io_finds(*({**postcode, "country": "England"} for postcode in EXAMPLE["near_postcodes"]))
    _postcodes_io_knows()
    _tfl_has(LONDON["stations"] + LONDON["bus_stops"])

    assert client.get(f"/device/{set_up}/setup/api/location").get_json() == WIZARD["located"]
    assert _post(client, set_up, "near", POSITION) == EXAMPLE["near_postcodes"]
    assert _post(client, set_up, "postcode", {"postcode": POSTCODE["postcode"]})["saved"] is None
    answer = _post(client, set_up, "save", WIZARD["save_request"])

    assert answer == WIZARD["saved"]
    with app.app_context():
        config = db.session.get_one(DeviceConfig, set_up)
        assert config.postcode == POSTCODE["postcode"]
        assert (config.weather_place_id, config.weather_location) == (PLACE["id"], "London")
        assert config.tfl_stop_ids == ["940GZZLUKNG", "490014501K"]
        assert config.bikes == {"enabled": True, "position": PHONE}
    assert _status(client).step == "done"
    saved = client.get("/api/devices/config", headers=_auth()).get_json()
    assert saved["notice_board"]["postcode"] == POSTCODE["postcode"]
    assert saved["bikes"] == {"enabled": True, "position": PHONE}


@responses.activate
def test_after_the_setup_a_postcode_with_no_stops_near_is_saved_and_the_setup_stays_done(
    app, client, set_up, monkeypatch
):
    _no_stops_near(monkeypatch)

    answer = _post(client, set_up, "postcode", {"postcode": POSTCODE["postcode"], "phone_position": PHONE})

    assert answer["saved"] == {"postcode": POSTCODE["postcode"], "place": "London", "stop_count": 0}
    assert _bikes(app, set_up) == {"enabled": True, "position": PHONE}
    assert _status(client).step == "done"


@responses.activate
def test_a_touchscreen_set_up_before_it_reported_its_setup_can_be_moved(app, client, monkeypatch):
    device_id = _paired(app, client)
    assert _save(client, device_id).status_code == 204
    _no_stops_near(monkeypatch)

    assert _post(client, device_id, "postcode", {"postcode": POSTCODE["postcode"]})["saved"] is not None


@pytest.mark.parametrize("call", ["save", "postcode"])
@responses.activate
def test_a_typed_postcode_far_from_the_phone_keeps_the_phones_position(app, client, set_up, monkeypatch, call):
    # None was offered near the phone, so the owner typed one: the touchscreen is where the phone is, all the same.
    asked = []
    monkeypatch.setattr(geoip, "place_near", lambda *position: asked.append(position) or geoip.Located("London", 0, 0))
    monkeypatch.setattr(setup_api.weather, "search_places", lambda _: [PLACE])
    _postcodes_io_knows()
    _tfl_finds()
    body = (
        {key: value for key, value in WIZARD["save_request"].items() if key != "stops"} | {"phone_position": MIDTOWN}
        if call == "save"
        else {"postcode": POSTCODE["postcode"], "phone_position": MIDTOWN}
    )

    assert _post(client, set_up, call, body)

    assert _bikes(app, set_up) == {"enabled": True, "position": MIDTOWN}
    assert asked == [(MIDTOWN["latitude"], MIDTOWN["longitude"])]
    assert _status(client).step == "done"


def test_skipping_after_the_setup_changes_nothing(app, client, set_up):
    assert _api(client, set_up, "location/skip").status_code == 204
    assert _status(client).step == "done"
