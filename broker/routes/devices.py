"""A device's routes: its registration, its config, its owner's account's links, and a touchscreen's Spotify token.

Once registered, a device reads its config here (GET /config, the store contract's getConfig), and a touchscreen
saves what its own settings panel shows (PUT /config, putConfig). A touchscreen draws itself from that config, as the
render pool draws an e-paper screen from the store's copy of one (services/config_store.py): it's the same config,
built the same way (renderer_config.build), and never has a pairing code, as a touchscreen is paired by its pairing
token, not a code it shows. Its owner sets it up on the settings site; a PUT sends the whole config as it got it and
may change only SAVED_HERE, and one that changes anything else is refused and saves nothing. An e-paper screen polls
for its frames (routes/frames.py).

A section at a time is PUT /config/<section> (putConfigSection, services/config_sections.py), which the settings site
calls too, with its owner's login instead of the secret (auth.require_device_or_owner), and GET /config with it. Every
answer carries the config's version as its ETag, and a section's save needs it back as If-Match: a stale one is a 409,
so whoever saved last isn't overwritten unseen.

A touchscreen draws its own weather, arrivals and notices from the store (GET /weather, /arrivals and /notices), and
its Podcasts tab's shows (GET /podcasts), or reads all four live as server-sent events (GET /feed, services/feed.py);
and its bikes card's and Bikes tab's bikes and scooters (GET /bikes), which aren't in the feed, and the Bikes tab's map
(GET /bikes/map, a PMTiles archive read in byte ranges, services/bikes_map.py).
An episode's audio and the owner's progress on it are read from NRK as it's asked (GET
/podcasts/<show>/episodes/<episode>), and the position it reaches is passed back to NRK (PUT .../progress), with the
owner's NRK session (services/nrk_session.py), which stays here.

A device someone owns asks for an OAuth client of its own in Pocket ID (POST /oauth-client,
services/oauth_clients.py), with its secret, and from then on sends a short-lived token for that client where it sent
the secret (auth.authenticate_device). A touchscreen that asks while it waits to be paired isn't told it is paired,
here or by GET /account, until the client is made.

A device asks which services its owner's account has linked (GET /account, services/accounts.links), as the links
aren't in its config: a touchscreen's settings then say how to set up one that isn't.

A touchscreen plays its owner's Spotify itself (its Web Playback SDK), so it asks for a short-lived access token for
the account's link (GET /spotify/token); the refresh token and the app's secret stay here.

A touchscreen's people sign in to Spotify on their phones (POST /spotify/sign-ins, GET /spotify/sign-ins/<id>,
services/spotify_sign_in.py): the touchscreen shows a code to scan and is handed Spotify's code once the phone is back.
Or the touchscreen signs its owner in on its own screen by Spotify's passwordless login, with the email and the one-time
code they left on the phone wizard for it to fetch (GET /spotify/login-email and /spotify/login-code,
services/spotify_login.py).

A paired touchscreen has one Spotify Soloist API key, its owner's, pasted in the phone wizard or made on its own screen,
which it then saves itself (PUT /soloist/key): it asks whether it has one (GET /soloist) and for the key itself when it
starts Soloist (GET /soloist/key, services/soloist.py).

A paired touchscreen joins the admin's tailnet with an auth key made for it (POST /tailscale/key,
clients/tailscale.py): the OAuth client the keys are made with stays here.

A touchscreen asks Claude through here (POST /claude/v1/messages, clients/claude.py): the API key stays here.

A new touchscreen's setup runs on its own screen and its owner's phone in step (GET and PUT /setup,
services/touchscreen_setup.py): both ask which step it is at, and the touchscreen reports what only it knows. In one
that Claude runs, the touchscreen asks for the stops near it to offer, and saves the ones its owner uses (GET and PUT
/setup/stops).

Each route but the feed, which streams, declares its request and answers with the contract's models
(broker/api_docs.py): a request its model refuses is a 400 before the view is called.
"""

import dataclasses
import functools
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests
from countdown_api.models import (
    Arrivals,
    ClaudeMessage,
    ClaudeRequest,
    ConfigResponse,
    DeviceAccount,
    DeviceArrivals,
    DeviceBikes,
    DeviceNotices,
    DeviceOAuthClient,
    DeviceRegistered,
    DeviceRegistration,
    DeviceWeather,
    EpaperConfig,
    PodcastPlayback,
    PodcastProgressReport,
    SetupReport,
    SetupStatus,
    SetupStops,
    SetupStopsSave,
    SoloistApiKey,
    SoloistKeyStatus,
    SpotifyAccessToken,
    SpotifyLoginCode,
    SpotifyLoginEmail,
    SpotifySignIn,
    SpotifySignInRequest,
    SpotifySignInResult,
    StoredPodcasts,
    TailscaleKey,
    TouchscreenConfig,
)
from cryptography.fernet import InvalidToken
from flask import Blueprint, Response, after_this_request, current_app, jsonify, request
from pydantic import ConfigDict, RootModel
from redis import RedisError
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from werkzeug.wsgi import FileWrapper

