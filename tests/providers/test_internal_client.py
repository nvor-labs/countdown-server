"""The providers' client for the broker's internal API (broker/providers/internal_client.py).

First with INTERNAL_API_TOKEN alone; then with an OAuth token from Pocket ID (broker/oauth.py's OAuthTokenFetcher,
whose own tests are tests/test_oauth.py's), and what it falls back to the shared token after; last against the broker
itself, whose guard (broker/internal_auth.py) is what answers it.
"""

import logging
import traceback
from pathlib import Path
from urllib.parse import parse_qsl

import fakeredis
import pytest
import requests
import responses
from requests.adapters import BaseAdapter
from responses import matchers

from broker.oauth import DEFAULT_SA_TOKEN_PATH, OAuthTokenFetcher
from broker.providers import bikes_map, internal_client
from broker.providers.internal_client import InternalApiError, InternalClient
from broker.providers.loop import ProviderLoop
from tests import test_oauth

# test_oauth's stand-in for Pocket ID, which pytest finds by this name. Not imported by it: an import that only a
# test's argument uses looks unused, and shadowed by every such test.
pocket_id = test_oauth.pocket_id

BASE = "http://broker.test:5000"
TOKEN = "s3cret-internal-token"
# A path with an id in it, which no log line or error may show.
PATH = "/internal/providers/music/devices/device-1234abcd/spotify-token"
# Pocket ID's token endpoint, the provider's client there, the API its tokens are for, the ServiceAccount token it
# asks with, and the access tokens Pocket ID gives it, in order.
TOKEN_URL = "https://id.example.test/api/oidc/token"
CLIENT_ID = "countdown-provider-bikes-map"
INTERNAL_API = "https://internal.countdown.example"
SA_TOKEN = "not-a-real-serviceaccount-token"
FIRST, SECOND = "not-a-real-access-token-1", "not-a-real-access-token-2"
SECRETS = ("device-1234abcd", TOKEN, "refresh-me-not", BASE, SA_TOKEN, FIRST, SECOND, "id.example.test")
OAUTH_SETTINGS = ("OAUTH_TOKEN_URL", "OAUTH_CLIENT_ID", "OAUTH_AUDIENCE", "OAUTH_SA_TOKEN_PATH")
# The warnings that a call went with the shared token, by why: the broker refused the OAuth token, or there was none.
REFUSED = "Internal API: calling with INTERNAL_API_TOKEN, as the broker answered 401 to a new OAuth token"
NO_TOKEN = "Internal API: calling with INTERNAL_API_TOKEN, as Pocket ID gave no token"


@pytest.fixture(autouse=True)
def _no_oauth_settings(monkeypatch):
    """Start each test without the OAuth settings, whatever the environment it runs in has."""
    for name in OAUTH_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(sleeps):
    return InternalClient(BASE, TOKEN, sleep=sleeps.append)


def _bearer():
    return matchers.header_matcher({"Authorization": f"Bearer {TOKEN}"})


def _assert_nothing_secret(error: BaseException, caplog):
    text = "".join(traceback.format_exception(error)) + caplog.text
    assert not [secret for secret in SECRETS if secret in text]


@responses.activate
def test_get_json_sends_the_token_and_returns_the_object(client):
    responses.get(BASE + PATH, json={"access_token": "abc"}, match=[_bearer()])
    assert client.get_json(PATH) == {"access_token": "abc"}


@responses.activate
def test_the_timeouts_are_set(client):
    responses.get(BASE + PATH, json={})
    client.get_json(PATH)
    sent = responses.calls[0].request
    assert sent.req_kwargs["timeout"] == (3, 10)  # ty: ignore[missing-attribute] -- responses adds it


@responses.activate
@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_get_is_tried_again_on_a_gateway_error(client, sleeps, status):
    responses.get(BASE + PATH, status=status)
    responses.get(BASE + PATH, json={"positions": []})
    assert client.get_json(PATH) == {"positions": []}
    assert len(responses.calls) == 2
    assert len(sleeps) == 1


