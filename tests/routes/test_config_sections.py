"""Test a device's config a section at a time: its version (ETag), PUT /api/devices/config/<section>, and If-Match.

A touchscreen saves its own sections with its secret; the settings site saves any of its owner's devices' with the
login and ?device_id=. Every save is one section whole, checked against the device type's model, and needs the
version the change was made to: a stale one is a 409, and nothing is saved.
"""

import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_api.models import ConfigVersion, PlaceSearchResult, StopSearchResult, TouchscreenConfig
from pydantic import TypeAdapter

from broker.clients import binable, kartverket, weather
from broker.db import db
from broker.models import Device, DeviceConfig
from broker.routes import devices
from broker.services import config_sections, device_locks, pairing, registration
from tests.conftest import name_screen

TOUCHSCREEN = fixtures.load("touchscreen.json")
SECRET = TOUCHSCREEN["registration"]["secret"]
CONFIG_URL = "/api/devices/config"
HOME_ASSISTANT = TOUCHSCREEN["config"]["lights"]["home_assistant_url"]
OSLO = {
    "id": 3143244,
    "name": "Oslo",
    "admin1": "Oslo",
    "country": "Norway",
    "country_code": "NO",
    "latitude": 59.91273,
    "longitude": 10.74609,
    "label": "Oslo, Norway",
}


def _auth(secret=SECRET):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def touchscreen(app, client):
    """Register the contract's touchscreen and pair the client's user with it; return its device id."""
    device_id = client.post("/api/devices/register", json=TOUCHSCREEN["registration"]).get_json()["device_id"]
    with app.app_context():
        name_screen(device_id)
        code = pairing.issue_code(device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302
    return device_id


def _version(client, **kwargs):
    response = client.get(CONFIG_URL, **kwargs)
    assert response.status_code == 200
    return response.headers["ETag"]


def _save(client, section, body, etag, **kwargs):
    headers = {**kwargs.pop("headers", {}), "If-Match": etag}
    return client.put(f"{CONFIG_URL}/{section}", json=body, headers=headers, **kwargs)


# --- the version -------------------------------------------------------------------------------------


def test_the_config_comes_with_its_version(app, client, touchscreen):
    response = client.get(CONFIG_URL, headers=_auth())

    with app.app_context():
        expected = config_sections.version(db.session.get_one(DeviceConfig, touchscreen))
    assert response.headers["ETag"] == expected
    TypeAdapter(ConfigVersion).validate_python(expected)


def test_an_unchanged_config_is_a_304(client, touchscreen):
    etag = _version(client, headers=_auth())

    response = client.get(CONFIG_URL, headers={**_auth(), "If-None-Match": etag})

    assert (response.status_code, response.headers["ETag"], response.data) == (304, etag, b"")
    assert client.get(CONFIG_URL, headers={**_auth(), "If-None-Match": '"stale"'}).status_code == 200


def test_the_version_changes_with_any_save(client, touchscreen):
    before = _version(client, headers=_auth())

    client.post(f"/device/{touchscreen}", data={"theme": "night", "postcode": "", "weather_location": ""})

    assert _version(client, headers=_auth()) != before


def test_the_settings_site_reads_its_owners_device_by_id(client, anonymous_client, touchscreen, register_device):
    assert client.get(CONFIG_URL, query_string={"device_id": touchscreen}).get_json()["device_id"] == touchscreen
    # Not theirs (registered, but nobody's), no id, and no login.
    other, _ = register_device("another-very-long-device-secret")
    assert client.get(CONFIG_URL, query_string={"device_id": other}).status_code == 404
    assert client.get(CONFIG_URL).status_code == 400
    assert anonymous_client.get(CONFIG_URL, query_string={"device_id": touchscreen}).status_code == 401


# --- a section's save --------------------------------------------------------------------------------


def test_a_touchscreen_saves_one_section_whole(app, client, touchscreen):
    etag = _version(client, headers=_auth())
    style = {"skin": "night", "colour": "plum", "dynamic": True}

    response = _save(client, "style", style, etag, headers=_auth())

    assert response.status_code == 200
    assert response.get_json()["style"] == style
    assert response.headers["ETag"] not in {etag, None}
    assert _version(client, headers=_auth()) == response.headers["ETag"]
    with app.app_context():
        config = db.session.get_one(DeviceConfig, touchscreen)
        assert (config.theme, config.theme_colour, config.theme_dynamic) == ("night", "plum", True)


def test_a_touchscreen_saves_how_it_shows_lyrics(app, client, touchscreen):
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["lyrics"] == {"size": "medium", "align": "left"}
    etag = _version(client, headers=_auth())

    response = _save(client, "lyrics", {"size": "x-large", "align": "center"}, etag, headers=_auth())

    assert (response.status_code, response.get_json()["lyrics"]) == (200, {"size": "x-large", "align": "center"})
    with app.app_context():
        config = db.session.get_one(DeviceConfig, touchscreen)
        assert (config.lyrics_size, config.lyrics_align) == ("x-large", "center")
    refused = _save(client, "lyrics", {"size": "huge", "align": "left"}, response.headers["ETag"], headers=_auth())
    assert refused.status_code == 400


def test_a_touchscreen_saves_how_soon_it_mentions_a_holiday(app, client, touchscreen):
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["holidays"] == {"days_ahead": 7}
    etag = _version(client, headers=_auth())

    response = _save(client, "holidays", {"days_ahead": 4}, etag, headers=_auth())

    assert (response.status_code, response.get_json()["holidays"]) == (200, {"days_ahead": 4})
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).holidays_days_ahead == 4
    refused = _save(client, "holidays", {"days_ahead": 31}, response.headers["ETag"], headers=_auth())
    assert refused.status_code == 400


