"""Pocket ID's OAuth tokens for machines: checking the ones the broker is sent, and getting the broker's own.

A pod or a screen gets a short-lived access token from Pocket ID with the client_credentials grant, for a client of its
own, and sends it as its bearer token in place of a shared secret. verify_token checks one: that it is signed with one
of Pocket ID's published keys (OAUTH_JWKS_URL), that Pocket ID issued it (OAUTH_ISSUER) for the API it is used on (the
audience the caller names), and that it is in date. It answers with the client the token was issued to. Whether that
client may make the request is the caller's to say: auth.py for a screen and for Devi, internal_auth.py for a provider.

Checked against Pocket ID's source (v3.5.0): a client's own token has the `sub` `client-<client id>`, which is what
tells it from a person's, whose `sub` is their user id. Its `aud` is the `resource` the client asked for, which Pocket
ID grants only for an API the client has been let use as itself.

What a failure means is in its type, as the callers answer differently to each:
- OAuthNotConfiguredError: the broker takes no tokens (no OAUTH_ISSUER), or none for that API (no audience).
- OAuthUnavailableError: Pocket ID's keys couldn't be fetched, so nothing is known of the token either way.
- OAuthError itself: the token is refused.

OAuthTokenFetcher gets the broker's own token, for what it calls itself: Pocket ID's admin API (clients/pocket_id.py),
and the internal API from the bikes map provider (providers/internal_client.py), which runs without the app. The pod
holds no secret for it. The cluster mounts a ServiceAccount token made out to Pocket ID in the pod, and Pocket ID trusts
the cluster's key for the pod's client: federated client credentials.

No message, log line or traceback from here has a token, a ServiceAccount token or what Pocket ID answered: only what
failed, an error's type and a status. The errors they stand for are dropped (`from None`).
"""

import logging
import re
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from flask import current_app

logger = logging.getLogger(__name__)

# The signatures a token may have, each with the kind of key that makes it. Nothing else is taken: not `none`, and not
# an HS*, which would have Pocket ID's public key be the secret.
_KEY_TYPES: dict[str, type[RSAPublicKey | EllipticCurvePublicKey]] = {
    "RS256": RSAPublicKey,
    "PS256": RSAPublicKey,
    "ES256": EllipticCurvePublicKey,
    "ES384": EllipticCurvePublicKey,
}
ALGORITHMS = tuple(_KEY_TYPES)
# How far the broker's clock and Pocket ID's may differ, in seconds, when a token's dates are checked.
LEEWAY_S = 30
# What the `sub` of a client's own token starts with; the rest is the client's ID.
CLIENT_SUBJECT_PREFIX = "client-"

# Where an issuer publishes its keys, unless OAUTH_JWKS_URL says otherwise.
JWKS_PATH = "/.well-known/jwks.json"
# How long the keys are kept before they are fetched again, in seconds.
JWKS_LIFESPAN_S = 3600
# How soon after a fetch the keys may be fetched again for a token whose key isn't among them, in seconds: Pocket ID
# has a new key, or anyone at all is sending tokens that name keys it never had.
JWKS_REFETCH_S = 30
# How long after a fetch failed the next is tried, in seconds. Until then a token that needs one isn't kept waiting.
JWKS_RETRY_S = 10
# How long a fetch waits on Pocket ID, in seconds: a request is waiting on it, and so is every thread behind it.
JWKS_TIMEOUT_S = 5

# Where the cluster mounts the pod's ServiceAccount token for Pocket ID, unless OAUTH_SA_TOKEN_PATH says otherwise.
DEFAULT_SA_TOKEN_PATH = "/var/run/secrets/tokens/pocket-id"  # noqa: S105 -- a path, not a token
# (connect, read), in seconds.
TOKEN_TIMEOUT_S = (3.05, 10)
# How long before an access token expires a new one is fetched, in seconds.
RENEW_EARLY_S = 60
# Says the client assertion is a JWT (RFC 7523).
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