from broker.api_docs import ErrorBody, parsed_json, spec
from broker.api_docs import Response as Answers
from broker.auth import (
    bearer_of,
    hash_secret,
    require_device_auth,
    require_device_or_owner,
    require_device_secret,
    with_retry_after,
)
from broker.clients import claude, nrk, spotify, telegram
from broker.clients.claude import ClaudeError
from broker.clients.tailscale import KEY_TTL_SECONDS, TailscaleError, TailscaleNotConfiguredError
from broker.clients.telegram import TelegramError
from broker.db import db
from broker.models import DEVICE_TYPES, FRAME_FORMATS, Device, DeviceConfig, SpotifyToken
from broker.routes.pages import _contract_errors, _publish_saved, _write_subscriptions_to_redis
from broker.services import (
    accounts,
    assignments,
    bikes_map,
    config_sections,
    config_store,
    device_locks,
    feed,
    nrk_session,
    oauth_clients,
    panels,
    podcasts,
    registration,
    renderer_config,
    replacement,
    setup_location,
    soloist,
    spotify_login,
    spotify_sign_in,
    touchscreen_setup,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import BinaryIO

    from flask.typing import ResponseReturnValue
    from redis import Redis

    from broker.clients.tailscale import TailscaleClient
    from broker.services.claude_allowance import ClaudeAllowance
    from broker.services.tailscale_keys import LiveKeys

bp = Blueprint("devices", __name__, url_prefix="/api/devices")


@bp.errorhandler(device_locks.DeviceGoneError)
def _gone(_error: device_locks.DeviceGoneError) -> ResponseReturnValue:
    """Answer 404 for a device deleted while its config was being saved."""
    return jsonify(error="not found"), 404


# Where the admin approves a touchscreen that joined the tailnet with a key from here (issue_tailscale_key).
TAILSCALE_MACHINES_URL = "https://login.tailscale.com/admin/machines"
# ConfigResponse's members, by their tag, `type`.
CONFIGS = {"epaper": EpaperConfig, "touchscreen": TouchscreenConfig}
# What a touchscreen's own settings panel changes, and so what a PUT may: its look, when it sleeps, its clock, its
# language, how it shows lyrics, how soon it mentions a holiday, its Podcasts tab, the lights it may control, and its
# bike share.
SAVED_HERE = frozenset(
    {"clock_format", "language", "style", "display", "lyrics", "holidays", "podcasts", "lights", "bikes"}
)
# What a PUT sends back as it came and is never saved from it, whatever it says: the update channel, which only an
# admin sets (routes/admin.py). So a save made before an admin's change, sending the old one, still saves the rest.
IGNORED_HERE = frozenset({"update_channel"})
# The largest request passed on to Claude, in bytes: a whole setup's conversation is far smaller.
MAX_CLAUDE_REQUEST = 256 * 1024
# How soon a device asks for its OAuth client again after Pocket ID couldn't make it, in seconds (Retry-After).
OAUTH_CLIENT_RETRY_S = 5


class Config(RootModel[ConfigResponse]):
    """The contract's ConfigResponse: an e-paper screen's config or a touchscreen's, by its `type`."""


class Registration(DeviceRegistration):
    """The contract's DeviceRegistration, strictly: a size is a number, not "800" or true.

    The name is any string, cleaned as an owner's is (assignments.clean_name), so a blank one is none.
    """

    model_config = ConfigDict(strict=True)

    name: str | None = None


class StrictSetupReport(SetupReport):
    """The contract's SetupReport, strictly: "yes" is not true, as the contract's booleans go."""

    model_config = ConfigDict(strict=True)


class StrictProgressReport(PodcastProgressReport):
    """The contract's PodcastProgressReport, strictly: the position is a number, not "12"."""

    model_config = ConfigDict(strict=True)


def _throttled(view: Callable[..., ResponseReturnValue]) -> Callable[..., ResponseReturnValue]:
    """Throttle registrations per IP, every call counting, before the request is looked at."""

    @functools.wraps(view)
    def throttled(*args: object, **kwargs: object) -> ResponseReturnValue:
        throttle = current_app.extensions["register_throttle"]
        ip = request.remote_addr or "unknown"
        retry_after = throttle.retry_after(ip)
        if retry_after is not None:
            return with_retry_after(jsonify(error="too many registrations"), retry_after), 429
        # The call that reaches the limit still goes through; it's the next one that's refused.
        lockout = throttle.record(ip)
        if lockout is not None:
            current_app.logger.warning("Too many registrations from %s; locked out for %ss", ip, lockout)
        return view(*args, **kwargs)

    return throttled


@bp.post("/register")
@_throttled
@spec.validate(
    json=Registration,
    resp=Answers(
        HTTP_200=DeviceRegistered,
        HTTP_201=DeviceRegistered,
        HTTP_400=ErrorBody,
        HTTP_429=ErrorBody,
        HTTP_503=ErrorBody,
    ),
)
def register() -> ResponseReturnValue:
    """Give a device its identity.

    {"secret": ..., "type": ..., "width": ..., "height": ..., "format": ..., "brightness_control": ...} (the store
    contract's DeviceRegistration): the secret the device generated and keeps, what it is (one of DEVICE_TYPES; an
    e-paper screen if it doesn't say), its size in pixels and, for an e-paper screen only, the format it takes its frame
    in (one of FRAME_FORMATS). A touchscreen draws itself, so says no format, and may say whether it can set its
    screen's brightness (false if it doesn't) and which Pi it is ("serial", services/replacement.py). Any device may say
    the name it was given where it was made ("name", such as a friend's touchscreen's own), which a new device starts
    with as its device_name. It becomes a device at once (201 {device_id}); only the secret's hash is stored, and
    identifies the device. A repeat, e.g. on every boot, is a 200, and changes nothing. A new device's weather location
    is guessed from its IP.

    Throttled per IP, every call counting (one that's refused too), as anyone can call it.
    """
    sent = parsed_json(Registration)
    screen = _screen(sent)
    if isinstance(screen, str):
        return jsonify(error=screen), 400

    secret_hash = hash_secret(sent.secret)
    try:
        found = registration.register_screen(secret_hash, screen, ip=request.remote_addr)
    except IntegrityError:
        # The same secret registered by a simultaneous request that got in first: answer as for any repeat.
        db.session.rollback()
        found = registration.register_screen(secret_hash, screen, ip=request.remote_addr)

    if found is None:
        return with_retry_after(jsonify(error="too many devices waiting"), 60), 503
    return jsonify(device_id=found.device_id), 201 if found.created else 200


def _screen(sent: Registration) -> registration.Screen | str:
    """Return what the device says of itself (its type, size, frame format and name), or what's wrong with it."""
    screen = _screen_of_type(sent)
    if isinstance(screen, str) or sent.name is None:
        return screen
    try:
        cleaned = assignments.clean_name(sent.name)
    except assignments.NameTooLongError:
        return f"name must be at most {assignments.NAME_MAX} characters"
    return dataclasses.replace(screen, name=cleaned)


def _screen_of_type(sent: Registration) -> registration.Screen | str:
    """Return what the device says of its type, size and frame format, or what's wrong with it.

    A touchscreen draws itself, so says no format, and may say whether it can set its brightness; an e-paper screen
    says its format, and nothing of its brightness. One that doesn't say its type is an e-paper screen, but a type
    sent as null is no type.
    """
    if sent.type is None and "type" in sent.model_fields_set:
        return f"type must be one of {', '.join(DEVICE_TYPES)}"
    if sent.type == "touchscreen":
        if "format" in sent.model_fields_set:
            return "a touchscreen draws itself, so takes no format"
        return registration.Screen(
            "touchscreen", sent.width, sent.height, brightness_control=sent.brightness_control, serial=sent.serial
        )
    if said := sent.model_fields_set & {"brightness_control", "serial"}:
        return f"only a touchscreen says {' or '.join(sorted(said))}"
    if sent.format is None:
        return f"format must be one of {', '.join(FRAME_FORMATS)}"
    return registration.Screen("epaper", sent.width, sent.height, sent.format)


def _only_where_clients_are_made(view: Callable[..., ResponseReturnValue]) -> Callable[..., ResponseReturnValue]:
    """Answer 404 where the server makes no OAuth clients, before the request is looked at, and let nothing be cached.

    Outside the route's auth: a server with no OAuth set up answers as one from before the route did, whatever the
    secret. Every answer is no-store, a refusal's too. The view's marker as a device route goes with it
    (functools.wraps copies it), for the tests that go by it (auth.require_device_secret).
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if oauth_clients.enabled():
            answer = view(*args, **kwargs)
        else:
            answer = jsonify(error="this server makes no OAuth clients: carry on with the secret"), 404
        response = current_app.make_response(answer)
        response.headers["Cache-Control"] = "no-store"
        return response

    return wrapped


@bp.post("/oauth-client")
@_only_where_clients_are_made
@require_device_secret
@spec.validate(
    resp=Answers(
        HTTP_200=DeviceOAuthClient, HTTP_401=ErrorBody, HTTP_404=ErrorBody, HTTP_409=ErrorBody, HTTP_503=ErrorBody
    )
)
def create_oauth_client(device_id: str) -> ResponseReturnValue:
    """Answer a device someone owns its own OAuth client in Pocket ID (DeviceOAuthClient), making it if it has none.

    The contract's createDeviceOAuthClient. It takes the device's secret alone, never a token, whatever
    ALLOW_LEGACY_AUTH says: the client is made inside this request with that secret as its own, as only the secret's
    hash is kept (services/oauth_clients.py). Asking again answers the same client, `screen-` and the device's id,
    and puts it right in Pocket ID, where it may have been lost. 404 where the server makes no clients (no OAuth set
    up), 401 for a missing or unknown secret, 409 while no one owns the device, and 503 with Retry-After when Pocket ID
    couldn't make the client: nothing is saved, and the next call tries again. The same 503 when another request of
    the device's has been making the client for some seconds and is at it still. Never cached (no-store, every
    answer), and the secret is never logged.
    """
    try:
        client_id = oauth_clients.client_for(device_id, bearer_of(request.headers.get("Authorization", "")))
    except oauth_clients.NotPairedError:
        return jsonify(error="the device isn't paired yet"), 409
    except oauth_clients.StillMakingError:
        # Another request of the device's own is at it, and Pocket ID is slow: this one holds no thread meanwhile.
        return with_retry_after(jsonify(error="the client is still being made"), OAUTH_CLIENT_RETRY_S), 503
    except oauth_clients.FAILURES as error:
        # Its text is safe to log (clients/pocket_id.py, oauth.py): what failed and a status, never the secret.
        current_app.logger.warning("Pocket ID didn't make device %s its OAuth client: %s", device_id, error)
        return with_retry_after(jsonify(error="Pocket ID couldn't make the client"), OAUTH_CLIENT_RETRY_S), 503
    return DeviceOAuthClient(client_id=client_id).model_dump(mode="json"), 200


@bp.get("/config")
@require_device_or_owner
@spec.validate(resp=Answers(HTTP_200=Config, HTTP_304=None))
def get_config(device_id: str, *, by_device: bool) -> ResponseReturnValue:  # noqa: ARG001 -- the same for both
    """Answer the device's config (ConfigResponse), paired or not, with no pairing code, and its version as the ETag.

    Takes the device's secret as `Authorization: Bearer <secret>`, or, from the settings site, its owner's login and
    ?device_id= (auth.require_device_or_owner). With If-None-Match of the version, a 304 while it's still the config.
    """
    built = renderer_config.build(db.session.get_one(DeviceConfig, device_id), pairing_code=None)
    etag = config_sections.version_of(built)
    if etag in _etags(request.headers.get("If-None-Match", ""), weak=True):
        return "", 304, {"ETag": etag}
    return renderer_config.as_json(built), 200, {"ETag": etag}


def _keep_left_out(sent: EpaperConfig | TouchscreenConfig, current: EpaperConfig | TouchscreenConfig) -> None:
    """Keep, in `sent`, what a device whose contract is older leaves out (parcels' window, the arrivals' grouping)."""
    if isinstance(sent, TouchscreenConfig) and sent.parcels is not None and isinstance(current, TouchscreenConfig):
        kept = {
            name: getattr(current.parcels, name)
            for name in type(sent.parcels).model_fields
            if name not in sent.parcels.model_fields_set
        }
        sent.parcels = sent.parcels.model_copy(update=kept)
    if sent.arrivals.group_by_route is None:
        sent.arrivals = sent.arrivals.model_copy(update={"group_by_route": current.arrivals.group_by_route})


def _save_own(config: DeviceConfig, sent: EpaperConfig | TouchscreenConfig, changed: list[str]) -> str | None:
    """Write a touchscreen's whole save to its settings; return why it can't be saved, or None once it's written.

    `changed` is what the save changes of the config as it stands: anything but SAVED_HERE is refused.
    """
    if not isinstance(sent, TouchscreenConfig) or not set(changed) <= SAVED_HERE:
        refused = [name for name in changed if name not in SAVED_HERE] or ["type"]
        return f"only {', '.join(sorted(SAVED_HERE))} can be saved here, not {', '.join(refused)}"
    config.clock_format = sent.clock_format
    config.theme = sent.style.skin
    config.theme_colour, config.theme_dynamic = config_sections.touchscreen_colour(sent.style)
    # Its brightness and quiet hours too, each kept as saved if a device that doesn't know it yet sends none.
    config_sections.set_section(config, "display", sent.display)
    # A device that doesn't know its language yet sends none: it keeps what's saved.
    if "language" in sent.model_fields_set:
        config.language = sent.language
    # A device that doesn't know lyrics yet sends none: it keeps what's saved.
    if sent.lyrics is not None:
        config.lyrics_size, config.lyrics_align = sent.lyrics.size, sent.lyrics.align
    if sent.holidays is not None:
        config.holidays_days_ahead = sent.holidays.days_ahead
    # Left out, its Podcasts tab stays as it's saved.
    if sent.podcasts is not None:
        config_sections.set_section(config, "podcasts", sent.podcasts)
    # A device that doesn't know bike share yet sends none: it keeps what's saved. A sent null is off.
    if "bikes" in sent.model_fields_set:
        config_sections.set_section(config, "bikes", sent.bikes)
    # A device that doesn't know lights yet sends none: it keeps what's saved. A sent null is no light controls.
    # Last, as the one that may be refused (an address that isn't a Home Assistant's).
    if "lights" in sent.model_fields_set:
        return config_sections.set_section(config, "lights", sent.lights)
    return None


@bp.put("/config")
@require_device_auth
@spec.validate(
    json=Config,
    resp=Answers(HTTP_200=Config, HTTP_400=ErrorBody, HTTP_403=ErrorBody, HTTP_409=ErrorBody),
)
def put_config(device_id: str) -> ResponseReturnValue:
    """Save a touchscreen's own settings from the whole config it sends, and answer the config as saved.

    400 for a config the contract doesn't allow (whoever sends it) or that changes anything but SAVED_HERE (read-only
    fields included, but for IGNORED_HERE, which is never saved from it), 409 for a device no one has paired yet, or
    an e-paper screen, which has no settings panel of its own, and for an If-Match that isn't the config's version
    any more; 403 when its owner doesn't approve the save (accounts.approves_device_save).
    """
    device = db.session.get_one(Device, device_id)
    if device.paired_at is None or device.type != "touchscreen":
        return jsonify(error="only a paired touchscreen saves its own config; set it up on the settings site"), 409
    if not accounts.approves_device_save(device):
        return jsonify(error="the device's owner hasn't approved this save"), 403
    if_match = request.headers.get("If-Match")

    def change(config: DeviceConfig) -> tuple[ResponseReturnValue | None, bool]:
        current = renderer_config.build(config, pairing_code=None)
        if if_match is not None and config_sections.version_of(current) not in _etags(if_match):
            return _stale(), False
        # A copy each time: a save made meanwhile runs the change again.
        sent = parsed_json(Config).root.model_copy(deep=True)
        _keep_left_out(sent, current)
        changed = sorted(
            name
            for name in type(current).model_fields.keys() - IGNORED_HERE
            if name in sent.model_fields_set and getattr(sent, name) != getattr(current, name)
        )
        if reason := _save_own(config, sent, changed):
            return (jsonify(error=reason), 400), False
        # What the providers fetch for it changes with its podcasts and its bike share.
        return None, bool({"podcasts", "bikes"} & set(changed))

    try:
        refused, subscribed = device_locks.save(device_id, change, keep=_kept)
    except device_locks.ChangedError:
        return _stale()
    if refused is not None:
        return refused
    # Every screen's copy, as a save on the settings site does (the render pool never draws a touchscreen, so
    # there's nothing to queue). A change to its podcasts is the NRK provider's to read, and to its bike share the
    # bike-share provider's, from the subscriptions.
    if subscribed:
        _write_subscriptions_to_redis()
    config_store.publish_all()
    return _saved(db.session.get_one(DeviceConfig, device_id))


def _kept(outcome: tuple[ResponseReturnValue | None, bool]) -> bool:
    """Whether a change (a refusal or None, and a flag) is to be saved: it wasn't refused."""
    return outcome[0] is None


