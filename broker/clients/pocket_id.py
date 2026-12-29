"""Pocket ID's admin API, as the broker calls it: a user's groups, and a screen's own OAuth client.

A user's groups are read for a caller with no login to read them from (a device): groups_of. A screen's client is what
it gets its tokens with (oauth.py). The broker makes it when the screen first asks for one after it is paired
(create_oauth_client, for POST /api/devices/oauth-client) and deletes it when the screen is removed
(delete_oauth_client).

Checked against Pocket ID's source (v3.5.0, backend/internal), and never run against a Pocket ID. Every call is under
/api/admin and takes one scope:
- GET /users/:id (users:read) -> 200 {id, ..., userGroups: [{id, name, friendlyName, ...}]} (dto.UserDto, its groups as
  dto.UserGroupMinimalDto); 404 for no such user. The groups' `name`s are the same names the login's `groups` claim (and
  so Tinyauth's Remote-Groups header) carries.
- GET /apis?pagination[page]=N&pagination[limit]=100 (apis:read) -> 200 {data: [{id, name, resource, ...}], pagination:
  {totalPages, ...}}. An API's `resource` is the audience of the tokens for it, kept without a slash at its end. 100 is
  the most a page has, and a page past the last is answered with the last, so `totalPages` is what ends the paging.
- POST /clients {id, name, isPublic: false} (clients:write) -> 201 with the client; 409 (client_id_already_exists) for
  an ID that is taken. The ID is the caller's to choose, 2 to 128 printable ASCII characters, and the name is at most 50
  characters. A Pocket ID set to make a secret for every new client makes one here, which only this answer has.
- GET /clients/:id/secrets (clients:read) -> 200 [{id, prefix, createdAt, expiresAt, isActive}], or null for none.
  Pocket ID keeps a secret's SHA-256 and its first characters, never the secret, so there is nothing to compare one to.
- DELETE /clients/:id/secrets/:secretId (clients:write) -> 204; 404 for a secret, or a client, that isn't there.
- POST /clients/:id/secrets {secret} (clients:write) -> 201. The secret is the caller's to choose, 16 or more printable
  ASCII characters, and doesn't expire. Without one, an empty one included, Pocket ID makes one up, so none is ever sent
  empty. A client has 20 at most, the expired among them.
- PUT /apis/:apiId/clients/:clientId {clientAccess: true, userDelegatedAccess: false, clientPermissionIds: [],
  userDelegatedPermissionIds: []} (apis:write) -> 200. It replaces what the client could do with the API, whatever that
  was. `clientAccess` is what lets the client ask for a token for the API as itself (client_credentials, with the API's
  resource as `resource`). 404 for an API or a client that isn't there; 400 for a public client.
- DELETE /clients/:id (clients:write) -> 204; 404 for a client that isn't there.
A refusal is a problem document (application/problem+json): 401 for a credential Pocket ID doesn't take, and 403 for one
without the call's scope. None of these calls on a screen's client needs admin-access:write, which Pocket ID asks for
only where a client that may use its own API is changed.

The broker calls as its own client in Pocket ID where it has one (OAUTH_TOKEN_URL and OAUTH_CLIENT_ID): with a token for
Pocket ID's API (OAUTH_POCKET_ID_AUDIENCE) as its bearer, which oauth.OAuthTokenFetcher gets with the pod's
ServiceAccount token. The token holds every scope the client was granted on that API, so none is asked for. A 401 is
tried once more with a new token. Without a client it calls with POCKET_ID_API_KEY, in the `X-API-Key` header. With
both, the key is what it falls back on when Pocket ID gives no token or refuses two (401), as every caller of this
migration falls back on what it had; never on a 403, which is a client without the scope, and should show. An API key
made for reading groups has users:read alone, so it makes no clients.

The key, the token and a screen's secret are secrets: they are only ever sent to Pocket ID, and none is logged or put
in an error message, nor is anything Pocket ID answers.
"""

import logging
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import requests
from flask import current_app

from broker.oauth import OAuthError, OAuthTokenFetcher

logger = logging.getLogger(__name__)