# Three parts of base64url, none empty: a header, a payload and a signature.
_JWT_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
# Where an app keeps the keys it has fetched, in its extensions: a _Keys for each JWKS address.
_EXTENSION = "oauth_keys"
_keys_lock = threading.Lock()


@dataclass(frozen=True)
class OAuthPrincipal:
    """Who a token was issued to: a Pocket ID client, by its ID."""

    client_id: str


class OAuthError(Exception):
    """A token was refused, or the broker couldn't get its own. The text is safe to log."""


class OAuthNotConfiguredError(OAuthError):
    """A setting is missing: the broker takes no tokens, or has nothing to ask for its own with."""


class OAuthUnavailableError(OAuthError):
    """Pocket ID's keys couldn't be fetched, so a token can't be checked: it may be good."""


def looks_like_jwt(token: str) -> bool:
    """Return whether a bearer token has a JWT's shape: three parts of base64url, none empty.

    Says nothing of whether it is a good one. It tells a Pocket ID token from the secrets the bearer could be instead
    (a screen's own, INTERNAL_API_TOKEN, DEVI_TOKEN), which is what decides how a request is checked.
    """
    return _JWT_SHAPE.fullmatch(token) is not None


def verify_token(token: str, audience: str) -> OAuthPrincipal:
    """Check an access token for the API `audience` names, and return the client it was issued to.

    The token must be signed with one of the issuer's keys, by one of ALGORITHMS; have OAUTH_ISSUER as its `iss` and
    `audience` in its `aud`; be in date, by `exp` (which it must have), `nbf` and `iat`, give or take LEEWAY_S; and be
    a client's own, with a `sub` of `client-<client id>` and no `client_id` that says otherwise. A person's token is
    refused: its `sub` is the person.

    Raises OAuthError for a token that isn't all of that, OAuthNotConfiguredError with no OAUTH_ISSUER set or no
    `audience` given, and OAuthUnavailableError when the keys can't be fetched. Needs an app context.
    """
    issuer = current_app.config["OAUTH_ISSUER"]
    if not issuer:
        msg = "OAuth isn't set up: OAUTH_ISSUER isn't set"
        raise OAuthNotConfiguredError(msg)
    if not audience:
        msg = "OAuth isn't set up for this API: it has no audience"
        raise OAuthNotConfiguredError(msg)
    algorithm, key_id = _algorithm_and_key_id(token)
    key = _keys(current_app.config["OAUTH_JWKS_URL"] or f"{issuer}{JWKS_PATH}").public_key(key_id, algorithm)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[algorithm],
            audience=audience,
            issuer=issuer,
            leeway=LEEWAY_S,
            options={"require": ["exp", "iss", "aud", "sub"], "enforce_minimum_key_length": True},
        )
    except jwt.PyJWTError as error:
        # The type says which check failed and, unlike the text, is sure to quote nothing of the token.
        msg = f"OAuth token refused: {type(error).__name__}"
        raise OAuthError(msg) from None
    return OAuthPrincipal(_client_of(claims))


