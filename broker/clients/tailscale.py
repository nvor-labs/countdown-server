"""Talks to Tailscale's API: the auth key a touchscreen joins the admin's tailnet with, and removing its node.

The key is made for routes/devices.py; a node goes once its touchscreen is set up again (services/replacement.py).

Endpoints, checked against Tailscale's OAuth clients page (kb/1215) and its OpenAPI schema:
- POST https://api.tailscale.com/api/v2/oauth/token, a form with client_id and client_secret
  -> 200 {"access_token", "token_type": "Bearer", "expires_in": 3600, "scope"}. The token lasts an hour; one is asked
  for per key, since a key is made a few times a year.
- POST https://api.tailscale.com/api/v2/tailnet/-/keys (`-` is the tailnet the token belongs to), as Bearer, with
  {"capabilities": {"devices": {"create": {"reusable", "ephemeral", "preauthorized", "tags"}}}, "expirySeconds",
  "description"} -> 200 {"id", "key", ...}. The key is only ever in this answer. A description is at most 50 letters,
  digits, hyphens and spaces.
- DELETE https://api.tailscale.com/api/v2/tailnet/-/keys/<id>, as Bearer -> 200. Revoking a key leaves a device that
  joined with it on the tailnet (kb/1085), and Tailscale itself revokes a single-use key once it is used, so a key
  that is already gone is no error here.
- GET and DELETE https://api.tailscale.com/api/v2/device/<node id>, as Bearer -> 200: a node, with its "tags", and its
  removal. One that is already gone is no error here either.

The OAuth client needs the scopes `auth_keys` and `devices:core` and owns the tag: a key made by an OAuth client must
carry tags, and only ones the client has. A tagged device's own key doesn't expire, so the touchscreen stays on the
tailnet. A key that is not `preauthorized` leaves its device waiting for the admin's approval where the tailnet asks for
one (device approval), which is the gate: until then it sends and receives nothing there.

The client secret, the access token and the key are secrets: the first two are only ever sent to Tailscale, the key
only to the touchscreen it was made for, and none is logged or put in an error message.
"""

import re
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests

if TYPE_CHECKING:
    from collections.abc import Mapping

API = "https://api.tailscale.com/api/v2"
TIMEOUT = (3.05, 10)  # connect, read: a touchscreen's service waits on these
# How long a key can be used for. The touchscreen uses it at once, so this is short.
KEY_TTL_SECONDS = 600
# Tailscale's own limit on a key's description, and what it may not hold.
MAX_DESCRIPTION = 50
NOT_IN_A_DESCRIPTION = re.compile(r"[^0-9A-Za-z -]")


class TailscaleError(Exception):
    """Tailscale couldn't be reached, or answered something unexpected. The text is safe to log."""


class TailscaleNotConfiguredError(TailscaleError):
    """TAILSCALE_OAUTH_CLIENT_ID, TAILSCALE_OAUTH_CLIENT_SECRET or TAILSCALE_KIOSK_TAG isn't set."""


class TailscaleNotAKioskError(TailscaleError):
    """The node isn't tagged as a touchscreen, so it isn't one to remove."""


@dataclass(frozen=True)
class IssuedKey:
    """A key Tailscale made: its id, which is no secret and revokes it, and the key itself, which is one."""

    id: str
    key: str

    def __repr__(self) -> str:
        """Leave the key out, so it can't be logged by mistake."""
        return f"IssuedKey(id={self.id!r})"


def description_for(device_id: str) -> str:
    """Return the description of a device's key, which names it in Tailscale's list of keys."""
    return NOT_IN_A_DESCRIPTION.sub("-", f"kiosk {device_id}")[:MAX_DESCRIPTION]


