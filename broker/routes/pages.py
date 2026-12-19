"""The owners' site: pairing the signed-in user with a device, and the device's settings page."""

import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any, Literal

from countdown_api import keys as store_keys
from countdown_api.models import SetupWizardStatus
from flask import Blueprint, Response, current_app, g, json, jsonify, redirect, render_template, request, url_for
from pydantic import BaseModel, Field
from redis import Redis, RedisError

from broker.api_docs import NOT_JSON, BodyNotJsonError, ErrorBody, parsed_json, posted_as_json_from_here, spec
from broker.api_docs import Response as Schemas
from broker.auth import (
    current_groups,
    current_user,
    is_admin,
    paired_device_id,
    require_paired_user,
    require_user_id,
    screen_label,
    signed_in_user,
    user_devices,
)
from broker.clients import weather
from broker.clients.pocket_id import PocketIdClient, PocketIdNotConfiguredError, UserExistsError
from broker.db import db
from broker.models import (
    CLOCK_FORMATS,
    HOLIDAYS_DAYS_AHEAD,
    LANGUAGES,
    LAST_MINUTE_OF_DAY,
    LAYOUTS,
    LIGHT_NAME_MAX,
    LIGHTS_MAX,
    LYRICS_ALIGNS,
    LYRICS_SIZES,
    ORIENTATIONS,
    PARCEL_DAYS_AHEAD,
    PARCEL_KEPT_HOURS,
    QUIET_HOURS_ON,
    QUIET_HOURS_TIMES,
    SCREEN_BRIGHTNESS,
    SCREEN_SLEEP_MINUTES,
    STYLES,
    THEME_COLOURS,
    THEME_DYNAMIC,
    THEMES,
    TYPE_FIELDS,
    WEATHER_DESIGNS,
    Device,
    DeviceConfig,
    DeviceType,
    GitHubToken,
    GlowmarktCredentials,
    ParcelKey,
    SpotifyToken,
    is_hd_screen,
    layout_choices,
)
from broker.routes.frames import NO_FRAME_RETRY_S
from broker.services import (
    accounts,
    assignments,
    background_places,
    bike_share_members,
    config_sections,
    config_store,
    device_locks,
    frame_image,
    frame_record,
    geoip,
    household_address,
    nrk_session,
    pace,
    pairing,
    panels,
    parcel_key,
    podcasts,
    registration,
    render_jobs,
    renderer_config,
    screen_defaults,
    signup,
    soloist,
    stops,
    touchscreen_setup,
    weather_place,
    wizard_bundles,
)
from broker.services.postcodes import normalize_postcode

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from countdown_api.models import NoticeBoardAddress
    from flask.typing import ResponseReturnValue

    from broker.models import Layout

bp = Blueprint("pages", __name__)
logger = logging.getLogger(__name__)


@bp.errorhandler(device_locks.DeviceGoneError)
def _gone(_error: device_locks.DeviceGoneError) -> ResponseReturnValue:
    """Answer 404 for a device deleted while its config was being saved."""
    return jsonify(error="not found"), 404


PAIRING_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
# What the phone wizard's address takes, after its ?device=, to open at its Soloist key step alone (soloist_key_page).
SOLOIST_KEY_STEP = "&step=soloist_key"
# And to open at its location step alone, to move a set-up touchscreen (location_page).
LOCATION_STEP = "&step=location"


class PairingTokenRequest(BaseModel):
    """What the pairing page sends: the token in the screen's QR code, 64 lower-case hex digits.

    `version` is what a touchscreen's code says it runs (`<tag>+<commit>`, the link's ?v=), which picks its phone
    wizard (services/wizard_bundles.py). One that isn't a release's is taken as none, not refused.
    """

    token: Annotated[str, Field(pattern=PAIRING_TOKEN_RE.pattern)]
    version: str | None = None


class PairingStatus(BaseModel):
    """Not paired (yet): waiting for the screen to register (202), someone else's (409), or not a token (400)."""

    status: Literal["waiting", "taken", "invalid"]


class Paired(BaseModel):
    """Paired: the screen's type and id, for where the pairing page goes next."""

    status: Literal["paired"]
    type: DeviceType
    device_id: str


class ScreenName(BaseModel):
    """A screen's name as saved (empty for none), and what the pages now call the screen."""

    name: str
    label: str


def _subscriptions() -> dict[str, set[str]]:
    """Return what each source's provider should fetch, by source, but the background provider's places."""
    configs = db.session.scalars(db.select(DeviceConfig)).all()
    subs: dict[str, set[str]] = {
        "tfl": set(),
        "entur": set(),
        # New York's subway stations (MTA:<station>), for the MTA's departures and its service alerts.
        "mta": set(),
        # LA Metro's rail stations and bus stops (LAMETRO:rail:<station>, LAMETRO:bus:<stop>), for its departures.
        "lametro": set(),
        "weather": set(),
        "glow": set(),
        "spotify": set(),
        "developer": set(),
        "parcel": set(),
        # The notice board's place, for the notice providers: each postcode in canonical form ("SW1A 1AA", "0150").
        "postcode": set(),
        # A Norwegian notice board's household address, for the bins provider:
        # "<street>|<house_number>|<postcode>|<city>".
        "address": set(),
        # The touchscreens with podcasts on whose owner has NRK linked, for the NRK provider.
        "nrk": set(),
        # The positions the paired touchscreens with bike share on are around, for the bike-share provider: each
        # rounded as bike_share.member() rounds it ("40.7580,-73.9855"), as getBikes reads it.
        "bikes": bike_share_members.members(),
    }

    # The users with a Parcel API key: a screen showing parcels is polled only if its owner has one.
    parcel_owners = set(db.session.scalars(db.select(ParcelKey.user_id)))
    # Those with NRK linked who may use Podcasts (accounts.may_use_podcasts, which asks Pocket ID, cached).
    nrk_owners = {owner for owner in nrk_session.owners() if accounts.may_use_podcasts(owner)}
    types = {row.device_id: row.type for row in db.session.execute(db.select(Device.device_id, Device.type))}
    owners: dict[str, str | None] = {
        row.device_id: row.owner for row in db.session.execute(db.select(Device.device_id, Device.owner))
    }
    for config in configs:
        for stop_id in config.tfl_stop_ids:
            subs[stops.source_of(stop_id)].add(stop_id)
        # By the place picked, not the text typed, so screens that picked the same place share its forecast.
        if weather_key := weather_place.weather_key(config):
            subs["weather"].add(weather_key)
        for source, on in (
            ("spotify", config.spotify_enabled),
            ("developer", config.developer_enabled),
            ("parcel", config.parcels_enabled and owners.get(config.device_id) in parcel_owners),
            (
                "nrk",
                types.get(config.device_id) == "touchscreen"
                and config.podcasts_enabled
                and owners.get(config.device_id) in nrk_owners,
            ),
        ):
            if on:
                subs[source].add(config.device_id)
        if config.postcode:
            subs["postcode"].add(config.postcode)
        if address := household_address.member(config):
            subs["address"].add(address)
    # The screens showing energy whose owner's account has a Glowmarkt password saved.
    subs["glow"] = set(
        db.session.scalars(
            db.select(DeviceConfig.device_id)
            .join(Device, Device.device_id == DeviceConfig.device_id)
            .join(GlowmarktCredentials, GlowmarktCredentials.user_id == Device.owner)
            .where(DeviceConfig.energy_enabled, GlowmarktCredentials.password_encrypted.is_not(None))
        )
    )
    return subs