@bp.put("/config/<section>")
@require_device_or_owner
# The body's model is the section's, so the view checks it: after the section is known (a 404 if not) and the
# If-Match is (428, 409), and a JSON null clears a section that may be none.
@spec.validate(
    resp=Answers(
        HTTP_200=Config,
        HTTP_400=ErrorBody,
        HTTP_403=ErrorBody,
        HTTP_404=ErrorBody,
        HTTP_409=ErrorBody,
        HTTP_428=ErrorBody,
        HTTP_503=ErrorBody,
    )
)
def put_config_section(device_id: str, section: str, *, by_device: bool) -> ResponseReturnValue:
    """Replace one section of the device's config whole (config_sections), and answer the config as saved.

    Needs If-Match, the version the change was made to (428 without): a stale one is a 409, so the caller reloads
    rather than overwrites what was saved in between. The section is put into the config as it stands and the result
    validated with the device type's model (400 if it refuses it, or the value can't be saved); one the type doesn't
    have is a 404. A device saves its own config only as a paired touchscreen whose owner approves (403 otherwise);
    on the settings site, any device of the person's (auth.require_device_or_owner). 503 when a weather place can't
    be checked with Open-Meteo right now, or an address with Kartverket or Binable.
    """
    device = db.session.get_one(Device, device_id)
    if by_device and (refused := _refused_own_save(device)):
        return refused
    model = CONFIGS[device.type]
    if section not in config_sections.sections(model):
        return jsonify(error=f"a {device.type} config has no section {section!r}"), 404
    if_match = request.headers.get("If-Match")
    if if_match is None:
        return jsonify(error="send the config's version (its ETag) as If-Match"), 428

    def change(config: DeviceConfig) -> tuple[ResponseReturnValue | None, bool]:
        current = renderer_config.build(config, pairing_code=None)
        if config_sections.version_of(current) not in _etags(if_match):
            return _stale(), False
        body = request.get_json(silent=True)
        # A null clears a section that may be none (lights, bikes); for any other, and for a body that isn't JSON, a
        # 400.
        cleared = section in config_sections.NULLABLE and request.get_data().strip() == b"null"
        try:
            if body is None and not cleared:
                raise ValueError  # noqa: TRY301 -- the same answer as a section the model refuses
            spliced = model.model_validate({**current.model_dump(mode="json"), section: body})
        except ValueError:  # pydantic's ValidationError is one
            return (jsonify(error=f"not a {section} the contract allows for a {device.type}"), 400), False
        turned = isinstance(spliced, EpaperConfig) and spliced.style.orientation != config.orientation
        return _set_section(config, section, getattr(spliced, section)), turned

    try:
        refused, turned = device_locks.save(device_id, change, keep=_kept)
    except device_locks.ChangedError:
        return _stale()
    if refused is not None:
        return refused
    _publish_saved(device_id, turned=turned)
    return _saved(db.session.get_one(DeviceConfig, device_id))