@responses.activate
def test_a_get_is_tried_again_when_the_broker_cannot_be_reached(client, sleeps):
    responses.get(BASE + PATH, body=requests.ConnectionError("refused"))
    responses.get(BASE + PATH, json={"targets": []})
    assert client.get_json(PATH) == {"targets": []}


@responses.activate
def test_a_get_gives_up_after_a_few_tries(client, sleeps, caplog):
    responses.get(BASE + PATH, status=503, json={"error": "refresh-me-not"})
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert raised.value.status == 503
    assert len(responses.calls) == internal_client.GET_ATTEMPTS
    assert len(sleeps) == internal_client.GET_ATTEMPTS - 1
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
@pytest.mark.parametrize("status", [400, 401, 404, 500])
def test_any_other_error_is_not_tried_again_and_keeps_its_status_and_code(client, status, caplog):
    responses.get(BASE + PATH, status=status, json={"error": "not_linked"})
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert len(responses.calls) == 1
    assert raised.value.status == status
    assert raised.value.error == "not_linked"
    assert "not_linked" not in str(raised.value)
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
def test_a_read_timeout_is_one_error(client, caplog):
    responses.get(BASE + PATH, body=requests.ReadTimeout(f"read timed out: {BASE}{PATH}"))
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    assert raised.value.status is None
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
@pytest.mark.parametrize("body", ["not json", "[1, 2]"])
def test_an_answer_that_is_not_a_json_object_is_an_error(client, body, caplog):
    responses.get(BASE + PATH, body=body, content_type="application/json")
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
def test_a_redirect_is_not_followed(client):
    """The token would go with it; the internal API never redirects."""
    responses.get(BASE + PATH, status=302, headers={"Location": "https://elsewhere.example/"})
    with pytest.raises(InternalApiError):
        client.get_json(PATH)
    assert len(responses.calls) == 1


def test_with_no_token_nothing_is_sent():
    with responses.RequestsMock() as mock, pytest.raises(InternalApiError):
        InternalClient(BASE, "").get_json(PATH)
    assert len(mock.calls) == 0


def test_from_env_reads_the_url_and_token(monkeypatch):
    monkeypatch.setenv("BROKER_INTERNAL_URL", "http://elsewhere:8000/")
    monkeypatch.setenv("INTERNAL_API_TOKEN", TOKEN)
    client = InternalClient.from_env()
    assert client.base_url == "http://elsewhere:8000"
    assert client._token == TOKEN


