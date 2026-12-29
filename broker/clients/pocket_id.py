"""Reads a user's groups from Pocket ID's admin API, for a caller with no login to read them from (a device).

Checked against Pocket ID's source (v3.2.0, backend/internal): GET /api/admin/users/:id -> 200 {id, ..., userGroups:
[{id, name, friendlyName, ...}]} (dto.UserDto, its groups as dto.UserGroupMinimalDto); 404 for no such user. The groups'
`name`s are the same names the login's `groups` claim (and so Tinyauth's Remote-Groups header) carries.

The API key goes in the `X-API-Key` header and needs only the scope users:read. It is a server secret: it is only ever
sent to Pocket ID, and never logged or put in an error message.
"""

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import requests
from flask import current_app

logger = logging.getLogger(__name__)

TIMEOUT = (3.05, 10)  # connect, read: a device's answer mustn't hang on Pocket ID
# How long groups_of() trusts what Pocket ID last said of a user's groups, and how soon it asks again after failing.
GROUPS_TTL_S = 10 * 60
GROUPS_RETRY_S = 60
# How many users groups_of() remembers, the least recently asked for forgotten first.
MAX_KNOWN_GROUPS = 1000
# A Pocket ID user id: a UUID (users.id), and the OIDC `sub` the login passes on.
USER_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class PocketIdError(Exception):
    """Pocket ID couldn't be reached, or answered something unexpected. The text is safe to log."""


class PocketIdNotConfiguredError(PocketIdError):
    """POCKET_ID_URL or POCKET_ID_API_KEY isn't set."""


def _json(response: requests.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        msg = "Pocket ID answered something that isn't JSON"
        raise PocketIdError(msg) from None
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
    base_url = current_app.config["POCKET_ID_URL"]
    api_key = current_app.config["POCKET_ID_API_KEY"]
    if not (base_url and api_key):
        msg = "Pocket ID isn't configured"
        raise PocketIdNotConfiguredError(msg)
    if not USER_ID.fullmatch(user_id):
        # Pocket ID's ids are UUIDs, so anything else is no user of its: in no groups, and nothing goes in the URL.
        return frozenset()
    try:
        response = requests.get(
            f"{base_url}/api/admin/users/{user_id}",
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            timeout=TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        # The type only, as the text of a request error can quote the URL.
        msg = f"Pocket ID GET /api/admin/users/:id: {type(error).__name__}"
        raise PocketIdError(msg) from None
    if response.status_code == HTTPStatus.NOT_FOUND:
        # No such user (deleted since): in no groups, which is an answer, not a failure.
        return frozenset()
    if response.status_code != HTTPStatus.OK:
        msg = f"Pocket ID read user: HTTP {response.status_code}"
        raise PocketIdError(msg)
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
    """
    raise NotImplementedError


def delete_oauth_client(client_id: str) -> None:
    """Delete the OAuth client `client_id` from Pocket ID. One that is already gone is fine. Raises PocketIdError."""
    raise NotImplementedError