def test_a_touchscreen_saves_the_lights_it_may_control(app, client, touchscreen):
    lights = TOUCHSCREEN["save"]["lights"]
    # None until they're chosen, as a config from before lights reads.
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["lights"] is None
    etag = _version(client, headers=_auth())

    response = _save(client, "lights", lights, etag, headers=_auth())

    # As sent, in their order: a light without a name of its own has no `name`.
    assert (response.status_code, response.get_json()["lights"]) == (200, lights)
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["lights"] == lights
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).lights == lights
    # The address alone is still a section: no light yet, but where Home Assistant is.
    alone = {"home_assistant_url": "https://home.example:8123", "entities": []}
    response = _save(client, "lights", alone, response.headers["ETag"], headers=_auth())
    assert (response.status_code, response.get_json()["lights"]) == (200, alone)


def test_null_lights_turns_a_touchscreens_light_controls_off(app, client, touchscreen):
    saved = _save(client, "lights", TOUCHSCREEN["save"]["lights"], _version(client, headers=_auth()), headers=_auth())

    # A JSON null, which the test client only sends spelled out.
    null = {"data": b"null", "content_type": "application/json"}
    response = client.put(f"{CONFIG_URL}/lights", headers={**_auth(), "If-Match": saved.headers["ETag"]}, **null)

    assert (response.status_code, response.get_json()["lights"]) == (200, None)
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).lights is None
    # Only lights: another section's null, or a body that isn't JSON, is refused as before.
    etag = response.headers["ETag"]
    assert client.put(f"{CONFIG_URL}/lyrics", headers={**_auth(), "If-Match": etag}, **null).status_code == 400
    refused = client.put(f"{CONFIG_URL}/lights", headers={**_auth(), "If-Match": etag}, **{**null, "data": b"nul"})
    assert refused.status_code == 400


def test_the_settings_site_saves_a_touchscreens_lights(client, touchscreen):
    query = {"device_id": touchscreen}
    lights = TOUCHSCREEN["save"]["lights"]

    response = _save(client, "lights", lights, _version(client, query_string=query), query_string=query)

    assert (response.status_code, response.get_json()["lights"]) == (200, lights)


def test_a_config_from_before_lights_reads_as_it_did(app, client, touchscreen):
    with app.app_context():
        # As migration 0048 leaves every device there was: no lights.
        assert db.session.get_one(DeviceConfig, touchscreen).lights is None

    body = client.get(CONFIG_URL, headers=_auth()).get_json()

    # Null, which the contract reads as left out: no light controls. The rest is the config as it was.
    assert body["lights"] is None
    older = {key: value for key, value in body.items() if key != "lights"}
    assert TouchscreenConfig.model_validate(older) == TouchscreenConfig.model_validate(body)
    assert TouchscreenConfig.model_validate(older).lights is None


@pytest.mark.parametrize(
    "address",
    [
        "homeassistant.local:8123",
        "ftp://homeassistant.local",
        "http://",
        "http://homeassistant.local:port",
        "http://home assistant.local",
        "https://owner:secret@homeassistant.local:8123",
        "http://homeassistant.local:8123/?token=secret",
        "http://homeassistant.local:8123/#lights",
        f"http://homeassistant.local/{'a' * 200}",
    ],
)
def test_lights_at_an_address_that_isnt_a_home_assistants_are_refused(app, client, touchscreen, address):
    etag = _version(client, headers=_auth())

    response = _save(client, "lights", {"home_assistant_url": address, "entities": []}, etag, headers=_auth())

    assert response.status_code == 400
    assert "Home Assistant address" in response.get_json()["error"]
    # Never quoted back: an address may have been typed with a login in it.
    assert "secret" not in response.get_json()["error"]
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).lights is None


def test_an_epaper_screen_has_no_lights_section(paired_client):
    client, device_id, _ = paired_client
    query = {"device_id": device_id}
    etag = _version(client, query_string=query)

    response = _save(client, "lights", TOUCHSCREEN["save"]["lights"], etag, query_string=query)

    assert response.status_code == 404
    assert "lights" not in client.get(CONFIG_URL, query_string=query).get_json()


