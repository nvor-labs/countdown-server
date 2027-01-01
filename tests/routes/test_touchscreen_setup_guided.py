"""Test a touchscreen's setup that Claude runs (`guided`): what the phone is asked for, what is done, and the stops.

It goes in whatever order suits, so nothing here follows the steps. The setup without Claude is in
test_touchscreen_setup_status.py and test_touchscreen_setup_api.py.
"""

import logging

import pytest
import responses
from countdown_api.models import SetupSaved, SetupStatus, SetupStops

from broker.clients.postcodes_io import API_BASE as POSTCODES_IO
from broker.db import db
from broker.models import Device, DeviceConfig, TouchscreenSetup
from broker.services import pairing, touchscreen_setup
from tests.routes.test_touchscreen_setup_api import (
    EXAMPLE,
    PHONE,
    POSITION,
    WIZARD,
    _postcodes_io_finds,
    _postcodes_io_knows,
    _tfl_finds,
    _tfl_has,
    _weather_is,
)
from tests.routes.test_touchscreen_setup_status import SETUP_URL, _api, _pair, _refused, _skip
from tests.routes.test_touchscreen_soloist import KEY
from tests.routes.test_touchscreens import TOUCHSCREEN, _auth, _registered

STOPS_URL = "/api/devices/setup/stops"
ASKED = TOUCHSCREEN["setup_guided_report"]
ALL = set(TOUCHSCREEN["setup_guided_done"]["done"])
EMAIL = WIZARD["login_email"]
CODE = WIZARD["login_code"]


def _report(client, body):
    response = client.put(SETUP_URL, json=body, headers=_auth())
    assert response.status_code == 200
    SetupStatus.model_validate(response.get_json())
    return response.get_json()


def _status(client):
    return client.get(SETUP_URL, headers=_auth()).get_json()


def _ask(client, kind, request_id="0123456789abcdef"):
    return _report(client, {"phone_request": {"id": request_id, "kind": kind}})


@pytest.fixture
def guided(app, client):
    """Return the id of a touchscreen whose setup Claude runs, just paired, with `client` its owner's phone."""
    device_id = _registered(app, client)
    assert _report(client, TOUCHSCREEN["setup_start"] | {"guided": True})["done"] == []
    _pair(app, client, device_id)
    return device_id


@pytest.fixture
def near_walworth(monkeypatch):
    """Have the phone be in Walworth, with its postcodes, its stops and London's weather."""
    _weather_is(monkeypatch)
    with responses.mock:
        _postcodes_io_finds(*({**postcode, "country": "England"} for postcode in EXAMPLE["near_postcodes"]))
        _postcodes_io_knows()
        _tfl_has(EXAMPLE["stops_near"])
        yield


# --- what the phone is asked for ------------------------------------------------------------------


def test_the_phone_is_asked_for_one_thing_until_it_has_left_it(client, guided):
    assert _report(client, ASKED) == TOUCHSCREEN["setup_guided_waiting"]
    # Its owner's phone reads the same.
    phone = client.get(SETUP_URL, query_string={"device_id": guided})
    assert phone.get_json() == TOUCHSCREEN["setup_guided_waiting"]

    assert _api(client, guided, "spotify/login-email", EMAIL).status_code == 204

    assert _status(client) == TOUCHSCREEN["setup_guided_answered"]
    # Reported once more, as when its answer was lost, it isn't asked again.
    assert _report(client, ASKED) == TOUCHSCREEN["setup_guided_answered"]


@pytest.mark.parametrize(
    ("kind", "other", "left"),
    [
        ("spotify_email", "spotify/login-code", "spotify/login-email"),
        ("spotify_email_known", "location/position", "spotify/login-email"),
        ("spotify_code", "spotify/login-email", "spotify/login-code"),
        ("location", "spotify/login-email", "location/position"),
    ],
)
@pytest.mark.usefixtures("near_walworth")
def test_only_what_a_request_asks_for_answers_it(client, guided, kind, other, left):
    bodies = {"spotify/login-email": EMAIL, "spotify/login-code": CODE, "location/position": POSITION}
    asked = _ask(client, kind)["phone_request"]

    assert _api(client, guided, other, bodies[other]).status_code in {200, 204}
    assert _status(client)["phone_request"] == asked

    assert _api(client, guided, left, bodies[left]).status_code in {200, 204}
    status = _status(client)
    assert "phone_request" not in status
    assert status["phone_answered"] == asked["id"]


