"""The guard on the broker's internal API (/internal/*): the routes the providers call, each with a bearer.

The providers call it on the internal port, INTERNAL_PORT: gunicorn's second listener, which answers nothing but
/internal/* (OnlyInternalOnItsPort). The bikes map provider, the one this repository runs, and countdown's reach it by
the broker's name on the cluster's network (BROKER_INTERNAL_URL).
It isn't published. Caddy answers 404 for /internal/* on every name it serves, and the broker sends no CORS headers on
it (cors.py doesn't list it), so no browser can use it either. The bearer is its only login: none of this goes through
the login proxy, so the Remote-* and X-Authentik-* headers prove nothing here and are never read.

The bearer is one of two (require_internal_auth):

- A token from Pocket ID for the calling provider's own client (oauth.py), made out to the internal API
  (OAUTH_INTERNAL_AUDIENCE). It opens the routes of the provider whose client it is (OAUTH_PROVIDER_CLIENTS) and no
  other's, so a provider that is broken into can't read what the broker keeps for the rest.
- INTERNAL_API_TOKEN, the one secret every provider shares, which opens every route. It is what they all sent before
  the tokens, and it works until ALLOW_LEGACY_AUTH is turned off.

A bearer with a JWT's shape is checked as the first and never compared with the second; any other, the other way round.
The log says which of the two let each request in, and whose token it was. It never has a bearer.
"""

import functools
import hmac
from http import HTTPStatus
from typing import TYPE_CHECKING

from flask import Response, current_app, jsonify, request
from werkzeug.exceptions import NotFound

from .oauth import OAuthError, OAuthNotConfiguredError, OAuthUnavailableError, looks_like_jwt, verify_token

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment
    from flask.typing import ResponseReturnValue

    from .auth import View

PATH_PREFIX = "/internal"
# Gunicorn's second listener (beside the main port 5000, in the cluster's manifest for the broker), for the providers.
# A string, as WSGI's SERVER_PORT is.
INTERNAL_PORT = "5001"

# What a request that isn't let in is answered: the status and the `error` of its JSON body, as the contract words them
# (countdown-api's store.yaml, `internal`). The providers go by them: countdown's and the bikes map provider fall back
# to INTERNAL_API_TOKEN after a 401 to their token and after no other answer.
type Refusal = tuple[HTTPStatus, str]
UNAUTHORIZED: Refusal = (HTTPStatus.UNAUTHORIZED, "unauthorized")
FORBIDDEN: Refusal = (HTTPStatus.FORBIDDEN, "forbidden")
OFF: Refusal = (HTTPStatus.SERVICE_UNAVAILABLE, "the internal API is off")


def require_internal_auth(provider: str) -> Callable[[View], View]:
    """Let in only a request whose bearer opens `provider`'s routes: that provider's own token, or INTERNAL_API_TOKEN.

    `provider` is the provider whose route the view is, by its name in the contract (the route's `x-provider`:
    bikes-map, developer, glow, music, nrk or parcel), which is also its name in OAUTH_PROVIDER_CLIENTS.

    - 401 `unauthorized` with no bearer, or one that is neither INTERNAL_API_TOKEN nor a token from Pocket ID that
      checks out for the internal API: a device's token doesn't, as it is made out to the devices' API. With
      ALLOW_LEGACY_AUTH off, INTERNAL_API_TOKEN is such a bearer too.
    - 403 `forbidden` for a token that checks out, but whose client isn't the one set for `provider`: another
      provider's, or any at all while none is set for it.
    - 503 `the internal API is off` with nothing set to check a bearer against (no Pocket ID set up for the internal
      API, and no INTERNAL_API_TOKEN or ALLOW_LEGACY_AUTH off), so an empty setting never makes an empty token the key.

    A token that can't be checked (the broker takes none, or Pocket ID's keys can't be fetched) is a 401 while the
    broker takes INTERNAL_API_TOKEN, so the provider falls back to that, and a 503 once it doesn't.
    """
    if not isinstance(provider, str):
        msg = 'require_internal_auth takes the provider whose route it guards: @require_internal_auth("glow")'
        raise TypeError(msg)

    def decorator(view: View) -> View:
        @functools.wraps(view)
        def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
            refusal = _refusal(provider)
            if refusal is not None:
                status, error = refusal
                return jsonify(error=error), status
            return view(*args, **kwargs)

        # For the tests that keep every /internal route behind this, and behind the provider the contract says is its
        # caller (tests/routes/test_internal_auth.py).
        wrapped.internal_auth = True  # ty: ignore[missing-attribute] -- a marker attribute, not part of the view type
        wrapped.internal_provider = provider  # ty: ignore[missing-attribute] -- the same
        return wrapped

    return decorator


