"""POST /api/devices/claude/v1/messages: a touchscreen's request to Claude, with Anthropic faked."""

import logging

import pytest
import requests
from countdown_api import fixtures

from broker.routes.devices import MAX_CLAUDE_REQUEST
from broker.services import claude_allowance
from tests.routes.test_touchscreens import SECRET, TOUCHSCREEN, _auth, _paired, _registered

URL = "/api/devices/claude/v1/messages"
KEY = "sk-ant-not-a-real-key"
REQUEST = fixtures.load("touchscreen.json")["claude_request"]
MESSAGE = fixtures.load("touchscreen.json")["claude_message"]


class _Answer:
    def __init__(self, status: int, body: object) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> object:
        return self._body


class FakeClaude:
    """Stands in for requests: records what is asked, and answers the contract's example, or fails as `fail` says."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.fail: requests.RequestException | int | None = None

    def request(self, method: str, _url: str, *, json: dict, **_kwargs: object) -> _Answer:
        assert method == "POST"
        self.asked.append(json)
        if isinstance(self.fail, requests.RequestException):
            raise self.fail
        if self.fail is not None:
            return _Answer(self.fail, {"error": {"type": "api_error", "message": "private"}})
        return _Answer(200, MESSAGE)


@pytest.fixture
def claude(app):
    """Give the server a Claude API key, with Anthropic itself faked."""
    fake = FakeClaude()
    app.config["ANTHROPIC_API_KEY"] = KEY
    app.extensions["claude_session"] = fake
    return fake


def test_a_touchscreen_is_answered_what_claude_said(app, client, claude):
    _paired(app, client)

    response = client.post(URL, json=REQUEST, headers=_auth())

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    # As it came, with what the contract doesn't pin.
    assert response.get_json() == MESSAGE
    assert claude.asked == [REQUEST]


def test_one_nobody_owns_yet_may_ask_from_a_small_shared_allowance(app, client, claude, monkeypatch):
    monkeypatch.setattr(claude_allowance, "FOR_ALL_UNOWNED", 2)
    _registered(app, client)

    answers = [client.post(URL, json=REQUEST, headers=_auth()) for _ in range(3)]

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert int(answers[-1].headers["Retry-After"]) > 0
    assert len(claude.asked) == 2


def test_a_touchscreens_own_tools_are_passed_on_as_they_came(app, client, claude):
    _paired(app, client)
    asked = TOUCHSCREEN["claude_tools_request"]
    custom = asked | {"tools": [tool | {"type": "custom"} for tool in asked["tools"]]}

    for body in (asked, custom):
        assert client.post(URL, json=body, headers=_auth()).status_code == 200

    assert claude.asked == [asked, custom]


@pytest.mark.parametrize("kind", ["web_search_20250305", "bash_20250124", "", {"custom": True}])
def test_a_tool_of_anthropics_own_is_not_passed_on(app, client, claude, kind):
    _paired(app, client)
    tools = [*TOUCHSCREEN["claude_tools_request"]["tools"], {"type": kind, "name": "web_search"}]

    assert client.post(URL, json=REQUEST | {"tools": tools}, headers=_auth()).status_code == 400
    assert claude.asked == []


@pytest.mark.parametrize("more", [{"tools": {}}, {"stream": True}, {"max_tokens": 4097}, {"model": "claude-other"}])
def test_nothing_but_what_the_contract_allows_is_passed_on(app, client, claude, more):
    _paired(app, client)

    assert client.post(URL, json=REQUEST | more, headers=_auth()).status_code == 400
    assert claude.asked == []


def test_too_large_a_request_is_not_passed_on(app, client, claude):
    _paired(app, client)
    long = [{"role": "user", "content": "x" * MAX_CLAUDE_REQUEST}]

    assert client.post(URL, json=REQUEST | {"messages": long}, headers=_auth()).status_code == 413
    assert claude.asked == []


def test_only_a_touchscreen_the_server_knows_may_ask(app, client, claude):
    assert client.post("/api/devices/register", json=TOUCHSCREEN["epaper_registration"]).status_code == 201
    epaper = _auth(TOUCHSCREEN["epaper_registration"]["secret"])

    assert client.post(URL, json=REQUEST).status_code == 401
    assert client.post(URL, json=REQUEST, headers=_auth("0" * len(SECRET))).status_code == 401
    assert client.post(URL, json=REQUEST, headers=epaper).status_code == 409
    assert claude.asked == []


def test_a_server_with_no_key_says_so(app, client):
    _paired(app, client)

    assert client.post(URL, json=REQUEST, headers=_auth()).status_code == 503


@pytest.mark.parametrize("failure", [529, requests.ConnectionError(f"could not send {KEY}")])
def test_a_failure_is_a_502_that_logs_neither_the_key_nor_what_was_said(app, client, claude, caplog, failure):
    _paired(app, client)
    claude.fail = failure

    with caplog.at_level(logging.DEBUG):
        response = client.post(URL, json=REQUEST, headers=_auth())

    assert response.status_code == 502
    for private in (KEY, "private", REQUEST["system"]):
        assert private not in caplog.text


def test_a_page_is_never_answered(app, client, claude):
    origin = "https://app.example"
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({origin})
    _paired(app, client)

    response = client.post(URL, json=REQUEST, headers=_auth() | {"Origin": origin})

    assert "Access-Control-Allow-Origin" not in response.headers
