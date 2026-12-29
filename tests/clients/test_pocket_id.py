"""Test the broker's calls to Pocket ID's admin API (broker/clients/pocket_id.py).

groups_of: a user's Pocket ID groups, read from the admin API, cached, and kept when it fails. create_oauth_client and
delete_oauth_client: a screen's own OAuth client, made so that a call that stopped anywhere is finished by the next.
And what the broker calls with: its own client's token, or the API key.

FakePocketId stands in for the admin API. It answers as Pocket ID's source (v3.5.0) says it does, which is all these
tests can hold the calls to: none of them has run against a Pocket ID.
"""

import contextlib
import hashlib
import itertools
import json
import logging
import re
import traceback
from dataclasses import dataclass
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
import responses

from broker.clients import pocket_id
from broker.clients.pocket_id import PocketIdError, PocketIdNotConfiguredError

USER_ID = "8c0b1f4e-6d1a-4a8e-9b3f-2f1c2d3e4f5a"
API_KEY = "pocket-id-api-key-secret"


def _user(*groups: str) -> Mock:
    """Pocket ID's answer to GET /api/admin/users/:id (dto.UserDto), in the groups named."""
    body = {
        "id": USER_ID,
        "username": "someone@example.com",
        "userGroups": [
            {"id": f"id-{name}", "name": name, "friendlyName": name.title(), "userCount": 1} for name in groups
        ],
    }
    return Mock(status_code=200, json=Mock(return_value=body))


@pytest.fixture
def configured(app):
    app.config.update(POCKET_ID_URL="https://id.example.com", POCKET_ID_API_KEY=API_KEY)
    with app.app_context():
        yield


@pytest.fixture
def clock(monkeypatch):
    """Return the clock groups_of reads, which a test moves on."""
    now = [1000.0]
    monkeypatch.setattr(pocket_id.time, "monotonic", lambda: now[0])
    return now


def test_the_groups_are_the_names_pocket_id_gives(configured):
    with patch("broker.clients.pocket_id.requests.request", return_value=_user("countdown", "podcasts")) as get:
        assert pocket_id.groups_of(USER_ID) == {"countdown", "podcasts"}

    assert get.call_args.args == ("GET", f"https://id.example.com/api/admin/users/{USER_ID}")
    assert get.call_args.kwargs["headers"] == {"X-API-Key": API_KEY, "Accept": "application/json"}
    assert get.call_args.kwargs["timeout"] == pocket_id.TIMEOUT
    assert get.call_args.kwargs["allow_redirects"] is False


def test_a_user_in_no_groups_has_none(configured):
    with patch("broker.clients.pocket_id.requests.request", return_value=_user()):
        assert pocket_id.groups_of(USER_ID) == frozenset()


def test_a_user_pocket_id_doesnt_have_is_in_no_groups(configured):
    with patch("broker.clients.pocket_id.requests.request", return_value=Mock(status_code=404)):
        assert pocket_id.groups_of(USER_ID) == frozenset()


@pytest.mark.parametrize("user_id", ["../user-groups", f"{USER_ID}/x", f"{USER_ID}?a=b", "", "user-1"])
def test_an_id_that_isnt_pocket_ids_is_in_no_groups_and_asks_no_one(configured, user_id):
    with patch("broker.clients.pocket_id.requests.request", return_value=_user("podcasts")) as get:
        assert pocket_id.groups_of(user_id) == frozenset()

    get.assert_not_called()


def test_the_answer_is_kept_for_ten_minutes(configured, clock):
    with patch("broker.clients.pocket_id.requests.request", return_value=_user("podcasts")) as get:
        pocket_id.groups_of(USER_ID)
        clock[0] += pocket_id.GROUPS_TTL_S - 1
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert get.call_count == 1

        get.return_value = _user()
        clock[0] += 1
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 2


def test_only_the_most_recently_asked_users_are_remembered(configured, monkeypatch):
    monkeypatch.setattr(pocket_id, "MAX_KNOWN_GROUPS", 2)
    first, second, third = (f"{n}e9a3c1d-2b4f-4c6e-8a1b-3d5f7a9c1e2b" for n in range(3))
    with patch("broker.clients.pocket_id.requests.request", return_value=_user("podcasts")) as get:
        for user_id in (first, second, first, third):
            pocket_id.groups_of(user_id)
        assert get.call_count == 3

        pocket_id.groups_of(first)
        assert get.call_count == 3
        pocket_id.groups_of(second)
        assert get.call_count == 4


def test_each_user_is_asked_for_on_their_own(configured):
    with patch("broker.clients.pocket_id.requests.request", side_effect=[_user("podcasts"), _user()]) as get:
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert pocket_id.groups_of("0e9a3c1d-2b4f-4c6e-8a1b-3d5f7a9c1e2b") == frozenset()

    assert get.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": requests.ConnectionError(f"https://id.example.com?key={API_KEY}")},
        {"return_value": Mock(status_code=500)},
        {"return_value": Mock(status_code=200, json=Mock(side_effect=ValueError))},
        {"return_value": Mock(status_code=200, json=Mock(return_value={"id": USER_ID}))},
    ],
)
def test_a_failure_keeps_the_last_answer_and_asks_again_a_minute_on(configured, clock, caplog, failure):
    with patch("broker.clients.pocket_id.requests.request", return_value=_user("podcasts")) as get:
        pocket_id.groups_of(USER_ID)
        clock[0] += pocket_id.GROUPS_TTL_S
        get.configure_mock(**failure)

        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert get.call_count == 2

        clock[0] += pocket_id.GROUPS_RETRY_S
        get.side_effect, get.return_value = None, _user()
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 3

    assert "keeping the last known" in caplog.text
    assert API_KEY not in caplog.text