def _refusal(provider: str) -> Refusal | None:
    """Return what the request is refused with, or None (and log what let it in) if it may call `provider`'s routes."""
    config = current_app.config
    shared_token = config.get("INTERNAL_API_TOKEN") or ""
    # Whether INTERNAL_API_TOKEN opens the API: only one that is set, and only until it is turned off.
    takes_shared_token = bool(shared_token) and config["ALLOW_LEGACY_AUTH"]
    # Whether a token can: verify_token takes none without both.
    takes_tokens = bool(config["OAUTH_ISSUER"] and config["OAUTH_INTERNAL_AUDIENCE"])
    if not (takes_shared_token or takes_tokens):
        return OFF
    authorization = request.headers.get("Authorization", "")
    bearer = authorization.removeprefix("Bearer ")
    if not authorization.startswith("Bearer ") or not bearer:
        return UNAUTHORIZED
    if looks_like_jwt(bearer):
        return _token_refusal(provider, bearer, takes_shared_token=takes_shared_token)
    # As bytes: compare_digest refuses a str that isn't ASCII, which a caller could send.
    if not takes_shared_token or not hmac.compare_digest(bearer.encode(), shared_token.encode()):
        return UNAUTHORIZED
    current_app.logger.info("Internal API: let in to %s's routes by INTERNAL_API_TOKEN", provider)
    return None


def _token_refusal(provider: str, token: str, *, takes_shared_token: bool) -> Refusal | None:
    """Return what a bearer with a JWT's shape is refused with on `provider`'s routes, or None if it opens them.

    Each line logged has the reason or the token's client, never the token: an OAuthError's text is safe to log.
    """
    logger = current_app.logger
    try:
        principal = verify_token(token, current_app.config["OAUTH_INTERNAL_AUDIENCE"])
    except (OAuthNotConfiguredError, OAuthUnavailableError) as error:
        # Nothing is known of the token: it may be good. A provider that also has INTERNAL_API_TOKEN sends that after
        # a 401 and after nothing else, so a 401 keeps it working while the broker takes that token: when the provider
        # is given its OAuth settings before the broker is, and while Pocket ID is down.
        logger.info("Internal API: a token for %s's routes couldn't be checked: %s", provider, error)
        return UNAUTHORIZED if takes_shared_token else OFF
    except OAuthError as error:
        logger.info("Internal API: a token for %s's routes was refused: %s", provider, error)
        return UNAUTHORIZED
    if principal.client_id != current_app.config["OAUTH_PROVIDER_CLIENTS"].get(provider):
        # A mistake in the settings, here or in the provider's, so it is said louder than a bad token is.
        logger.warning(
            "Internal API: the token of the client %s doesn't open %s's routes, as OAUTH_PROVIDER_CLIENTS has them",
            principal.client_id,
            provider,
        )
        return FORBIDDEN
    logger.info("Internal API: let in to %s's routes by the token of the client %s", provider, principal.client_id)
    return None


def is_internal(path: str) -> bool:
    """Return whether `path` is the internal API's."""
    return path == PATH_PREFIX or path.startswith(f"{PATH_PREFIX}/")


class OnlyInternalOnItsPort:
    """Wrap the app so a request on INTERNAL_PORT gets a 404 unless its path is the internal API's.

    That port is reached from the host without Caddy, which is what strips and sets the login's Remote-* headers, so
    any other route there would take a host process's word for who is signed in. The port is the listening socket's:
    gunicorn sets SERVER_PORT from the socket it accepted the request on (the Host header counts only for a unix
    socket, which the broker doesn't bind), and ProxyFix trusts no X-Forwarded-Port. The path is PATH_INFO, which is
    what Flask routes on. Outermost, so nothing of the app runs for a refused request, not even its static files.
    """

    def __init__(self, wsgi_app: WSGIApplication) -> None:
        """Wrap `wsgi_app`, the app as the rest of create_app() wraps it."""
        self.wsgi_app = wsgi_app

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        """Answer 404 on the internal port for a path outside /internal; pass anything else on."""
        if environ.get("SERVER_PORT") == INTERNAL_PORT and not is_internal(environ.get("PATH_INFO", "")):
            return NotFound()(environ, start_response)
        return self.wsgi_app(environ, start_response)


def no_store(response: Response) -> Response:
    """Keep every answer from the internal API out of caches: its tokens and its refusals, a 404 included.

    An app-wide hook rather than the blueprint's, which doesn't run for a path that matches none of its routes.
    """
    if is_internal(request.path):
        response.headers["Cache-Control"] = "no-store"
    return response