# device_bikes.json's Midtown touchscreen's bike share, and the v1:sub:bikes member it rounds to (bikes.json's key).
BIKES = fixtures.load("device_bikes.json")["devices"][0]["bikes_config"]
BIKES_MEMBER = "40.7580,-73.9855"
SUB_BIKES = store_keys.subscription(store_keys.BIKES)


def test_a_touchscreen_saves_its_bike_share_and_is_subscribed_at_its_rounded_position(app, client, touchscreen):
    # None until it's set, as a config from before bike share reads.
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["bikes"] is None
    etag = _version(client, headers=_auth())

    response = _save(client, "bikes", BIKES, etag, headers=_auth())

    # The position as sent: only the member it's subscribed under is rounded.
    assert (response.status_code, response.get_json()["bikes"]) == (200, BIKES)
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).bikes == BIKES
    assert app.extensions["redis"].sets[SUB_BIKES] == {BIKES_MEMBER}
    # Switched off, it keeps its position for next time, and isn't subscribed any more.
    off = {**BIKES, "enabled": False}
    response = _save(client, "bikes", off, response.headers["ETag"], headers=_auth())
    assert (response.status_code, response.get_json()["bikes"]) == (200, off)
    assert SUB_BIKES not in app.extensions["redis"].sets


def test_bike_share_left_out_of_a_section_is_on_with_no_position(app, client, touchscreen):
    response = _save(client, "bikes", {}, _version(client, headers=_auth()), headers=_auth())

    assert (response.status_code, response.get_json()["bikes"]) == (200, {"enabled": True, "position": None})
    assert SUB_BIKES not in app.extensions["redis"].sets


def test_null_bikes_turns_a_touchscreens_bike_share_off(app, client, touchscreen):
    saved = _save(client, "bikes", BIKES, _version(client, headers=_auth()), headers=_auth())
    null = {"data": b"null", "content_type": "application/json"}

    response = client.put(f"{CONFIG_URL}/bikes", headers={**_auth(), "If-Match": saved.headers["ETag"]}, **null)

    assert (response.status_code, response.get_json()["bikes"]) == (200, None)
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).bikes is None
    assert SUB_BIKES not in app.extensions["redis"].sets


@pytest.mark.parametrize(
    "bikes",
    [
        {"enabled": True, "position": {"latitude": 91, "longitude": 0}},
        {"enabled": True, "position": {"latitude": 0, "longitude": -180.5}},
        {"enabled": True, "position": {"latitude": 51.5}},
        {"enabled": True, "position": {"latitude": 51.5, "longitude": 0, "accuracy": 10}},
        {"enabled": True, "position": "40.7580,-73.9855"},
    ],
)
def test_a_bike_share_the_contract_doesnt_allow_is_refused(app, client, touchscreen, bikes):
    response = _save(client, "bikes", bikes, _version(client, headers=_auth()), headers=_auth())

    assert response.status_code == 400
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).bikes is None


def test_the_settings_site_saves_a_touchscreens_bike_share(client, touchscreen):
    query = {"device_id": touchscreen}

    response = _save(client, "bikes", BIKES, _version(client, query_string=query), query_string=query)

    assert (response.status_code, response.get_json()["bikes"]) == (200, BIKES)


def test_an_epaper_screen_has_no_bike_share_section(paired_client):
    client, device_id, _ = paired_client
    query = {"device_id": device_id}
    etag = _version(client, query_string=query)

    response = _save(client, "bikes", BIKES, etag, query_string=query)

    assert response.status_code == 404
    assert "bikes" not in client.get(CONFIG_URL, query_string=query).get_json()


def test_a_touchscreen_groups_its_arrivals_by_route_and_a_save_without_the_switch_keeps_it(app, client, touchscreen):
    arrivals = client.get(CONFIG_URL, headers=_auth()).get_json()["arrivals"]
    assert arrivals["group_by_route"] is False
    etag = _version(client, headers=_auth())

    response = _save(client, "arrivals", {**arrivals, "group_by_route": True}, etag, headers=_auth())

    assert (response.status_code, response.get_json()["arrivals"]["group_by_route"]) == (200, True)
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).arrivals_group_by_route
    # An older kiosk saves its stops without the switch.
    response = _save(client, "arrivals", {"stops": arrivals["stops"]}, response.headers["ETag"], headers=_auth())
    assert response.get_json()["arrivals"]["group_by_route"] is True


def test_a_touchscreen_saves_which_parcels_it_shows_and_a_switch_alone_keeps_them(app, client, touchscreen):
    etag = _version(client, headers=_auth())

    window = {"enabled": False, "days_ahead": 2, "kept_hours": 24}
    response = _save(client, "parcels", window, etag, headers=_auth())

    assert (response.status_code, response.get_json()["parcels"]) == (200, window)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, touchscreen)
        assert (config.parcels_days_ahead, config.parcels_kept_hours) == (2, 24)
    # An older kiosk sends only the switch; null is any day.
    response = _save(client, "parcels", {"enabled": False}, response.headers["ETag"], headers=_auth())
    assert response.get_json()["parcels"] == window
    response = _save(client, "parcels", {**window, "days_ahead": None}, response.headers["ETag"], headers=_auth())
    assert response.get_json()["parcels"]["days_ahead"] is None
    refused = _save(client, "parcels", {**window, "kept_hours": 3}, response.headers["ETag"], headers=_auth())
    assert refused.status_code == 400