def test_a_failure_with_no_answer_yet_is_no_groups_until_pocket_id_answers(configured, clock):
    with patch("broker.clients.pocket_id.requests.request", side_effect=requests.Timeout) as get:
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 1

        clock[0] += pocket_id.GROUPS_RETRY_S
        get.side_effect, get.return_value = None, _user("podcasts")
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}


def test_unconfigured_is_no_groups_and_asks_no_one(app):
    with app.app_context(), patch("broker.clients.pocket_id.requests.request") as get:
        assert pocket_id.groups_of(USER_ID) == frozenset()

    get.assert_not_called()


# --- a screen's own OAuth client --------------------------------------------------------------------------------------

BASE = "https://id.example.com"
TOKEN_URL = f"{BASE}/api/oidc/token"
OWN_API = f"{BASE}/api"
DEVICE_API = "https://api.countdown.example"
OWN_API_ID = "api-pocket-id"
DEVICE_API_ID = "api-devices"
BROKER = "countdown-server"
CLIENT = "screen-0a1b2c3d4e5f"
SECRET = "not-a-real-screen-secret"
SOMEONE_ELSES = "not-a-real-secret-of-someone-else"
POCKET_IDS_OWN = "not-a-real-secret-pocket-id-made"
SA_TOKEN = "not-a-real-serviceaccount-token"
ACCESS_TOKEN = "not-a-real-access-token"
# What every refusal of the stand-in says, which the broker is to repeat nowhere.
ANSWERED = "what-pocket-id-answered"
SCOPES = {"users:read", "apis:read", "apis:write", "clients:read", "clients:write"}
CLIENT_ACCESS = {
    "clientAccess": True,
    "userDelegatedAccess": False,
    "clientPermissionIds": [],
    "userDelegatedPermissionIds": [],
}
# How a call can fail: Pocket ID answers 500 and does nothing; it can't be reached; or it does what it was asked and
# the answer never arrives, which is how a broker that died before the next call leaves things.
FAILURES = ("refused", "unreachable", "lost")


def _hash(secret: str) -> str:
    """Return what Pocket ID keeps of a secret."""
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class Asked:
    """One request the stand-in got: what it asked, and what it came with."""

    method: str
    path: str
    query: dict[str, str]
    body: Any
    api_key: str | None
    authorization: str | None
    options: dict[str, Any]

    @property
    def call(self):
        return (self.method, self.path, self.body)


