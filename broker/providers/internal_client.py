"""The providers' client for the broker's internal API (/internal/providers/*, broker/routes/internal).

It calls the broker at BROKER_INTERNAL_URL (the broker's container name on the compose network) with the token both
share, INTERNAL_API_TOKEN (internal.env). Every failure is one exception, InternalApiError, which a provider catches to
end its cycle. Neither its message nor the logs here ever have the URL (a path can name a device or an owner), the
token or what the broker answered: only the method and the status.

A GET is tried again a few times on a 502, 503 or 504 (the broker restarting behind a deploy) or when the broker can't
be reached. A POST or DELETE is tried once: it may have happened, and a second could renew a token twice.
"""

import logging
import os
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_URL = "http://countdown-server:5000"
# (connect, read), in seconds.
TIMEOUT_S = (3, 10)
# How many times a GET is tried in all, and how long to wait before the second (doubled before each after it).
GET_ATTEMPTS = 3
RETRY_BACKOFF_S = 0.5
RETRY_STATUSES = frozenset({HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT})

logger = logging.getLogger("broker.internal_client")


class InternalApiError(Exception):
    """A call to the internal API failed.

    `status` is the HTTP status (None if there was no answer), and `error` the `error` code of the answer's JSON body
    if it had one (`not_linked`, say), for the caller to tell failures apart. Neither the URL nor the body is in the
    message.
    """

    def __init__(self, message: str, status: int | None = None, error: str | None = None) -> None:
        """See the class."""
        super().__init__(message)
        self.status = status
        self.error = error


class InternalClient:
    """Calls the broker's internal API: get_json, post_json and delete, each with a path under it."""

    def __init__(
        self,
        base_url: str,
        token: str,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Make the client. Nothing is sent until a call, and a call with no token fails before sending anything."""
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._session = session or requests.Session()
        self._sleep = sleep

    @classmethod
    def from_env(cls) -> InternalClient:
        """Make the client from BROKER_INTERNAL_URL and INTERNAL_API_TOKEN, neither of which has to be set."""
        return cls(os.environ.get("BROKER_INTERNAL_URL") or DEFAULT_URL, os.environ.get("INTERNAL_API_TOKEN", ""))

    @property
    def has_token(self) -> bool:
        """Return whether there's a token to call with."""
        return bool(self._token)

    def get_json(self, path: str) -> dict[str, Any]:
        """GET `path` and return its JSON object, trying again on a gateway error or no connection."""
        for attempt in range(1, GET_ATTEMPTS + 1):
            last = attempt == GET_ATTEMPTS
            try:
                response = self._send("GET", path)
            except requests.ConnectionError as e:
                if last:
                    error = _unreachable("GET", e)
                    raise error from None
                logger.warning("Internal API: GET couldn't connect (%s); trying again", type(e).__name__)
            else:
                if last or response.status_code not in RETRY_STATUSES:
                    return _json_object("GET", response)
                logger.warning("Internal API: GET answered %s; trying again", response.status_code)
            self._sleep(RETRY_BACKOFF_S * 2 ** (attempt - 1))
        raise AssertionError  # unreachable: the last attempt returns or raises

    def post_json(self, path: str, body: Any) -> dict[str, Any]:  # noqa: ANN401 -- any JSON value
        """POST `body` as JSON to `path`, once, and return its JSON object."""
        try:
            response = self._send("POST", path, json=body)
        except requests.ConnectionError as e:
            error = _unreachable("POST", e)
            raise error from None
        return _json_object("POST", response)

    def delete(self, path: str) -> None:
        """DELETE `path`, once."""
        try:
            response = self._send("DELETE", path)
        except requests.ConnectionError as e:
            error = _unreachable("DELETE", e)
            raise error from None
        _check("DELETE", response)

    def _send(self, method: str, path: str, json: Any = None) -> requests.Response:  # noqa: ANN401 -- any JSON value
        """Send the request; raise InternalApiError for anything but a connection error, which the caller handles."""
        if not path.startswith("/"):
            msg = "the path must be absolute: /internal/..."
            raise ValueError(msg)
        if not self._token:
            msg = f"Internal API: no {method}, as INTERNAL_API_TOKEN isn't set"
            raise InternalApiError(msg)
        try:
            return self._session.request(
                method,
                self.base_url + path,
                json=json,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=TIMEOUT_S,
                # The token would go with it; the internal API never redirects.
                allow_redirects=False,
            )
        except requests.ConnectionError:
            raise
        except requests.RequestException as e:
            # A read timeout, say. Its text has the URL.
            msg = f"Internal API: {method} failed ({type(e).__name__})"
            raise InternalApiError(msg) from None


def _unreachable(method: str, error: requests.ConnectionError) -> InternalApiError:
    # The exception's text has the URL.
    return InternalApiError(f"Internal API: {method} couldn't connect ({type(error).__name__})")


def _check(method: str, response: requests.Response) -> None:
    """Raise InternalApiError unless the answer is a 2xx."""
    if HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
        return
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else None
    msg = f"Internal API: {method} answered {response.status_code}"
    raise InternalApiError(msg, status=response.status_code, error=error)


def _json_object(method: str, response: requests.Response) -> dict[str, Any]:
    """Return the 2xx answer's JSON object; raise InternalApiError for any other answer."""
    _check(method, response)
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        msg = f"Internal API: {method} answered {response.status_code} without a JSON object"
        raise InternalApiError(msg, status=response.status_code)
    return body