def test_a_touchscreen_saves_its_brightness_and_quiet_hours(app, client, touchscreen):
    etag = _version(client, headers=_auth())
    # Quiet from 23:30 to 06:15: an end before the start runs past midnight.
    display = {"sleep_minutes": 15, "brightness": 30, "quiet_hours": {"on": True, "start": 1410, "end": 375}}

    response = _save(client, "display", display, etag, headers=_auth())

    assert (response.status_code, response.get_json()["display"]) == (200, display)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, touchscreen)
        assert (config.screen_sleep_minutes, config.screen_brightness) == (15, 30)
        assert (config.quiet_hours_on, config.quiet_hours_start, config.quiet_hours_end) == (True, 1410, 375)
    # An older kiosk sends only the screen sleep: the rest stays as saved.
    response = _save(client, "display", {"sleep_minutes": 2}, response.headers["ETag"], headers=_auth())
    assert response.get_json()["display"] == {**display, "sleep_minutes": 2}
    # Off keeps the times.
    off = {**display, "quiet_hours": {**display["quiet_hours"], "on": False}}
    response = _save(client, "display", off, response.headers["ETag"], headers=_auth())
    assert response.get_json()["display"] == off


def test_a_flat_field_is_a_section_of_its_own(client, touchscreen):
    etag = _version(client, headers=_auth())

    response = _save(client, "clock_format", "12h", etag, headers=_auth())

    assert (response.status_code, response.get_json()["clock_format"]) == (200, "12h")


def test_a_save_needs_the_version_it_was_made_to(app, client, touchscreen):
    etag = _version(client, headers=_auth())
    assert _save(client, "display", {"sleep_minutes": 30}, etag, headers=_auth()).status_code == 200

    # Made to the version before that save: someone else's change would be lost, so nothing is saved.
    stale = _save(client, "style", {"skin": "night", "colour": "navy"}, etag, headers=_auth())
    missing = client.put(f"{CONFIG_URL}/style", json={"skin": "night", "colour": "navy"}, headers=_auth())

    assert (stale.status_code, missing.status_code) == (409, 428)
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).theme != "night"


@pytest.mark.parametrize(
    ("saved_by", "hook"),
    [
        ("the touchscreen, a section", "_set_section"),
        ("the settings site, a section", "_set_section"),
        ("the touchscreen, whole", "_save_own"),
    ],
)
def test_two_saves_at_once_of_one_version_save_only_one(app, client, touchscreen, saved_by, hook):
    """The broker's threads (gunicorn.conf.py) take both at once: the second waits, then is a 409, not saved over."""
    etag = _version(client, headers=_auth())
    whole = client.get(CONFIG_URL, headers=_auth()).get_json()
    # Each save waits here, past its If-Match check, until the other gets here too or a second has gone by: so two
    # saves that both pass the check save over each other, and one that waits for the other to commit is a 409.
    both_checked = threading.Barrier(2, timeout=1)
    real = getattr(devices, hook)

    def checked_then_saved(*args, **kwargs):
        with contextlib.suppress(threading.BrokenBarrierError):
            both_checked.wait()
        return real(*args, **kwargs)

    def save(colour):
        style = {"skin": "night", "colour": colour, "dynamic": False}
        saver = app.test_client()
        saver.environ_base.update(client.environ_base)
        if saved_by == "the touchscreen, whole":
            return saver.put(CONFIG_URL, json={**whole, "style": style}, headers={**_auth(), "If-Match": etag})
        if saved_by == "the settings site, a section":
            return _save(saver, "style", style, etag, query_string={"device_id": touchscreen})
        return _save(saver, "style", style, etag, headers=_auth())

    with patch.object(devices, hook, side_effect=checked_then_saved), ThreadPoolExecutor(2) as pool:
        plum, navy = pool.map(save, ["plum", "navy"])

    assert sorted([plum.status_code, navy.status_code]) == [200, 409]
    saved = (plum if plum.status_code == 200 else navy).get_json()["style"]["colour"]
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).theme_colour == saved