class FakePocketId:
    """Pocket ID's admin API, as far as the broker calls it, and its token endpoint."""

    def __init__(self):
        # Each API's resource, by its ID, in the order they are listed.
        self.apis = {OWN_API_ID: OWN_API, DEVICE_API_ID: DEVICE_API}
        # Each client by its ID: {"name", "isPublic", "secrets": {secret ID: its hash}}.
        self.clients: dict[str, dict[str, Any]] = {}
        # What each client may do with each API, by (API ID, client ID).
        self.grants: dict[tuple[str, str], dict[str, Any]] = {}
        self.groups: dict[str, list[str]] = {}
        # Whether it is set to make a secret for every new client.
        self.makes_secrets = False
        # Whether a client's secrets go once they have been listed, as when someone else drops them meanwhile.
        self.loses_secrets_once_listed = False
        # Whether it sends every request on to another address.
        self.redirects = False
        # Whether its list of APIs says there is always another page.
        self.endless = False
        # A status it refuses every request with, whatever the request.
        self.refuses_with: int | None = None
        # What it takes: the API key, and the access tokens it issued and hasn't dropped.
        self.api_key = API_KEY
        self.tokens: set[str] = set()
        self.issues_tokens = True
        # Whether it takes the tokens it issues from now on.
        self.takes_tokens = True
        self.issued: list[str] = []
        self.token_forms: list[dict[str, str]] = []
        # The scopes the caller holds, whichever way it calls.
        self.scopes = set(SCOPES)
        self.asked: list[Asked] = []
        self._failing: tuple[int, str] | None = None
        self._ids = itertools.count(1)

    # --- what a test sets up and reads ---

    def has_client(self, client_id=CLIENT, *, secrets=(), public=False, may_use=()):
        self.clients[client_id] = {
            "name": "An earlier one",
            "isPublic": public,
            "secrets": {f"secret-{next(self._ids)}": _hash(secret) for secret in secrets},
        }
        for api_id in may_use:
            self.grants[api_id, client_id] = {**CLIENT_ACCESS, "clientPermissionIds": ["permission-1"]}

    def fail(self, at: int, how: str):
        """Have the request `at` from now (0 is the next) fail, in one of FAILURES' ways."""
        self._failing = (len(self.asked) + at, how)

    def drop_tokens(self):
        """Take none of the tokens issued so far, as after Pocket ID has changed the key it signs them with."""
        self.tokens.clear()

    def secrets_of(self, client_id=CLIENT):
        return sorted(self.clients[client_id]["secrets"].values())

    def calls(self):
        return [asked.call for asked in self.asked]

    # --- the token endpoint ---

    def token(self, request):
        self.token_forms.append(dict(parse_qsl(request.body)))
        if not self.issues_tokens:
            return 400, {}, json.dumps({"error": "invalid_client", "error_description": ANSWERED})
        token = f"{ACCESS_TOKEN}-{len(self.issued) + 1}"
        self.issued.append(token)
        if self.takes_tokens:
            self.tokens.add(token)
        return 200, {}, json.dumps({"access_token": token, "token_type": "Bearer", "expires_in": 3600})

    # --- the admin API ---

    def admin(self, request):
        url = urlsplit(request.url)
        asked = Asked(
            method=request.method,
            path=url.path.removeprefix("/api/admin"),
            query=dict(parse_qsl(url.query)),
            body=json.loads(request.body) if request.body else None,
            api_key=request.headers.get("X-API-Key"),
            authorization=request.headers.get("Authorization"),
            options=request.req_kwargs,
        )
        how = self._failing[1] if self._failing and self._failing[0] == len(self.asked) else None
        self.asked.append(asked)
        # As requests words them: with the address, and here with something only Pocket ID would say.
        lost = f"{request.url} {ANSWERED}"
        if how == "unreachable":
            raise requests.ConnectionError(lost)
        if self.redirects:
            return 302, {"Location": f"{BASE}/api/admin/elsewhere"}, ""
        status, answer = self._refusal(500, "internal_error") if how == "refused" else self._answer(asked)
        if how == "lost":
            raise requests.ReadTimeout(lost)
        return status, {}, "" if answer is ... else json.dumps(answer)

    def _answer(self, asked):
        if self.refuses_with:
            return self._refusal(self.refuses_with, "refused")
        took = asked.api_key == self.api_key if asked.api_key else asked.authorization in self._bearers()
        if not took:
            return self._refusal(401, "not_signed_in")
        for method, pattern, scope, answer in self._ROUTES:
            found = re.fullmatch(pattern, asked.path)
            if method == asked.method and found:
                if scope not in self.scopes:
                    return self._refusal(403, "forbidden", required_scope=scope)
                return answer(self, asked, *found.groups())
        return self._refusal(404, "not_found")

    def _bearers(self):
        return {f"Bearer {token}" for token in self.tokens}

    def _refusal(self, status, code, **details):
        return status, {"status": status, "code": code, "detail": ANSWERED, "details": details}

    def _missing(self, resource):
        return self._refusal(404, "not_found", resource=resource)

    def _invalid(self):
        return self._refusal(400, "validation_failed")

    def _read_user(self, _asked, user_id):
        if user_id not in self.groups:
            return self._missing("User")
        groups = [{"id": f"id-{name}", "name": name, "friendlyName": name.title()} for name in self.groups[user_id]]
        return 200, {"id": user_id, "username": "someone@example.com", "userGroups": groups}

    def _list_apis(self, asked):
        limit = min(int(asked.query.get("pagination[limit]", 0)) or 20, 100)
        pages = max(1, -(-len(self.apis) // limit))
        # A page past the last is the last.
        page = min(max(int(asked.query.get("pagination[page]", 1)), 1), pages)
        listed = list(self.apis.items())[(page - 1) * limit : page * limit]
        apis = [{"id": api_id, "name": f"API {api_id}", "resource": resource} for api_id, resource in listed]
        pagination = {"totalPages": pages, "totalItems": len(self.apis), "currentPage": page, "itemsPerPage": limit}
        if self.endless:
            pagination["totalPages"] = int(asked.query["pagination[page]"]) + 1
        return 200, {"data": apis or None, "pagination": pagination}

    def _create_client(self, asked):
        body = asked.body or {}
        client_id, name = body.get("id", ""), body.get("name", "")
        if not re.fullmatch(r"[\x21-\x7e]{2,128}", client_id) or not 0 < len(name) <= 50:
            return self._invalid()
        if client_id in self.clients:
            return self._refusal(409, "client_id_already_exists")
        client = self.clients[client_id] = {"name": name, "isPublic": body.get("isPublic", False), "secrets": {}}
        answer = {"id": client_id, "name": name, "isPublic": client["isPublic"]}
        if self.makes_secrets and not client["isPublic"]:
            secret_id = f"secret-{next(self._ids)}"
            client["secrets"][secret_id] = _hash(POCKET_IDS_OWN)
            answer["createdSecret"] = {"id": secret_id, "secret": POCKET_IDS_OWN}
        return 201, answer

    def _list_secrets(self, _asked, client_id):
        if client_id not in self.clients:
            return self._missing("Client")
        held = [{"id": secret_id, "prefix": "", "isActive": True} for secret_id in self.clients[client_id]["secrets"]]
        if self.loses_secrets_once_listed:
            self.clients[client_id]["secrets"].clear()
        # None is how it writes a client with none.
        return 200, held or None

    def _delete_secret(self, _asked, client_id, secret_id):
        if client_id not in self.clients:
            return self._missing("Client")
        if secret_id not in self.clients[client_id]["secrets"]:
            return self._missing("Client secret")
        del self.clients[client_id]["secrets"][secret_id]
        return 204, ...

    def _add_secret(self, asked, client_id):
        if client_id not in self.clients:
            return self._missing("Client")
        client = self.clients[client_id]
        # Without one, an empty one too, it makes one up.
        secret = (asked.body or {}).get("secret") or POCKET_IDS_OWN
        if client["isPublic"] or len(client["secrets"]) >= 20 or not re.fullmatch(r"[\x20-\x7e]{16,}", secret):
            return self._invalid()
        secret_id = f"secret-{next(self._ids)}"
        client["secrets"][secret_id] = _hash(secret)
        return 201, {"id": secret_id, "prefix": secret[:4], "secret": secret}

    def _let_use_api(self, asked, api_id, client_id):
        if api_id not in self.apis:
            return self._missing("API")
        if client_id not in self.clients:
            return self._missing("Client")
        if self.clients[client_id]["isPublic"] and asked.body["clientAccess"]:
            return self._invalid()
        self.grants[api_id, client_id] = asked.body
        return 200, asked.body

    def _delete_client(self, _asked, client_id):
        if client_id not in self.clients:
            return self._missing("Client")
        del self.clients[client_id]
        self.grants = {key: grant for key, grant in self.grants.items() if key[1] != client_id}
        return 204, ...

    # Each route with the scope it takes, as Pocket ID registers them (oidc/module.go, api/module.go).
    _ROUTES = (
        ("GET", r"/users/([^/]+)", "users:read", _read_user),
        ("GET", r"/apis", "apis:read", _list_apis),
        ("POST", r"/clients", "clients:write", _create_client),
        ("GET", r"/clients/([^/]+)/secrets", "clients:read", _list_secrets),
        ("DELETE", r"/clients/([^/]+)/secrets/([^/]+)", "clients:write", _delete_secret),
        ("POST", r"/clients/([^/]+)/secrets", "clients:write", _add_secret),
        ("PUT", r"/apis/([^/]+)/clients/([^/]+)", "apis:write", _let_use_api),
        ("DELETE", r"/clients/([^/]+)", "clients:write", _delete_client),
    )


@contextlib.contextmanager
def _pocket_id(app, tmp_path, *, key: bool, client: bool):
    """Stand in for Pocket ID, with the broker set to call it with the API key, as its own client, or either."""
    fake = FakePocketId()
    sa_token = tmp_path / "pocket-id"
    sa_token.write_text(f"{SA_TOKEN}\n")
    app.config.update(
        POCKET_ID_URL=BASE,
        POCKET_ID_API_KEY=API_KEY if key else "",
        OAUTH_TOKEN_URL=TOKEN_URL if client else "",
        OAUTH_CLIENT_ID=BROKER if client else "",
        OAUTH_POCKET_ID_AUDIENCE=OWN_API,
        OAUTH_SA_TOKEN_PATH=str(sa_token),
    )
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        for method in ("GET", "POST", "PUT", "DELETE"):
            mock.add_callback(method, re.compile(re.escape(f"{BASE}/api/admin/")), callback=fake.admin)
        mock.add_callback("POST", TOKEN_URL, callback=fake.token)
        with app.app_context():
            yield fake


@pytest.fixture(params=["key", "client"])
def pocket(request, app, tmp_path):
    """Return the stand-in, for each way the broker calls: with the API key alone, and as its own client alone."""
    with _pocket_id(app, tmp_path, key=request.param == "key", client=request.param == "client") as fake:
        yield fake


@pytest.fixture
def with_key(app, tmp_path):
    with _pocket_id(app, tmp_path, key=True, client=False) as fake:
        yield fake


@pytest.fixture
def as_client(app, tmp_path):
    with _pocket_id(app, tmp_path, key=False, client=True) as fake:
        yield fake


@pytest.fixture
def with_both(app, tmp_path):
    with _pocket_id(app, tmp_path, key=True, client=True) as fake:
        yield fake


def _made(fake: FakePocketId, client_id: str = CLIENT, secret: str = SECRET) -> bool:
    """Return whether the client is as create_oauth_client leaves it: with that secret alone, and the device API."""
    client = fake.clients.get(client_id)
    return (
        client is not None
        and not client["isPublic"]
        and fake.secrets_of(client_id) == [_hash(secret)]
        and fake.grants.get((DEVICE_API_ID, client_id)) == CLIENT_ACCESS
    )


def _fails(call, *args) -> PocketIdError:
    """Check the call fails, with a failure that stands alone, and return it."""
    with pytest.raises(PocketIdError) as failure:
        call(*args)
    # What it stands for was dropped (`from None`), so a traceback of it shows nothing of the request or the answer.
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None or failure.value.__suppress_context__
    return failure.value


# --- making one ---


def test_a_new_client_is_made_given_its_secret_and_let_use_the_api(pocket):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert pocket.calls() == [
        ("GET", "/apis", None),
        ("POST", "/clients", {"id": CLIENT, "name": "Kitchen", "isPublic": False}),
        ("GET", f"/clients/{CLIENT}/secrets", None),
        ("POST", f"/clients/{CLIENT}/secrets", {"secret": SECRET}),
        ("PUT", f"/apis/{DEVICE_API_ID}/clients/{CLIENT}", CLIENT_ACCESS),
    ]
    assert pocket.asked[0].query == {"pagination[page]": "1", "pagination[limit]": "100"}
    assert not any(asked.query for asked in pocket.asked[1:])
    assert _made(pocket)
    assert pocket.clients[CLIENT]["name"] == "Kitchen"
    # It may use the one API, and not Pocket ID's own.
    assert pocket.grants.keys() == {(DEVICE_API_ID, CLIENT)}


def test_no_call_waits_longer_than_the_timeout(pocket):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)

    assert len(pocket.asked) == 6
    assert {asked.options["timeout"] for asked in pocket.asked} == {pocket_id.TIMEOUT}


def test_a_redirect_isnt_followed(pocket):
    """What the broker calls with would go where it leads."""
    pocket.redirects = True

    assert str(_fails(pocket_id.delete_oauth_client, CLIENT)) == "Pocket ID delete client: HTTP 302"

    assert pocket.calls() == [("DELETE", f"/clients/{CLIENT}", None)]


def test_a_secret_pocket_id_made_with_the_client_is_dropped(pocket):
    pocket.makes_secrets = True

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert pocket.calls()[2:4] == [
        ("GET", f"/clients/{CLIENT}/secrets", None),
        ("DELETE", f"/clients/{CLIENT}/secrets/secret-1", None),
    ]
    assert _made(pocket)


def test_making_it_twice_is_the_same_as_making_it_once(pocket):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    first = len(pocket.asked)

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    # The client is there (409), and so is its secret, which can't be told from any other: dropped, and set again.
    assert pocket.calls()[first:] == [
        ("POST", "/clients", {"id": CLIENT, "name": "Kitchen", "isPublic": False}),
        ("GET", f"/clients/{CLIENT}/secrets", None),
        ("DELETE", f"/clients/{CLIENT}/secrets/secret-1", None),
        ("POST", f"/clients/{CLIENT}/secrets", {"secret": SECRET}),
        ("PUT", f"/apis/{DEVICE_API_ID}/clients/{CLIENT}", CLIENT_ACCESS),
    ]
    assert _made(pocket)
    assert pocket.clients.keys() == {CLIENT}


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("step", range(6))
def test_a_call_that_stopped_at_any_step_is_finished_by_the_next(pocket, step, how):
    """Six steps, with a secret of Pocket ID's own to drop: find the API, make, list, drop, set, let use."""
    pocket.makes_secrets = True
    pocket.fail(at=step, how=how)

    _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert len(pocket.asked) == step + 1
    # Whatever it left, no token for the device API can be had with a secret that isn't the screen's.
    if (DEVICE_API_ID, CLIENT) in pocket.grants:
        assert pocket.secrets_of() == [_hash(SECRET)]

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert _made(pocket)
    assert pocket.clients.keys() == {CLIENT}


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("step", range(5))
def test_a_second_call_that_stopped_at_any_step_is_finished_by_the_next_too(pocket, step, how):
    """Five steps for a client that is there, the API's ID being known: make (409), list, drop, set, let use."""
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket.fail(at=step, how=how)

    _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert pocket.secrets_of() in ([], [_hash(SECRET)])

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert _made(pocket)


def test_a_client_that_is_there_with_other_secrets_ends_with_the_screens_alone(pocket):
    pocket.has_client(secrets=[SOMEONE_ELSES, POCKET_IDS_OWN], may_use=[DEVICE_API_ID])

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert [call[:2] for call in pocket.calls()[1:]] == [
        ("POST", "/clients"),
        ("GET", f"/clients/{CLIENT}/secrets"),
        ("DELETE", f"/clients/{CLIENT}/secrets/secret-1"),
        ("DELETE", f"/clients/{CLIENT}/secrets/secret-2"),
        ("POST", f"/clients/{CLIENT}/secrets"),
        ("PUT", f"/apis/{DEVICE_API_ID}/clients/{CLIENT}"),
    ]
    # And with what it may do with the API as the broker gives it, whatever it could before.
    assert _made(pocket)


def test_a_client_with_as_many_secrets_as_pocket_id_keeps_still_gets_the_screens(pocket):
    """Which is why they are dropped before the screen's is set: a twenty-first is refused."""
    pocket.has_client(secrets=[f"{SOMEONE_ELSES}-{number}" for number in range(20)])

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert _made(pocket)


def test_a_secret_someone_else_dropped_meanwhile_is_fine(pocket):
    pocket.has_client(secrets=[SOMEONE_ELSES])
    pocket.loses_secrets_once_listed = True

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert ("DELETE", f"/clients/{CLIENT}/secrets/secret-1", None) in pocket.calls()
    assert _made(pocket)


def test_a_public_client_with_that_id_gets_no_secret(pocket):
    """Nothing the broker made: it is left as it is, and the screen gets no client."""
    pocket.has_client(public=True)

    assert str(_fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)) == (
        "Pocket ID add client secret: HTTP 400"
    )

    assert pocket.clients[CLIENT]["isPublic"]
    assert not pocket.grants