def test_from_env_needs_neither(monkeypatch):
    """A provider that doesn't call the internal API yet starts without them."""
    monkeypatch.delenv("BROKER_INTERNAL_URL", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    client = InternalClient.from_env()
    assert client.base_url == "http://countdown-server:5001"
    assert not client._token


def test_a_path_must_be_absolute(client):
    with pytest.raises(ValueError, match="absolute"):
        client.get_json("internal/providers")


@responses.activate
def test_a_retry_is_logged_without_the_path(client, caplog):
    responses.get(BASE + PATH, status=502)
    responses.get(BASE + PATH, json={})
    with caplog.at_level(logging.DEBUG, logger="broker.internal_client"):
        client.get_json(PATH)
    assert "502" in caplog.text
    assert not [secret for secret in SECRETS if secret in caplog.text]


class _Provider(ProviderLoop):
    label = "Test"

    def run_cycle(self) -> int:
        return 0

    def interval_s(self) -> float:
        return 60.0


def test_a_provider_makes_its_client_from_the_environment(monkeypatch):
    """Without INTERNAL_API_TOKEN too: the providers that don't call the internal API yet still start."""
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    provider = _Provider(fakeredis.FakeRedis())
    assert isinstance(provider.client, InternalClient)


def test_a_provider_can_be_given_its_client(client):
    assert _Provider(fakeredis.FakeRedis(), client=client).client is client


# --- with an OAuth token ----------------------------------------------------------------------------------------------


@pytest.fixture
def sa_token_file(tmp_path):
    """Return the file the cluster keeps the pod's ServiceAccount token in, with one in it."""
    path = tmp_path / "pocket-id"
    path.write_text(f"{SA_TOKEN}\n")
    return path


@pytest.fixture
def now():
    """Return the clock the client's warnings go by, which a test moves on."""
    return [1000.0]


@pytest.fixture
def make_client(sleeps, sa_token_file, now):
    """Return what makes a client that gets OAuth tokens, with INTERNAL_API_TOKEN too unless told otherwise."""

    def _make(token: str = TOKEN) -> InternalClient:
        fetcher = OAuthTokenFetcher(TOKEN_URL, CLIENT_ID, INTERNAL_API, str(sa_token_file))
        return InternalClient(BASE, token, sleep=sleeps.append, token_fetcher=fetcher, monotonic=lambda: now[0])

    return _make


def _pocket_id_gives(*access_tokens: str) -> None:
    """Have Pocket ID answer each request for a token with the next of these, and the last from then on."""
    for access_token in access_tokens:
        responses.post(TOKEN_URL, json={"access_token": access_token, "token_type": "Bearer", "expires_in": 3600})


def _broker_answers(*statuses: int) -> None:
    """Have the broker answer each call with the next of these, and the last from then on: a refusal, or positions."""
    errors = {401: "unauthorized", 403: "forbidden", 503: "the internal API is off"}
    for status in statuses:
        responses.get(BASE + PATH, status=status, json={"error": errors[status]} if status in errors else {"ok": True})


def _bearers() -> list[str]:
    """Return the bearer of each call to the broker, in order."""
    calls = [call.request for call in responses.calls if (call.request.url or "").startswith(BASE)]
    return [str(request.headers["Authorization"]).removeprefix("Bearer ") for request in calls]


def _asked_pocket_id() -> list[dict[str, str]]:
    """Return the form of each request for a token, in order."""
    bodies = [call.request.body for call in responses.calls if call.request.url == TOKEN_URL]
    return [dict(parse_qsl(body)) for body in bodies if isinstance(body, str)]


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@responses.activate
def test_a_call_goes_with_an_oauth_token_for_the_internal_api(make_client, caplog):
    _pocket_id_gives(FIRST)
    _broker_answers(200)

    assert make_client().get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST]
    assert _asked_pocket_id() == [
        {
            "grant_type": "client_credentials",
            "client_id": CLIENT_ID,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": SA_TOKEN,
            "resource": INTERNAL_API,
        }
    ]
    assert _warnings(caplog) == []


@responses.activate
def test_the_oauth_token_is_kept_from_one_call_to_the_next(make_client):
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(200)
    client = make_client()

    client.get_json(PATH)
    client.get_json(PATH)

    assert _bearers() == [FIRST, FIRST]
    assert len(_asked_pocket_id()) == 1


@responses.activate
@pytest.mark.parametrize("shared_token", [TOKEN, ""])
def test_a_401_has_the_call_sent_once_more_with_a_new_oauth_token(make_client, caplog, shared_token):
    """The kept token is one the broker has stopped taking: the shared one isn't needed for that."""
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(401, 200)

    with caplog.at_level(logging.DEBUG, logger="broker.internal_client"):
        assert make_client(shared_token).get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST, SECOND]
    assert _warnings(caplog) == []
    assert not [secret for secret in SECRETS if secret in caplog.text]


@responses.activate
def test_a_401_to_the_new_token_too_has_the_call_go_with_the_shared_token(make_client, caplog):
    """A broker that takes no OAuth tokens yet, or can't check one: the provider goes on working."""
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(401, 401, 200)

    assert make_client().get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST, SECOND, TOKEN]
    assert _warnings(caplog) == [REFUSED]
    assert not [secret for secret in SECRETS if secret in caplog.text]