@pytest.mark.usefixtures("near_walworth")
def test_a_typed_postcode_answers_the_location_once_it_is_saved(client, guided):
    _ask(client, "location")
    # With stops near it, nothing is saved yet: the phone saves it with none ticked.
    found = _api(client, guided, "location/postcode", WIZARD["postcode_request"]).get_json()
    assert found["saved"] is None
    assert _status(client)["phone_request"]["kind"] == "location"

    place = {key: found["postcode"][key] for key in ("postcode", "latitude", "longitude")}
    assert _api(client, guided, "location/save", place | {"stops": []}).status_code == 200

    status = _status(client)
    assert "phone_request" not in status
    assert "location" in status["done"]


def test_what_cant_be_taken_leaves_the_request_waiting(client, guided):
    _ask(client, "spotify_code")

    assert _refused(_api(client, guided, "spotify/login-code", {"code": "12"}), "invalid")

    assert _status(client)["phone_request"]["kind"] == "spotify_code"


def test_a_new_request_takes_the_place_of_the_last_and_null_takes_it_back(client, guided):
    _ask(client, "spotify_email", "0" * 16)
    asked = _ask(client, "location", "1" * 16)
    assert asked["phone_request"] == {"id": "1" * 16, "kind": "location"}
    # A report that says nothing of it leaves it.
    assert _report(client, {"soloist_signed_in": False})["phone_request"]["id"] == "1" * 16

    withdrawn = _report(client, {"phone_request": None})

    assert "phone_request" not in withdrawn
    assert "phone_answered" not in withdrawn


@pytest.mark.usefixtures("guided")
@pytest.mark.parametrize("wrong", [{"id": "1", "kind": "location"}, {"id": "1" * 16, "kind": "a_key"}, "location"])
def test_a_request_that_isnt_one_is_refused(client, wrong):
    assert client.put(SETUP_URL, json={"phone_request": wrong}, headers=_auth()).status_code == 400


def test_a_request_goes_with_the_touchscreens_owner(app, client, guided, cli):
    _ask(client, "spotify_email")
    with app.app_context():
        pairing.claim(db.session.get_one(Device, guided), "someone-new")
        db.session.commit()
    # It is guided still: that is the touchscreen's own.
    status = _status(client)
    assert (status["guided"], status["done"]) == (True, ["account"])
    assert "phone_request" not in status

    _ask(client, "location")
    assert cli("unpair", guided).exit_code == 0
    assert "phone_request" not in _status(client)


def test_nothing_the_phone_leaves_is_answered_or_logged(client, guided, caplog):
    with caplog.at_level(logging.DEBUG):
        for kind, path, body in (
            ("spotify_email", "login-email", EMAIL),
            ("spotify_code", "login-code", CODE),
        ):
            _ask(client, kind)
            _api(client, guided, f"spotify/{path}", body)
        said = client.get(SETUP_URL, headers=_auth()).get_data(as_text=True)
    for private in (EMAIL["email"], CODE["code"]):
        assert private not in said
        assert private not in caplog.text


# --- any order --------------------------------------------------------------------------------------


@pytest.mark.usefixtures("near_walworth")
def test_the_location_and_the_email_can_come_at_any_time(client, guided):
    client.environ_base["HTTP_REMOTE_EMAIL"] = EMAIL["email"]
    assert _status(client)["step"] == "spotify"
    assert client.get(f"/device/{guided}/setup/api/location").get_json() == {"us": False}
    assert _api(client, guided, "location/near", POSITION).status_code == 200
    assert _api(client, guided, "location/postcode", WIZARD["postcode_request"]).status_code == 200

    # And the email the owner is signed in with, once Spotify's step is behind it.
    _report(client, {"spotify_signed_in": True})
    assert _api(client, guided, "spotify").get_json()["email"] == EMAIL["email"]