def test_a_settings_form_saved_while_a_section_was_being_set_makes_that_section_stale(app, client, touchscreen):
    """A section is set without the device's lock (device_locks.save), so a form's save can commit meanwhile.

    The section's save then finds the config changed under it, and is a 409 rather than writing over the form's.
    """
    etag = _version(client, headers=_auth())
    checked, go_on = threading.Event(), threading.Event()
    real = devices._set_section

    def checked_then_saved(*args, **kwargs):
        checked.set()
        go_on.wait(timeout=5)
        return real(*args, **kwargs)

    def save_section():
        return _save(
            app.test_client(), "style", {"skin": "night", "colour": "navy", "dynamic": False}, etag, headers=_auth()
        )

    def save_form():
        saver = app.test_client()
        saver.environ_base.update(client.environ_base)
        return saver.post(f"/device/{touchscreen}", data={"theme": "night", "theme_colour": "plum"})

    with patch.object(devices, "_set_section", side_effect=checked_then_saved), ThreadPoolExecutor(2) as pool:
        section = pool.submit(save_section)
        assert checked.wait(timeout=5)
        # Not held up by the section's lookups.
        assert pool.submit(save_form).result(timeout=5).status_code == 302
        go_on.set()

    assert section.result().status_code == 409
    with app.app_context():
        assert db.session.get_one(DeviceConfig, touchscreen).theme_colour == "plum"


@pytest.mark.parametrize(
    ("section", "body"),
    [
        ("style", {"skin": "dusk", "colour": "plum"}),
        ("style", {"orientation": "vertical", "drawing": "airy", "weather": "columns", "layout": None}),
        ("display", {"sleep_minutes": 10}),
        ("display", {"sleep_minutes": 5, "brightness": 9}),
        ("display", {"sleep_minutes": 5, "brightness": 101}),
        ("display", {"sleep_minutes": 5, "brightness": 50.5}),
        ("display", {"sleep_minutes": 5, "quiet_hours": {"on": True, "start": 1320}}),
        ("display", {"sleep_minutes": 5, "quiet_hours": {"on": True, "start": -1, "end": 420}}),
        ("display", {"sleep_minutes": 5, "quiet_hours": {"on": True, "start": 1320, "end": 1440}}),
        ("display", None),
        ("clock_format", "25h"),
        ("arrivals", {"stops": [{"source": "tfl"}]}),
        ("lights", {"entities": []}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"name": "Kitchen"}]}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"entity_id": "sensor.kitchen"}]}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"entity_id": "light.Kitchen"}]}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"entity_id": "light.kitchen", "name": ""}]}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"entity_id": "light.k", "name": "x" * 41}]}),
        ("lights", {"home_assistant_url": HOME_ASSISTANT, "entities": [{"entity_id": "light.kitchen"}] * 33}),
        ("lights", "http://homeassistant.local:8123"),
    ],
)
def test_a_section_its_types_model_refuses_is_a_400(app, client, touchscreen, section, body):
    etag = _version(client, headers=_auth())

    assert _save(client, section, body, etag, headers=_auth()).status_code == 400
    assert _version(client, headers=_auth()) == etag


@pytest.mark.parametrize("section", ["interval", "timezone", "device_id", "width", "format", "nothing"])
def test_only_a_types_sections_can_be_saved(client, touchscreen, section):
    etag = _version(client, headers=_auth())

    assert _save(client, section, {}, etag, headers=_auth()).status_code == 404


def test_an_epaper_screen_has_no_display_section(paired_client):
    client, device_id, _ = paired_client
    etag = _version(client, query_string={"device_id": device_id})

    response = _save(client, "display", {"sleep_minutes": 5}, etag, query_string={"device_id": device_id})

    assert response.status_code == 404


def test_a_device_saves_its_own_config_only_as_a_paired_touchscreen(client, paired_client):
    _, _, epaper_secret = paired_client
    etag = _version(client, headers=_auth(epaper_secret))

    response = _save(client, "clock_format", "12h", etag, headers=_auth(epaper_secret))

    assert response.status_code == 403


def test_an_unpaired_touchscreen_cant_save(app, client):
    client.post("/api/devices/register", json=TOUCHSCREEN["registration"])
    etag = _version(client, headers=_auth())

    assert _save(client, "clock_format", "12h", etag, headers=_auth()).status_code == 403


def test_the_settings_site_saves_an_epaper_screens_sections(app, paired_client, fake_redis):
    client, device_id, _ = paired_client
    site = {"query_string": {"device_id": device_id}}
    etag = _version(client, **site)
    style = {"orientation": "vertical", "drawing": "card", "weather": "poster", "layout": None}

    saved = _save(client, "style", style, etag, **site)
    arrivals = {"stops": [{"source": "tfl", "id": "490000077E"}, {"source": "entur", "id": "NSR:Quay:7333"}]}
    saved = _save(client, "arrivals", arrivals, saved.headers["ETag"], **site)

    assert saved.status_code == 200
    assert (saved.get_json()["style"], saved.get_json()["arrivals"]) == (style, {**arrivals, "group_by_route": False})
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        assert (config.orientation, config.style, config.weather_design) == ("vertical", "card", "poster")
    # Published as a save on the page is: the stops' subscriptions, and a render queued.
    assert fake_redis.sets["v1:sub:tfl"] == {"490000077E"}
    assert fake_redis.sets["v1:sub:entur"] == {"NSR:Quay:7333"}


