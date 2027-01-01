"""How the broker knows who is asking: devices by their tokens or their secrets, browsers by the login proxy's headers.

A device sends a bearer: a short-lived access token from Pocket ID for its own OAuth client (oauth.py), once it has
one (services/oauth_clients.py), or else the secret it registered with. What looks like a JWT is checked as a token
and nothing else is, so a token that is refused never falls back to being looked up as a secret.

A secret opened everything before the tokens, and goes on doing so while ALLOW_LEGACY_AUTH is on. Once it is off, the
secret of a device someone owns opens only the route its client is made by (require_device_secret): the rest take its
token. A device no one owns has no client, so its secret stays good. Each request's log line says which let it in
(`auth=`), so the logs show who still depends on a secret before it is turned off.

Devi, the admin's phone app, is let in the same way, to the one route it calls (require_admin_or_devi): by a token for
its own client, or by DEVI_TOKEN while ALLOW_LEGACY_AUTH is on.

No token or secret is ever logged, nor what a token said: a refusal's log line has only why (oauth.py's errors).
"""

import functools
import hashlib
import hmac
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from flask import current_app, g, jsonify, redirect, request, url_for
from sqlalchemy import select

from .db import db
from .models import Device
from .oauth import JWKS_RETRY_S, OAuthError, OAuthPrincipal, OAuthUnavailableError, looks_like_jwt, verify_token

if TYPE_CHECKING:
    from flask import Response
    from flask.typing import ResponseReturnValue

# A Flask view function, as the decorators here take and return it.
type View = Callable[..., ResponseReturnValue]

# How stale a device's last-seen times may get before a request updates them, so a screen's polls aren't each a
# database write.
LAST_SEEN_RESOLUTION = timedelta(minutes=1)

# What let a request in, as its log line says (`auth=`). A device's: a Pocket ID token for its own client; its secret
# where that stays good (a device no one owns, and the route its client is made by); or its secret on any other route
# though someone owns it, which is what ALLOW_LEGACY_AUTH=false refuses.
BY_TOKEN = "token"  # noqa: S105 -- a word in a log line, not a token
BY_SECRET = "secret"  # noqa: S105 -- the same
BY_LEGACY_SECRET = "legacy-secret"  # noqa: S105 -- the same
# And Devi's: DEVI_TOKEN, which ALLOW_LEGACY_AUTH=false refuses too.
BY_LEGACY_TOKEN = "legacy-token"  # noqa: S105 -- the same


def hash_secret(secret: str) -> str:
    """Return the stored form of a device secret.

    A plain unsalted SHA-256 is enough because secrets are long random strings, not passwords, and being
    deterministic lets a secret find its device.
    """
    return hashlib.sha256(secret.encode()).hexdigest()


def with_retry_after(response: Response, seconds: int) -> Response:
    """Set Retry-After on a response, so a view can return (response, status) on every path."""
    response.headers["Retry-After"] = str(seconds)
    return response


class DeviceAuthError(Exception):
    """A request that device auth turns away.

    `status` is 401 for a missing, malformed or unknown secret, a token that doesn't check out or is no device's, and
    the secret of a device someone owns once those aren't taken; and 503 while a token can't be checked, with
    `retry_after`, the seconds until it is worth asking again. `message` is the `error` it is answered with.
    """

    def __init__(self, status: int, message: str, retry_after: int | None = None) -> None:
        """Turn the request away with `status`, answering `message`, and Retry-After if `retry_after` is given."""
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


def bearer_of(authorization: str) -> str:
    """Return the bearer of an `Authorization` header, or "" if it has none.

    The prefix is case-sensitive: `bearer x` has none.
    """
    return authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""