def test_the_location_cant_be_skipped_until_the_setup_has_finished(app, client, guided):
    assert _refused(_skip(client, guided), "not_at_step")
    assert "location" not in _status(client)["done"]
    with app.app_context():
        assert db.session.get_one(TouchscreenSetup, guided).location_done_at is None


def test_a_location_skipped_before_claude_took_over_isnt_done(app, client):
    device_id = _registered(app, client)
    _report(client, TOUCHSCREEN["setup_start"])
    _pair(app, client, device_id)
    assert _skip(client, device_id).status_code == 204

    assert "location" not in _report(client, {"guided": True})["done"]


@pytest.mark.usefixtures("near_walworth")
def test_it_finishes_only_with_every_part_done(client, guided):
    finish = TOUCHSCREEN["setup_finish"]
    _api(client, guided, "soloist-key", {"api_key": KEY})
    _report(client, TOUCHSCREEN["setup_spotify_report"] | TOUCHSCREEN["setup_soloist_report"])

    unfinished = _report(client, finish)

    assert _sorted(unfinished) == _sorted(TOUCHSCREEN["setup_guided_unfinished"])
    # Everything done isn't finished either, until the touchscreen says so again: the phone may be asked for more.
    _api(client, guided, "location/position", POSITION)
    ready = _status(client)
    assert set(ready["done"]) == ALL
    assert ready["step"] != "done"
    assert _sorted(_report(client, finish)) == _sorted(TOUCHSCREEN["setup_guided_done"])
    assert _skip(client, guided).status_code == 204


def _sorted(status):
    return status | {"done": sorted(status["done"])}


@pytest.mark.usefixtures("near_walworth")
def test_a_part_that_stops_being_true_drops_out(client, guided):
    _api(client, guided, "soloist-key", {"api_key": KEY})
    _api(client, guided, "location/position", POSITION)
    done = {"spotify_signed_in": True, "soloist_signed_in": True, "phone_paired": True}
    assert set(_report(client, done)["done"]) == ALL

    assert set(_report(client, {"phone_paired": False, "finished": True})["done"]) == ALL - {"presence"}

    assert _status(client)["step"] == "presence"


# --- the phone's position ---------------------------------------------------------------------------


@pytest.mark.usefixtures("near_walworth")
def test_the_phones_position_is_saved_as_the_postcode_nearest_it(app, client, guided):
    answer = _api(client, guided, "location/position", POSITION)

    assert (answer.status_code, answer.get_json()) == (200, WIZARD["position_saved"])
    SetupSaved.model_validate(answer.get_json())
    assert answer.headers["Cache-Control"] == "no-store"
    with app.app_context():
        config = db.session.get_one(DeviceConfig, guided)
        assert (config.postcode, config.weather_location) == ("SE17 2PU", "London")
        assert config.bikes == {"enabled": True, "position": PHONE}
        assert config.tfl_stop_ids == []


@responses.activate
def test_a_position_with_no_postcode_near_or_that_cant_be_looked_up_saves_nothing(client, guided, caplog):
    oslo = {"latitude": 59.91, "longitude": 10.75}
    with caplog.at_level(logging.DEBUG):
        assert _refused(_api(client, guided, "location/position", {"latitude": 91, "longitude": 0}), "no_position")
        _postcodes_io_finds()
        assert _refused(_api(client, guided, "location/position", oslo), "no_postcode")
        responses.replace(responses.GET, f"{POSTCODES_IO}/postcodes", status=503)
        unavailable = _api(client, guided, "location/position", oslo)
        assert (unavailable.status_code, unavailable.get_json()["error"]) == (422, "unavailable")
    assert "location" not in _status(client)["done"]
    assert "59.91" not in caplog.text


@responses.activate
def test_a_setup_that_isnt_guided_takes_a_position_only_at_its_step(app, client):
    device_id = _registered(app, client)
    _report(client, TOUCHSCREEN["setup_start"])
    _pair(app, client, device_id)

    assert _refused(_api(client, device_id, "location/position", POSITION), "not_at_step")
    assert len(responses.calls) == 0