TIMEOUT = (3.05, 10)  # connect, read: a device's answer mustn't hang on Pocket ID
# How long groups_of() trusts what Pocket ID last said of a user's groups, and how soon it asks again after failing.
GROUPS_TTL_S = 10 * 60
GROUPS_RETRY_S = 60
# How many users groups_of() remembers, the least recently asked for forgotten first.
MAX_KNOWN_GROUPS = 1000
# A Pocket ID user id: a UUID (users.id), and the OIDC `sub` the login passes on.
USER_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# Where the admin API is, at Pocket ID's address.
ADMIN = "/api/admin"
# The ID of a client the broker makes: `screen-<device id>`. Pocket ID takes more than this, but an ID goes in an
# address as it is, so only what needs no escaping there is one.
CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,127}")
# Pocket ID's limits: the most characters in a client's name, and the fewest in a secret, all of them printable ASCII.
MAX_CLIENT_NAME = 50
MIN_SECRET = 16
# The most APIs Pocket ID lists at a time, and the most pages the API is looked for in.
APIS_PER_PAGE = 100
MAX_API_PAGES = 20
# What lets a client ask for a token for an API as itself and nothing more: no permission of the API's, and nothing on
# a person's behalf.
CLIENT_ACCESS = {
    "clientAccess": True,
    "userDelegatedAccess": False,
    "clientPermissionIds": [],
    "userDelegatedPermissionIds": [],
}


class PocketIdError(Exception):
    """Pocket ID couldn't be reached, or answered something unexpected. The text is safe to log."""


class PocketIdNotConfiguredError(PocketIdError):
    """POCKET_ID_URL isn't set, or there is nothing to call it with: neither a client of the broker's nor an API key."""


@dataclass(frozen=True)
class _Call:
    """One thing the broker asks of the admin API.

    `what` is what an error calls it, `scope` the scope Pocket ID wants for it, and `also` the statuses beside a 2xx
    that are an answer to it and no failure: that what it asks for is there already, or already gone.
    """

    method: str
    what: str
    scope: str
    also: tuple[int, ...] = ()


READ_USER = _Call("GET", "read user", "users:read", also=(HTTPStatus.NOT_FOUND,))
LIST_APIS = _Call("GET", "list APIs", "apis:read")
CREATE_CLIENT = _Call("POST", "create client", "clients:write", also=(HTTPStatus.CONFLICT,))
LIST_SECRETS = _Call("GET", "list client secrets", "clients:read")
DELETE_SECRET = _Call("DELETE", "delete client secret", "clients:write", also=(HTTPStatus.NOT_FOUND,))
ADD_SECRET = _Call("POST", "add client secret", "clients:write")
LET_USE_API = _Call("PUT", "let client use API", "apis:write")
DELETE_CLIENT = _Call("DELETE", "delete client", "clients:write", also=(HTTPStatus.NOT_FOUND,))


@dataclass
class _Kept:
    """What is kept for the app, which is to say for the process, under _kept_lock.

    `fetchers` has the fetcher of the broker's own token, by the settings it was made from: one, unless a test changes
    them. `api_ids` has the ID of each API that has been looked up, by Pocket ID's address and the API's resource.
    """

    fetchers: dict[tuple[str, str, str, str], OAuthTokenFetcher] = field(default_factory=dict)
    api_ids: dict[tuple[str, str], str] = field(default_factory=dict)


# Where an app keeps its _Kept, in its extensions.
_EXTENSION = "pocket_id"
_kept_lock = threading.Lock()


def _kept() -> _Kept:
    """Return what is kept for the app. Only ever called with _kept_lock held."""
    return current_app.extensions.setdefault(_EXTENSION, _Kept())


def _credentials() -> tuple[str, str, OAuthTokenFetcher | None]:
    """Return Pocket ID's address and what the broker calls it with: the API key, and the fetcher of its own token.

    The key is empty without one, and the fetcher None without a client of the broker's. Raises
    PocketIdNotConfiguredError with no address, or with neither.
    """
    config = current_app.config
    base_url, api_key = config["POCKET_ID_URL"], config["POCKET_ID_API_KEY"]
    fetcher = None
    if config["OAUTH_TOKEN_URL"] and config["OAUTH_CLIENT_ID"]:
        settings = (
            config["OAUTH_TOKEN_URL"],
            config["OAUTH_CLIENT_ID"],
            config["OAUTH_POCKET_ID_AUDIENCE"],
            config["OAUTH_SA_TOKEN_PATH"],
        )
        with _kept_lock:
            fetchers = _kept().fetchers
            if settings not in fetchers:
                fetchers[settings] = OAuthTokenFetcher(*settings)
            fetcher = fetchers[settings]
    if not base_url or not (api_key or fetcher):
        msg = "Pocket ID isn't configured"
        raise PocketIdNotConfiguredError(msg)
    return base_url, api_key, fetcher