@responses.activate
def test_a_401_to_the_shared_token_as_well_is_the_answer(make_client, caplog):
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(401)

    with pytest.raises(InternalApiError) as raised:
        make_client().get_json(PATH)

    assert raised.value.status == 401
    assert _bearers() == [FIRST, SECOND, TOKEN]
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
def test_without_a_shared_token_the_second_401_is_the_answer(make_client, caplog):
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(401)

    with pytest.raises(InternalApiError) as raised:
        make_client("").get_json(PATH)

    assert raised.value.status == 401
    assert raised.value.error == "unauthorized"
    assert _bearers() == [FIRST, SECOND]
    assert _warnings(caplog) == []
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
def test_when_pocket_id_gives_no_token_the_call_goes_with_the_shared_token(make_client, caplog):
    responses.post(TOKEN_URL, status=503, body="refresh-me-not")
    _broker_answers(200)

    assert make_client().get_json(PATH) == {"ok": True}

    assert _bearers() == [TOKEN]
    assert _warnings(caplog) == [f"{NO_TOKEN} (OAuth token: Pocket ID answered 503)"]
    assert not [secret for secret in SECRETS if secret in caplog.text]


@responses.activate
def test_when_pocket_id_gives_no_new_token_after_a_401_the_call_goes_with_the_shared_token(make_client, caplog):
    _pocket_id_gives(FIRST)
    responses.post(TOKEN_URL, body=requests.ConnectionError(f"refused: {TOKEN_URL}"))
    _broker_answers(401, 200)

    assert make_client().get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST, TOKEN]
    assert _warnings(caplog) == [f"{NO_TOKEN} (OAuth token: the request failed (ConnectionError))"]
    assert not [secret for secret in SECRETS if secret in caplog.text]


@responses.activate
def test_when_pocket_id_gives_no_token_and_there_is_no_shared_token_nothing_is_sent(make_client, caplog):
    responses.post(TOKEN_URL, status=400, json={"error": "invalid_client", "error_description": "refresh-me-not"})
    _broker_answers(200)

    with pytest.raises(InternalApiError) as raised:
        make_client("").get_json(PATH)

    assert str(raised.value) == (
        "Internal API: no GET, as Pocket ID gave no token and INTERNAL_API_TOKEN isn't set "
        "(OAuth token: Pocket ID answered 400)"
    )
    assert raised.value.status is None
    assert _bearers() == []
    _assert_nothing_secret(raised.value, caplog)


@responses.activate
def test_a_403_is_never_a_reason_to_send_the_shared_token(make_client, caplog):
    """The broker knew the token and said no: a mistake in the settings, which the shared token would hide."""
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(403)

    with pytest.raises(InternalApiError) as raised:
        make_client().get_json(PATH)

    assert raised.value.status == 403
    assert raised.value.error == "forbidden"
    assert _bearers() == [FIRST]
    assert len(_asked_pocket_id()) == 1
    assert _warnings(caplog) == []


@responses.activate
def test_a_503_is_tried_again_with_the_oauth_token_and_never_the_shared_one(make_client, sleeps, caplog):
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(503)

    with pytest.raises(InternalApiError) as raised:
        make_client().get_json(PATH)

    assert raised.value.status == 503
    assert _bearers() == [FIRST] * internal_client.GET_ATTEMPTS
    assert len(_asked_pocket_id()) == 1
    assert not [warning for warning in _warnings(caplog) if "INTERNAL_API_TOKEN" in warning]


@responses.activate
def test_each_try_of_a_get_can_fall_back(make_client, sleeps):
    """A try that falls back is still a try: a gateway error to the shared token is tried again from the start."""
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(401, 401, 502, 200)

    assert make_client().get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST, SECOND, TOKEN, SECOND]
    assert len(sleeps) == 1


@responses.activate
def test_the_warning_of_falling_back_is_repeated_only_every_five_minutes(make_client, now, caplog):
    responses.post(TOKEN_URL, status=503)
    _broker_answers(200)
    client = make_client()
    warning = f"{NO_TOKEN} (OAuth token: Pocket ID answered 503)"

    for _ in range(3):
        client.get_json(PATH)
    now[0] += internal_client.FALLBACK_WARNING_S - 1
    client.get_json(PATH)
    assert _warnings(caplog) == [warning]

    now[0] += 1
    client.get_json(PATH)
    assert _warnings(caplog) == [warning, warning]
    assert _bearers() == [TOKEN] * 5