# --- the stops --------------------------------------------------------------------------------------


@pytest.mark.usefixtures("near_walworth")
def test_the_stops_near_it_are_offered_and_the_ones_they_use_saved(app, client, guided):
    _api(client, guided, "location/position", POSITION)

    offered = client.get(STOPS_URL, headers=_auth())

    assert offered.headers["Cache-Control"] == "no-store"
    SetupStops.model_validate(offered.get_json())
    # The borough and half the postcode; never the whole one, or a position.
    assert offered.get_json() == TOUCHSCREEN["setup_stops"]

    saved = client.put(STOPS_URL, json=TOUCHSCREEN["setup_stops_save"], headers=_auth())

    assert (saved.status_code, saved.get_data()) == (204, b"")
    with app.app_context():
        assert db.session.get_one(DeviceConfig, guided).tfl_stop_ids == ["940GZZLUKNG", "490014501K"]
    # Saved again, they take the place of those.
    assert client.put(STOPS_URL, json={"stops": []}, headers=_auth()).status_code == 204
    with app.app_context():
        assert db.session.get_one(DeviceConfig, guided).tfl_stop_ids == []


@pytest.mark.usefixtures("near_walworth")
def test_only_stops_just_offered_are_saved(app, client, guided):
    _api(client, guided, "location/position", POSITION)
    save = TOUCHSCREEN["setup_stops_save"]
    assert client.put(STOPS_URL, json=save, headers=_auth()).status_code == 400
    client.get(STOPS_URL, headers=_auth())

    elsewhere = {"stops": [*save["stops"], {"source": "tfl", "id": "940GZZLUOXC"}]}

    assert client.put(STOPS_URL, json=elsewhere, headers=_auth()).status_code == 400
    assert client.put(STOPS_URL, json={"stops": save["stops"] * 6}, headers=_auth()).status_code == 400
    with app.app_context():
        assert db.session.get_one(DeviceConfig, guided).tfl_stop_ids == []


@pytest.mark.usefixtures("guided")
def test_there_are_no_stops_before_there_is_a_location(client):
    assert client.get(STOPS_URL, headers=_auth()).status_code == 409


@responses.activate
def test_a_norwegian_postcode_is_said_whole_and_a_lookup_that_fails_is_a_502(app, client, guided, monkeypatch):
    with app.app_context():
        db.session.get_one(DeviceConfig, guided).postcode = "0150"
        db.session.commit()
        touchscreen_setup.location_done(guided)
    place = WIZARD["saved_at_once"]["postcode"]
    monkeypatch.setattr("broker.services.setup_location.postcode_place", lambda _: place)
    _tfl_finds()
    assert client.get(STOPS_URL, headers=_auth()).get_json() == {
        "area": "Oslo",
        "postcode_area": "0150",
        "stations": [],
        "bus_stops": [],
    }

    monkeypatch.setattr("broker.services.setup_location.postcode_place", lambda _: None)
    assert client.get(STOPS_URL, headers=_auth()).status_code == 502


@pytest.mark.usefixtures("near_walworth")
def test_one_that_is_unpaired_no_longer_says_where_its_last_owner_is(client, guided, cli):
    _api(client, guided, "location/position", POSITION)
    assert client.get(STOPS_URL, headers=_auth()).status_code == 200

    assert cli("unpair", guided).exit_code == 0

    assert client.get(STOPS_URL, headers=_auth()).status_code == 409
    assert "location" not in _status(client)["done"]


def test_only_a_touchscreen_someone_owns_has_stops(app, client, register_device):
    _, secret = register_device()
    _registered(app, client)
    _report(client, {"guided": True})

    for auth in (_auth(secret), _auth()):
        assert client.get(STOPS_URL, headers=auth).status_code == 409
        assert client.put(STOPS_URL, json={"stops": []}, headers=auth).status_code == 403
    assert client.get(STOPS_URL).status_code == 401