def _write_subscriptions_to_redis() -> None:
    subs = _subscriptions()
    # The places the paired touchscreens show, for the background provider: a subset of the weather's, and beside each
    # what its key doesn't say (its name, country and the notice boards' postcodes), in the same transaction.
    places = {place.key: background_places.stored(place) for place in background_places.places()}
    subs[store_keys.BACKGROUND] = set(places)
    redis: Redis = current_app.extensions["redis"]
    try:
        # The places written before, to delete those of the members that have left.
        written = redis.smembers(store_keys.subscription(store_keys.BACKGROUND))
        left = {str(weather_key) for weather_key in written} - places.keys()
        with redis.pipeline(transaction=True) as pipe:
            for name, members in subs.items():
                key = store_keys.subscription(name)
                pipe.delete(key)
                if members:
                    pipe.sadd(key, *members)
            for weather_key in left:
                pipe.delete(store_keys.background_place(weather_key))
            for weather_key, place in places.items():
                # One with nothing to call it has no place written, as the contract allows.
                if place is None:
                    pipe.delete(store_keys.background_place(weather_key))
                else:
                    pipe.set(store_keys.background_place(weather_key), place)
            pipe.publish(store_keys.SUB_CHANGED, "")
            pipe.execute()
    except RedisError as e:
        # The error's type only: a failed pipeline's text quotes its commands, and SADD v1:sub:postcode's has postcodes
        # (as has SET v1:background-place's), SADD v1:sub:address's addresses, and SADD v1:sub:bikes's positions.
        current_app.logger.warning("Couldn't publish subscriptions to Redis (%s)", type(e).__name__)


@bp.app_context_processor
def screens() -> dict[str, list[dict[str, str | bool]] | bool]:
    """List the signed-in user's screens, for the sidebar on every page: [{id, label, current}], and what's open.

    That's a screen's page, the one adding a screen (adding_screen), the account's (on_account) or, for an admin
    (is_admin), the admin's (on_admin).
    """
    devices = user_devices()
    if not devices:
        return {"screens": []}
    # On the page adding a screen, the account's or the admin's, that's what the sidebar marks rather than a screen.
    adding = request.endpoint == "pages.add_screen"
    on_account = request.blueprint == "account"
    on_admin = request.blueprint == "admin"
    current = None if adding or on_account or on_admin else g.get("device_id") or devices[0].device_id
    return {
        "screens": [{"id": d.device_id, "label": screen_label(d), "current": d.device_id == current} for d in devices],
        "adding_screen": adding,
        "on_account": on_account,
        "is_admin": is_admin(),
        "on_admin": on_admin,
    }


@bp.get("/")
def index() -> ResponseReturnValue:
    """Send the user to their screen's settings, or to pairing if they have none."""
    return redirect(url_for("pages.device_config") if paired_device_id() else url_for("pages.add_screen"))


@bp.get("/about")
def about() -> ResponseReturnValue:
    """Show the public page about the display, to anyone: no login, and nothing about the visitor or their screens."""
    return render_template("about.html")


@bp.before_app_request
def claim_reserved_device() -> None:
    """Give a user who has just signed in after signing up (pair) the device whose code they entered."""
    user = current_user()
    if user is None or request.endpoint == "static":
        return
    device_id = pairing.claim_pending(user)
    if device_id is not None:
        config_store.publish(device_id)
        _write_subscriptions_to_redis()


@bp.route("/pair", methods=["GET", "POST"])
def pair() -> ResponseReturnValue:
    """Sign a new owner up: the public page a screen's Wi-Fi setup sends them to, with its pairing code (?code=).

    It's outside the login, so the visitor has no account yet. They give their name and email, and the broker creates
    them in Pocket ID (clients/pocket_id.py) and sends them there to add a passkey; the screen becomes theirs when they
    first arrive signed in (claim_reserved_device). An email that already has an account is never given a token: that
    person is sent through the login to /pair/add?code=, which adds the screen without retyping the code.
    """
    if current_user() is not None:
        return redirect(
            url_for(
                "pages.add_screen",
                code=request.args.get("code") or None,
                t=request.args.get("t") or None,
                v=request.args.get("v") or None,
            )
        )
    if request.method == "GET":
        code = request.args.get("code", "")
        code = code.strip().upper() if pairing.looks_like_code(code) else ""
        tag = wizard_bundles.tag_of(request.args.get("v"))
        return _render_signup(code=code, token=_pairing_token(request.args.get("t", "")), version=tag or "")
    return _sign_up()


def _pairing_token(value: str) -> str:
    """Return the pairing token in `value` (the screen's own, from its link), or "" if it isn't shaped like one."""
    value = value.strip().lower()
    return value if PAIRING_TOKEN_RE.match(value) else ""


def _site_url() -> str:
    return current_app.config["SITE_URL"] or url_for("pages.index", _external=True)


def _render_signup(  # noqa: PLR0913, PLR0917 -- what the form holds
    code: str = "", error: str | None = None, name: str = "", email: str = "", token: str = "", version: str = ""
) -> str:
    # `version` is the release tag the link said a touchscreen runs (?v=, through wizard_bundles.tag_of), or "".
    return render_template(
        "signup.html",
        code=code,
        error=error,
        name=name,
        email=email,
        token=token,
        version=version,
        signin_url=_add_screen_url(token, code, version),
    )


def _add_screen_url(token: str, code: str, version: str) -> str:
    """Return /pair/add behind the login, where the screen is paired from its token (or code) with no form."""
    return url_for("pages.add_screen", t=token or None, code=None if token else code or None, v=version or None)