def _send(call: _Call, path: str, body: dict[str, Any] | None, params: dict[str, str] | None) -> requests.Response:
    """Send a call to Pocket ID and return whatever it answers. Raises PocketIdError if it can't be asked.

    As the broker's own client where it has one, once more with a new token after a 401; else, or when Pocket ID gives
    no token or refuses both, with the API key.
    """
    base_url, api_key, fetcher = _credentials()

    def ask(headers: dict[str, str]) -> requests.Response:
        try:
            return requests.request(
                call.method,
                f"{base_url}{ADMIN}{path}",
                headers={**headers, "Accept": "application/json"},
                json=body,
                params=params,
                timeout=TIMEOUT,
                # The key or the token would go with it; the admin API never redirects.
                allow_redirects=False,
            )
        except requests.RequestException as error:
            # The type only, as the text of a request error can quote the URL.
            msg = f"Pocket ID {call.what}: {type(error).__name__}"
            raise PocketIdError(msg) from None

    if fetcher is None:
        return ask({"X-API-Key": api_key})
    try:
        response = ask({"Authorization": f"Bearer {fetcher.get_token()}"})
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            # Pocket ID no longer takes the kept token, as after it has changed its key: a 401 comes before anything
            # is done, so asking again does nothing twice.
            fetcher.invalidate()
            response = ask({"Authorization": f"Bearer {fetcher.get_token()}"})
    except OAuthError as error:
        refusal = str(error)
    else:
        if response.status_code != HTTPStatus.UNAUTHORIZED:
            return response
        refusal = "its token was refused twice"
    if not api_key:
        msg = f"Pocket ID {call.what}: the broker's own client can't ask ({refusal})"
        raise PocketIdError(msg)
    logger.warning("Pocket ID %s: asked with the API key, as the broker's own client can't (%s)", call.what, refusal)
    return ask({"X-API-Key": api_key})


def _ask(
    call: _Call, path: str, *, body: dict[str, Any] | None = None, params: dict[str, str] | None = None
) -> requests.Response:
    """Ask the admin API for one thing and return its answer: a 2xx, or one of the call's other answers.

    Raises PocketIdError for anything else, with the status and nothing of what the answer said.
    """
    response = _send(call, path, body, params)
    if not (HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES or response.status_code in call.also):
        msg = f"Pocket ID {call.what}: HTTP {response.status_code}"
        if response.status_code == HTTPStatus.FORBIDDEN:
            msg += f" (the call takes the scope {call.scope})"
        raise PocketIdError(msg)
    return response


def _decoded(response: requests.Response) -> Any:  # noqa: ANN401 -- whatever JSON the answer is
    try:
        return response.json()
    except ValueError:
        msg = "Pocket ID answered something that isn't JSON"
        raise PocketIdError(msg) from None


def _json(response: requests.Response) -> dict[str, Any]:
    data = _decoded(response)
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class _KnownGroups:
    """What groups_of() knows of a user: their groups as Pocket ID last said (None if it never has), and when to ask."""

    names: frozenset[str] | None
    ask_after: float


_known_groups: OrderedDict[str, _KnownGroups] = OrderedDict()
_known_groups_lock = threading.Lock()