def test_a_stop_whose_source_isnt_its_ids_is_refused(paired_client):
    client, device_id, _ = paired_client
    site = {"query_string": {"device_id": device_id}}
    etag = _version(client, **site)

    response = _save(client, "arrivals", {"stops": [{"source": "tfl", "id": "NSR:Quay:7333"}]}, etag, **site)

    assert response.status_code == 400
    assert "source" in response.get_json()["error"]


def test_the_notice_boards_country_is_the_postcodes(paired_client):
    client, device_id, _ = paired_client
    site = {"query_string": {"device_id": device_id}}
    etag = _version(client, **site)

    saved = _save(client, "notice_board", {"postcode": "sw1a1aa", "country": "NO"}, etag, **site)
    refused = _save(client, "notice_board", {"postcode": "NOPE", "country": None}, saved.headers["ETag"], **site)

    assert saved.get_json()["notice_board"] == {"postcode": "SW1A 1AA", "country": "GB", "address": None}
    assert refused.status_code == 400


EUFEMIAS = {"adressenavn": "Dronning Eufemias gate", "nummer": 1, "bokstav": "", "poststed": "OSLO"}
SAVED_ADDRESS = {"street": "Dronning Eufemias gate", "house_number": "1", "city": "Oslo"}


def test_the_address_is_looked_up_by_street_and_number_and_saved_as_kartverket_has_it(client, touchscreen):
    etag = _version(client, headers=_auth())
    sent = {
        "postcode": "0150",
        "country": "NO",
        "address": {"street": "dronning eufemias gate", "house_number": "1", "city": ""},
    }
    with patch("broker.clients.kartverket.search", return_value=[EUFEMIAS]) as search:
        saved = _save(client, "notice_board", sent, etag, headers=_auth())

    search.assert_called_once_with("dronning eufemias gate 1", "0150")
    assert saved.get_json()["notice_board"] == {"postcode": "0150", "country": "NO", "address": SAVED_ADDRESS}

    # Sent back as it came, it isn't looked up again; with a new postcode, it's cleared.
    with patch("broker.clients.kartverket.search") as search:
        again = _save(client, "notice_board", saved.get_json()["notice_board"], saved.headers["ETag"], headers=_auth())
        moved = _save(
            client,
            "notice_board",
            {**again.get_json()["notice_board"], "postcode": "0151"},
            again.headers["ETag"],
            headers=_auth(),
        )
    search.assert_not_called()
    assert again.get_json()["notice_board"]["address"] == SAVED_ADDRESS
    assert moved.get_json()["notice_board"] == {"postcode": "0151", "country": "NO", "address": None}


def test_a_device_that_sends_no_address_keeps_it(client, touchscreen):
    etag = _version(client, headers=_auth())
    sent = {"postcode": "0150", "country": "NO", "address": SAVED_ADDRESS}
    with patch("broker.clients.kartverket.search", return_value=[EUFEMIAS]):
        saved = _save(client, "notice_board", sent, etag, headers=_auth())

    kept = _save(client, "notice_board", {"postcode": "0150", "country": "NO"}, saved.headers["ETag"], headers=_auth())

    assert kept.get_json()["notice_board"]["address"] == SAVED_ADDRESS


@pytest.mark.parametrize(("found", "error"), [([], "no address"), ([EUFEMIAS, EUFEMIAS], "more than one address")])
def test_an_address_that_isnt_exactly_one_of_kartverkets_is_refused(client, touchscreen, found, error):
    etag = _version(client, headers=_auth())
    sent = {
        "postcode": "0150",
        "country": "NO",
        "address": {"street": "Dronning Eufemias gate", "house_number": "", "city": ""},
    }
    with patch("broker.clients.kartverket.search", return_value=found):
        response = _save(client, "notice_board", sent, etag, headers=_auth())

    assert response.status_code == 400
    assert response.get_json()["error"].startswith(error)
    assert "Eufemias" not in response.get_json()["error"]
    assert _version(client, headers=_auth()) == etag


def test_an_address_that_cant_be_checked_is_a_503(client, touchscreen):
    etag = _version(client, headers=_auth())
    sent = {"postcode": "0150", "country": "NO", "address": SAVED_ADDRESS}
    with patch("broker.clients.kartverket.search", side_effect=kartverket.AddressLookupUnavailableError):
        response = _save(client, "notice_board", sent, etag, headers=_auth())

    assert response.status_code == 503
    assert response.get_json()["error"] == "the address can't be checked just now"
    assert "Retry-After" in response.headers


# The Shard and the Empire State Building: public landmarks, where no one lives.
SHARD = {"postcode": "SE1 9SG", "street": "London Bridge Street", "house_number": "32", "city": "London"}
EMPIRE_STATE = {"postcode": "10118", "street": "5 AVE", "house_number": "350", "city": "New York"}