def _refused_own_save(device: Device) -> ResponseReturnValue | None:
    """Return the 403 for a device that may not save its own config, or None if it may."""
    if device.paired_at is None or device.type != "touchscreen":
        return jsonify(error="only a paired touchscreen saves its own config; set it up on the settings site"), 403
    if not accounts.approves_device_save(device):
        return jsonify(error="the device's owner hasn't approved this save"), 403
    return None


def _set_section(config: DeviceConfig, section: str, value: object) -> ResponseReturnValue | None:
    """Write a section to the device's settings; return the answer if it can't be saved, or None if it was."""
    try:
        reason = config_sections.set_section(config, section, value)
    except config_sections.SectionUnavailableError as error:
        return with_retry_after(jsonify(error=error.reason), 60), 503
    if reason is not None:
        return jsonify(error=reason), 400
    # Every save is checked as the settings page's are: the config it makes, as built, against the type's model.
    if _contract_errors(config):
        return jsonify(error=f"not a {section} the contract allows for a {config.device.type}"), 400
    return None


def _etags(header: str, *, weak: bool = False) -> set[str]:
    """Return the ETags an If-Match header lists; `weak` for If-None-Match's, where W/"x" is "x" too."""
    tags = {tag.strip() for tag in header.split(",") if tag.strip()}
    return {tag.removeprefix("W/") for tag in tags} if weak else tags


def _stale() -> ResponseReturnValue:
    return jsonify(error="the config has changed since: read it again"), 409


def _saved(config: DeviceConfig) -> ResponseReturnValue:
    """Answer the config as saved, with its new version."""
    built = renderer_config.build(config, pairing_code=None)
    return renderer_config.as_json(built), 200, {"ETag": config_sections.version_of(built)}