def groups_of(user_id: str) -> frozenset[str]:
    """Return the names of the Pocket ID groups the user is in, for a caller with no login to read them from (a device).

    Asked of Pocket ID's admin API (GET /api/admin/users/:id) at most every GROUPS_TTL_S per user, in this process. When
    Pocket ID fails (or isn't configured), the last answer is kept and asked for again after GROUPS_RETRY_S; with no
    answer yet the user is in no groups, so whatever a group opens stays shut until Pocket ID answers. Never raises.
    """
    now = time.monotonic()
    with _known_groups_lock:
        known = _known_groups.get(user_id)
        if known is not None:
            _known_groups.move_to_end(user_id)
    if known is not None and now < known.ask_after:
        return known.names or frozenset()
    try:
        names = _read_groups(user_id)
    except PocketIdError as error:
        logger.warning("Couldn't read a user's Pocket ID groups, keeping the last known: %s", error)
        last = known.names if known is not None else None
        _remember_groups(user_id, _KnownGroups(last, now + GROUPS_RETRY_S))
        return last or frozenset()
    _remember_groups(user_id, _KnownGroups(names, now + GROUPS_TTL_S))
    return names


def _remember_groups(user_id: str, known: _KnownGroups) -> None:
    with _known_groups_lock:
        _known_groups[user_id] = known
        _known_groups.move_to_end(user_id)
        while len(_known_groups) > MAX_KNOWN_GROUPS:
            _known_groups.popitem(last=False)


def forget_groups() -> None:
    """Forget what groups_of() knows, so it asks Pocket ID again for everyone."""
    with _known_groups_lock:
        _known_groups.clear()


def _read_groups(user_id: str) -> frozenset[str]:
    """Return the names of the user's groups, as Pocket ID says now; raise PocketIdError if it can't say."""
    _credentials()
    if not USER_ID.fullmatch(user_id):
        # Pocket ID's ids are UUIDs, so anything else is no user of its: in no groups, and nothing goes in the URL.
        return frozenset()
    response = _ask(READ_USER, f"/users/{user_id}")
    if response.status_code == HTTPStatus.NOT_FOUND:
        # No such user (deleted since): in no groups, which is an answer, not a failure.
        return frozenset()
    groups = _json(response).get("userGroups")
    if not isinstance(groups, list):
        msg = "Pocket ID read user: no userGroups in the answer"
        raise PocketIdError(msg)
    return frozenset(
        name for group in groups if isinstance(group, dict) and isinstance(name := group.get("name"), str) and name
    )


def create_oauth_client(client_id: str, name: str, secret: str, audience: str) -> None:
    """Make the OAuth client `client_id` in Pocket ID, give it `secret` and let it use the API with `audience`.

    `name` is what Pocket ID lists the client as. Safe to repeat: a client that is there already is given the secret
    and the API all the same, so a call that died halfway is finished by the next one. Raises PocketIdError.

    When it returns, the client has that secret and no other, and may ask for a token for that API as itself. In order:
    1. The API is found, by its resource, before anything is made: without it there is nothing to make a client for.
       Pocket ID's setup makes the API (cluster's scripts/pocket-id-setup.sh), never the broker.
    2. The client is made, not public. One with that ID is taken to be the one an earlier call made.
    3. Every secret it has is dropped: one Pocket ID made by itself with the client, or whatever an earlier call or
       anyone else left. Pocket ID can't say whether one of them is `secret`, so none is kept.
    4. `secret` is added. Dropping comes first so that a call that stops between the two leaves a client with no
       secret, which opens nothing, and not one with a secret that isn't the screen's.
    5. The client is let use the API. Last, so that no client could ever get a token with a secret other than `secret`.
    A call that stops anywhere leaves what the next one starts from: each step is taken again, and none minds having
    been taken before.
    """
    _check_client_id(client_id)
    if len(secret) < MIN_SECRET or not all(" " <= character <= "~" for character in secret):
        # Before anything is made: Pocket ID would refuse it, or make a secret of its own up for an empty one.
        msg = f"Pocket ID create client: the secret isn't {MIN_SECRET} or more printable ASCII characters"
        raise PocketIdError(msg)
    api_id = _api_id(audience)
    made = _ask(
        CREATE_CLIENT, "/clients", body={"id": client_id, "name": _client_name(name, client_id), "isPublic": False}
    )
    dropped = _drop_secrets(client_id)
    _ask(ADD_SECRET, f"/clients/{client_id}/secrets", body={"secret": secret})
    try:
        _ask(LET_USE_API, f"/apis/{quote(api_id, safe='')}/clients/{client_id}", body=CLIENT_ACCESS)
    except PocketIdError:
        # In case it is the API that is gone, and made again since under another ID: the next call looks it up.
        _forget_api_id(audience)
        raise
    logger.info(
        "Pocket ID client %s: %s, %d earlier secret(s) dropped, its own set, and let use %s",
        client_id,
        "was there already" if made.status_code == HTTPStatus.CONFLICT else "made",
        dropped,
        audience,
    )