def _sign_up() -> ResponseReturnValue:  # noqa: PLR0911 -- one return per way the sign-up can end
    config = current_app.config
    try:
        pocket_id = PocketIdClient(
            config["POCKET_ID_URL"], config["POCKET_ID_API_KEY"], config["POCKET_ID_COUNTDOWN_GROUP_ID"]
        )
    except PocketIdNotConfiguredError:
        return _render_signup(error="Sign-up isn't available right now."), HTTPStatus.SERVICE_UNAVAILABLE

    # Every attempt counts against signup_throttle (it makes accounts), and wrong codes against pair_throttle (it
    # guards the codes); a locked-out IP is refused even with the right code.
    pair_throttle = current_app.extensions["pair_throttle"]
    signup_throttle = current_app.extensions["signup_throttle"]
    ip = request.remote_addr or "unknown"
    retry_after = max(pair_throttle.retry_after(ip) or 0, signup_throttle.retry_after(ip) or 0)
    if retry_after:
        return _too_many_attempts(retry_after, _render_signup)
    if (lockout := signup_throttle.record(ip)) is not None:
        return _too_many_attempts(lockout, _render_signup)

    code = request.form.get("code", "").strip().upper()
    token = _pairing_token(request.form.get("token", ""))
    name = " ".join(request.form.get("name", "").split())
    email = request.form.get("email", "").strip().lower()
    # The release the link said a touchscreen runs, checked as the pairing page's is; the tag goes on, never the text.
    tag = wizard_bundles.tag_of(request.form.get("version"))
    site = _site_url().rstrip("/")
    # A touchscreen's new owner comes back to the rest of its setup, as one who was signed in does.
    touchscreen = pairing.touchscreen_to_sign_up_for(token, code)
    return_to = site + url_for("pages.phone_setup", device_id=touchscreen) if touchscreen else _site_url()
    try:
        url = signup.sign_up(pocket_id, code, name, email, return_to, token, tag)
    except UserExistsError:
        # Back through the login to /pair/add, which pairs the screen from ?t= or ?code= with no typing.
        login_url = site + _add_screen_url(token, code, tag or "")
        return render_template("signup_exists.html", login_url=login_url), HTTPStatus.CONFLICT
    except signup.SignupError as e:
        if e.wrong_code:
            current_app.logger.warning("Wrong pairing code from %s", ip)
            if (lockout := pair_throttle.record(ip)) is not None:
                return _too_many_attempts(lockout, _render_signup)
        page = _render_signup(
            code="" if e.wrong_code else code, error=e.message, name=name, email=email, token=token, version=tag or ""
        )
        return page, e.status
    return redirect(url, HTTPStatus.SEE_OTHER)


@bp.route("/pair/add", methods=["GET", "POST"])
@require_user_id
def add_screen(user_id: str) -> ResponseReturnValue:
    """Pair the signed-in user with a device.

    A device that has just finished Wi-Fi setup sends its owner's browser here with a pairing token (?t=, or the URL
    fragment): the page waits for the device to register, then goes to its settings. Without a token it asks for the
    code the device shows. A code in ?code= is filled in and sent at once, through the same POST as a typed one, so it's
    throttled the same.
    """
    if request.method == "GET":
        code = request.args.get("code", "")
        code = code.strip().upper() if pairing.looks_like_code(code) else ""
        return _render_pair(error=None, token=request.args.get("t", ""), code=code)

    # Codes are guessable given enough tries, so wrong ones are throttled per IP; a locked-out IP is
    # refused even with the right code, or the lockout wouldn't slow guessing down.
    throttle = current_app.extensions["pair_throttle"]
    ip = request.remote_addr or "unknown"
    retry_after = throttle.retry_after(ip)
    if retry_after is not None:
        return _too_many_attempts(retry_after)

    device_id = pairing.redeem_code(
        request.form.get("code", "").strip().upper(), user_id, wizard_bundles.tag_of(request.form.get("version"))
    )
    if device_id is None:
        lockout = throttle.record(ip)
        current_app.logger.warning("Wrong pairing code from %s", ip)
        if lockout is not None:
            current_app.logger.warning("Too many wrong pairing codes from %s; locked out for %ss", ip, lockout)
            return _too_many_attempts(lockout)
        return _render_pair(error="That code is invalid or has expired.")

    # Paired, and the code spent: its config goes back in the store, for the render pool to draw, and what it shows
    # (the weather location registration gave it) is subscribed to.
    config_store.publish(device_id)
    _write_subscriptions_to_redis()
    # A touchscreen goes on through the rest of its own setup on this phone, as one paired by its token does.
    if db.session.get_one(Device, device_id).type == "touchscreen":
        return redirect(url_for("pages.phone_setup", device_id=device_id))
    return redirect(url_for("pages.device_config"))