def authenticate_device(authorization: str, *, secret_only: bool = False) -> Device:
    """Identify the device behind an `Authorization: Bearer ...` header: by its token, or by its secret.

    A bearer that looks like a JWT is a Pocket ID token (oauth.verify_token) for the devices' API,
    OAUTH_DEVICE_AUDIENCE, and its client says which device it is (devices.oauth_client_id). Anything else is the
    screen's secret (devices.display_secret_hash), which finds the device alone. With ALLOW_LEGACY_AUTH off, the
    secret of a device someone owns is refused: that device has, or can get, a client. With `secret_only`, for the
    route a client is made by, the bearer is the secret whatever it looks like, and is taken whoever owns the device.

    Raises DeviceAuthError: a 401 for no bearer, an unknown secret, a secret no longer taken, a token that doesn't
    check out (or any token, where the broker takes none) and one whose client no device has; a 503 while Pocket ID's
    keys can't be fetched, as the token may be good. Sets g.device_id, logs the request with what let it in, and
    records the device as seen.
    """
    bearer = bearer_of(authorization)
    if not bearer:
        raise DeviceAuthError(401, "unauthorized")

    if looks_like_jwt(bearer) and not secret_only:
        device, how = _find_by_token(bearer), BY_TOKEN
    else:
        device = _find_by_secret(bearer)
        if device is None:
            raise DeviceAuthError(401, "unauthorized")
        how = BY_SECRET if secret_only or device.owner is None else BY_LEGACY_SECRET
        if how == BY_LEGACY_SECRET and not current_app.config["ALLOW_LEGACY_AUTH"]:
            current_app.logger.info(
                "%s %s device=%s refused: a paired device's secret isn't taken any more",
                request.method,
                request.path,
                device.device_id,
            )
            raise DeviceAuthError(401, "a paired device's secret isn't taken any more: send a token for its client")

    g.device_id = device.device_id
    # The slug, not the friendly name (device_name): that's whatever its owner typed, which could name a place, and
    # nothing logged may.
    current_app.logger.info(
        "%s %s device=%s (%s) auth=%s",
        request.method,
        request.path,
        device.assignment.slug if device.assignment else "unnamed",
        device.device_id,
        how,
        extra={"fields": {"auth": how}},
    )
    _mark_seen(device)
    return device


def _turned_away(error: DeviceAuthError) -> ResponseReturnValue:
    """Answer a request that device auth turned away."""
    response = jsonify(error=error.message)
    if error.retry_after is not None:
        with_retry_after(response, error.retry_after)
    return response, error.status


def _require_device(view: View, *, secret_only: bool) -> View:
    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        try:
            device = authenticate_device(request.headers.get("Authorization", ""), secret_only=secret_only)
        except DeviceAuthError as error:
            return _turned_away(error)
        return view(*args, device_id=device.device_id, **kwargs)

    # For the tests that match a device route to the contract's deviceSecret (test_api_contract) and to the addresses
    # without the browser login (test_cluster_routes).
    wrapped.device_auth = True  # ty: ignore[missing-attribute] -- a marker attribute, not part of the view type
    return wrapped


def require_device_auth(view: View) -> View:
    """Protect a device-facing endpoint with the device's token or secret (authenticate_device), passing device_id."""
    return _require_device(view, secret_only=False)


def require_device_secret(view: View) -> View:
    """Protect the route a device's OAuth client is made by with the device's secret alone, passing device_id.

    Never a token: the client is made with the secret the request carries. The secret is taken there whoever owns
    the device and whatever ALLOW_LEGACY_AUTH says, as it is how a paired device gets the client its tokens are for.
    """
    return _require_device(view, secret_only=True)


def _verified(token: str) -> OAuthPrincipal:
    """Return whose a Pocket ID token for the devices' API is; DeviceAuthError if it can't be said.

    A token that doesn't check out is a 401, as is any token while the broker takes none (no OAUTH_ISSUER or
    OAUTH_DEVICE_AUDIENCE). While Pocket ID's keys can't be fetched it is a 503: the token may be good, so its sender
    asks again rather than give it up.
    """
    try:
        return verify_token(token, current_app.config["OAUTH_DEVICE_AUDIENCE"])
    except OAuthUnavailableError:
        raise DeviceAuthError(503, "the token can't be checked right now", retry_after=JWKS_RETRY_S) from None
    except OAuthError as error:
        # Its text says why and nothing of the token (oauth.py).
        current_app.logger.info("%s %s refused: %s", request.method, request.path, error)
        raise DeviceAuthError(401, "unauthorized") from None


def _find_by_token(token: str) -> Device:
    """Return the device whose own client a Pocket ID token was issued to; DeviceAuthError if it is no device's."""
    client_id = _verified(token).client_id
    device = db.session.scalar(select(Device).where(Device.oauth_client_id == client_id))
    if device is None:
        # A client whose device was removed, or one that was never a device's (Devi's, a provider's).
        current_app.logger.info(
            "%s %s refused: a token for the client %s, which is no device's", request.method, request.path, client_id
        )
        raise DeviceAuthError(401, "unauthorized")
    return device


def _find_by_secret(secret: str) -> Device | None:
    # An indexed lookup rather than a constant-time compare: the timing can only reveal something
    # about the hash, and no one can work back from a hash to a secret that produces it.
    return db.session.scalar(select(Device).where(Device.display_secret_hash == hash_secret(secret)))


def _mark_seen(device: Device) -> None:
    now = datetime.now(UTC)
    stale = {"last_seen_at": device.last_seen_at, "display_last_seen_at": device.display_last_seen_at}
    changed = False
    for column, seen in stale.items():
        if seen is None or now - LAST_SEEN_RESOLUTION >= seen:
            setattr(device, column, now)
            changed = True
    if changed:
        db.session.commit()