@bp.get("/spotify/token")
@require_device_auth
@spec.validate(
    resp=Answers(
        HTTP_200=SpotifyAccessToken, HTTP_403=ErrorBody, HTTP_404=ErrorBody, HTTP_409=ErrorBody, HTTP_502=ErrorBody
    )
)
def spotify_token(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen an access token for its owner's Spotify (SpotifyAccessToken).

    404 when the owner's account hasn't linked Spotify, 403 when the link was made without the scopes a touchscreen
    plays with (linking it again on the Account page grants them), 409 for a device no one has paired yet or an e-paper
    screen, and 502 when Spotify won't renew the token.
    """
    device = db.session.get_one(Device, device_id)
    if device.paired_at is None or device.type != "touchscreen" or device.owner is None:
        return jsonify(error="only a paired touchscreen gets a Spotify token"), 409
    link = db.session.get(SpotifyToken, device.owner)
    if link is None:
        return jsonify(error="the owner's account hasn't linked Spotify"), 404
    if spotify.lacks_touchscreen_scopes(link):
        return jsonify(error="link Spotify again on the Account page to play it on a touchscreen"), 403
    try:
        token = spotify.touchscreen_token(device_id)
    except requests.RequestException as error:
        # Its type only: the error's text may carry the request, and so the refresh token.
        current_app.logger.warning("Spotify didn't renew a touchscreen's token: %s", type(error).__name__)
        return jsonify(error="Spotify couldn't renew the token"), 502
    if token is None:  # unlinked in between
        return jsonify(error="the owner's account hasn't linked Spotify"), 404
    return token.model_dump(mode="json"), 200


def _soloist_touchscreen(device_id: str) -> ResponseReturnValue | None:
    """Return the 409 for a device that has no Soloist key: one not paired yet, or an e-paper screen."""
    if soloist.is_paired_touchscreen(db.session.get_one(Device, device_id)):
        return None
    return jsonify(error="only a paired touchscreen has a Soloist API key"), 409


@bp.get("/soloist")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SoloistKeyStatus, HTTP_409=ErrorBody))
def soloist_key_status(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen whether it has its Soloist API key saved (SoloistKeyStatus), and never the key.

    So its page can skip asking for one, or show the code to the owner's soloist-key page when it has none. 409 for a
    device no one has paired yet or an e-paper screen.
    """
    if (refusal := _soloist_touchscreen(device_id)) is not None:
        return refusal
    return SoloistKeyStatus(saved=soloist.has_key(device_id)).model_dump(mode="json"), 200


@bp.get("/soloist/key")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SoloistApiKey, HTTP_404=ErrorBody, HTTP_409=ErrorBody))
def soloist_key(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen its Soloist API key (SoloistApiKey), to start Soloist with for each of its people.

    The one route that sends a saved key: Soloist runs on the touchscreen's Pi and takes it at every start. A
    touchscreen is only ever sent the key saved for it (services/soloist.py), so a device anyone registers gets no one
    else's. Never cached (no-store), never logged, and never answered to a web page (broker/cors.py). 404 when it has
    no key, and 409 for a device no one has paired yet or an e-paper screen.
    """
    if (refusal := _soloist_touchscreen(device_id)) is not None:
        return refusal
    saved = soloist.key_of(device_id)
    if saved is None:
        return jsonify(error="no Soloist API key saved"), 404
    try:
        key = saved.key
    except InvalidToken:
        # CREDENTIAL_ENCRYPTION_KEY changed since it was saved: as good as none, until the owner pastes it again.
        current_app.logger.warning("A saved Soloist API key won't decrypt; it has to be saved again")
        return jsonify(error="no Soloist API key saved"), 404
    return SoloistApiKey(api_key=key).model_dump(mode="json"), 200, {"Cache-Control": "no-store"}


@bp.put("/soloist/key")
@require_device_auth
@spec.validate(json=SoloistApiKey, resp=Answers(HTTP_204=None, HTTP_400=ErrorBody, HTTP_409=ErrorBody))
def save_soloist_key(device_id: str) -> ResponseReturnValue:
    """Save the paired touchscreen's Soloist API key (SoloistApiKey), over any it had: its owner made it on its screen.

    As the phone wizard saves one (setup_api.soloist_key), with the touchscreen's own login instead of its owner's, and
    a setup at the key's step moves on. 400 for what can't be a key (soloist.key_from), and 409 for a device no one has
    paired yet or an e-paper screen. Never logged, and never answered to a web page (broker/cors.py).
    """
    if (refusal := _soloist_touchscreen(device_id)) is not None:
        return refusal
    key = soloist.key_from(parsed_json(SoloistApiKey).api_key)
    if key is None:
        return jsonify(error="that can't be a Soloist API key"), 400
    soloist.save(device_id, key)
    return "", 204


@bp.post("/tailscale/key")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=TailscaleKey, HTTP_409=ErrorBody, HTTP_502=ErrorBody, HTTP_503=ErrorBody))
def issue_tailscale_key(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen a new Tailscale auth key to join the admin's tailnet with (TailscaleKey).

    Its root service passes the key to `tailscale up`, so the admin can reach it for maintenance wherever it lives.
    Only a touchscreen someone owns gets one: anyone can register a device, but pairing takes a login. The key works
    once, for ten minutes, and unless TAILSCALE_PREAUTHORIZED is set leaves the touchscreen waiting for the admin's
    approval in the tailnet (clients/tailscale.py). A new key takes the place of the touchscreen's last one, which is
    revoked first, so it has one key that works at most, however often it asks (services/tailscale_keys.py), and the
    nodes of its earlier registrations are taken off the tailnet (services/replacement.py). Never cached (no-store),
    never logged, and never answered to a web page (broker/cors.py). 409 for a device no one has paired yet or an
    e-paper screen, 503 when the server has no Tailscale OAuth client, and 502 when Tailscale won't make the key.
    """
    device = db.session.get_one(Device, device_id)
    if not soloist.is_paired_touchscreen(device):
        return jsonify(error="only a paired touchscreen gets a Tailscale auth key"), 409
    try:
        client = replacement.tailscale_client()
    except TailscaleNotConfiguredError:
        return jsonify(error="this server makes no Tailscale auth keys"), 503
    live: LiveKeys = current_app.extensions["tailscale_keys"]
    _revoke_tailscale_key(client, live.take(device_id))
    # It asks only while logged out, so it is on no node of an earlier one. Before it joins, so that its name is
    # free there again.
    replacement.remove_stale_nodes(device_id, client)
    try:
        issued = client.create_key(device_id)
    except TailscaleError as error:
        # Its text is safe to log (clients/tailscale.py): a status or an error's type, never a secret.
        current_app.logger.warning("Tailscale didn't make a touchscreen's auth key: %s", error)
        return jsonify(error="Tailscale couldn't make the key"), 502
    # One made meanwhile, by a request at the same time: this key is the one that stays.
    _revoke_tailscale_key(client, live.remember(device_id, issued.id))
    current_app.logger.info("Made a Tailscale auth key for a touchscreen")
    notice = _tailscale_join_notice(device, preauthorized=current_app.config["TAILSCALE_PREAUTHORIZED"])

    @after_this_request
    def tell_the_admin(response: Response) -> Response:
        # Once the touchscreen has its answer, so it never waits on Telegram. On the answer that is sent, which is
        # not the one returned here: the route's checks (broker/api_docs.py) make it anew.
        response.call_on_close(notice)
        return response

    return (
        TailscaleKey(key=issued.key, expires_in=KEY_TTL_SECONDS).model_dump(mode="json"),
        200,
        {"Cache-Control": "no-store"},
    )


def _tailscale_join_notice(device: Device, *, preauthorized: bool) -> Callable[[], None]:
    """Return what tells the admin a touchscreen is joining the tailnet, which sends no notice of its own.

    A Telegram message with the touchscreen's name and where to approve it, sent when called (clients/telegram.py).
    Nothing is sent while the bot is unset, and a failure is logged, not raised: the key is already handed over.
    Everything it needs is read here, since it is called after the request is over.
    """
    config = current_app.config
    token, chat_id = config["TELEGRAM_BOT_TOKEN"], config["TELEGRAM_ADMIN_CHAT_ID"]
    session = current_app.extensions.get("telegram_session")
    logger = current_app.logger
    named = f"{device.device_name} ({device.device_id})" if device.device_name else device.device_id
    then = "It is approved already." if preauthorized else f"Approve it to let it on: {TAILSCALE_MACHINES_URL}"
    text = f"A touchscreen is joining the tailnet: {named}. {then}"

    def send() -> None:
        if not (token and chat_id):
            return
        try:
            telegram.send_message(token, chat_id, text, session)
        except TelegramError as error:
            logger.warning("Telegram didn't tell the admin a touchscreen is joining the tailnet: %s", error)

    return send


def _revoke_tailscale_key(client: TailscaleClient, key_id: str | None) -> None:
    """Revoke a touchscreen's earlier key, if it has one. A failure is logged, not raised: the key runs out anyway."""
    if key_id is None:
        return
    try:
        client.revoke_key(key_id)
    except TailscaleError as error:
        current_app.logger.warning("Tailscale didn't revoke a touchscreen's earlier auth key: %s", error)


@bp.post("/claude/v1/messages")
@require_device_auth
@spec.validate(
    json=ClaudeRequest,
    resp=Answers(
        HTTP_200=ClaudeMessage,
        HTTP_400=ErrorBody,
        HTTP_409=ErrorBody,
        HTTP_413=ErrorBody,
        HTTP_429=ErrorBody,
        HTTP_502=ErrorBody,
        HTTP_503=ErrorBody,
    ),
)
def send_claude_message(device_id: str) -> ResponseReturnValue:
    """Pass a touchscreen's request on to Claude with the server's API key, and answer what Claude does (ClaudeMessage).

    Claude guides a touchscreen's first setup, which starts before anyone owns it, so one nobody owns yet may ask too:
    all of those share a small allowance, and each owned one has its own (services/claude_allowance.py). Only what the
    contract's ClaudeRequest has is passed on. Never cached (no-store), never logged, and never answered to a web page
    (broker/cors.py). 409 for an e-paper screen, 400 for a model the server doesn't use or a tool of Anthropic's own
    (each of its calls costs money), 413 for too large a request, 429 with Retry-After once the allowance is used up,
    502 when Claude couldn't be reached or didn't take the request, and 503 when the server has no API key.
    """
    refused = _claude_refusal(db.session.get_one(Device, device_id))
    if refused is not None:
        return refused
    # Claude may take half a minute: the database's connection is given back meanwhile.
    db.session.close()
    try:
        answer = claude.send_message(
            current_app.config["ANTHROPIC_API_KEY"],
            parsed_json(ClaudeRequest).model_dump(mode="json", exclude_unset=True),
            current_app.extensions.get("claude_session"),
        )
    except ClaudeError as error:
        # Its text is safe to log (clients/claude.py): a status or an error's type, never the key or what was said.
        current_app.logger.warning("Claude didn't answer a touchscreen: %s", error)
        return jsonify(error="Claude couldn't answer"), 502
    return jsonify(answer), 200, {"Cache-Control": "no-store"}


def _claude_refusal(device: Device) -> ResponseReturnValue | None:
    """Return the answer to a request that isn't passed on to Claude; None for one that is, which counts as asked."""
    refusal: tuple[str, int] | None = None
    if device.type != "touchscreen":
        refusal = "only a touchscreen asks Claude", 409
    elif not current_app.config["ANTHROPIC_API_KEY"]:
        refusal = "this server has no Claude API key", 503
    elif len(request.get_data()) > MAX_CLAUDE_REQUEST:
        refusal = "the request is too large", 413
    elif parsed_json(ClaudeRequest).model not in claude.MODELS:
        refusal = "the server doesn't use that model", 400
    elif any(tool.get("type") not in (None, "custom") for tool in parsed_json(ClaudeRequest).tools or []):
        refusal = "the tools may only be the touchscreen's own", 400
    if refusal is not None:
        error, status = refusal
        return jsonify(error=error), status
    allowance: ClaudeAllowance = current_app.extensions["claude_allowance"]
    wait = allowance.take(device.device_id, owned=soloist.is_paired_touchscreen(device))
    if wait is None:
        return None
    current_app.logger.warning("A touchscreen has used up what it may ask Claude for now")
    return jsonify(error="asked Claude too often"), 429, {"Retry-After": str(wait)}


@bp.post("/spotify/sign-ins")
@require_device_auth
@spec.validate(json=SpotifySignInRequest, resp=Answers(HTTP_201=SpotifySignIn, HTTP_400=ErrorBody, HTTP_409=ErrorBody))
def create_spotify_sign_in(device_id: str) -> ResponseReturnValue:
    """Answer a touchscreen a Spotify sign-in to show as a code to scan (SpotifySignIn).

    It sends its client id, PKCE challenge and scopes, and whether someone new is signing in (SpotifySignInRequest),
    and keeps the verifier. The answer's
    redirect_uri is the settings site's callback, which it sends again when it exchanges Spotify's code. 400 for a
    request that isn't one, and 409 for an e-paper screen.
    """
    device = db.session.get_one(Device, device_id)
    if device.type != "touchscreen":
        return jsonify(error="only a touchscreen signs in to Spotify"), 409
    asked = parsed_json(SpotifySignInRequest)
    redirect_uri = spotify_sign_in.callback_uri()
    started = spotify_sign_in.start(
        device, asked.client_id, asked.code_challenge, asked.scope, redirect_uri, someone_new=asked.someone_new is True
    )
    answer = SpotifySignIn(
        id=started.id, redirect_uri=redirect_uri, expires_in=int(spotify_sign_in.TTL.total_seconds())
    )
    return answer.model_dump(mode="json"), 201


@bp.get("/spotify/sign-ins/<id>")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SpotifySignInResult, HTTP_404=ErrorBody))
def get_spotify_sign_in(device_id: str, id: str) -> ResponseReturnValue:  # noqa: A002 -- the contract's {id}
    """Answer a touchscreen where its Spotify sign-in stands (SpotifySignInResult), and Spotify's code once, when done.

    404 for no such sign-in of this touchscreen's, one that has lapsed, or one already answered.
    """
    taken = spotify_sign_in.take(device_id, id)
    if taken is None:
        return jsonify(error="no such sign-in: start another"), 404
    status, answer = taken
    result = SpotifySignInResult(
        status=status,
        code=answer if status == "done" else None,
        error=answer if status == "failed" else None,
    )
    return result.model_dump(mode="json", exclude_none=True), 200, {"Cache-Control": "no-store"}


