"""The phone wizard's API: what a touchscreen's setup does from its owner's phone (/device/<id>/setup/api/...).

The wizard is the-max-mix's single page, served here at /wizard/<tag>/ (services/wizard_bundles.py), so its calls come
from this site with the owner's login. It reads where the setup stands from GET /api/devices/setup?device_id=
(routes/devices.py) and acts through these, each at the step it belongs to (services/touchscreen_setup.py):

- `spotify`: where to send the phone to sign the touchscreen's first person in to Spotify, and the email its owner is
  signed in here with, to offer as their Spotify account's.
- `spotify/login-email` and `spotify/login-code`: the owner's Spotify email, and the one-time code Spotify then sends
  them, for a touchscreen that signs them in on its own screen to fetch (services/spotify_login.py). Each is left over
  any left before; never logged.
- `soloist-key`: the touchscreen's one Soloist API key, its owner's, saved over any it had (services/soloist.py). At
  the `soloist_key` step and after the setup alike: a set-up touchscreen with no key sends its owner's phone to the
  wizard's key step alone (pages.soloist_key_page). The key is never logged or shown again.
- `location/...`: where the touchscreen is. The postcodes nearest the phone (`near`), the stations and bus stops near
  a postcode (`postcode`), the save (`save`), the phone's own position saved as it is (`position`) and the skip. All but
  the skip at the `location` step and after the setup alike: a set-up touchscreen's Set location code sends its owner's
  phone to the wizard's location step alone (pages.location_page), to move it, and saving then leaves the setup done.

In a setup that Claude runs (touchscreen_setup.is_guided) `spotify` and `location/...` work at any step, but the
location can't be skipped. Leaving an email, a code or a location ends the request for it that the phone was showing.

What each takes and answers is the store contract's: countdown-api's store.yaml, the paths under
/device/{device_id}/setup/api, with its examples in the fixture setup_wizard.json. The answers are its models, and the
location's data is as the kiosk's own routes answer it (routes/location.py), for the wizard to draw. The requests are
its models too, but taken leniently: where the contract has a route refuse something with a word the wizard knows
(SetupError), the view does that rather than the request's check (a 400), and anything else sent in a body is ignored.

JSON in and out. Every route is for a touchscreen of the signed-in person's (404 otherwise), and nothing keeps an
answer (no-store). The POSTs take only JSON sent by this site's own pages (api_docs.posted_as_json_from_here), so
another site's form can't act for someone signed in. A position is posted, never part of an address, and neither it
nor a postcode is logged.
"""

import functools
import math
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from countdown_api.models import (
    DepartureStop,
    EmptyRequest,
    NearPostcodesRequest,
    SetupError,
    SetupLocated,
    SetupPostcodeAnswer,
    SetupPostcodeRequest,
    SetupSaved,
    SetupSaveRequest,
    SetupSoloistKeyRequest,
    SetupSpotifyTarget,
    SpotifyLoginCodeDeposit,
    SpotifyLoginEmailDeposit,
)
from flask import Blueprint, Response, g, jsonify, url_for
from pydantic import ConfigDict, RootModel

from broker.api_docs import NOT_JSON, ErrorBody, parsed_json, posted_as_json_from_here, spec
from broker.api_docs import Response as Schemas
from broker.auth import View, current_email, require_paired_user
from broker.clients import postcodes_io, weather
from broker.db import db
from broker.models import Device, DeviceConfig
from broker.routes.location import MAX_LATITUDE, MAX_LONGITUDE, NearbyPostcodes, _postcodes_near
from broker.routes.pages import _contract_errors, _publish_saved
from broker.routes.place_search import _same_place
from broker.services import (
    config_sections,
    device_locks,
    geoip,
    setup_location,
    soloist,
    spotify_login,
    spotify_sign_in,
    touchscreen_setup,
)
from broker.services.postcodes import normalize_postcode, postcode_country

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("setup_api", __name__, url_prefix="/device/<device_id>/setup/api")


class Nothing(RootModel[EmptyRequest]):
    """The contract's EmptyRequest, the body of a POST that says nothing: `{}`."""