@pytest.mark.parametrize(
    ("name", "listed_as"),
    [
        ("Kitchen", "Kitchen"),
        ("  Kitchen \n", "Kitchen"),
        ("K" * 51, "K" * 50),
        (f"{'K' * 49} screen", "K" * 49),
        # Composed first, as Pocket ID does before it counts: fifty letters, each with its accent apart.
        ("e\u0301" * 50, "\u00e9" * 50),
        ("", CLIENT),
        ("   ", CLIENT),
    ],
)
def test_the_client_is_listed_by_a_name_pocket_id_takes(with_key, name, listed_as):
    pocket_id.create_oauth_client(CLIENT, name, SECRET, DEVICE_API)

    assert with_key.clients[CLIENT]["name"] == listed_as
    assert _made(with_key)


@pytest.mark.parametrize("secret", ["", "fifteen-letters", f"{SECRET}\n", f"{SECRET}\u00e9", "\u00e9" * 16, " " * 15])
def test_a_secret_pocket_id_wouldnt_take_makes_nothing(pocket, caplog, secret):
    """An empty one would have Pocket ID make one up, which no screen has."""
    caplog.set_level(logging.DEBUG)

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", secret, DEVICE_API)

    assert str(failure) == "Pocket ID create client: the secret isn't 16 or more printable ASCII characters"
    assert pocket.asked == []
    assert pocket.token_forms == []
    assert not secret.strip() or secret not in caplog.text


