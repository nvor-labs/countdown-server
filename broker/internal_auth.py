"""The guard on the broker's internal API (/internal/*): the routes its own providers call, with a token they share.

Only the providers reach it, on the compose network, by the broker's container name (docker-compose.yml's
BROKER_INTERNAL_URL). Caddy answers 404 for /internal/* on every name it serves, and the broker sends no CORS headers
on it (cors.py doesn't list it), so no browser can use it either. The token (INTERNAL_API_TOKEN, internal.env) is its
only login: nothing on the compose network goes through the login proxy, so the Remote-* and X-Authentik-* headers
prove nothing here and are never read.
"""

import functools
import hmac
from typing import TYPE_CHECKING

from flask import Response, current_app, jsonify, request

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

    from .auth import View

PATH_PREFIX = "/internal"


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


def no_store(response: Response) -> Response:
    """Keep every answer from the internal API out of caches: its tokens and its refusals, a 404 included.

    An app-wide hook rather than the blueprint's, which doesn't run for a path that matches none of its routes.
    """
    if is_internal(request.path):
        response.headers["Cache-Control"] = "no-store"
    return response