class SoloistKeyBody(SetupSoloistKeyRequest):
    """The contract's SetupSoloistKeyRequest, but no key is an empty one, which the view refuses (`invalid`)."""

    model_config = ConfigDict(extra="ignore")

    api_key: str = ""


class LoginCodeBody(SpotifyLoginCodeDeposit):
    """The contract's SpotifyLoginCodeDeposit, but no code is an empty one, which the view refuses (`invalid`)."""

    model_config = ConfigDict(extra="ignore")

    code: str = ""


class LoginEmailBody(SpotifyLoginEmailDeposit):
    """The contract's SpotifyLoginEmailDeposit, but no email is an empty one, which the view refuses (`invalid`)."""

    model_config = ConfigDict(extra="ignore")

    email: str = ""


class PositionBody(NearPostcodesRequest):
    """The contract's NearPostcodesRequest, but the position is the view's to check.

    So one that isn't a position is refused as `no_position`, which the wizard words, not as a malformed body.
    """

    model_config = ConfigDict(extra="ignore")

    latitude: Any = None
    longitude: Any = None
    accuracy: Any = None


class PostcodeBody(SetupPostcodeRequest):
    """The contract's SetupPostcodeRequest, but no postcode is an empty one, which isn't a postcode.

    A phone position that isn't one is none (_phone_position).
    """

    model_config = ConfigDict(extra="ignore")

    postcode: str = ""
    phone_position: Any = None


class SaveBody(SetupSaveRequest):
    """The contract's SetupSaveRequest, but the postcode and the position are the view's to check.

    No postcode is an empty one, which isn't a postcode. A position that isn't one is none, and the postcode is saved
    alone; a phone position that isn't one is none too (_phone_position). Of more stops than a page offers, the first
    are saved (setup_location.MOST_STOPS).
    """

    model_config = ConfigDict(extra="ignore")

    postcode: str = ""
    latitude: Any = None
    longitude: Any = None
    phone_position: Any = None
    stops: list[DepartureStop] | None = None


@bp.after_request
def _keep_nothing(response: Response) -> Response:
    # Where someone lives, and where their setup stands right now.
    response.headers["Cache-Control"] = "no-store"
    return response


def _own_post(view: View) -> View:
    """Let a POST through only as JSON from this site's own pages (see the module's docstring): a 400 otherwise."""

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if not posted_as_json_from_here():
            return jsonify(error=NOT_JSON), 400
        return view(*args, **kwargs)

    return wrapped


def _at_location(view: View) -> View:
    """Let the view run while the touchscreen's setup is at the location step, done or guided: a 409 at any other step.

    Done is a setup that says so, or a touchscreen set up before it reported on its setup (touchscreen_setup.in_setup).
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        is_anytime = _step() in {"location", "done"} or touchscreen_setup.is_guided(g.device_id)
        if not is_anytime and touchscreen_setup.in_setup(g.device_id):
            return _error("not_at_step", 409)
        return view(*args, **kwargs)

    return wrapped


def _step() -> str | None:
    """Return the step the touchscreen's setup is at; None for one that has reported nothing of it."""
    device = db.session.get_one(Device, g.device_id)
    return touchscreen_setup.step_of(device) if device.setup is not None else None


def _error(error: str, status: int, **more: bool) -> tuple[dict[str, Any], int]:
    """Answer why not, as the contract's SetupError: a word the wizard knows, with `us` where it words a postcode's."""
    return {"error": error, **more}, status


@bp.post("/spotify")
@require_paired_user
@_own_post
@spec.validate(json=Nothing, resp=Schemas(HTTP_200=SetupSpotifyTarget, HTTP_400=ErrorBody, HTTP_409=SetupError))
def spotify() -> ResponseReturnValue:
    """Answer where the phone goes to sign the touchscreen's first person in to Spotify.

    The sign-in still open if there is one, else a new one from the challenge the touchscreen reported. `url` is null
    while there is nothing to go to: the touchscreen has reported no challenge yet, or the phone is just back from
    Spotify and the touchscreen is catching up. With it, the email the owner is signed in here with, when the login
    says it. 409 `not_at_step` anywhere but at the `spotify` step or in a guided setup.
    """
    if _step() != "spotify" and not touchscreen_setup.is_guided(g.device_id):
        return _error("not_at_step", 409)
    device = db.session.get_one(Device, g.device_id)
    sign_in = touchscreen_setup.sign_in_for_phone(device, spotify_sign_in.callback_uri())
    url = url_for("spotify_sign_in_page.start", id=sign_in) if sign_in is not None else None
    email = current_email()
    return {"url": url, **({"email": email} if email is not None else {})}


