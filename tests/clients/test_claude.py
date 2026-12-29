"""The Claude client: Anthropic's Messages API mocked (responses)."""

import json

import pytest
import requests
import responses
from countdown_api import fixtures

from broker.clients.claude import API_VERSION, URL, ClaudeError, send_message

KEY = "sk-ant-not-a-real-key"
REQUEST = fixtures.load("touchscreen.json")["claude_request"]
MESSAGE = fixtures.load("touchscreen.json")["claude_message"]


@responses.activate
def test_the_request_goes_as_it_came_with_the_servers_key():
    responses.post(URL, json=MESSAGE)

    assert send_message(KEY, REQUEST) == MESSAGE

    (call,) = responses.calls
    body = call.request.body
    assert isinstance(body, bytes)
    assert json.loads(body) == REQUEST
    assert call.request.headers["Authorization"] == f"Bearer {KEY}"
    assert call.request.headers["anthropic-version"] == API_VERSION


@responses.activate
@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            {"json": {"error": {"type": "overloaded_error", "message": "private"}}, "status": 529},
            "529 overloaded_error",
        ),
        ({"json": {"error": {"type": "not a kind"}}, "status": 400}, "HTTP 400"),
        ({"body": "<html>private</html>", "status": 502}, "HTTP 502"),
        ({"json": ["private"]}, "HTTP 200"),
        ({"body": requests.ConnectionError(f"could not send {KEY}")}, "ConnectionError"),
    ],
)
def test_a_failure_says_what_kind_and_nothing_that_was_said(answer, said):
    responses.post(URL, **answer)

    with pytest.raises(ClaudeError) as failed:
        send_message(KEY, REQUEST)

    text = str(failed.value)
    assert text.endswith(said)
    assert KEY not in text
    assert "private" not in text