@responses.activate
def test_another_reason_to_fall_back_is_warned_of_at_once(make_client, caplog):
    responses.post(TOKEN_URL, status=503)
    _pocket_id_gives(FIRST, SECOND)
    _broker_answers(200, 401, 401, 200)
    client = make_client()

    client.get_json(PATH)
    client.get_json(PATH)

    assert _bearers() == [TOKEN, FIRST, SECOND, TOKEN]
    assert _warnings(caplog) == [f"{NO_TOKEN} (OAuth token: Pocket ID answered 503)", REFUSED]


# --- from the environment, with the OAuth settings --------------------------------------------------------------------


@responses.activate
def test_from_env_gets_oauth_tokens_once_the_token_endpoint_and_the_client_are_set(monkeypatch, sa_token_file):
    monkeypatch.setenv("BROKER_INTERNAL_URL", BASE)
    monkeypatch.setenv("INTERNAL_API_TOKEN", TOKEN)
    monkeypatch.setenv("OAUTH_TOKEN_URL", f" {TOKEN_URL} ")
    monkeypatch.setenv("OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("OAUTH_AUDIENCE", INTERNAL_API)
    monkeypatch.setenv("OAUTH_SA_TOKEN_PATH", str(sa_token_file))
    _pocket_id_gives(FIRST)
    _broker_answers(200)

    assert InternalClient.from_env().get_json(PATH) == {"ok": True}

    assert _bearers() == [FIRST]
    asked = _asked_pocket_id()
    assert [(form["client_id"], form["resource"], form["client_assertion"]) for form in asked] == [
        (CLIENT_ID, INTERNAL_API, SA_TOKEN)
    ]


@responses.activate
def test_from_env_falls_back_to_the_shared_token_it_also_read(monkeypatch, sa_token_file):
    monkeypatch.setenv("BROKER_INTERNAL_URL", BASE)
    monkeypatch.setenv("INTERNAL_API_TOKEN", TOKEN)
    monkeypatch.setenv("OAUTH_TOKEN_URL", TOKEN_URL)
    monkeypatch.setenv("OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("OAUTH_SA_TOKEN_PATH", str(sa_token_file))
    responses.post(TOKEN_URL, status=503)
    _broker_answers(200)

    assert InternalClient.from_env().get_json(PATH) == {"ok": True}

    assert _bearers() == [TOKEN]
    # With no OAUTH_AUDIENCE, no API is asked for.
    assert ["resource" in form for form in _asked_pocket_id()] == [False]


@pytest.mark.parametrize("path", [None, "", "  "])
def test_from_env_reads_the_serviceaccount_token_where_the_cluster_mounts_it_unless_told_otherwise(monkeypatch, path):
    monkeypatch.setenv("OAUTH_TOKEN_URL", TOKEN_URL)
    monkeypatch.setenv("OAUTH_CLIENT_ID", CLIENT_ID)
    if path is not None:
        monkeypatch.setenv("OAUTH_SA_TOKEN_PATH", path)

    fetcher = InternalClient.from_env()._token_fetcher

    assert fetcher is not None
    assert fetcher._sa_token_path == Path(DEFAULT_SA_TOKEN_PATH)


@responses.activate
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"OAUTH_TOKEN_URL": TOKEN_URL},
        {"OAUTH_CLIENT_ID": CLIENT_ID},
        {"OAUTH_TOKEN_URL": TOKEN_URL, "OAUTH_CLIENT_ID": " "},
        {"OAUTH_TOKEN_URL": "", "OAUTH_CLIENT_ID": CLIENT_ID, "OAUTH_AUDIENCE": INTERNAL_API},
    ],
)
def test_from_env_without_both_is_as_it_was_before_the_oauth_tokens(monkeypatch, settings):
    monkeypatch.setenv("BROKER_INTERNAL_URL", BASE)
    monkeypatch.setenv("INTERNAL_API_TOKEN", TOKEN)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    _broker_answers(401)

    client = InternalClient.from_env()
    with pytest.raises(InternalApiError) as raised:
        client.get_json(PATH)

    assert client._token_fetcher is None
    assert raised.value.status == 401
    # One call, with the shared token, and Pocket ID never asked.
    assert [call.request.url for call in responses.calls] == [BASE + PATH]
    assert _bearers() == [TOKEN]