@bp.post("/soloist-key")
@require_paired_user
@_own_post
@spec.validate(
    json=SoloistKeyBody, resp=Schemas(HTTP_204=None, HTTP_400=ErrorBody, HTTP_404=ErrorBody, HTTP_422=SetupError)
)
def soloist_key() -> ResponseReturnValue:
    """Save the touchscreen's one Soloist API key, over any it had.

    At any step, and after the setup: it is how the owner gives a set-up touchscreen with no key a new one. 204 once
    saved; 422 `invalid` for what can't be a key (soloist.key_from), so the phone stays on the step and asks again; 404
    for an e-paper screen, which has no key.
    """
    if not soloist.is_paired_touchscreen(db.session.get_one(Device, g.device_id)):
        return jsonify(error="not found"), 404
    key = soloist.key_from(parsed_json(SoloistKeyBody).api_key)
    if key is None:
        return _error("invalid", 422)
    soloist.save(g.device_id, key)
    return "", 204


@bp.post("/spotify/login-code")
@require_paired_user
@_own_post
@spec.validate(
    json=LoginCodeBody, resp=Schemas(HTTP_204=None, HTTP_400=ErrorBody, HTTP_404=ErrorBody, HTTP_422=SetupError)
)
def deposit_login_code() -> ResponseReturnValue:
    """Leave the one-time Spotify login code the owner typed, for the touchscreen to fetch (devices.py).

    The code Spotify emailed or texted them, for the passwordless sign-in the wizard does instead of a code to scan. At
    any step, and after the setup: 204 once kept, over any code left before; 422 `invalid` for what can't be a
    six-digit code (spotify_login.read), so the phone asks again; 404 for an e-paper screen, which has no setup. The
    code is never logged.
    """
    return _deposit_login("code", parsed_json(LoginCodeBody).code)


@bp.post("/spotify/login-email")
@require_paired_user
@_own_post
@spec.validate(
    json=LoginEmailBody, resp=Schemas(HTTP_204=None, HTTP_400=ErrorBody, HTTP_404=ErrorBody, HTTP_422=SetupError)
)
def deposit_login_email() -> ResponseReturnValue:
    """Leave the owner's Spotify email, for the touchscreen to fetch and sign them in with (devices.py).

    Spotify then sends them the code that deposit_login_code takes, and this answers as that does: 422 `invalid` for
    what can't be an email address. The email is never logged.
    """
    return _deposit_login("email", parsed_json(LoginEmailBody).email)


def _deposit_login(kind: spotify_login.Kind, typed: str) -> ResponseReturnValue:
    if not soloist.is_paired_touchscreen(db.session.get_one(Device, g.device_id)):
        return jsonify(error="not found"), 404
    value = spotify_login.read(kind, typed)
    if value is None:
        return _error("invalid", 422)
    spotify_login.deposit(g.device_id, kind, value)
    touchscreen_setup.answered(g.device_id, kind)
    return "", 204


@bp.get("/location")
@require_paired_user
@_at_location
@spec.validate(resp=Schemas(HTTP_200=SetupLocated, HTTP_409=SetupError))
def location() -> ResponseReturnValue:
    """Answer whether the touchscreen seems to be in the US, by its weather's place: how the step words a postcode."""
    return {"us": _in_us()}