@pytest.mark.parametrize("secret", ["sixteen-letters!", " " * 16, "".join(chr(code) for code in range(0x20, 0x7F))])
def test_a_secret_of_sixteen_printable_ascii_characters_or_more_is_taken(with_key, secret):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", secret, DEVICE_API)

    assert _made(with_key, secret=secret)


# Some of them IDs Pocket ID would take, but each with something that would have to be escaped in an address, or more.
NOT_THE_BROKERS = ["", "s", "../users", "screen/1", "screen 1", "screen?1", "screen#1", "screen%2F1", "~screen"]
NOT_THE_BROKERS += ["-screen", "screen-1\n", "scr\u00e9en", "s" * 129]


@pytest.mark.parametrize("client_id", NOT_THE_BROKERS)
@pytest.mark.parametrize("call", ["create", "delete"])
def test_an_id_that_isnt_one_of_the_brokers_goes_in_no_address(pocket, call, client_id):
    if call == "create":
        failure = _fails(pocket_id.create_oauth_client, client_id, "Kitchen", SECRET, DEVICE_API)
    else:
        failure = _fails(pocket_id.delete_oauth_client, client_id)

    assert str(failure) == "Pocket ID: not the ID of a client the broker makes"
    assert pocket.asked == []


@pytest.mark.parametrize("client_id", ["sc", "screen-0a1b2c3d4e5f", "Screen_1.a", "s" * 128])
def test_an_id_of_letters_digits_and_a_few_marks_is_one_of_the_brokers(with_key, client_id):
    pocket_id.create_oauth_client(client_id, "Kitchen", SECRET, DEVICE_API)
    assert _made(with_key, client_id)

    pocket_id.delete_oauth_client(client_id)
    assert not with_key.clients