def _algorithm_and_key_id(token: str) -> tuple[str, str]:
    """Return the algorithm and the key a token says it is signed with, before anything is fetched for it."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        msg = "OAuth token refused: it isn't a JWT"
        raise OAuthError(msg) from None
    algorithm, key_id = header.get("alg"), header.get("kid")
    if not isinstance(algorithm, str) or algorithm not in ALGORITHMS:
        msg = "OAuth token refused: its algorithm isn't one the broker takes"
        raise OAuthError(msg)
    if not isinstance(key_id, str) or not key_id:
        msg = "OAuth token refused: it names no key"
        raise OAuthError(msg)
    return algorithm, key_id


def _client_of(claims: dict[str, Any]) -> str:
    """Return the ID of the client a checked token's claims are of; refuse a person's."""
    subject = claims.get("sub")
    client_id = subject.removeprefix(CLIENT_SUBJECT_PREFIX) if isinstance(subject, str) else ""
    if not client_id or client_id == subject:
        msg = "OAuth token refused: it isn't a client's own"
        raise OAuthError(msg)
    if "client_id" in claims and claims["client_id"] != client_id:
        msg = "OAuth token refused: its client_id isn't its subject's"
        raise OAuthError(msg)
    return client_id


class _Keys(jwt.PyJWKClient):
    """An issuer's signing keys, fetched from its JWKS address and kept for JWKS_LIFESPAN_S.

    PyJWKClient does the fetching and the keeping, under a lock of its own: gunicorn's threads share one of these, and
    the keys are fetched once between them. For a token whose key isn't among them it fetches again, at most every
    JWKS_REFETCH_S. It follows no redirect.

    What is added here: a fetch that failed isn't tried again for JWKS_RETRY_S, and a token that needs one in that time
    is turned away at once. PyJWKClient would try for each, one at a time, so with Pocket ID down every thread would
    end up waiting out JWKS_TIMEOUT_S in a queue. Keys still in date go on being used meanwhile.
    """

    def __init__(self, url: str) -> None:
        """Fetch nothing yet. Raises PyJWKClientError for an address that isn't http(s)."""
        super().__init__(
            url,
            cache_jwk_set=True,
            lifespan=JWKS_LIFESPAN_S,
            cooldown_duration=JWKS_REFETCH_S,
            timeout=JWKS_TIMEOUT_S,
            headers={"User-Agent": "countdown-server", "Accept": "application/json"},
        )
        # When a fetch may next be tried, by the monotonic clock: None unless the last one failed.
        self._retry_at: float | None = None

    def public_key(self, key_id: str, algorithm: str) -> RSAPublicKey | EllipticCurvePublicKey:
        """Return the key with that ID, which must be of the kind `algorithm` (one of ALGORITHMS) signs with.

        Raises OAuthError if the issuer has no such key, and OAuthUnavailableError if its keys can't be fetched.
        """
        try:
            key = self.get_signing_key(key_id).key
        except jwt.PyJWTError:
            msg = "OAuth token refused: the issuer has no such key"
            raise OAuthError(msg) from None
        if not isinstance(key, _KEY_TYPES[algorithm]):
            # Whatever algorithm the key itself names: an RSA key checks RS256 and PS256 alike.
            msg = "OAuth token refused: its algorithm isn't its key's"
            raise OAuthError(msg)
        return key

    def fetch_data(self) -> dict[str, Any]:
        """Fetch the keys, as PyJWKClient does, unless a fetch has just failed. Raises OAuthUnavailableError.

        Only ever called under PyJWKClient's lock (get_signing_key), which is what keeps `_retry_at` to one thread.
        """
        if self._retry_at is not None and time.monotonic() < self._retry_at:
            msg = "OAuth keys: not fetched again so soon after failing"
            raise OAuthUnavailableError(msg)
        try:
            data = super().fetch_data()
        except (jwt.PyJWTError, OSError, ValueError) as error:
            # No answer, a status other than 200, or an answer that isn't a set of keys. The type only: the text can
            # quote the answer.
            self._retry_at = time.monotonic() + JWKS_RETRY_S
            logger.warning("Couldn't fetch the OAuth issuer's keys: %s", type(error).__name__)
            msg = f"OAuth keys: couldn't be fetched ({type(error).__name__})"
            raise OAuthUnavailableError(msg) from None
        self._retry_at = None
        return data


def _keys(url: str) -> _Keys:
    """Return the app's keys for a JWKS address: one _Keys for each, made once and shared by every thread."""
    with _keys_lock:
        kept: dict[str, _Keys] = current_app.extensions.setdefault(_EXTENSION, {})
        if url not in kept:
            try:
                kept[url] = _Keys(url)
            except jwt.PyJWKClientError:
                msg = "OAuth isn't set up: OAUTH_JWKS_URL isn't an http(s) address"
                raise OAuthNotConfiguredError(msg) from None
        return kept[url]