@bp.post("/location/near")
@require_paired_user
@_own_post
@_at_location
@spec.validate(
    json=PositionBody,
    resp=Schemas(HTTP_200=NearbyPostcodes, HTTP_400=ErrorBody, HTTP_409=SetupError, HTTP_422=SetupError),
)
def near() -> ResponseReturnValue:
    """Answer the postcodes nearest the position the phone found for itself, as POST /api/postcodes/near does.

    Nearest first, or in the US the ZIP code the position lies in first (NearbyPostcode each). None with no postcode
    near (outside the UK and the US, say) or with postcodes.io not answering: the owner types theirs. 422
    `no_position` for a position that isn't one.
    """
    body = parsed_json(PositionBody)
    position = _position(body.latitude, body.longitude)
    if position is None:
        return _error("no_position", 422)
    accuracy = _number(body.accuracy) or 0
    try:
        return jsonify(_postcodes_near(*position, max(accuracy, 0)))
    except postcodes_io.PostcodesUnavailableError:
        return jsonify([])


@bp.post("/location/postcode")
@require_paired_user
@_own_post
@_at_location
@spec.validate(
    json=PostcodeBody,
    resp=Schemas(HTTP_200=SetupPostcodeAnswer, HTTP_400=ErrorBody, HTTP_409=SetupError, HTTP_422=SetupError),
)
def postcode() -> ResponseReturnValue:
    """Take the postcode picked or typed, and answer it and the stops near it; with none near, save it and end the step.

    The postcode as GET /api/postcodes/lookup answers it (Postcode), and the stations apart from the bus stops, each
    as GET /api/stops/near answers a stop (NearbyStopResult). 422 `not_a_postcode` for what isn't a UK or Norwegian
    postcode or a US ZIP code, `unknown` for one its source doesn't know and `unavailable` when it couldn't be asked,
    each with `us` for how to word it.
    """
    body = parsed_json(PostcodeBody)
    typed = body.postcode.strip()
    try:
        found = setup_location.find_postcode(typed)
    except setup_location.NotAPostcodeError:
        return _error("not_a_postcode", 422, us=_in_us(typed))
    except setup_location.LookupUnavailableError:
        return _error("unavailable", 422, us=_in_us(typed))
    if found is None:
        return _error("unknown", 422, us=_in_us(typed))
    position = (found["latitude"], found["longitude"])
    stations, bus_stops = setup_location.stops_near(*position)
    saved = None
    if not stations and not bus_stops:
        saved, status = _save(found["postcode"], position, [], _phone_position(body.phone_position))
        if status != HTTPStatus.OK:
            return saved, status
    return {"postcode": found, "stations": stations, "bus_stops": bus_stops, "saved": saved}


@bp.post("/location/position")
@require_paired_user
@_own_post
@_at_location
@spec.validate(
    json=PositionBody, resp=Schemas(HTTP_200=SetupSaved, HTTP_400=ErrorBody, HTTP_409=SetupError, HTTP_422=SetupError)
)
def save_position() -> ResponseReturnValue:
    """Save where the phone is as where the touchscreen is: the postcode nearest it, as save does, with no stops.

    422 `no_position` for a position that isn't one, `no_postcode` with no postcode near it (the owner types theirs),
    and `unavailable` when postcodes.io couldn't be asked or the postcode can't be saved just now.
    """
    body = parsed_json(PositionBody)
    position = _position(body.latitude, body.longitude)
    if position is None:
        return _error("no_position", 422)
    accuracy = _number(body.accuracy) or 0
    try:
        found = _postcodes_near(*position, max(accuracy, 0))
    except postcodes_io.PostcodesUnavailableError:
        return _error("unavailable", 422)
    if not found:
        return _error("no_postcode", 422)
    return _save(found[0]["postcode"], None, [], position)


@bp.post("/location/save")
@require_paired_user
@_own_post
@_at_location
@spec.validate(
    json=SaveBody, resp=Schemas(HTTP_200=SetupSaved, HTTP_400=ErrorBody, HTTP_409=SetupError, HTTP_422=SetupError)
)
def save() -> ResponseReturnValue:
    """Save the postcode, the weather's place and the stops ticked, which ends the step (or leaves a setup done).

    The weather's town and the bike share are at the phone's position, else the postcode's. Each stop as its result's
    `value` (DepartureStop). 422 `not_a_postcode` for a postcode that isn't one, `unavailable` when it can't be
    checked or saved just now; 400 for a stop whose source isn't its id's.
    """
    body = parsed_json(SaveBody)
    position = _position(body.latitude, body.longitude)
    return _save(body.postcode, position, body.stops or [], _phone_position(body.phone_position))