# --- the API it is let use ---


def test_without_the_api_nothing_is_made_and_the_failure_says_so(pocket):
    """Pocket ID's setup makes the API, not the broker."""
    del pocket.apis[DEVICE_API_ID]

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert str(failure) == (
        f"Pocket ID has no API whose resource is {DEVICE_API}: its setup makes the API, not the broker"
    )
    assert pocket.calls() == [("GET", "/apis", None)]
    assert not pocket.clients


@pytest.mark.parametrize(
    "resource",
    [f"{DEVICE_API}/", f"{DEVICE_API}/v1", DEVICE_API.upper(), DEVICE_API.removeprefix("https://"), OWN_API],
)
def test_the_api_is_the_one_whose_resource_is_the_audience_to_the_letter(with_key, resource):
    """The audience is what the screens' tokens are checked for, so an API that only looks like it isn't it."""
    with_key.apis = {OWN_API_ID: OWN_API, "api-other": resource}

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert "has no API whose resource is" in str(failure)
    assert not with_key.clients


def test_with_no_audience_no_api_is_looked_for(pocket):
    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, "")

    assert str(failure) == "Pocket ID create client: no audience to find the API by"
    assert pocket.asked == []


def test_the_api_is_looked_for_on_every_page(pocket):
    """A hundred at a time, which is the most Pocket ID lists."""
    others = {f"api-{number}": f"https://other-{number}.example" for number in range(250)}
    pocket.apis = {OWN_API_ID: OWN_API, **others, DEVICE_API_ID: DEVICE_API}

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    pages = [asked.query for asked in pocket.asked if asked.path == "/apis"]
    assert pages == [{"pagination[page]": str(page), "pagination[limit]": "100"} for page in (1, 2, 3)]
    assert _made(pocket)


def test_the_paging_ends_at_the_last_page_when_the_api_isnt_there(pocket):
    """Pocket ID answers a page past the last with the last, so only its count of them says when to stop."""
    pocket.apis = {f"api-{number}": f"https://other-{number}.example" for number in range(150)}

    _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert [asked.query["pagination[page]"] for asked in pocket.asked] == ["1", "2"]


def test_a_list_that_never_ends_is_given_up_on(with_key):
    with_key.apis = {OWN_API_ID: OWN_API}
    with_key.endless = True

    _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert len(with_key.asked) == pocket_id.MAX_API_PAGES


def test_a_pocket_id_with_no_apis_at_all_has_not_this_one_either(with_key):
    with_key.apis = {}

    assert "has no API whose resource is" in str(
        _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)
    )


def test_the_apis_id_is_looked_up_once_for_the_process(pocket):
    for device in ("0a1b2c3d4e5f", "5f4e3d2c1b0a"):
        pocket_id.create_oauth_client(f"screen-{device}", "Kitchen", SECRET, DEVICE_API)

    assert [asked.path for asked in pocket.asked].count("/apis") == 1
    assert _made(pocket, "screen-5f4e3d2c1b0a")


def test_an_api_that_isnt_there_is_looked_for_again_by_the_next_call(pocket):
    """So the broker needn't be restarted once Pocket ID's setup has run."""
    del pocket.apis[DEVICE_API_ID]
    _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    pocket.apis[DEVICE_API_ID] = DEVICE_API
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert _made(pocket)


def test_an_api_made_again_under_another_id_is_found_by_the_call_after_the_one_it_fails(pocket):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    del pocket.apis[DEVICE_API_ID]
    pocket.apis["api-devices-again"] = DEVICE_API
    other = "screen-5f4e3d2c1b0a"

    assert str(_fails(pocket_id.create_oauth_client, other, "Hall", SECRET, DEVICE_API)) == (
        "Pocket ID let client use API: HTTP 404"
    )
    pocket_id.create_oauth_client(other, "Hall", SECRET, DEVICE_API)

    assert pocket.grants["api-devices-again", other] == CLIENT_ACCESS
    assert pocket.secrets_of(other) == [_hash(SECRET)]


def test_each_pocket_id_has_its_own_apis(app, with_key):
    """The ID is kept for the Pocket ID it was looked up in."""
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    app.config["POCKET_ID_URL"] = "https://id.other.example"
    with responses.RequestsMock() as elsewhere:
        elsewhere.get("https://id.other.example/api/admin/apis", json={"data": None, "pagination": {"totalPages": 1}})
        _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)


@pytest.mark.parametrize(
    "answer",
    [
        {"body": "<html>"},
        {"json": []},
        {"json": {"data": "none", "pagination": {"totalPages": 1}}},
        {"json": {"data": [{"resource": DEVICE_API}, {"id": 7, "resource": DEVICE_API}, "api"]}},
        {"json": {"data": [{"id": "", "resource": DEVICE_API}], "pagination": {"totalPages": "many"}}},
    ],
)
def test_a_list_of_apis_that_isnt_one_is_a_failure(app, tmp_path, answer):
    with _pocket_id(app, tmp_path, key=True, client=False), responses.RequestsMock() as mock:
        mock.get(f"{BASE}/api/admin/apis", **answer)

        _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

        assert len(mock.calls) == 1