def delete_oauth_client(client_id: str) -> None:
    """Delete the OAuth client `client_id` from Pocket ID. One that is already gone is fine. Raises PocketIdError."""
    _check_client_id(client_id)
    deleted = _ask(DELETE_CLIENT, f"/clients/{client_id}")
    gone = deleted.status_code == HTTPStatus.NOT_FOUND
    logger.info("Pocket ID client %s: %s", client_id, "was gone already" if gone else "deleted")


def _check_client_id(client_id: str) -> None:
    """Raise PocketIdError for an ID that isn't one of the broker's clients', before it goes in an address."""
    if not CLIENT_ID.fullmatch(client_id):
        msg = "Pocket ID: not the ID of a client the broker makes"
        raise PocketIdError(msg)


def _client_name(name: str, client_id: str) -> str:
    """Return what Pocket ID is to list the client as: the name as it takes one, or the ID for none."""
    # Composed first, as Pocket ID does before it counts the characters.
    return unicodedata.normalize("NFC", name).strip()[:MAX_CLIENT_NAME].strip() or client_id[:MAX_CLIENT_NAME]


def _drop_secrets(client_id: str) -> int:
    """Delete every secret the client has, and return how many there were. One gone meanwhile is fine."""
    held = _decoded(_ask(LIST_SECRETS, f"/clients/{client_id}/secrets"))
    if held is None:
        # How Pocket ID writes a client with none.
        return 0
    if not isinstance(held, list):
        msg = "Pocket ID list client secrets: the answer isn't a list"
        raise PocketIdError(msg)
    for kept in held:
        secret_id = kept.get("id") if isinstance(kept, dict) else None
        if not isinstance(secret_id, str) or not secret_id:
            msg = "Pocket ID list client secrets: a secret with no ID"
            raise PocketIdError(msg)
        _ask(DELETE_SECRET, f"/clients/{client_id}/secrets/{quote(secret_id, safe='')}")
    return len(held)


def _api_id(audience: str) -> str:
    """Return the ID of the API whose resource is `audience`, looked up once for the process. Raises PocketIdError."""
    key = (current_app.config["POCKET_ID_URL"], audience)
    with _kept_lock:
        api_id = _kept().api_ids.get(key)
    if api_id is None:
        api_id = _find_api(audience)
        with _kept_lock:
            _kept().api_ids[key] = api_id
    return api_id


def _forget_api_id(audience: str) -> None:
    with _kept_lock:
        _kept().api_ids.pop((current_app.config["POCKET_ID_URL"], audience), None)


def _find_api(audience: str) -> str:
    """Return the ID of the API whose resource is `audience`, from Pocket ID's list of them. Raises PocketIdError."""
    if not audience:
        msg = "Pocket ID create client: no audience to find the API by"
        raise PocketIdError(msg)
    for page in range(1, MAX_API_PAGES + 1):
        params = {"pagination[page]": str(page), "pagination[limit]": str(APIS_PER_PAGE)}
        listed = _json(_ask(LIST_APIS, "/apis", params=params))
        # None is how Pocket ID writes a page of none.
        apis = listed.get("data") or []
        if not isinstance(apis, list):
            msg = "Pocket ID list APIs: no data in the answer"
            raise PocketIdError(msg)
        for api in apis:
            if isinstance(api, dict) and api.get("resource") == audience:
                api_id = api.get("id")
                if isinstance(api_id, str) and api_id:
                    return api_id
        pagination = listed.get("pagination")
        pages = pagination.get("totalPages") if isinstance(pagination, dict) else None
        if not isinstance(pages, int) or page >= pages:
            break
    # The audience is an address and no secret.
    msg = f"Pocket ID has no API whose resource is {audience}: its setup makes the API, not the broker"
    raise PocketIdError(msg)