def _too_many_attempts(retry_after: int, render: Callable[..., str] | None = None) -> ResponseReturnValue:
    minutes = -(-retry_after // 60)
    wait = "a minute" if minutes == 1 else f"{minutes} minutes"
    error = f"Too many incorrect codes. Please wait {wait} and try again."
    page = (render or _render_pair)(error=error)
    return page, 429, {"Retry-After": str(retry_after)}


def _render_pair(error: str | None, token: str = "", code: str = "") -> str:
    # A registered touchscreen's token is the start of its setup on its owner's phone, so the page looks like the pages
    # that follow it (touchscreen_base.html). Anything else is the settings site's own page: an e-paper screen's token,
    # one no screen has registered with yet, one in the fragment (which never gets here), a code.
    template = "touchscreen_pair.html" if pairing.is_touchscreen_token(_pairing_token(token)) else "pair.html"
    return render_template(template, error=error, token=token, code=code)


def _invalid_token(_request: object, response: Response | None, error: Exception | None, *_: object) -> None:
    """Answer a body that isn't a pairing token as the pairing page expects: {"status": "invalid"}, a 400."""
    if error is not None and response is not None:
        response.set_data(json.dumps({"status": "invalid"}))


@bp.post("/pair/token")
@require_user_id
@spec.validate(
    json=PairingTokenRequest,
    resp=Schemas(HTTP_200=Paired, HTTP_202=PairingStatus, HTTP_400=PairingStatus, HTTP_409=PairingStatus),
    before=_invalid_token,
)
def pair_by_token(user_id: str) -> ResponseReturnValue:
    """Pair the signed-in user with the device a pairing token is for.

    The pairing page polls this: 200 once the user is paired, 202 while the device hasn't registered yet,
    409 if someone else owns it. The token is 256 random-looking bits, so there's nothing to throttle.
    """
    try:
        sent = parsed_json(PairingTokenRequest)
    except BodyNotJsonError:
        return jsonify(status="invalid"), 400
    token = sent.token
    status = pairing.pair_by_token(user_id, token, wizard_bundles.tag_of(sent.version))
    if status != "paired":
        return jsonify(status=status), {"waiting": 202, "taken": 409}[status]
    # A paired screen's config goes in the store (all of them: this one is known here only by its token), and
    # what it shows is subscribed to.
    config_store.publish_all()
    _write_subscriptions_to_redis()
    # Its type and id, for where the page goes next: an e-paper screen to its settings page, a touchscreen through
    # the rest of its own setup (phone_setup).
    device = db.session.scalars(db.select(Device).where(Device.pairing_token == token)).one()
    return jsonify(status=status, type=device.type, device_id=device.device_id), 200


@bp.get("/pair/done")
@require_user_id
def pair_done(user_id: str) -> ResponseReturnValue:  # noqa: ARG001 -- only signed-in people get here
    """Say a touchscreen paired by its QR code is ready, and nothing more.

    The person scanned the code on their phone, and the touchscreen sets itself up from there, so the page ends the
    visit rather than send them on to the settings: it tries to close its tab (a browser lets it only for a tab a script
    opened) and has no sidebar or link onward.
    """
    return render_template("pair_done.html")


@bp.get("/device/setup", defaults={"device_id": None})
@bp.get("/device/<device_id>/setup")
@require_paired_user
def phone_setup() -> ResponseReturnValue:
    """Send the owner's phone to the touchscreen's phone wizard, or show the wait for it.

    The one QR code a new touchscreen shows pairs it, then lands here; so does the Spotify callback while it is still
    being set up. The wizard is the-max-mix's, the one of the version the touchscreen said it runs when it was paired
    (services/wizard_bundles.py): a 303 to /wizard/<tag>/?device=<id> once that bundle is unpacked.
    Until then this starts its fetch and shows a page that waits for it (touchscreen_wizard.html, which asks
    wizard_status), and says so if it failed, with a button to try again. A touchscreen that sent no version a
    release has is asked to be updated and scanned again: no other version's wizard stands in. One already set up,
    and an e-paper screen, is told it's ready.
    """
    device = db.session.get_one(Device, g.device_id)
    tag = device.wizard_tag if device.type == "touchscreen" else None
    if tag is None:
        if not touchscreen_setup.in_setup(device.device_id):
            return redirect(url_for("pages.pair_done"))
        return _no_store(render_template("touchscreen_wizard.html", state="none", device_id=device.device_id))
    state = wizard_bundles.ensure(tag)
    if state == "ready":
        return redirect(wizard_bundles.url_of(tag, device.device_id), HTTPStatus.SEE_OTHER)
    return _no_store(render_template("touchscreen_wizard.html", state=state, device_id=device.device_id))


@bp.get("/device/<device_id>/soloist-key")
@require_paired_user
def soloist_key_page() -> ResponseReturnValue:
    """Send the owner's phone to the phone wizard's Soloist key step alone, for a touchscreen that has no key.

    The code a set-up touchscreen shows when it has no Soloist API key (as when it adds someone to Spotify) opens this.
    As phone_setup: a 303 to the wizard of the version the touchscreen runs, at its key step
    (/wizard/<tag>/?device=<id>&step=soloist_key), which saves the key through the wizard's API (routes/setup_api.py),
    or the page that waits for that wizard while it is fetched, and goes to the same step. A touchscreen that has a
    key is told so, and an e-paper screen, which has none, is a 404.
    """
    device = db.session.get_one(Device, g.device_id)
    if device.type != "touchscreen":
        return jsonify(error="not found"), 404
    if soloist.has_key(device.device_id):
        return _no_store(render_template("soloist_key_saved.html"))
    tag = device.wizard_tag
    if tag is None:
        return _no_store(render_template("touchscreen_wizard.html", state="none", device_id=device.device_id))
    state = wizard_bundles.ensure(tag)
    if state == "ready":
        return redirect(wizard_bundles.url_of(tag, device.device_id) + SOLOIST_KEY_STEP, HTTPStatus.SEE_OTHER)
    return _no_store(
        render_template("touchscreen_wizard.html", state=state, device_id=device.device_id, step_query=SOLOIST_KEY_STEP)
    )


@bp.get("/device/<device_id>/location")
@require_paired_user
def location_page() -> ResponseReturnValue:
    """Send the owner's phone to the phone wizard's location step alone, to move a set-up touchscreen.

    The Set location code in a touchscreen's settings opens this. As soloist_key_page: a 303 to the wizard of the
    version the touchscreen runs, at its location step (/wizard/<tag>/?device=<id>&step=location), which saves where it
    is through the wizard's API (routes/setup_api.py) and leaves the setup done, or the page that waits for that wizard
    and goes to the same step. A touchscreen still in its first setup goes to the setup's own wizard instead (no
    step), as phone_setup sends it, where the location step comes in its turn. An e-paper screen is a 404.
    """
    device = db.session.get_one(Device, g.device_id)
    if device.type != "touchscreen":
        return jsonify(error="not found"), 404
    step_query = "" if touchscreen_setup.in_setup(device.device_id) else LOCATION_STEP
    tag = device.wizard_tag
    if tag is None:
        return _no_store(render_template("touchscreen_wizard.html", state="none", device_id=device.device_id))
    state = wizard_bundles.ensure(tag)
    if state == "ready":
        return redirect(wizard_bundles.url_of(tag, device.device_id) + step_query, HTTPStatus.SEE_OTHER)
    return _no_store(
        render_template("touchscreen_wizard.html", state=state, device_id=device.device_id, step_query=step_query)
    )


@bp.route("/device/<device_id>/setup/wizard", methods=["GET", "POST"])
@require_paired_user
@spec.validate(resp=Schemas(HTTP_200=SetupWizardStatus, HTTP_400=ErrorBody))
def wizard_status() -> ResponseReturnValue:
    """Answer how the touchscreen's phone wizard stands, to the page that waits for it; a POST tries a failed one again.

    The contract's SetupWizardStatus. `ready` comes with the wizard's address, to go to. `fetching` is asked again; a
    fetch that died with its process is started afresh by the asking. `failed` stays until the page posts here (its
    Try again button: JSON, from this site), and `none` is a touchscreen with no version a release has.
    """
    device = db.session.get_one(Device, g.device_id)
    tag = device.wizard_tag if device.type == "touchscreen" else None
    if tag is None:
        return _wizard_answer("none")
    if request.method == "POST":
        if not posted_as_json_from_here():
            return jsonify(error=NOT_JSON), 400
        state = wizard_bundles.retry(tag)
    else:
        state = wizard_bundles.ensure(tag)
    return _wizard_answer(state, wizard_bundles.url_of(tag, device.device_id) if state == "ready" else None)


def _wizard_answer(state: str, url: str | None = None) -> ResponseReturnValue:
    return ({"state": state, "url": url} if url else {"state": state}), 200, {"Cache-Control": "no-store"}


def _no_store(page: str) -> Response:
    """Answer a page that says where something stands right now, which nothing should keep."""
    response = current_app.make_response(page)
    response.headers["Cache-Control"] = "no-store"
    return response


# Every page about a screen is at /device/<id>/..., and at /device/... for the user's most recently paired one.
@bp.route("/device", methods=["GET", "POST"], defaults={"device_id": None})
@bp.route("/device/<device_id>", methods=["GET", "POST"])
@require_paired_user
def device_config() -> ResponseReturnValue:
    """Show a screen's settings page, and save the settings posted from it."""
    device_id = g.device_id
    # A paired screen without a slug gets one now, which lists it in the pool.
    if assignments.auto_name(db.session.get_one(Device, device_id)) is not None:
        db.session.commit()
        config_store.publish(device_id)

    if request.method == "POST":
        return _save_device_config(device_id)
    return _render_device_config(device_id)


# The settings picked from a fixed list, each by its form field (also its DeviceConfig attribute): the values
# allowed, and what an error message calls it. Errors are listed in this order.
CHOICES = {
    "language": (LANGUAGES, "The language"),
    "clock_format": (CLOCK_FORMATS, "The clock format"),
    "orientation": (ORIENTATIONS, "Orientation"),
    "style": (STYLES, "The style"),
    # Only on an HD screen's page (is_hd_screen), so another screen's save keeps what's stored, like any field unposted.
    "weather_design": (WEATHER_DESIGNS, "The weather design"),
    # Only on a touchscreen's page, so an e-paper screen's save keeps what's stored (the defaults).
    "theme": (THEMES, "The theme"),
    "theme_colour": (THEME_COLOURS, "The theme colour"),
    # Stored as a bool (_set_choices), picked as off or on.
    "theme_dynamic": (THEME_DYNAMIC, "Dynamic"),
    # A number of minutes, picked by its form value (_set_choices stores it as one).
    "screen_sleep_minutes": (SCREEN_SLEEP_MINUTES, "The screen sleep"),
    # Stored as a bool, like Dynamic.
    "quiet_hours_on": (QUIET_HOURS_ON, "Quiet hours"),
    "lyrics_size": (LYRICS_SIZES, "The lyrics size"),
    "lyrics_align": (LYRICS_ALIGNS, "The lyrics alignment"),
    # A number of days, stored as one like the screen sleep.
    "holidays_days_ahead": (HOLIDAYS_DAYS_AHEAD, "How soon holidays show"),
}


# The settings that are a whole number in a range, each by its form field (also its DeviceConfig attribute): the least
# and the most allowed, and what an error message calls it. All are a touchscreen's, in its config's `display`. The
# quiet hours' times are any minute of the day, as the contract has them, though the page offers the half-hours.
NUMBERS = {
    "screen_brightness": (*SCREEN_BRIGHTNESS, "The brightness"),
    "quiet_hours_start": (0, LAST_MINUTE_OF_DAY, "The quiet hours' start"),
    "quiet_hours_end": (0, LAST_MINUTE_OF_DAY, "The quiet hours' end"),
}


# What an error calls each type of device. A save from a page of one type that posts a field of the other's
# (models.TYPE_FIELDS) is refused, as its config has nowhere for it.
TYPE_NAMES: dict[DeviceType, str] = {"epaper": "an e-paper screen", "touchscreen": "a touchscreen"}


def _foreign_fields(device_type: DeviceType) -> list[str]:
    """Return the errors for the fields posted that belong to another type of device than `device_type`."""
    labels = {
        **{field: label for field, (_, label) in CHOICES.items()},
        **{field: label for field, (_, _, label) in NUMBERS.items()},
        "layout": "The layout",
    }
    return [
        f"{labels[field]} isn't a setting of {TYPE_NAMES[device_type]}."
        for other, fields in TYPE_FIELDS.items()
        if other != device_type
        for field in sorted(fields)
        if field in request.form
    ]


def _save_device_config(device_id: str) -> ResponseReturnValue:
    """Save the settings posted from the page, or show it again with what's wrong and nothing saved.

    The saved settings must make a config the contract allows for the device's type (_contract_errors), and a field
    that's another type's is refused (TYPE_FIELDS).

    The save is device_locks.save's, as the API's saves are, so it can't come between one's If-Match check and its
    write, and the weather place and address are looked up without the lock. The form has no version to check: a save
    made meanwhile has the form's settings set again on the config that one saved, keeping from it what wasn't posted.
    """
    try:
        errors, turned = device_locks.save(device_id, _set_posted, keep=lambda outcome: not outcome[0])
    except device_locks.ChangedError:
        errors = ["The settings were changed elsewhere while saving these. Please try again."]
    if errors:
        return _render_device_config(device_id, errors=[*errors, "Nothing was saved."]), 400
    _publish_saved(device_id, turned=turned)
    return redirect(url_for("pages.device_config", device_id=device_id))


def _set_posted(config: DeviceConfig) -> tuple[list[str], bool]:
    """Set the settings posted to the config (not committed); return what's wrong with them, and whether it turned.

    With anything wrong nothing is meant to be saved, and the config may be left half set: roll it back.
    """
    raw_stops = request.form.get("stops_order", "")
    stop_ids = [s.strip() for s in raw_stops.split(",") if s.strip()]

    raw_postcode = request.form.get("postcode", "")
    postcode = normalize_postcode(raw_postcode)

    device_type = config.device.type
    choices = {field: request.form.get(field, _choice_value(config, field)) for field in CHOICES}
    # Only on a page with the picker (layout_choices), so a save from one without keeps what's stored. Any of the
    # contract's layouts is taken, whatever the screen's size and whichever way it hangs: one it doesn't have is drawn
    # as its default. Empty is the screen's default (None).
    raw_layout = request.form.get("layout", config.layout or "")
    layout = next((known for known in LAYOUTS if known == raw_layout), None)
    numbers = {field: request.form.get(field, str(getattr(config, field))) for field in NUMBERS}
    # Each kept as stored when it isn't posted, like the choices.
    days_ahead = request.form.get("parcels_days_ahead", _form_value(config.parcels_days_ahead))
    kept_hours = request.form.get("parcels_kept_hours", _form_value(config.parcels_kept_hours))

    place, errors = _weather_place(config)
    address = None
    if postcode is None:
        errors.append(f'"{raw_postcode.strip()}" isn\'t a valid UK or Norwegian postcode, or US ZIP code.')
    else:
        address, address_errors = _address(config, postcode)
        errors += address_errors
    errors += _foreign_fields(device_type)
    errors += [
        f"{label} must be one of {', '.join(allowed)}."
        for field, (allowed, label) in CHOICES.items()
        if choices[field] not in allowed
    ]
    errors += [
        f"{label} must be a whole number from {least} to {most}."
        for field, (least, most, label) in NUMBERS.items()
        if not _in_range(numbers[field], least, most)
    ]
    if raw_layout and layout is None:
        errors.append(f"The layout must be one of {', '.join(LAYOUTS)}.")
    if days_ahead not in PARCEL_DAYS_AHEAD:
        errors.append(f"The parcels shown must be one of {', '.join(PARCEL_DAYS_AHEAD.values())}.")
    if kept_hours not in PARCEL_KEPT_HOURS:
        errors.append(f"How long delivered parcels stay must be one of {', '.join(PARCEL_KEPT_HOURS.values())}.")
    # postcode is never None here (that is an error above), but saying so lets type checkers see it.
    if errors or postcode is None:
        return errors, False

    weather_place.store(config, place)
    household_address.store(config, address)
    config.postcode = postcode
    _set_integrations(config, device_type)
    config.parcels_days_ahead = int(days_ahead) if days_ahead else None
    config.parcels_kept_hours = int(kept_hours)
    config.tfl_stop_ids = stop_ids
    turned = _set_choices(config, choices)
    for field, value in numbers.items():
        setattr(config, field, int(value))
    config.layout = layout
    return _contract_errors(config), turned


def _set_integrations(config: DeviceConfig, device_type: DeviceType) -> None:
    """Switch the integrations on or off as the page's boxes are ticked.

    An unticked box isn't posted, so only a page that has them sets them: a touchscreen's keeps what's stored.
    """
    if _has_section(device_type, "integrations"):
        for integration in INTEGRATIONS:
            setattr(config, f"{integration}_enabled", request.form.get(f"{integration}_enabled") == "on")


def _contract_errors(config: DeviceConfig) -> list[str]:
    """Return what's wrong with the config the settings now make, by the contract's model for the device's type.

    Every save is checked here, whatever the page checked first (renderer_config.contract_allows).
    """
    if renderer_config.contract_allows(config):
        return []
    # Not the validation's own text: it quotes the values, which are the owner's.
    current_app.logger.warning("A save of %s made a config the contract refuses", config.device_id)
    return [f"These settings aren't allowed for {TYPE_NAMES[config.device.type]}."]


def _publish_saved(device_id: str, *, turned: bool) -> None:
    """Tell the store of a screen's saved settings, and queue a render of it; `turned` if its orientation changed."""
    _write_subscriptions_to_redis()
    # Every screen's, not just this one's: it costs little, and puts back any copy the store lost.
    config_store.publish_all()
    if turned:
        # Its picture was drawn for it hung the other way, and the page would show that on its side. Forgotten after
        # the new config is in the store: the pool writes no frame drawn from a config that has been replaced
        # (countdown's frame_record.write_if_changed), so a render in flight can't put the old picture back. Until the
        # render queued below there's no picture yet, for the page and for the screen, which keeps the one it has and
        # asks again shortly.
        frame_record.forget(device_id)
    # A render of this screen, if the render pool draws it, even if its copy didn't change: and after the picture is
    # forgotten, so one drawn in between is drawn again.
    render_jobs.enqueue(current_app.extensions["redis"], [device_id])


def _choice_value(config: DeviceConfig, field: str) -> str:
    """Return a stored CHOICES setting as its form value: a bool (Dynamic, quiet hours) is off or on."""
    value = getattr(config, field)
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def _set_choices(config: DeviceConfig, choices: Mapping[str, str]) -> bool:
    """Set the config's CHOICES to those picked, and return whether that turns the screen (a new orientation)."""
    turned = choices["orientation"] != config.orientation
    for field, value in choices.items():
        if field in {"screen_sleep_minutes", "holidays_days_ahead"}:
            setattr(config, field, int(value))
        elif field in {"theme_dynamic", "quiet_hours_on"}:
            setattr(config, field, value == "on")
        else:
            setattr(config, field, value)
    return turned


def _in_range(value: str, least: int, most: int) -> bool:
    """Whether a NUMBERS setting's form value is a whole number from `least` to `most`, in plain digits."""
    return value.isascii() and value.isdigit() and least <= int(value) <= most


def _quiet_hours_times(config: DeviceConfig) -> dict[str, str]:
    """Return the times the page offers for the quiet hours, by form value: each half-hour, and the saved ones.

    A touchscreen may save any minute of the day, so a saved time that isn't a half-hour is offered too, in its place.
    """
    minutes = {*map(int, QUIET_HOURS_TIMES), config.quiet_hours_start, config.quiet_hours_end}
    return {str(minute): f"{minute // 60:02d}:{minute % 60:02d}" for minute in sorted(minutes)}


def _form_value(number: int | None) -> str:
    """Return a stored number setting as its form value: None (any) is ""."""
    return "" if number is None else str(number)


def _weather_place(config: DeviceConfig) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the weather place posted (None for none) and what's wrong with it, as a list of at most one error.

    The picker posts the id of the place picked (weather_place_id) beside the text in its box (weather_location);
    weather_place.resolve decides which counts.
    """
    text = request.form.get("weather_location", "").strip()
    # Only a place Open-Meteo knows is ever stored; if it can't be checked right now, that's refused too rather than
    # saved unverified.
    try:
        return weather_place.resolve(request.form.get("weather_place_id", ""), text, config), []
    except weather_place.PlaceNotFoundError:
        return None, [
            (
                f'We couldn\'t find "{text}" for the weather: try just the town or city name, '
                'not a postcode (e.g. "Kennington" or "Oslo").'
            )
        ]
    except weather.GeocodingUnavailableError:
        return None, ["We couldn't check the weather location just now. Please try again in a minute."]


def _address(config: DeviceConfig, postcode: str) -> tuple[NoticeBoardAddress | None, list[str]]:
    """Return the household address to save with the notice board's `postcode`, and what's wrong with the one posted.

    Only a Norwegian postcode has one, and only one Kartverket has, exactly one match in the postcode
    (household_address.posted); a new postcode clears it. If Kartverket can't be asked right now, that's refused rather
    than saved unchecked.
    """
    text = request.form.get("address")
    try:
        return household_address.posted(config, postcode, text), []
    except household_address.AddressNotFoundError as error:
        typed = " ".join((text or "").split())
        if error.several:
            return None, [
                (
                    f'"{typed}" matches more than one address in {postcode}: give the house number, and its letter '
                    'if it has one (e.g. "Thorvald Meyers gate 12B").'
                )
            ]
        return None, [
            (
                f'We couldn\'t find "{typed}" in {postcode}: type the street and house number as on the letterbox '
                '(e.g. "Thorvald Meyers gate 10"), and check the postcode.'
            )
        ]
    except household_address.AddressUnavailableError:
        return None, ["We couldn't check the address just now. Please try again in a minute."]


@bp.route("/device/name", methods=["GET", "POST"], defaults={"device_id": None})
@bp.route("/device/<device_id>/name", methods=["GET", "POST"])
@require_paired_user
@spec.validate(resp=Schemas(HTTP_200=ScreenName, HTTP_400=ErrorBody))
def name_screen() -> ResponseReturnValue:
    """Save the screen's name on its own (POST, from the title of its settings page), or redirect to that page (GET).

    The name isn't in the device's config, so every type of screen's page saves it here, from the title
    (screen_name.js), apart from its settings. It's answered with the name as saved and what the pages now call the
    screen. An empty name clears it; a post without one is a 400.
    """
    if request.method == "GET":
        return redirect(url_for("pages.device_config", device_id=g.device_id))
    if "screen_name" not in request.form:
        return jsonify(error="Send the screen's name as screen_name."), 400
    try:
        name = assignments.clean_name(request.form["screen_name"])
    except assignments.NameTooLongError:
        return jsonify(error=f"The screen's name can be at most {assignments.NAME_MAX} characters."), 400
    device = db.session.get_one(Device, g.device_id)
    device.device_name = name
    db.session.commit()
    return jsonify(name=device.device_name or "", label=screen_label(device))


@bp.get("/device/screen", defaults={"device_id": None})
@bp.get("/device/<device_id>/screen")
@require_paired_user
def screen_view() -> ResponseReturnValue:
    """Show the screen's latest frame, and say how often the page checks for a new one (the screen's own poll rate)."""
    config = db.session.get_one(DeviceConfig, g.device_id)
    shown = frame_record.head(g.device_id)
    width, height = _frame_size(config)
    now = pace.clock()
    return render_template(
        "screen.html",
        device_id=g.device_id,
        has_frame=shown is not None,
        frame_etag=_frame_etag(shown, config) if shown else None,
        frame_portrait=_frame_portrait(config),
        rendered_at=shown.rendered_at if shown else None,
        # As often as the screen polls, right now.
        interval=pace.poll_interval_s(now, pace.screen_hints(g.device_id, now)),
        width=width,
        height=height,
    )


def _frame_portrait(config: DeviceConfig) -> bool:
    """Whether the page turns the picture to portrait: a portrait screen's png frame is served as the panel has it."""
    return config.format == "png" and config.orientation != "horizontal"