class TailscaleClient:
    """The calls a key takes, and a node's removal."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        tag: str,
        *,
        preauthorized: bool = False,
        session: requests.Session | None = None,
    ) -> None:
        """Make keys with an OAuth client, for devices tagged `tag` that are approved beforehand or not."""
        if not (client_id and client_secret and tag):
            msg = "Tailscale isn't configured"
            raise TailscaleNotConfiguredError(msg)
        self._client_id = client_id
        self._client_secret = client_secret
        self._tag = tag
        self._preauthorized = preauthorized
        self._session = session or requests.Session()
        self._token: str | None = None

    def create_key(self, device_id: str) -> IssuedKey:
        """Make a key that works once, for KEY_TTL_SECONDS."""
        body = {
            "capabilities": {
                "devices": {
                    "create": {
                        "reusable": False,
                        "ephemeral": False,
                        "preauthorized": self._preauthorized,
                        "tags": [self._tag],
                    }
                }
            },
            "expirySeconds": KEY_TTL_SECONDS,
            "description": description_for(device_id),
        }
        made = self._json("create key", self._request("POST", "/tailnet/-/keys", json=body, token=self._access_token()))
        return IssuedKey(id=self._field("create key", made, "id"), key=self._field("create key", made, "key"))

    def revoke_key(self, key_id: str) -> None:
        """Revoke a key by its id, so it can't be used any more. One Tailscale no longer has is as good as revoked."""
        path = f"/tailnet/-/keys/{quote(key_id, safe='')}"
        response = self._request("DELETE", path, token=self._access_token())
        if response.status_code not in (HTTPStatus.OK, HTTPStatus.NOT_FOUND):
            msg = f"Tailscale revoke key: HTTP {response.status_code}"
            raise TailscaleError(msg)

    def remove_node(self, node_id: str) -> None:
        """Take a node off the tailnet, if it has the touchscreens' tag; TailscaleNotAKioskError if it hasn't.

        The id is the touchscreen's own word, so the tag is what keeps the admin's other machines out of its reach.
        """
        path = f"/device/{quote(node_id, safe='')}"
        found = self._request("GET", path, token=self._access_token())
        if found.status_code == HTTPStatus.NOT_FOUND:
            return
        if self._tag not in (self._json("get node", found).get("tags") or []):
            msg = f"Tailscale remove node: it isn't tagged {self._tag}"
            raise TailscaleNotAKioskError(msg)
        removed = self._request("DELETE", path, token=self._access_token())
        if removed.status_code not in (HTTPStatus.OK, HTTPStatus.NO_CONTENT, HTTPStatus.NOT_FOUND):
            msg = f"Tailscale remove node: HTTP {removed.status_code}"
            raise TailscaleError(msg)

    def _access_token(self) -> str:
        """Return an access token, asked for once per client: it outlasts the request the client is made for."""
        if self._token is None:
            form = {"client_id": self._client_id, "client_secret": self._client_secret}
            answer = self._json("token", self._request("POST", "/oauth/token", data=form))
            self._token = self._field("token", answer, "access_token")
        return self._token

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: Mapping[str, str] | None = None,
        json: Mapping[str, Any] | None = None,
        token: str | None = None,
    ) -> requests.Response:
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            return self._session.request(
                method, API + path, data=data, json=json, headers=headers, timeout=TIMEOUT, allow_redirects=False
            )
        except requests.RequestException as error:
            # The type only: the text of a request error can quote the request, and nothing here needs more.
            msg = f"Tailscale {method} {path}: {type(error).__name__}"
            raise TailscaleError(msg) from None

    @staticmethod
    def _json(what: str, response: requests.Response) -> dict[str, Any]:
        """Return a 200's JSON object. An error names the status only: a body can quote a secret."""
        if response.status_code != HTTPStatus.OK:
            msg = f"Tailscale {what}: HTTP {response.status_code}"
            raise TailscaleError(msg)
        try:
            data = response.json()
        except ValueError:
            data = None
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _field(what: str, data: dict[str, Any], name: str) -> str:
        """Return the string `name` of an answer."""
        value = data.get(name)
        if not isinstance(value, str) or not value:
            msg = f"Tailscale {what}: no {name} in the answer"
            raise TailscaleError(msg)
        return value