@bp.get("/spotify/login-code")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SpotifyLoginCode, HTTP_404=ErrorBody, HTTP_409=ErrorBody))
def get_spotify_login_code(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen the one-time Spotify login code its owner left (SpotifyLoginCode), and take it out.

    The code Spotify emailed or texted the owner, which they typed into the phone wizard
    (setup_api.deposit_login_code): the touchscreen finishes signing a person in to Spotify with it, instead of a code
    to scan. Single-use and answered once, so a second ask is a 404; the touchscreen polls while it waits. Never cached
    (no-store), never logged, and never answered to a web page (broker/cors.py). 404 while none is waiting, and 409 for
    a device no one has paired yet or an e-paper screen.
    """
    return _taken_login(device_id, "code")


@bp.get("/spotify/login-email")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SpotifyLoginEmail, HTTP_404=ErrorBody, HTTP_409=ErrorBody))
def get_spotify_login_email(device_id: str) -> ResponseReturnValue:
    """Answer a paired touchscreen the Spotify email its owner left (SpotifyLoginEmail), and take it out.

    What the owner gave in the phone wizard (setup_api.deposit_login_email), for the touchscreen to type into Spotify's
    page on its own screen. Answered once, as the code that follows is (get_spotify_login_code), and refused alike.
    """
    return _taken_login(device_id, "email")


def _taken_login(device_id: str, kind: spotify_login.Kind) -> ResponseReturnValue:
    if not soloist.is_paired_touchscreen(db.session.get_one(Device, device_id)):
        return jsonify(error="only a paired touchscreen signs in to Spotify"), 409
    value = spotify_login.take(device_id, kind)
    if value is None:
        return jsonify(error=f"no Spotify login {kind} waiting"), 404
    return {kind: value}, 200, {"Cache-Control": "no-store"}


@bp.get("/setup")
@require_device_or_owner
@spec.validate(resp=Answers(HTTP_200=SetupStatus, HTTP_404=ErrorBody, HTTP_409=ErrorBody))
def get_setup(device_id: str, *, by_device: bool) -> ResponseReturnValue:  # noqa: ARG001 -- the same for both
    """Answer where a touchscreen's setup stands (SetupStatus), to it and to its owner's phone alike.

    Takes the device's secret, or, from the settings site, its owner's login and ?device_id=
    (auth.require_device_or_owner). 404 for a touchscreen that has reported nothing, which doesn't take part, and 409
    for an e-paper screen.
    """
    device = db.session.get_one(Device, device_id)
    if device.type != "touchscreen":
        return jsonify(error="only a touchscreen has a setup"), 409
    status = touchscreen_setup.status(device, spotify_sign_in.callback_uri())
    if status is None:
        return jsonify(error="the touchscreen has reported nothing of its setup"), 404
    return status.model_dump(mode="json", exclude_none=True), 200, {"Cache-Control": "no-store"}


@bp.put("/setup")
@require_device_auth
@spec.validate(
    json=StrictSetupReport,
    resp=Answers(HTTP_200=SetupStatus, HTTP_400=ErrorBody, HTTP_404=ErrorBody, HTTP_409=ErrorBody),
)
def report_setup(device_id: str) -> ResponseReturnValue:
    """Keep what a touchscreen reports of its own setup (SetupReport), and answer where the setup then stands.

    Paired or not: its first report comes as soon as it has registered, with its first Spotify sign-in's challenge,
    and makes it a touchscreen that takes part. 400 for a body that isn't a report, and 409 for an e-paper screen.
    """
    device = db.session.get_one(Device, device_id)
    if device.type != "touchscreen":
        return jsonify(error="only a touchscreen has a setup"), 409
    # Every field of a report may be left out, so a body that isn't a JSON object (which SpecTree reads as {}) is
    # refused here.
    if not isinstance(request.get_json(silent=True), dict):
        return jsonify(error="send what the touchscreen knows of its setup, as a SetupReport"), 400
    touchscreen_setup.report(device, parsed_json(StrictSetupReport))
    status = touchscreen_setup.status(device, spotify_sign_in.callback_uri())
    if status is None:  # pragma: no cover -- it has just reported
        return jsonify(error="the touchscreen has reported nothing of its setup"), 404
    return status.model_dump(mode="json", exclude_none=True), 200, {"Cache-Control": "no-store"}


@bp.get("/setup/stops")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=SetupStops, HTTP_409=ErrorBody, HTTP_502=ErrorBody))
def get_setup_stops(device_id: str) -> ResponseReturnValue:
    """Answer roughly where a touchscreen being set up is and the stops near it, for Claude to offer (SetupStops).

    The stops answered are kept, as the only ones save_setup_stops takes. 409 until the owner has said where it is, and
    502 when the postcode's source couldn't be asked. Never cached (no-store).
    """
    if not touchscreen_setup.has_location(db.session.get_one(Device, device_id)):
        return jsonify(error="the touchscreen has no location yet"), 409
    try:
        near = setup_location.near_saved(db.session.get_one(DeviceConfig, device_id))
    except setup_location.LookupUnavailableError:
        return jsonify(error="couldn't look up where the touchscreen is"), 502
    touchscreen_setup.stops_offered(device_id, [stop["id"] for stop in (*near["stations"], *near["bus_stops"])])
    return near, 200, {"Cache-Control": "no-store"}


@bp.put("/setup/stops")
@require_device_auth
@spec.validate(json=SetupStopsSave, resp=Answers(HTTP_204=None, HTTP_400=ErrorBody, HTTP_403=ErrorBody))
def save_setup_stops(device_id: str) -> ResponseReturnValue:
    """Save the stops a touchscreen's owner uses as its arrivals, in place of any it had (SetupStopsSave).

    400 for one that get_setup_stops didn't just answer, and 403 for a device that may not save its own config.
    """
    device = db.session.get_one(Device, device_id)
    if refused := _refused_own_save(device):
        return refused
    stops = parsed_json(SetupStopsSave).stops
    offered = device.setup.offered_stop_ids if device.setup is not None else []
    if not {stop.id for stop in stops} <= set(offered):
        return jsonify(error="only the stops just offered can be saved"), 400
    with device_locks.saving(device_id) as config:
        if refused := _set_section(config, "arrivals", Arrivals(stops=stops, group_by_route=None)):
            db.session.rollback()
            return refused
        db.session.commit()
    _publish_saved(device_id, turned=False)
    return "", 204


@bp.get("/account")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=DeviceAccount, HTTP_409=ErrorBody))
def account(device_id: str) -> ResponseReturnValue:
    """Answer a paired device which services its owner's account has linked (DeviceAccount, getAccount).

    The links are the account's, not the device's, so they aren't in its config: with them a touchscreen tells a
    service that's switched off from one never set up. Only whether each is linked; 409 for a device no one has paired.

    A touchscreen takes its first 200 here to mean it is paired. So one whose pairing waits for its OAuth client
    (oauth_clients.pairing_waits) is a 409 still, though someone owns it.
    """
    device = db.session.get_one(Device, device_id)
    if device.paired_at is None or device.owner is None or oauth_clients.pairing_waits(device) is not None:
        return jsonify(error="the device isn't paired yet"), 409
    return accounts.links(device.owner).model_dump(mode="json"), 200


@bp.get("/weather")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=DeviceWeather, HTTP_409=ErrorBody, HTTP_503=ErrorBody))
def weather(device_id: str) -> ResponseReturnValue:
    """Answer the device's weather (DeviceWeather): its place's forecast, as the store has it."""
    return _panel(panels.weather, device_id)


@bp.get("/arrivals")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=DeviceArrivals, HTTP_409=ErrorBody, HTTP_503=ErrorBody))
def arrivals(device_id: str) -> ResponseReturnValue:
    """Answer the device's live arrivals (DeviceArrivals): each of its stops' departures, as the store has them."""
    return _panel(panels.arrivals, device_id)


@bp.get("/bikes")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=DeviceBikes, HTTP_409=ErrorBody, HTTP_503=ErrorBody))
def bikes(device_id: str) -> ResponseReturnValue:
    """Answer the device's nearby bikes and scooters (DeviceBikes): what the store has at its bike-share position."""
    return _panel(panels.bikes, device_id)


# How much of a map is read from disk at a time as it's answered.
MAP_CHUNK = 64 * 1024


@bp.get("/bikes/map")
@require_device_auth
def get_bikes_map(device_id: str) -> ResponseReturnValue:
    """Answer the map round the device's bike-share position (getBikesMap): a PMTiles archive, in byte ranges.

    Not declared with spec.validate: it passes a file through, which SpecTree would read whole. A Range is answered
    with those bytes (206), one starting past the end (or not a single range of bytes) with 416 and the archive's size,
    and a request without one with the whole archive. The ETag is strong and changes with each cut, as each cut is a
    new file renamed into place. 404 with bike share off, no position or no map cut yet; 409 and 503 as getBikes.
    """
    store = current_app.extensions["redis"]
    try:
        position = panels.bikes_position(store, device_id)
    except panels.NotPairedError:
        return jsonify(error="the device isn't paired yet"), 409
    except RedisError as error:
        current_app.logger.warning("Couldn't read a device's config from Redis: %s", type(error).__name__)
        return with_retry_after(jsonify(error="the store couldn't be reached"), 5), 503
    if position is None:
        return jsonify(error="bike share is off, or has no position"), 404
    try:
        archive = bikes_map.path(Path(current_app.config["BIKES_MAP_ROOT"]), position).open("rb")
    except FileNotFoundError:
        return jsonify(error="the map isn't cut yet; try again in a few minutes"), 404
    return _map_answer(archive)


def _map_answer(archive: BinaryIO) -> Response:
    """Answer an open map as asked: whole, or the one range of it the Range header asks for.

    Its size and ETag are the open file's own (fstat), so a cut renamed into place while it's read never pairs one
    cut's ETag with another's bytes. Werkzeug's own FileWrapper, not the server's: it can seek to a range's start.
    """
    stat = os.fstat(archive.fileno())
    answer = Response(FileWrapper(archive, MAP_CHUNK), mimetype=bikes_map.MEDIA_TYPE, direct_passthrough=True)
    answer.content_length = stat.st_size
    # Strong (set_etag's default): a PMTiles reader drops a weak one, and with it its check that the cut is the same.
    answer.set_etag(f"{stat.st_ino:x}-{stat.st_mtime_ns:x}-{stat.st_size:x}")
    # Only for the device that asked, and checked again before a cached copy is used.
    answer.cache_control.private = True
    answer.cache_control.no_cache = True
    try:
        answer.make_conditional(request, accept_ranges=True, complete_length=stat.st_size)
    except RequestedRangeNotSatisfiable:
        answer.close()
        refused = jsonify(error="the range isn't one range of bytes within the map")
        refused.status_code = 416
        refused.headers["Content-Range"] = f"bytes */{stat.st_size}"
        refused.headers["Accept-Ranges"] = "bytes"
        return refused
    return answer


@bp.get("/notices")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=DeviceNotices, HTTP_409=ErrorBody, HTTP_503=ErrorBody))
def notices(device_id: str) -> ResponseReturnValue:
    """Answer the device's notices (DeviceNotices): their sources for its stops and postcode, as the store has them."""
    return _panel(panels.notices, device_id)