# --- against the broker itself ----------------------------------------------------------------------------------------


class _ToTheBroker(BaseAdapter):
    """Hands a session's requests to the app, as the network would to the broker."""

    def __init__(self, app):
        super().__init__()
        self._app = app

    def send(self, request, *_args, **_kwargs):
        answer = self._app.test_client().open(
            request.path_url, method=request.method, headers=dict(request.headers), data=request.body
        )
        response = requests.Response()
        response.status_code = answer.status_code
        response.headers.update(answer.headers)
        response._content = answer.get_data()
        response.url = request.url
        response.request = request
        return response

    def close(self):
        """Nothing is kept open."""


@pytest.fixture
def provider_client(app, pocket_id, sa_token_file, sleeps):
    """Return the bikes map provider's client, calling a broker that takes its token and the shared one.

    Pocket ID, as the broker knows it, signs the token its token endpoint gives the provider.
    """
    app.config.update(
        INTERNAL_API_TOKEN=TOKEN,
        OAUTH_INTERNAL_AUDIENCE=INTERNAL_API,
        OAUTH_PROVIDER_CLIENTS={"bikes-map": CLIENT_ID, "glow": "countdown-provider-glow"},
    )
    access_token = pocket_id.token(aud=INTERNAL_API, sub=f"client-{CLIENT_ID}")
    session = requests.Session()
    session.mount(BASE, _ToTheBroker(app))
    fetcher = OAuthTokenFetcher(TOKEN_URL, CLIENT_ID, INTERNAL_API, str(sa_token_file))
    with responses.RequestsMock(assert_all_requests_are_fired=False) as token_endpoint:
        token_endpoint.post(TOKEN_URL, json={"access_token": access_token, "token_type": "Bearer", "expires_in": 3600})
        yield InternalClient(BASE, TOKEN, session, sleeps.append, token_fetcher=fetcher)


def _let_in_by(caplog) -> list[str]:
    """Return what the broker's log says let each request in."""
    messages = [record.getMessage() for record in caplog.records if record.name == "broker"]
    return [message for message in messages if "let in" in message]


def test_the_brokers_guard_takes_the_bikes_map_providers_token_on_its_route(provider_client, caplog):
    with caplog.at_level(logging.INFO):
        assert provider_client.get_json(bikes_map.POSITIONS_PATH) == {"positions": []}

    assert _let_in_by(caplog) == [f"Internal API: let in to bikes-map's routes by the token of the client {CLIENT_ID}"]
    assert _warnings(caplog) == []


def test_the_brokers_guard_refuses_it_on_another_providers_route_and_the_shared_token_isnt_tried(
    provider_client, caplog
):
    with caplog.at_level(logging.INFO), pytest.raises(InternalApiError) as raised:
        provider_client.get_json("/internal/providers/glow/targets")

    assert (raised.value.status, raised.value.error) == (403, "forbidden")
    assert _let_in_by(caplog) == []


def test_a_broker_that_takes_no_tokens_yet_is_called_with_the_shared_token(app, provider_client, caplog):
    """The provider is given its OAuth settings before the broker is: its 401s have the provider fall back."""
    app.config["OAUTH_ISSUER"] = ""

    with caplog.at_level(logging.INFO):
        assert provider_client.get_json(bikes_map.POSITIONS_PATH) == {"positions": []}

    assert _let_in_by(caplog) == ["Internal API: let in to bikes-map's routes by INTERNAL_API_TOKEN"]
    assert _warnings(caplog) == [REFUSED]


def test_a_broker_that_takes_tokens_alone_answers_the_provider_all_the_same(app, provider_client, caplog):
    app.config["ALLOW_LEGACY_AUTH"] = False

    with caplog.at_level(logging.INFO):
        assert provider_client.get_json(bikes_map.POSITIONS_PATH) == {"positions": []}

    assert _let_in_by(caplog) == [f"Internal API: let in to bikes-map's routes by the token of the client {CLIENT_ID}"]
