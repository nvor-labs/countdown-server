"""The guard on the broker's internal API (/internal/*): the routes the providers call, with a token they share.

Two ways in, both left out of the login proxy. The bikes map provider, the one this repository runs, calls it on the
compose network, by the broker's container name and its main port (docker-compose.yml's BROKER_INTERNAL_URL).
Countdown's providers run on the host's network, so they call it on the internal port, INTERNAL_PORT: gunicorn's second
listener, which compose publishes on the host's loopback only, and which answers nothing but /internal/*
(OnlyInternalOnItsPort). Caddy answers 404 for /internal/* on every name it serves, and the broker sends no CORS
headers on it (cors.py doesn't list it), so no browser can use it either. The token (INTERNAL_API_TOKEN, internal.env)
is its only login: neither way in goes through the login proxy, so the Remote-* and X-Authentik-* headers prove
nothing here and are never read.
"""

import functools
import hmac
from typing import TYPE_CHECKING

from flask import Response, current_app, jsonify, request
from werkzeug.exceptions import NotFound

if TYPE_CHECKING:
    from collections.abc import Iterable

    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment
    from flask.typing import ResponseReturnValue

    from .auth import View

PATH_PREFIX = "/internal"
# Gunicorn's second listener (docker-compose.yml's command, beside the main port 5000), published on the host's
# loopback for countdown's providers. A string, as WSGI's SERVER_PORT is.
INTERNAL_PORT = "5001"


def require_internal_auth(view: View) -> View:
    """Let in only a request with `Authorization: Bearer <INTERNAL_API_TOKEN>`.

    401 for a missing or wrong token. With no token set the internal API is off: 503 for every request, so an empty
    setting never makes an empty token the key.
    """

    @functools.wraps(view)
    def wrapped(*args: object, **kwargs: object) -> ResponseReturnValue:
        expected = current_app.config.get("INTERNAL_API_TOKEN") or ""
        if not expected:
            return jsonify(error="the internal API is off"), 503
        authorization = request.headers.get("Authorization", "")
        # As bytes: compare_digest refuses a str that isn't ASCII, which a caller could send.
        given = authorization.removeprefix("Bearer ").encode()
        if not authorization.startswith("Bearer ") or not hmac.compare_digest(given, expected.encode()):
            return jsonify(error="unauthorized"), 401
        return view(*args, **kwargs)

    # For the test that keeps every /internal route behind this (tests/routes/test_internal_auth.py).
    wrapped.internal_auth = True  # ty: ignore[missing-attribute] -- a marker attribute, not part of the view type
    return wrapped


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