@bp.get("/podcasts")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=StoredPodcasts, HTTP_409=ErrorBody, HTTP_503=ErrorBody))
def get_podcasts(device_id: str) -> ResponseReturnValue:
    """Answer the device's podcasts (StoredPodcasts), as the NRK provider stored them; none while there are none."""
    return _panel(podcasts.stored, device_id)


def _nrk_owner(device_id: str) -> str | ResponseReturnValue:
    """Return the owner whose NRK the device plays from; the 409 for one unpaired or whose owner hasn't NRK linked.

    An owner who may not use Podcasts (accounts.may_use_podcasts) is as one with NRK unlinked, as getAccount says.
    """
    device = db.session.get_one(Device, device_id)
    if device.paired_at is None or device.owner is None:
        return jsonify(error="the device isn't paired yet"), 409
    if not nrk_session.linked(device.owner) or not accounts.may_use_podcasts(device.owner):
        return jsonify(error="the owner's account hasn't NRK linked"), 409
    return device.owner


def _nrk_failed(error: Exception) -> ResponseReturnValue:
    current_app.logger.warning("NRK failed a touchscreen's podcast: %s", error)
    return with_retry_after(jsonify(error="NRK couldn't be reached or refused"), 5), 502


@bp.get("/podcasts/<podcast_id>/episodes/<episode_id>")
@require_device_auth
@spec.validate(resp=Answers(HTTP_200=PodcastPlayback, HTTP_404=ErrorBody, HTTP_409=ErrorBody, HTTP_502=ErrorBody))
def get_podcast_playback(device_id: str, podcast_id: str, episode_id: str) -> ResponseReturnValue:  # noqa: PLR0911 -- an answer per failure
    """Answer what to play for an episode, where the owner left it and how often to report (PodcastPlayback).

    Read from NRK as it's asked: the episode's playback manifest, and the owner's NRK progress on it. 404 for an
    episode NRK hasn't or can't play, 409 for a device unpaired or whose owner hasn't NRK linked, 502 when NRK fails.
    """
    if not podcasts.PODCAST_ID.match(podcast_id) or not podcasts.EPISODE_ID.match(episode_id):
        return jsonify(error="no such episode"), 404
    owner = _nrk_owner(device_id)
    if not isinstance(owner, str):
        return owner
    try:
        manifest = nrk.manifest(episode_id)
        progress = nrk_session.call(
            owner, lambda token, user_id: nrk.episode_progress(token, user_id, podcast_id, episode_id)
        )
    except nrk_session.NotLinkedError:
        return jsonify(error="the owner's account hasn't NRK linked"), 409
    except nrk.NotFoundError:
        return jsonify(error="NRK has no such episode"), 404
    except nrk.NrkError as error:
        return _nrk_failed(error)
    playback = podcasts.playback(manifest, progress)
    if playback is None:
        return jsonify(error="NRK can't play the episode"), 404
    return playback.model_dump(mode="json"), 200, {"Cache-Control": "no-store"}


