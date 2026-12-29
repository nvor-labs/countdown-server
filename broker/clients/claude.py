"""Asks Claude on a touchscreen's behalf (routes/devices.py): Anthropic's Messages API, with the server's own key.

Endpoint (platform.claude.com/docs/en/api/messages): POST https://api.anthropic.com/v1/messages with the request as
JSON, the key as Bearer and `anthropic-version` -> 200 {"content": [...], "stop_reason", ...}. The body is the
touchscreen's, which the-max-mix's server writes with Anthropic's own SDK, of the API version below.

The key is a server secret: it is only ever sent to Anthropic. Neither it, the request nor the answer is logged or put
in an error message: what is said to Claude is the household's own.
"""

from http import HTTPStatus
from typing import Any

import requests

URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
# Connect, read. The touchscreen itself gives up after 30 seconds, and nobody waits for the answer after that.
TIMEOUT = (3.05, 28)
# The models a touchscreen may ask for: the one its setup's guide speaks with (the-max-mix, server/src/claude/guide.ts).
MODELS = frozenset({"claude-sonnet-5-6"})


class ClaudeError(Exception):
    """Claude couldn't be reached, or didn't take the request. The text is safe to log."""


def send_message(api_key: str, body: dict[str, Any], session: requests.Session | None = None) -> dict[str, Any]:
    """Send Claude a Messages request and return the answer as it came."""
    try:
        response = (session or requests).request(
            "POST",
            URL,
            json=body,
            headers={"Authorization": f"Bearer {api_key}", "anthropic-version": API_VERSION},
            timeout=TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        msg = f"Claude: {type(error).__name__}"
        raise ClaudeError(msg) from None
    try:
        answer = response.json()
    except requests.JSONDecodeError:
        answer = None
    if response.status_code != HTTPStatus.OK or not isinstance(answer, dict):
        msg = f"Claude: HTTP {response.status_code}{_kind(answer)}"
        raise ClaudeError(msg)
    return answer


def _kind(answer: object) -> str:
    """Return the kind of error Anthropic named (" overloaded_error"), never its message: it may quote the request."""
    error = answer.get("error") if isinstance(answer, dict) else None
    kind = error.get("type") if isinstance(error, dict) else None
    return f" {kind}" if isinstance(kind, str) and kind.isidentifier() else ""