@pytest.mark.parametrize("answer", [{"body": "<html>"}, {"json": {"id": "secret-1"}}, {"json": [{}]}, {"json": ["a"]}])
def test_a_list_of_secrets_that_isnt_one_is_a_failure_and_no_secret_is_set(app, tmp_path, answer):
    with _pocket_id(app, tmp_path, key=True, client=False), responses.RequestsMock() as mock:
        mock.get(f"{BASE}/api/admin/apis", json={"data": [{"id": DEVICE_API_ID, "resource": DEVICE_API}]})
        mock.post(f"{BASE}/api/admin/clients", status=409)
        mock.get(f"{BASE}/api/admin/clients/{CLIENT}/secrets", **answer)

        _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

        assert len(mock.calls) == 3


# --- deleting one ---


def test_a_client_is_deleted(pocket):
    pocket.has_client(secrets=[SECRET], may_use=[DEVICE_API_ID])

    pocket_id.delete_oauth_client(CLIENT)

    assert pocket.calls() == [("DELETE", f"/clients/{CLIENT}", None)]
    assert not pocket.clients
    assert not pocket.grants


def test_deleting_a_client_that_is_gone_is_fine(pocket):
    pocket_id.delete_oauth_client(CLIENT)
    pocket_id.delete_oauth_client(CLIENT)

    assert pocket.calls() == [("DELETE", f"/clients/{CLIENT}", None)] * 2


@pytest.mark.parametrize(
    ("how", "failure"),
    [
        ("refused", "Pocket ID delete client: HTTP 500"),
        ("unreachable", "Pocket ID delete client: ConnectionError"),
        ("lost", "Pocket ID delete client: ReadTimeout"),
    ],
)
def test_a_delete_that_fails_says_so_and_the_next_finishes_it(pocket, how, failure):
    pocket.has_client(secrets=[SECRET])
    pocket.fail(at=0, how=how)

    assert str(_fails(pocket_id.delete_oauth_client, CLIENT)) == failure

    pocket_id.delete_oauth_client(CLIENT)
    assert not pocket.clients


# --- what the broker calls with ---


def test_with_a_key_alone_every_call_carries_it_and_no_token_is_asked_for(with_key):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)

    assert len(with_key.asked) == 6
    assert {(asked.api_key, asked.authorization) for asked in with_key.asked} == {(API_KEY, None)}
    assert with_key.token_forms == []


def test_as_its_own_client_every_call_carries_the_one_token_it_got_for_pocket_ids_api(as_client):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)

    assert len(as_client.asked) == 6
    assert {(asked.api_key, asked.authorization) for asked in as_client.asked} == {(None, f"Bearer {ACCESS_TOKEN}-1")}
    # Asked for with the pod's ServiceAccount token, for Pocket ID's own API, and with no scope: the token has every
    # scope the client was granted there.
    assert as_client.token_forms == [
        {
            "grant_type": "client_credentials",
            "client_id": BROKER,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": SA_TOKEN,
            "resource": OWN_API,
        }
    ]


def test_with_both_it_calls_as_its_own_client(with_both):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert {(asked.api_key, asked.authorization) for asked in with_both.asked} == {(None, f"Bearer {ACCESS_TOKEN}-1")}


def test_a_token_pocket_id_no_longer_takes_is_replaced_and_the_call_made_again(as_client):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    as_client.drop_tokens()

    pocket_id.delete_oauth_client(CLIENT)

    assert [(asked.call, asked.authorization) for asked in as_client.asked[-2:]] == [
        (("DELETE", f"/clients/{CLIENT}", None), f"Bearer {ACCESS_TOKEN}-1"),
        (("DELETE", f"/clients/{CLIENT}", None), f"Bearer {ACCESS_TOKEN}-2"),
    ]
    assert not as_client.clients
    # And the new one is kept for the calls after it.
    pocket_id.delete_oauth_client(CLIENT)
    assert as_client.asked[-1].authorization == f"Bearer {ACCESS_TOKEN}-2"
    assert len(as_client.issued) == 2


def test_a_call_with_a_body_is_made_again_whole_with_the_new_token(as_client):
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    as_client.drop_tokens()

    pocket_id.create_oauth_client("screen-5f4e3d2c1b0a", "Hall", SECRET, DEVICE_API)

    assert _made(as_client, "screen-5f4e3d2c1b0a")
    assert [asked.call for asked in as_client.asked[5:7]] == [
        ("POST", "/clients", {"id": "screen-5f4e3d2c1b0a", "name": "Hall", "isPublic": False})
    ] * 2


def test_two_tokens_refused_are_a_failure_and_a_third_isnt_tried(as_client, caplog):
    caplog.set_level(logging.DEBUG)
    as_client.takes_tokens = False

    failure = _fails(pocket_id.delete_oauth_client, CLIENT)

    assert str(failure) == "Pocket ID delete client: the broker's own client can't ask (its token was refused twice)"
    assert [asked.authorization for asked in as_client.asked] == [
        f"Bearer {ACCESS_TOKEN}-1",
        f"Bearer {ACCESS_TOKEN}-2",
    ]
    assert ACCESS_TOKEN not in caplog.text


def test_no_token_from_pocket_id_is_a_failure_and_nothing_is_asked_without_one(as_client):
    as_client.issues_tokens = False

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert str(failure) == (
        "Pocket ID list APIs: the broker's own client can't ask (OAuth token: Pocket ID answered 400)"
    )
    assert as_client.asked == []


@pytest.mark.parametrize("trouble", ["no token", "tokens refused"])
def test_with_both_the_key_is_what_it_falls_back_on_and_the_log_says_so(with_both, caplog, trouble):
    """As every caller of the migration falls back on what it had, until the key goes."""
    if trouble == "no token":
        with_both.issues_tokens = False
    else:
        with_both.takes_tokens = False
    with_both.has_client(secrets=[SECRET])

    pocket_id.delete_oauth_client(CLIENT)

    assert not with_both.clients
    assert with_both.asked[-1].api_key == API_KEY
    assert with_both.asked[-1].authorization is None
    assert "Pocket ID delete client: asked with the API key, as the broker's own client can't" in caplog.text
    assert API_KEY not in caplog.text
    assert ACCESS_TOKEN not in caplog.text


