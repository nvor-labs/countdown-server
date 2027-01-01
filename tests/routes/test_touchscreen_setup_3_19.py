"""Play a whole setup of a touchscreen on the-max-mix 3.19.0, which knows nothing of a setup that Claude runs.

Every request is what that release's touchscreen and its phone wizard send, and every answer is compared whole, as JSON
written out here rather than the contract's examples. So anything a newer contract adds to such a setup's answers, or
asks of its requests, fails here.
"""

import responses

from tests.routes.test_touchscreen_setup_api import (
    EXAMPLE,
    LONDON,
    PHONE,
    POSITION,
    _postcodes_io_finds,
    _postcodes_io_knows,
    _tfl_has,
    _weather_is,
)
from tests.routes.test_touchscreen_setup_status import SETUP_URL, _api, _pair
from tests.routes.test_touchscreen_soloist import KEY, KEY_URL
from tests.routes.test_touchscreen_spotify_sign_in import CALLBACK_URL, CODE, SIGN_INS_URL
from tests.routes.test_touchscreens import _auth, _registered

NAME = {"soloist_device": "The Max Mix"}
SPOTIFY = {
    "client_id": "79012ca710ca4dd5ad18c2973510b670",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "scope": "user-read-private user-read-playback-state user-modify-playback-state",
}


def _both_read(client, device_id, status):
    """Whether the touchscreen and its owner's phone are both answered exactly `status`."""
    touchscreen = client.get(SETUP_URL, headers=_auth())
    phone = client.get(SETUP_URL, query_string={"device_id": device_id})
    return (touchscreen.status_code, phone.status_code) == (200, 200) and (
        touchscreen.get_json() == phone.get_json() == status
    )


def _report(client, body):
    response = client.put(SETUP_URL, json=body, headers=_auth())
    assert response.status_code == 200
    return response.get_json()


def _answer(response):
    return response.status_code, response.get_json(silent=True)


@responses.activate
def test_a_touchscreen_on_3_19_0_sets_up_from_start_to_finish(app, client, anonymous_client, monkeypatch):
    device_id = _registered(app, client)
    assert client.get(SETUP_URL, headers=_auth()).status_code == 404
    assert _report(client, NAME | {"spotify": SPOTIFY}) == {"step": "account"} | NAME

    # Its owner scans the code, and the phone goes on to Spotify.
    _pair(app, client, device_id)
    assert _both_read(client, device_id, {"step": "spotify"} | NAME)
    assert _answer(client.get(f"/device/{device_id}/setup/api/location")) == (409, {"error": "not_at_step"})
    status, target = _answer(_api(client, device_id, "spotify"))
    sign_in = target["url"].removeprefix("/spotify/sign-in?id=")
    assert (status, target) == (200, {"url": f"/spotify/sign-in?id={sign_in}"})
    told = client.get(SETUP_URL, headers=_auth()).get_json()
    assert told.keys() == {"step", "spotify_sign_in", "soloist_device"}
    assert (told["step"], told["spotify_sign_in"]["id"]) == ("spotify", sign_in)
    anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})
    taken = client.get(f"{SIGN_INS_URL}/{sign_in}", headers=_auth())
    assert _answer(taken) == (200, {"status": "done", "code": CODE})

    # The key, pasted on the phone.
    assert _report(client, NAME | {"spotify_signed_in": True}) == {"step": "soloist_key"} | NAME
    assert _answer(_api(client, device_id, "spotify")) == (409, {"error": "not_at_step"})
    assert _answer(_api(client, device_id, "soloist-key", {"api_key": KEY})) == (204, None)
    assert client.get(KEY_URL, headers=_auth()).get_json() == {"api_key": KEY}
    assert _both_read(client, device_id, {"step": "soloist_sign_in"} | NAME)

    # They pick the touchscreen in Spotify, then say where it is: the phone's position, a postcode, its stops.
    assert _report(client, NAME | {"soloist_signed_in": True}) == {"step": "location"} | NAME
    assert _answer(client.get(f"/device/{device_id}/setup/api/location")) == (200, {"us": False})
    _postcodes_io_finds(*({**postcode, "country": "England"} for postcode in EXAMPLE["near_postcodes"]))
    _postcodes_io_knows()
    _tfl_has(EXAMPLE["stops_near"])
    _weather_is(monkeypatch)
    assert _answer(_api(client, device_id, "location/near", POSITION)) == (200, EXAMPLE["near_postcodes"])
    picked = {"postcode": "SE17 2PU", "phone_position": PHONE}
    assert _answer(_api(client, device_id, "location/postcode", picked)) == (200, LONDON)
    assert _both_read(client, device_id, {"step": "location"} | NAME)
    save = {
        "postcode": "SE17 2PU",
        "latitude": LONDON["postcode"]["latitude"],
        "longitude": LONDON["postcode"]["longitude"],
        "phone_position": PHONE,
        "stops": [LONDON["stations"][0]["value"]],
    }
    saved = {"postcode": "SE17 2PU", "place": "London", "stop_count": 1}
    assert _answer(_api(client, device_id, "location/save", save)) == (200, saved)
    assert _both_read(client, device_id, {"step": "presence"} | NAME)

    # Bluetooth, and Done on the touchscreen.
    paired = NAME | {"soloist_signed_in": True, "phone_paired": True}
    assert _report(client, paired) == {"step": "done"} | NAME
    assert _report(client, {"finished": True}) == {"step": "done"} | NAME
    assert _both_read(client, device_id, {"step": "done"} | NAME)


def test_a_touchscreen_on_3_19_0_may_still_leave_its_location_for_later_and_finish(app, client):
    device_id = _registered(app, client)
    _report(client, NAME | {"spotify": SPOTIFY})
    _pair(app, client, device_id)

    assert _answer(_api(client, device_id, "location/skip")) == (204, None)

    # And finishes whenever it says so, whatever is missing.
    assert _report(client, {"finished": True}) == {"step": "done"} | NAME