def current_user() -> str | None:
    """Return the signed-in user's id, from the header the login proxy sets.

    The broker trusts it because only the proxy can reach it (Traefik with Tinyauth, in nvor-labs/cluster).
    """
    return request.headers.get(current_app.config["USER_HEADER"], "").strip() or None


def signed_in_user() -> str:
    """Return the signed-in user's id, in a view only they reach (require_paired_user has turned anyone else away)."""
    user_id = current_user()
    if user_id is None:  # pragma: no cover -- the view's decorator has already answered 401
        msg = "no signed-in user"
        raise RuntimeError(msg)
    return user_id


def current_username() -> str | None:
    """Return the signed-in user's username, from the header the login proxy sets next to the user id.

    It's only for display: it's not the user's identity (that's current_user) and it can change.
    """
    return request.headers.get(current_app.config["USERNAME_HEADER"], "").strip() or None


def current_email() -> str | None:
    """Return the signed-in user's email, from the header the login proxy sets next to the user id.

    It's only offered to them (setup_api.spotify): it's not their identity (that's current_user). Never logged.
    """
    return request.headers.get(current_app.config["EMAIL_HEADER"], "").strip() or None


def current_groups() -> frozenset[str]:
    """Return the names of the signed-in user's Pocket ID groups, from the login proxy's header (comma-separated).

    Tinyauth reads them from the login's `groups` claim, so they are as they were when the person last signed in.
    """
    header = request.headers.get(current_app.config["GROUPS_HEADER"], "")
    return frozenset(name for part in header.split(",") if (name := part.strip()))


def is_admin() -> bool:
    """Whether the signed-in user is an admin: in the Pocket ID group ADMIN_GROUP names. With none set, no one is."""
    group = current_app.config["ADMIN_GROUP"]
    return bool(group) and current_user() is not None and group in current_groups()


def require_admin(view: View) -> View:
    """Protect a route for the server's admins (is_admin): a 401 without a login, a 403 for anyone else signed in."""

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if current_user() is None:
            return jsonify(error="sign in as an admin"), 401
        if not is_admin():
            return jsonify(error="only an admin may"), 403
        return view(*args, **kwargs)

    return wrapped


def require_admin_or_devi(view: View) -> View:
    """Protect a route for the server's admins (require_admin), and for Devi, the admin's phone app.

    With an Authorization header it's Devi's call, judged by its bearer alone: a browser never sends one, and no
    login is read. A bearer that looks like a JWT is a Pocket ID token for the devices' API (as a device's is), which
    must be Devi's own client's, OAUTH_DEVI_CLIENT_ID: a 401 for one that doesn't check out, a 403 for another
    client's (every client's, with none set as Devi's), and a 503 while Pocket ID's keys can't be fetched. Anything
    else is DEVI_TOKEN, taken while ALLOW_LEGACY_AUTH is on: a 401 for any other token, and a 404 with none set, as
    before the tokens; with it off, a 401.
    """
    for_admins = require_admin(view)

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if "Authorization" not in request.headers:
            return for_admins(*args, **kwargs)
        bearer = bearer_of(request.headers["Authorization"])
        if looks_like_jwt(bearer):
            refusal, how = _devis_token(bearer), BY_TOKEN
        else:
            refusal, how = _devis_old_token(bearer), BY_LEGACY_TOKEN
        if refusal is not None:
            return refusal
        current_app.logger.info(
            "%s %s Devi auth=%s", request.method, request.path, how, extra={"fields": {"auth": how}}
        )
        return view(*args, **kwargs)

    return wrapped


def _devis_token(token: str) -> ResponseReturnValue | None:
    """Return the refusal of a Pocket ID token that isn't Devi's own client's, or None for one that is."""
    try:
        client_id = _verified(token).client_id
    except DeviceAuthError as error:
        return _turned_away(error)
    # With no client set as Devi's, no client is.
    if not current_app.config["OAUTH_DEVI_CLIENT_ID"] or client_id != current_app.config["OAUTH_DEVI_CLIENT_ID"]:
        current_app.logger.info(
            "%s %s refused: a token for the client %s, which isn't Devi's", request.method, request.path, client_id
        )
        return jsonify(error="forbidden"), 403
    return None


def _devis_old_token(bearer: str) -> ResponseReturnValue | None:
    """Return the refusal of a bearer that isn't DEVI_TOKEN, or None for one that is.

    With no DEVI_TOKEN set the route is off to it and answers 404, as if it didn't exist; with ALLOW_LEGACY_AUTH off
    the token isn't taken at all.
    """
    if not current_app.config["ALLOW_LEGACY_AUTH"]:
        return jsonify(error="unauthorized"), 401
    expected = current_app.config["DEVI_TOKEN"]
    if not expected:
        return jsonify(error="not found"), 404
    if not bearer or not hmac.compare_digest(bearer.encode(), expected.encode()):
        return jsonify(error="unauthorized"), 401
    return None