def _frame_size(config: DeviceConfig) -> tuple[int, int]:
    """Return the width and height of a screen's frame as the pages show it: portrait, unless the screen's landscape."""
    long, short = max(config.width, config.height), min(config.width, config.height)
    return (short, long) if config.orientation != "horizontal" else (long, short)


def _frame_etag(shown: frame_record.StoredFrame, config: DeviceConfig) -> str:
    """Return the ETag of a screen's picture as the pages are served it: the frame's, and which way up it's shown."""
    return f"{shown.etag}-{'h' if config.orientation == 'horizontal' else 'v'}"


@bp.get("/device/screen/frame.png", defaults={"device_id": None})
@bp.get("/device/<device_id>/screen/frame.png")
@require_paired_user
def screen_frame() -> ResponseReturnValue:
    """Serve the frame the screen is served as a PNG, in portrait or landscape as the screen is.

    Conditional on the frame's ETag and the orientation, so a page following it (static/frame_poll.js) only downloads
    a frame that changed: a 304 is answered from the record's etag, without reading the frame. Every answer carries
    the Retry-After the screen's own poll would get now (services/pace.py), so the page asks again when the screen
    does. X-Rendered-At is when the pool first drew the picture.
    """
    shown = frame_record.head(g.device_id)
    sleep_s = pace.retry_after(g.device_id)
    if shown is None:
        return _no_picture(sleep_s)
    config = db.session.get_one(DeviceConfig, g.device_id)
    resp = Response(mimetype="image/png")
    resp.set_etag(_frame_etag(shown, config))
    resp.headers["Cache-Control"] = "private, no-cache"
    resp.headers["Retry-After"] = str(sleep_s)
    resp.headers["X-Rendered-At"] = shown.rendered_at.isoformat(timespec="seconds")
    resp = resp.make_conditional(request)
    if resp.status_code != HTTPStatus.OK:  # a 304 needs no picture
        return resp
    frame = frame_record.frame_of(g.device_id, shown.etag)
    if frame is None:
        # The record went, or changed, since its etag was read: serve it whole as it is now, if there is one.
        latest = frame_record.read(g.device_id)
        if latest is None or latest.frame is None:
            return _no_picture(sleep_s)
        resp.set_etag(_frame_etag(latest, config))
        resp.headers["X-Rendered-At"] = latest.rendered_at.isoformat(timespec="seconds")
        frame = latest.frame
    try:
        picture = frame_image.preview(
            frame, config.format, (config.width, config.height), portrait=config.orientation != "horizontal"
        )
    except ValueError:
        # Not this screen's size: drawn for a size it no longer has. Its next render will be.
        logger.warning("A screen's frame isn't the size of its config")
        return _no_picture(sleep_s)
    resp.set_data(picture)
    return resp