def _binable(*, found=True):
    """Stand in for Binable, which has a collection day for any address (or, not `found`, for none)."""
    return patch("broker.clients.binable.has_collection_days", return_value=found)


@pytest.mark.parametrize(("place", "country"), [(SHARD, "GB"), (EMPIRE_STATE, "US")], ids=["GB", "US"])
def test_an_address_outside_norway_is_saved_as_sent_once_binable_has_its_days(
    client, touchscreen, fake_redis, place, country
):
    postcode, address = place["postcode"], {key: value for key, value in place.items() if key != "postcode"}
    etag = _version(client, headers=_auth())
    sent = {"postcode": postcode, "country": country, "address": {**address, "street": f" {address['street']} "}}
    with _binable() as asked, patch("broker.clients.kartverket.search") as search:
        saved = _save(client, "notice_board", sent, etag, headers=_auth())

    asked.assert_called_once_with(postcode=postcode, country=country, **address)
    search.assert_not_called()
    assert saved.get_json()["notice_board"] == {"postcode": postcode, "country": country, "address": address}
    member = f"{address['street']}|{address['house_number']}|{postcode}|{address['city']}"
    assert fake_redis.sets["v1:sub:address"] == {member}

    # Sent back as it came, it isn't asked about again; with a new postcode, it's cleared.
    with _binable() as asked:
        again = _save(client, "notice_board", saved.get_json()["notice_board"], saved.headers["ETag"], headers=_auth())
        kept = _save(
            client, "notice_board", {"postcode": postcode, "country": country}, again.headers["ETag"], headers=_auth()
        )
        moved = _save(
            client,
            "notice_board",
            {**kept.get_json()["notice_board"], "postcode": "SW1A 1AA"},
            kept.headers["ETag"],
            headers=_auth(),
        )
    asked.assert_not_called()
    assert again.get_json()["notice_board"]["address"] == address
    assert kept.get_json()["notice_board"]["address"] == address
    assert moved.get_json()["notice_board"] == {"postcode": "SW1A 1AA", "country": "GB", "address": None}
    assert "v1:sub:address" not in fake_redis.sets


@pytest.mark.parametrize(
    "address",
    [
        {"street": "London Bridge Street", "house_number": "32", "city": "London"},
        {"street": "London Bridge Street", "house_number": "32", "city": ""},
        {"street": "London Bridge Street|32|SE1 9SG|London", "house_number": "32", "city": "London"},
    ],
    ids=["no days", "no town", "a bar"],
)
def test_an_address_binable_has_no_days_for_is_refused(client, touchscreen, address):
    etag = _version(client, headers=_auth())
    sent = {"postcode": "SE1 9SG", "country": "GB", "address": address}
    with _binable(found=False):
        response = _save(client, "notice_board", sent, etag, headers=_auth())

    assert response.status_code == 400
    assert response.get_json()["error"] == (
        "no bin collection days are known for this address: check the street, house number and town"
    )
    assert _version(client, headers=_auth()) == etag


def test_an_address_binable_cant_be_asked_about_is_a_503(client, touchscreen):
    etag = _version(client, headers=_auth())
    sent = {
        "postcode": "10118",
        "country": "US",
        "address": {"street": "5 AVE", "house_number": "350", "city": "New York"},
    }
    with patch("broker.clients.binable.has_collection_days", side_effect=binable.BinableUnavailableError):
        response = _save(client, "notice_board", sent, etag, headers=_auth())

    assert response.status_code == 503
    assert response.get_json()["error"] == "the address can't be checked just now"
    assert "Retry-After" in response.headers
    assert _version(client, headers=_auth()) == etag


def test_a_services_switch_is_saved_but_on_only_with_its_login(app, paired_client):
    client, device_id, _ = paired_client
    site = {"query_string": {"device_id": device_id}}

    saved = _save(client, "glowmarkt", {"enabled": True}, _version(client, **site), **site)

    assert saved.get_json()["glowmarkt"] == {"enabled": False}  # no Glowmarkt login on the account
    with app.app_context():
        assert db.session.get_one(DeviceConfig, device_id).energy_enabled


# --- the weather -------------------------------------------------------------------------------------


def test_the_weather_is_saved_by_the_key_a_place_search_answered(app, client, touchscreen):
    etag = _version(client, headers=_auth())
    with patch("broker.clients.weather.get_place", return_value=OSLO) as get_place:
        response = _save(client, "weather", {"location": "anything", "key": "oslo-no-3143244"}, etag, headers=_auth())

    get_place.assert_called_once_with(3143244)
    assert response.get_json()["weather"] == {"location": "Oslo", "key": "oslo-no-3143244"}
    with app.app_context():
        config = db.session.get_one(DeviceConfig, touchscreen)
        assert (config.weather_place_id, config.weather_lat) == (3143244, 59.91273)

    # Sent back as it came, the saved place isn't looked up again.
    with patch("broker.clients.weather.get_place") as get_place:
        again = _save(client, "weather", response.get_json()["weather"], response.headers["ETag"], headers=_auth())
    get_place.assert_not_called()
    assert again.status_code == 200