def user_devices() -> list[Device]:
    """Return the devices the signed-in user is paired with, the one paired most recently first."""
    user = current_user()
    if user is None:
        return []
    return list(
        db.session.scalars(
            select(Device).where(Device.owner == user, Device.paired_at.is_not(None)).order_by(Device.paired_at.desc())
        )
    )


def paired_device_id() -> str | None:
    """Return the device the signed-in user is paired with (the one paired most recently, if several)."""
    devices = user_devices()
    return devices[0].device_id if devices else None


def screen_label(device: Device) -> str:
    """Return what a screen is called on the pages.

    That is its friendly name, else a slug its owner chose, else "Screen" and a piece of its id (a slug that is the
    device id is never shown).
    """
    if device.device_name:
        return device.device_name
    if device.assignment and device.assignment.slug != device.device_id:
        return device.assignment.slug
    return f"Screen {device.device_id[:6]}"


def _signed_in_user() -> str | ResponseReturnValue:
    """Return the signed-in user's id, or the 401 that turns away a request that didn't come through the login."""
    return current_user() or ("Sign in required.", 401)


def require_user(view: View) -> View:
    """Protect browser pages that only need someone signed in.

    Without the proxy's header the request didn't come through the login, so it's a 401.
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        user = _signed_in_user()
        if not isinstance(user, str):
            return user
        return view(*args, **kwargs)

    return wrapped


def require_user_id(view: View) -> View:
    """Protect browser pages like require_user, and pass the signed-in user's id to the view as `user_id`."""

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        user = _signed_in_user()
        if not isinstance(user, str):
            return user
        return view(*args, user_id=user, **kwargs)

    return wrapped


def require_paired_user(view: View) -> View:
    """Protect browser pages that act on one of the signed-in user's devices.

    A page with a `device_id` in its URL is for that device, and 404s unless it's the user's (never admits it
    exists); one without is for the one paired most recently. A user with none goes to /pair. Sets g.device_id,
    and the view doesn't get the URL's device_id. Looked up on every request, so unpairing and forgetting take
    effect at once.
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if current_user() is None:
            return "Sign in required.", 401
        requested = kwargs.pop("device_id", None)
        owned = [device.device_id for device in user_devices()]
        if requested is None:
            if not owned:
                return redirect(url_for("pages.add_screen"))
            g.device_id = owned[0]
        elif requested in owned:
            g.device_id = requested
        else:
            return jsonify(error="not found"), 404
        return view(*args, **kwargs)

    return wrapped


def require_device_or_owner(view: View) -> View:
    """Protect a route a device calls with its token or secret and the settings site with its owner's login.

    With an Authorization header it's the device's own call (authenticate_device), for itself. Without one it's the
    settings site's, by a signed-in person (401 otherwise) for the device of theirs that ?device_id= names: a 400
    without one, and a 404 for one that isn't theirs (never admitting it exists). The view gets `device_id`, and
    `by_device`, which says which it was.
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if "Authorization" in request.headers:
            try:
                device = authenticate_device(request.headers["Authorization"])
            except DeviceAuthError as error:
                return _turned_away(error)
            return view(*args, device_id=device.device_id, by_device=True, **kwargs)
        if current_user() is None:
            return jsonify(error="sign in, or send the device's secret"), 401
        requested = request.args.get("device_id", "")
        if not requested:
            return jsonify(error="device_id is needed"), 400
        if requested not in {device.device_id for device in user_devices()}:
            return jsonify(error="not found"), 404
        g.device_id = requested
        return view(*args, device_id=requested, by_device=False, **kwargs)

    # A device route, which the screens' API must serve (see require_device_auth).
    wrapped.device_auth = True  # ty: ignore[missing-attribute] -- a marker attribute, not part of the view type
    return wrapped


def require_paired_device_or_user(view: View) -> View:
    """Protect a route for a paired device (by its token or secret), or a person with a paired device (by the login).

    Either way it takes a screen someone has set up, as signing up is open to anyone: one with none is a 403.
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        if "Authorization" in request.headers:
            try:
                device = authenticate_device(request.headers["Authorization"])
            except DeviceAuthError as error:
                return _turned_away(error)
            if device.paired_at is None:
                return jsonify(error="the device isn't paired yet"), 403
        elif current_user() is None:
            return jsonify(error="sign in, or send the device's secret"), 401
        elif not user_devices():
            return jsonify(error="pair a screen first"), 403
        return view(*args, **kwargs)

    wrapped.device_auth = True  # ty: ignore[missing-attribute] -- a marker attribute, not part of the view type
    return wrapped