def _no_picture(sleep_s: int) -> ResponseReturnValue:
    """Answer a page that asks for a picture there isn't yet: 404, and ask again as soon as the screen would."""
    return jsonify(error="no frame yet"), 404, {"Retry-After": str(min(sleep_s, NO_FRAME_RETRY_S))}


# The orientation the page sets for a screen that isn't HD, without letting it be changed, whatever is stored.
PAGE_ORIENTATION = "vertical"


def _shown_layout(config: DeviceConfig, layouts: Mapping[Layout, object] | None) -> Layout | None:
    """Return the layout the picker shows picked: the stored one, or else the default (the first).

    The default stands for none stored and for one the way the screen hangs doesn't have, as the screen draws it then.
    """
    if layouts is None:
        return None
    return config.layout if config.layout in layouts else next(iter(layouts))


def _seen_ago(seen: datetime | None, now: datetime) -> str | None:
    """Return when the screen last asked for its picture, as the page's header says it ("5 min ago"); None if never."""
    if seen is None:
        return None
    minutes = int((now - seen).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:  # noqa: PLR2004 -- an hour
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"


# A config page's sections for each type of device, in order: device/sections/<name>.html, each for a section of the
# device's config (ConfigResponse), the ones every device has and then its type's own style. A pair goes side by side
# on a wide page.
PAGE_SECTIONS: dict[DeviceType, tuple[str | tuple[str, str], ...]] = {
    "epaper": ("general", "style_epaper", "layout", ("weather", "notice_board"), "arrivals", "integrations", "screen"),
    # What the tablet shows and nothing else: no integrations (its music is its own) but its parcel notices. The page's
    # sections follow the config's: the flat fields (general), its panels (its bike share after its departures, as its
    # card follows theirs) and parcels, then its style, display and lyrics, how soon it mentions a holiday, and the
    # lights it may control.
    "touchscreen": (
        "general",
        "arrivals",
        "bikes",
        ("weather", "notice_board"),
        "parcels",
        "style_touchscreen",
        "display",
        "lyrics",
        "holidays",
        "podcasts",
        "lights",
        "screen",
    ),
}
# The integrations' switches on a page with them, each its form field and DeviceConfig attribute <name>_enabled.
INTEGRATIONS = ("spotify", "developer", "parcels", "energy")


def _has_section(device_type: DeviceType, name: str) -> bool:
    """Whether a page of `device_type` has the section `name`."""
    return any(name in ((section,) if isinstance(section, str) else section) for section in PAGE_SECTIONS[device_type])


# What the page calls each type of device.
DEVICE_TYPE_LABELS: dict[DeviceType, str] = {"epaper": "E-paper screen", "touchscreen": "Touchscreen"}
# What the page calls the screens of each type still to be set up, which start with the settings saved for them.
NEW_SCREENS: dict[DeviceType, str] = {"epaper": "new e-paper screens", "touchscreen": "new touchscreens"}


# What's wrong with the account's Parcel key, by what Parcel last said of it for this screen, on the screen's page
# (the account's page says what to do about it).
PARCEL_PROBLEMS = {"invalid_key": "Key refused", "rate_limited": "Rate limited"}


def _render_device_config(device_id: str, errors: list[str] | None = None) -> str:
    """Render a screen's settings page, with any errors from saving it."""
    config = db.session.get_one(DeviceConfig, device_id)
    # The services are linked to the signed-in user's account, which every screen of theirs shows from.
    user_id = signed_in_user()
    creds = db.session.get(GlowmarktCredentials, user_id)

    device = db.session.get_one(Device, device_id)
    layouts = layout_choices(config)
    # The header shows the screen's latest frame, as the screen's own page does.
    frame_width, frame_height = _frame_size(config)
    # An empty weather location is prefilled with a guess from the visitor's IP, shown as one; it's
    # only stored if they save it.
    weather_suggestion = None if config.weather_location else geoip.suggest_weather_location(request.remote_addr)
    drawn = frame_record.head(device_id)
    now = pace.clock()
    built = renderer_config.build(config, pairing_code=None) if device.type == "touchscreen" else None
    return render_template(
        "device.html",
        device_id=device_id,
        display_attached=device.display_secret_hash is not None,
        # A touchscreen draws itself: its page has its own settings, and none of the render pool's (no picture, style,
        # layout or orientation).
        touchscreen=device.type == "touchscreen",
        # A touchscreen's page saves a section at a time (config_sections.js), from the config as built and its version.
        sections_config=renderer_config.as_json(built) if built else None,
        config_version=config_sections.version_of(built) if built else None,
        # Podcasts only for a user who may use them.
        sections=[
            section
            for section in PAGE_SECTIONS[device.type]
            if section != "podcasts" or accounts.may_use_podcasts(user_id, current_groups())
        ],
        # A Norwegian notice board's household address, as saved (NoticeBoardAddress), or None.
        notice_address=household_address.stored(config),
        device_type=device.type,
        device_types=DEVICE_TYPE_LABELS,
        # What the user's new screens of this type start with (services/screen_defaults), if they saved any.
        new_screens=NEW_SCREENS[device.type],
        screen_defaults=screen_defaults.get(user_id, device.type),
        themes=THEMES,
        theme_colours=THEME_COLOURS,
        theme_dynamic=THEME_DYNAMIC,
        screen_sleep_minutes=SCREEN_SLEEP_MINUTES,
        screen_brightness=SCREEN_BRIGHTNESS,
        quiet_hours_on=QUIET_HOURS_ON,
        quiet_hours_times=_quiet_hours_times(config),
        lyrics_sizes=LYRICS_SIZES,
        lyrics_aligns=LYRICS_ALIGNS,
        holidays_days_ahead=HOLIDAYS_DAYS_AHEAD,
        # The Home Assistant lights it may control, as saved (the config's TouchscreenLights), or None.
        lights=config.lights,
        lights_max=LIGHTS_MAX,
        light_name_max=LIGHT_NAME_MAX,
        home_assistant_url_max=config_sections.HOME_ASSISTANT_URL_MAX,
        # Its bike share, as saved (the config's TouchscreenBikes), or None: off, and no position yet.
        bikes=config.bikes,
        display_seen=_seen_ago(device.display_last_seen_at, now),
        screen_label=screen_label(device),
        has_frame=drawn is not None,
        frame_etag=_frame_etag(drawn, config) if drawn else None,
        frame_drawn=_seen_ago(drawn.rendered_at, now) if drawn else None,
        frame_width=frame_width,
        frame_height=frame_height,
        frame_portrait=_frame_portrait(config),
        screen_name=device.device_name or "",
        name_max=assignments.NAME_MAX,
        assignment=device.assignment,
        config=config,
        weather_suggestion=weather_suggestion,
        clock_formats=CLOCK_FORMATS,
        languages=LANGUAGES,
        orientation_labels={orientation: orientation.capitalize() for orientation in ORIENTATIONS},
        styles=STYLES,
        # The weather design is only an HD screen's to pick: elsewhere the weather has one way to fit its panel.
        weather_designs=WEATHER_DESIGNS,
        hd_screen=is_hd_screen(config),
        # The layouts the screen's size has the way it hangs; None where it has one (a 7.5" screen hung landscape).
        layouts=layouts,
        layout=_shown_layout(config, layouts),
        landscape=config.orientation == "horizontal",
        page_orientation=PAGE_ORIENTATION,
        stops=stops.resolve(config.tfl_stop_ids),
        MODE_ICONS=stops.MODE_ICONS,
        spotify_linked=db.session.get(SpotifyToken, user_id) is not None,
        glowmarkt_linked=bool(creds and creds.password_encrypted),
        github_linked=db.session.get(GitHubToken, user_id) is not None,
        parcel_linked=parcel_key.has_key(db, user_id),
        parcel_days_ahead=PARCEL_DAYS_AHEAD,
        parcel_kept_hours=PARCEL_KEPT_HOURS,
        form_value=_form_value,
        parcel_problem=PARCEL_PROBLEMS.get(parcel_key.link_status(current_app.extensions["redis"], device_id)),
        nrk_linked=nrk_session.linked(user_id),
        podcast_pins=_podcast_pins(config) if device.type == "touchscreen" else [],
        errors=errors or [],
    )


def _podcast_pins(config: DeviceConfig) -> list[dict[str, Any]]:
    """Return the shows pinned to a touchscreen, in order, each {id, title, image_url} as its stored podcasts name it.

    A show the NRK provider hasn't read for it yet is called by its id, with no picture.
    """
    try:
        listed = podcasts.stored(current_app.extensions["redis"], config.device_id)["shows"]
    except panels.NotPairedError, RedisError:
        listed = []
    known = {show["id"]: show for show in listed}
    return [
        {
            "id": podcast_id,
            "title": known.get(podcast_id, {}).get("title", podcast_id),
            "image_url": known.get(podcast_id, {}).get("image_url"),
        }
        for podcast_id in config.podcasts_pinned
    ]


@bp.post("/device/<device_id>/defaults")
@require_paired_user
def save_screen_defaults() -> ResponseReturnValue:
    """Keep the screen's settings, as last saved, as what the user's new screens of its type start with."""
    device = db.session.get_one(Device, g.device_id)
    config = db.session.get_one(DeviceConfig, g.device_id)
    screen_defaults.save(signed_in_user(), config, screen_label(device))
    db.session.commit()
    return redirect(url_for("pages.device_config", device_id=g.device_id))


@bp.post("/device/<device_id>/defaults/clear")
@require_paired_user
def clear_screen_defaults() -> ResponseReturnValue:
    """Forget the settings the user saved for new screens of this screen's type: they start with the defaults again."""
    screen_defaults.clear(signed_in_user(), db.session.get_one(Device, g.device_id).type)
    db.session.commit()
    return redirect(url_for("pages.device_config", device_id=g.device_id))


@bp.post("/device/<device_id>/forget")
@require_paired_user
def forget_screen() -> ResponseReturnValue:
    """Delete the screen entirely, as `flask devices forget` does, so it must register again. Not in prod.

    For trying a screen's first-time setup over and over on dev, without a shell on the server. The Screen section
    only shows its button where the page has the environment banner, and prod answers 404 as if the route were not
    there.
    """
    if not current_app.config["ENVIRONMENT_LABEL"]:
        return jsonify(error="not found"), 404
    # Not while its config is being saved, which would then find it gone.
    with device_locks.held(g.device_id):
        registration.forget(db.session.get_one(Device, g.device_id))
    return redirect(url_for("pages.index"))


@bp.post("/device/display/unlink", defaults={"device_id": None})
@bp.post("/device/<device_id>/display/unlink")
@require_paired_user
def display_unlink() -> ResponseReturnValue:
    """Forget the screen's secret, so it gets a 401 from then on.

    For a screen that's lost, stolen or retired. Registering again makes it a new device.
    """
    db.session.get_one(Device, g.device_id).display_secret_hash = None
    db.session.commit()
    return redirect(url_for("pages.device_config", device_id=g.device_id))