@bp.post("/location/skip")
@require_paired_user
@_own_post
@spec.validate(json=Nothing, resp=Schemas(HTTP_204=None, HTTP_400=ErrorBody, HTTP_409=SetupError))
def skip() -> ResponseReturnValue:
    """Leave where the touchscreen is for later, in its settings, and go on with its setup.

    409 `not_at_step` in a guided setup that hasn't finished, which has no skip.
    """
    if touchscreen_setup.is_guided(g.device_id) and touchscreen_setup.in_setup(g.device_id):
        return _error("not_at_step", 409)
    touchscreen_setup.location_done(g.device_id)
    return "", 204


def _save(
    postcode: str,
    position: tuple[float, float] | None,
    ticked: list[DepartureStop],
    phone: tuple[float, float] | None,
) -> tuple[dict[str, Any], int]:
    """Save where the touchscreen is and end the step, answering what was set (SetupSaved); or why it can't be saved.

    `position` is the postcode's and `phone` the phone's own: the weather's town and the bike share are at the phone's,
    else the postcode's. The phone is where the touchscreen is, even when the postcode was typed because none was
    offered near it (outside the UK and the US). After the setup it saves the same, and the setup stays done.

    The save holds the device's lock (device_locks.saving) from its read of the config to its commit, as the API's
    saves do; the weather's town is looked up before, as it doesn't depend on the config.
    """
    where = phone or position
    # The weather is the town's there. Not found, or not to be had just now, it stays as it was.
    place = _weather_place(*where) if where is not None else None
    with device_locks.saving(g.device_id) as config:
        try:
            # Refused, it isn't a postcode after all.
            refused = setup_location.save(config, postcode, place, ticked, where)
            problem = "not_a_postcode" if refused is not None else None
        except setup_location.NotStopsError as error:
            # Not what the wizard was offered: a malformed body, in the API's usual words.
            db.session.rollback()
            return {"error": str(error)}, 400
        except config_sections.SectionUnavailableError:
            problem = "unavailable"
        if problem is None and _contract_errors(config):
            problem = "unavailable"
        if problem is not None:
            db.session.rollback()
            return _error(problem, 422)
        saved_postcode, saved_stops = config.postcode, len(ticked[: setup_location.MOST_STOPS])
        db.session.commit()
    _publish_saved(g.device_id, turned=False)
    touchscreen_setup.location_done(g.device_id)
    touchscreen_setup.answered(g.device_id, "location")
    return {"postcode": saved_postcode, "place": place["name"] if place else None, "stop_count": saved_stops}, 200


def _in_us(typed: str = "") -> bool:
    """Whether the place is in the US, by what is known so far: a ZIP-shaped `typed`, else the screen's weather place.

    Anything else typed (a UK or Norwegian postcode, or something that isn't one) says it isn't.
    """
    if typed.strip():
        return postcode_country(normalize_postcode(typed) or "") == "US"
    config = db.session.get(DeviceConfig, g.device_id)
    return config is not None and config.weather_country_code == "US"


def _weather_place(latitude: float, longitude: float) -> dict[str, Any] | None:
    """Return the town or city at a position as Open-Meteo has it, for the weather; None with none, or no answer."""
    located = geoip.place_near(latitude, longitude)
    if located is None:
        return None
    try:
        places = weather.search_places(located.name)
    except weather.GeocodingUnavailableError:
        return None
    return _same_place(places, located)


def _number(value: object) -> float | None:
    """Return a JSON number as a float; None for anything else (a string, true, null) and for what isn't finite."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _position(latitude: object, longitude: object) -> tuple[float, float] | None:
    """Return a posted latitude and longitude as a position, or None if they aren't one."""
    lat, lon = _number(latitude), _number(longitude)
    if lat is None or lon is None or abs(lat) > MAX_LATITUDE or abs(lon) > MAX_LONGITUDE:
        return None
    return lat, lon


def _phone_position(posted: object) -> tuple[float, float] | None:
    """Return a posted phone_position (BikePosition) as a position, or None for one that isn't, whatever else it has."""
    if not isinstance(posted, dict):
        return None
    return _position(posted.get("latitude"), posted.get("longitude"))