def test_a_token_without_the_scope_is_a_failure_that_names_it_and_the_key_isnt_tried(with_both):
    """A client that wasn't granted the scope is a mistake in Pocket ID's setup, which should show."""
    with_both.scopes -= {"clients:read"}

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)

    assert str(failure) == "Pocket ID list client secrets: HTTP 403 (the call takes the scope clients:read)"
    assert {asked.api_key for asked in with_both.asked} == {None}
    assert len(with_both.issued) == 1


def test_a_key_pocket_id_doesnt_take_is_a_failure(with_key):
    with_key.api_key = "another-key-altogether"

    assert str(_fails(pocket_id.delete_oauth_client, CLIENT)) == "Pocket ID delete client: HTTP 401"
    assert len(with_key.asked) == 1


def _calls():
    return [call for call in vars(pocket_id).values() if isinstance(call, pocket_id._Call)]


def test_the_calls_take_five_scopes_between_them():
    """What the broker's client in Pocket ID has to be granted on Pocket ID's own API, or its API key to hold."""
    assert {call.scope for call in _calls()} == SCOPES


@pytest.mark.parametrize("scope", sorted(SCOPES))
def test_without_any_one_of_its_scopes_a_call_fails_and_says_which(pocket, scope):
    pocket.groups[USER_ID] = ["podcasts"]
    pocket.scopes.discard(scope)
    failures = []

    for call in (
        lambda: pocket_id._read_groups(USER_ID),
        lambda: pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API),
        lambda: pocket_id.delete_oauth_client(CLIENT),
    ):
        try:
            call()
        except PocketIdError as failure:
            failures.append(str(failure))

    assert failures
    assert all(failure.endswith(f"HTTP 403 (the call takes the scope {scope})") for failure in failures)


def test_with_all_five_every_call_is_let_through(pocket):
    pocket.groups[USER_ID] = ["podcasts"]

    assert pocket_id._read_groups(USER_ID) == {"podcasts"}
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)

    assert not pocket.clients


@pytest.mark.parametrize(
    "settings",
    [
        {"POCKET_ID_URL": ""},
        {"POCKET_ID_API_KEY": "", "OAUTH_TOKEN_URL": ""},
        {"POCKET_ID_API_KEY": "", "OAUTH_CLIENT_ID": ""},
    ],
)
def test_with_no_address_or_nothing_to_call_with_nothing_is_asked(app, with_both, settings):
    app.config.update(settings)

    with pytest.raises(PocketIdNotConfiguredError):
        pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    with pytest.raises(PocketIdNotConfiguredError):
        pocket_id.delete_oauth_client(CLIENT)

    assert with_both.asked == []
    assert with_both.token_forms == []


def test_a_users_groups_are_read_as_the_brokers_own_client_where_it_has_one(as_client):
    as_client.groups[USER_ID] = ["countdown", "podcasts"]

    assert pocket_id.groups_of(USER_ID) == {"countdown", "podcasts"}

    [asked] = as_client.asked
    assert asked.call == ("GET", f"/users/{USER_ID}", None)
    assert (asked.api_key, asked.authorization) == (None, f"Bearer {ACCESS_TOKEN}-1")


def test_a_users_groups_are_still_read_with_the_key_while_the_brokers_client_cant_ask(with_both, caplog):
    """So turning the client on can't take anyone's groups away: the key reads them as it did."""
    with_both.issues_tokens = False
    with_both.groups[USER_ID] = ["podcasts"]

    assert pocket_id.groups_of(USER_ID) == {"podcasts"}

    assert with_both.asked[-1].api_key == API_KEY
    assert "Pocket ID read user: asked with the API key" in caplog.text


# --- what is said of it ---


def test_making_and_deleting_a_client_is_logged_by_its_id(with_key, caplog):
    caplog.set_level(logging.INFO)
    with_key.makes_secrets = True

    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)
    pocket_id.delete_oauth_client(CLIENT)

    done = "1 earlier secret(s) dropped, its own set, and let use"
    assert [record.getMessage() for record in caplog.records if record.name == "broker.clients.pocket_id"] == [
        f"Pocket ID client {CLIENT}: made, {done} {DEVICE_API}",
        f"Pocket ID client {CLIENT}: was there already, {done} {DEVICE_API}",
        f"Pocket ID client {CLIENT}: deleted",
        f"Pocket ID client {CLIENT}: was gone already",
    ]


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("step", range(6))
def test_no_secret_token_key_or_answer_is_logged_or_in_a_failure(pocket, caplog, step, how):
    caplog.set_level(logging.DEBUG)
    pocket.makes_secrets = True
    pocket.fail(at=step, how=how)

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.create_oauth_client(CLIENT, "Kitchen", SECRET, DEVICE_API)
    pocket_id.delete_oauth_client(CLIENT)

    said = f"{caplog.text} {failure} {failure!r} {''.join(traceback.format_exception(failure))}"
    for secret in (SECRET, POCKET_IDS_OWN, API_KEY, ACCESS_TOKEN, SA_TOKEN, ANSWERED, "id.example.com"):
        assert secret not in said


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500])
def test_what_pocket_id_says_in_a_refusal_goes_nowhere(pocket, caplog, status):
    caplog.set_level(logging.DEBUG)
    pocket.refuses_with = status

    failure = _fails(pocket_id.create_oauth_client, CLIENT, "Kitchen", SECRET, DEVICE_API)
    assert pocket_id.groups_of(USER_ID) == frozenset()
    pocket_id.forget_groups()

    assert ANSWERED not in f"{caplog.text} {failure} {''.join(traceback.format_exception(failure))}"
    assert f"HTTP {status}" in str(failure) or "refused twice" in str(failure)