@pytest.mark.parametrize("key", ["oslo-no-1", "bergen-no-3143244", "oslo"])
def test_a_key_that_isnt_a_places_is_refused(client, touchscreen, key):
    etag = _version(client, headers=_auth())
    with patch("broker.clients.weather.get_place", side_effect=lambda place_id: OSLO if place_id == 3143244 else None):
        response = _save(client, "weather", {"location": "Oslo", "key": key}, etag, headers=_auth())

    assert response.status_code == 400


def test_no_key_clears_the_place(app, client, touchscreen):
    etag = _version(client, headers=_auth())

    cleared = _save(client, "weather", {"location": "", "key": None}, etag, headers=_auth())
    typed = _save(client, "weather", {"location": "Oslo", "key": None}, cleared.headers["ETag"], headers=_auth())

    assert cleared.get_json()["weather"] == {"location": "", "key": None}
    assert typed.status_code == 400


def test_a_place_that_cant_be_checked_is_a_503(client, touchscreen):
    etag = _version(client, headers=_auth())
    with patch("broker.clients.weather.get_place", side_effect=weather.GeocodingUnavailableError):
        response = _save(client, "weather", {"location": "Oslo", "key": "oslo-no-3143244"}, etag, headers=_auth())

    assert response.status_code == 503
    assert "Retry-After" in response.headers


# --- the searches, with a device's secret --------------------------------------------------------------


def test_a_paired_touchscreen_searches_with_its_secret(anonymous_client, touchscreen):
    with patch("broker.clients.weather.search_places", return_value=[OSLO]):
        places = anonymous_client.get("/api/places/search?q=oslo", headers=_auth())
    with patch("broker.services.stops.search", return_value=[]):
        stops = anonymous_client.get("/api/stops/search?q=oslo", headers=_auth())

    assert (places.status_code, stops.status_code) == (200, 200)
    (place,) = [PlaceSearchResult.model_validate(result) for result in places.get_json()]
    assert place.value.key == "oslo-no-3143244"


def test_a_device_must_be_paired_to_search(anonymous_client):
    anonymous_client.post("/api/devices/register", json=TOUCHSCREEN["registration"])

    with patch("broker.clients.weather.search_places") as search:
        assert anonymous_client.get("/api/places/search?q=oslo", headers=_auth()).status_code == 403
        assert anonymous_client.get("/api/places/search?q=oslo", headers=_auth("not-any-secret")).status_code == 401
    search.assert_not_called()


def test_the_searches_answer_the_contracts_results(anonymous_client, touchscreen):
    stop = {
        "id": "490000077E",
        "source": "tfl",
        "name": "Oval Station",
        "area": "London",
        "mode": "bus",
        "letter": "E",
        "lines": ["36"],
        "subtitle": "Stop E • 36",
        "indent": False,
    }
    with (
        patch("broker.clients.tfl.search_stops", return_value=[stop]),
        patch("broker.clients.entur.search_stops", return_value=[]),
    ):
        results = anonymous_client.get("/api/stops/search?q=oval", headers=_auth()).get_json()

    (result,) = [StopSearchResult.model_validate(result) for result in results]
    assert (result.value.source, result.value.id) == ("tfl", "490000077E")


# --- what a save holds ------------------------------------------------------------------------------


def test_a_weather_place_is_looked_up_without_the_devices_lock(client, touchscreen):
    etag = _version(client, headers=_auth())
    held = []

    def get_place(_place_id):
        held.append(device_locks.count())
        return OSLO

    with patch("broker.clients.weather.get_place", side_effect=get_place):
        response = _save(client, "weather", {"location": "Oslo", "key": "oslo-no-3143244"}, etag, headers=_auth())

    assert response.status_code == 200
    assert held == [0]


def test_a_whole_save_writes_the_store_after_letting_go_of_the_lock(client, touchscreen):
    whole = client.get(CONFIG_URL, headers=_auth()).get_json()
    held = []

    with patch("broker.services.config_store.publish_all", side_effect=lambda: held.append(device_locks.count())):
        response = client.put(CONFIG_URL, json={**whole, "clock_format": "12h"}, headers=_auth())

    assert response.status_code == 200
    assert held == [0]


def test_a_device_forgotten_while_its_section_was_being_set_is_a_404(app, client, touchscreen):
    etag = _version(client, headers=_auth())
    real = devices._set_section

    def forgotten_meanwhile(*args, **kwargs):
        def forget():
            with app.app_context():
                registration.forget(db.session.get_one(Device, touchscreen))

        thread = threading.Thread(target=forget)
        thread.start()
        thread.join()
        return real(*args, **kwargs)

    with patch.object(devices, "_set_section", side_effect=forgotten_meanwhile):
        response = _save(client, "style", {"skin": "night", "colour": "navy", "dynamic": False}, etag, headers=_auth())

    assert response.status_code == 404
