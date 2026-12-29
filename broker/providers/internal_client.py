"""The providers' client for the broker's internal API (/internal/providers/*, broker/routes/internal).

It calls the broker at BROKER_INTERNAL_URL (the broker's name on the cluster's network) with one of two bearer tokens:

- An OAuth access token from Pocket ID for the provider's own client, when it has a token fetcher
  (oauth.OAuthTokenFetcher, which from_env() makes when OAUTH_TOKEN_URL and OAUTH_CLIENT_ID are set). It opens that
  provider's routes and no other's. If the broker answers 401, the token is dropped, a new one fetched and the call
  sent once more.
- The token every provider shares with the broker, INTERNAL_API_TOKEN, when it has none. Until the broker takes OAuth
  tokens alone it is the fallback too: when Pocket ID gives no token, or the broker answers 401 to a new one as well,
  that call is made with INTERNAL_API_TOKEN if it is set, and a warning says so (the same one at most every
  FALLBACK_WARNING_S). So the OAuth settings can arrive before the broker takes tokens, and going back needs no
  deploy. A 403 or a 503 is never a reason to fall back: the broker knew the token and said no, or its internal API
  is off.

This is what countdown's providers do (countdown_providers/broker.py in nvor-labs/countdown).

Every failure is one exception, InternalApiError, which a provider catches to end its cycle. Neither its message nor
the logs here ever have the URL (a path can name a device or an owner), a token or what the broker answered: only the
method and the status, and why Pocket ID gave no token (an oauth.OAuthError's text, which is safe).

A GET is tried again a few times on a 502, 503 or 504 (the broker restarting behind a deploy) or when the broker can't
be reached.
"""

import logging
import os
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests

# It loads nothing of the database: the providers run without it (tests/providers/test_no_database.py).
from broker.oauth import DEFAULT_SA_TOKEN_PATH, OAuthError, OAuthTokenFetcher

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_URL = "http://countdown-server:5001"
# (connect, read), in seconds.
TIMEOUT_S = (3, 10)
# How many times a GET is tried in all, and how long to wait before the second (doubled before each after it).
GET_ATTEMPTS = 3
RETRY_BACKOFF_S = 0.5
RETRY_STATUSES = frozenset({HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT})
# Seconds before the warning that calls go with INTERNAL_API_TOKEN is repeated for the same reason: a provider can be
# nudged into a cycle by every config that is saved.
FALLBACK_WARNING_S = 300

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
    """Calls the broker's internal API: get_json, with a path under it."""

    def __init__(  # noqa: PLR0913 -- the broker, its two kinds of token, and three for the tests
        self,
        base_url: str,
        token: str,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        *,
        token_fetcher: OAuthTokenFetcher | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Make the client. Nothing is sent until a call, and a call with no token fails before sending anything.

        `token` is INTERNAL_API_TOKEN, and `token_fetcher` gets OAuth tokens from Pocket ID. With both, a call goes
        with an OAuth token, and with `token` only when that can't be had or the broker refuses it (see the module).
        `session`, `sleep` and `monotonic` are for the tests.
        """
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._token_fetcher = token_fetcher
        self._session = session or requests.Session()
        self._sleep = sleep
        self._monotonic = monotonic
        # When each reason for falling back to INTERNAL_API_TOKEN was last warned of, by the monotonic clock.
        self._fallback_warned_at: dict[str, float] = {}

    @classmethod
    def from_env(cls) -> InternalClient:
        """Make the client from the environment, where nothing has to be set.

        BROKER_INTERNAL_URL and INTERNAL_API_TOKEN, as ever. With OAUTH_TOKEN_URL and OAUTH_CLIENT_ID both set it
        also gets OAuth tokens from Pocket ID, made out to OAUTH_AUDIENCE (the internal API), with the ServiceAccount
        token in OAUTH_SA_TOKEN_PATH. They are the broker's own settings (config.py), read here from the environment
        as a provider has no app.
        """
        token_url = os.environ.get("OAUTH_TOKEN_URL", "").strip()
        client_id = os.environ.get("OAUTH_CLIENT_ID", "").strip()
        token_fetcher = None
        if token_url and client_id:
            token_fetcher = OAuthTokenFetcher(
                token_url,
                client_id,
                os.environ.get("OAUTH_AUDIENCE", "").strip(),
                os.environ.get("OAUTH_SA_TOKEN_PATH", "").strip() or DEFAULT_SA_TOKEN_PATH,
            )
        return cls(
            os.environ.get("BROKER_INTERNAL_URL") or DEFAULT_URL,
            os.environ.get("INTERNAL_API_TOKEN", ""),
            token_fetcher=token_fetcher,
        )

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

    def _send(self, method: str, path: str) -> requests.Response:
        """Send the request; raise InternalApiError for anything but a connection error, which the caller handles."""
        if not path.startswith("/"):
            msg = "the path must be absolute: /internal/..."
            raise ValueError(msg)
        if self._token_fetcher is not None:
            return self._send_with_oauth(self._token_fetcher, method, path)
        if not self._token:
            msg = f"Internal API: no {method}, as INTERNAL_API_TOKEN isn't set"
            raise InternalApiError(msg)
        return self._request(method, path, self._token)

    def _send_with_oauth(self, token_fetcher: OAuthTokenFetcher, method: str, path: str) -> requests.Response:
        """Send the request with an OAuth token, and return the broker's answer to it.

        A 401 gets it sent once more, with a new token. If Pocket ID gives no token, or the second answer is a 401
        too, the request goes with INTERNAL_API_TOKEN instead when that is set. When it isn't, the second 401 is the
        answer, and Pocket ID giving no token is an InternalApiError.
        """
        try:
            response = self._request(method, path, token_fetcher.get_token())
            if response.status_code == HTTPStatus.UNAUTHORIZED:
                # The token was the kept one, which the broker may have stopped taking. The broker refused the call
                # before doing anything, so it is safe to send again.
                logger.debug("Internal API: %s answered 401; trying again with a new OAuth token", method)
                token_fetcher.invalidate()
                response = self._request(method, path, token_fetcher.get_token())
        except OAuthError as e:
            # Its text is safe to log (oauth.py): what failed, an error's type or a status.
            if not self._token:
                msg = f"Internal API: no {method}, as Pocket ID gave no token and INTERNAL_API_TOKEN isn't set ({e})"
                raise InternalApiError(msg) from None
            reason = f"Pocket ID gave no token ({e})"
        else:
            if response.status_code != HTTPStatus.UNAUTHORIZED or not self._token:
                return response
            reason = "the broker answered 401 to a new OAuth token"
        self._warn_of_fallback(reason)
        return self._request(method, path, self._token)

    def _warn_of_fallback(self, reason: str) -> None:
        """Warn that a call goes with INTERNAL_API_TOKEN, at most every FALLBACK_WARNING_S for the same reason.

        `reason` is safe to log: the broker's status, or an OAuthError's text.
        """
        now = self._monotonic()
        warned_at = self._fallback_warned_at.get(reason)
        if warned_at is not None and now - warned_at < FALLBACK_WARNING_S:
            return
        self._fallback_warned_at[reason] = now
        logger.warning("Internal API: calling with INTERNAL_API_TOKEN, as %s", reason)

    def _request(self, method: str, path: str, token: str) -> requests.Response:
        """Send the request once with `token`; raise InternalApiError for anything but a connection error."""
        try:
            return self._session.request(
                method,
                self.base_url + path,
                headers={"Authorization": f"Bearer {token}"},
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