class OAuthTokenFetcher:
    """Gets the pod an access token from Pocket ID with its ServiceAccount token: get_token() and invalidate().

    The token is kept until RENEW_EARLY_S before it expires, under a lock, so threads that share a fetcher make one
    request between them. It needs no app: the bikes map provider has none.
    """

    def __init__(
        self,
        token_url: str,
        client_id: str,
        audience: str = "",
        sa_token_path: str = DEFAULT_SA_TOKEN_PATH,
        *,
        session: requests.Session | None = None,
    ) -> None:
        """Make the fetcher. Nothing is read or sent until get_token().

        `token_url` is Pocket ID's token endpoint and `client_id` the pod's client there. `audience` is the API the
        token is for (the request's `resource`); without one Pocket ID makes the token out to the client itself.
        `sa_token_path` is the file the cluster keeps the pod's ServiceAccount token in.
        """
        self._token_url = token_url
        self._client_id = client_id
        self._audience = audience
        self._sa_token_path = Path(sa_token_path)
        self._session = session or requests.Session()
        # Held for a whole request to Pocket ID, so the session is only ever used by one thread at a time.
        self._lock = threading.Lock()
        self._access_token: str | None = None
        # When to fetch the next one, by the monotonic clock: RENEW_EARLY_S before the kept one expires.
        self._renew_at = 0.0

    def get_token(self) -> str:
        """Return an access token: the kept one, or a new one from Pocket ID once that is about to expire.

        Raises OAuthError if Pocket ID gives none, and OAuthNotConfiguredError without a token endpoint or a client to
        ask with. A failure isn't remembered: the next call asks again.
        """
        if not (self._token_url and self._client_id):
            msg = "OAuth isn't set up: no token endpoint or no client to ask with"
            raise OAuthNotConfiguredError(msg)
        with self._lock:
            if self._access_token is not None and time.monotonic() < self._renew_at:
                return self._access_token
            # Read before asking, so the token is never thought to last longer than it does.
            asked_at = time.monotonic()
            access_token, expires_in = self._exchange()
            self._access_token = access_token
            self._renew_at = asked_at + expires_in - RENEW_EARLY_S
            return access_token

    def invalidate(self) -> None:
        """Forget the kept access token, so the next get_token() asks Pocket ID. For when the token is refused."""
        with self._lock:
            self._access_token = None

    def _exchange(self) -> tuple[str, float]:
        """Ask Pocket ID for an access token; return it and the seconds it lasts (0 if the answer doesn't say)."""
        form = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_assertion_type": CLIENT_ASSERTION_TYPE,
            "client_assertion": self._read_sa_token(),
        }
        if self._audience:
            form["resource"] = self._audience
        try:
            response = self._session.post(
                self._token_url,
                data=form,
                headers={"Accept": "application/json"},
                timeout=TOKEN_TIMEOUT_S,
                # The ServiceAccount token would go with it; the token endpoint never redirects.
                allow_redirects=False,
            )
        except requests.RequestException as error:
            # The type only, as the text of a request error can quote the URL.
            msg = f"OAuth token: the request failed ({type(error).__name__})"
            raise OAuthError(msg) from None
        if response.status_code != HTTPStatus.OK:
            msg = f"OAuth token: Pocket ID answered {response.status_code}"
            raise OAuthError(msg)
        try:
            body = response.json()
        except ValueError:
            body = None
        answer = body if isinstance(body, dict) else {}
        access_token = answer.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            msg = "OAuth token: Pocket ID answered 200 without an access token"
            raise OAuthError(msg)
        expires_in = answer.get("expires_in")
        # One that doesn't say how long it lasts is used for this call and not kept.
        lasts = isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool)
        return access_token, expires_in if lasts else 0

    def _read_sa_token(self) -> str:
        """Read the ServiceAccount token as it is now: the kubelet replaces the file before the token in it expires."""
        try:
            sa_token = self._sa_token_path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as error:
            msg = f"OAuth token: couldn't read the ServiceAccount token ({type(error).__name__})"
            raise OAuthError(msg) from None
        if not sa_token:
            msg = "OAuth token: the ServiceAccount token is empty"
            raise OAuthError(msg)
        return sa_token