@bp.put("/podcasts/<podcast_id>/episodes/<episode_id>/progress")
@require_device_auth
@spec.validate(
    json=StrictProgressReport, resp=Answers(HTTP_204=None, HTTP_400=ErrorBody, HTTP_409=ErrorBody, HTTP_502=ErrorBody)
)
def put_podcast_progress(device_id: str, podcast_id: str, episode_id: str) -> ResponseReturnValue:
    """Pass where the owner is in an episode (PodcastProgressReport) on to their NRK account: 204 once NRK has it.

    400 for a body that isn't a report (or ids that aren't NRK's), 409 for a device unpaired or whose owner hasn't
    NRK linked, 502 when NRK fails.
    """
    report = parsed_json(StrictProgressReport)
    if not podcasts.PODCAST_ID.match(podcast_id) or not podcasts.EPISODE_ID.match(episode_id):
        return jsonify(error="not an NRK show and episode"), 400
    owner = _nrk_owner(device_id)
    if not isinstance(owner, str):
        return owner
    position = podcasts.iso_duration(report.position_s)
    try:
        nrk_session.call(
            owner, lambda token, user_id: nrk.put_progress(token, user_id, podcast_id, episode_id, position)
        )
    except nrk_session.NotLinkedError:
        return jsonify(error="the owner's account hasn't NRK linked"), 409
    except nrk.NrkError as error:
        return _nrk_failed(error)
    return "", 204


@bp.get("/feed")
@require_device_auth
def device_feed(device_id: str) -> ResponseReturnValue:
    """Stream the device's weather, arrivals, notices and podcasts (getFeed), each again when it changes.

    The first reading is taken here, so a device that isn't paired, or a store that's down, is refused (409, 503) as
    the other panel routes refuse it, before the stream starts.
    """
    store = current_app.extensions["redis"]
    try:
        first = feed.read(store, device_id)
    except panels.NotPairedError:
        return jsonify(error="the device isn't paired yet"), 409
    except RedisError as error:
        current_app.logger.warning("Couldn't read a device's panels from Redis: %s", type(error).__name__)
        return with_retry_after(jsonify(error="the store couldn't be reached"), 5), 503
    # The app's own context maker (the proxy's, read now), so the stream reads in contexts of its own.
    stream = feed.Feed(current_app.app_context, store, device_id, first)
    # No buffering on the way (Caddy flushes an event stream as it comes), and nothing to cache.
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    return Response(iter(stream), mimetype="text/event-stream", headers=headers)


def _panel(read: Callable[[Redis, str], dict[str, Any]], device_id: str) -> ResponseReturnValue:
    """Answer what `read` makes of the store for the device: 409 while it isn't paired, 503 while Redis is down."""
    try:
        return read(current_app.extensions["redis"], device_id), 200
    except panels.NotPairedError:
        return jsonify(error="the device isn't paired yet"), 409
    except RedisError as error:
        current_app.logger.warning("Couldn't read a device's panel from Redis: %s", type(error).__name__)
        return with_retry_after(jsonify(error="the store couldn't be reached"), 5), 503
