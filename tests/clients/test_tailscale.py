"""The Tailscale client: Tailscale's API mocked (responses)."""

import json
from urllib.parse import parse_qsl

import pytest
import requests
import responses

from broker.clients.tailscale import (
    API,
    KEY_TTL_SECONDS,
    TailscaleClient,
    TailscaleError,
    TailscaleNotAKioskError,
    TailscaleNotConfiguredError,
    description_for,
)

CLIENT_SECRET = "tskey-client-not-a-real-secret"
ACCESS_TOKEN = "tskey-api-not-a-real-token"
KEY = "tskey-auth-not-a-real-key"
TOKEN_URL = f"{API}/oauth/token"
KEYS_URL = f"{API}/tailnet/-/keys"


def _client(**kwargs) -> TailscaleClient:
    return TailscaleClient("client-id", CLIENT_SECRET, "tag:kiosk", **kwargs)


def _body(index: int) -> str:
    """Return the body of the call mocked at `index`, as text."""
    body = responses.calls[index].request.body
    assert isinstance(body, str | bytes)
    return body.decode() if isinstance(body, bytes) else body


def _token_answers() -> None:
    responses.post(TOKEN_URL, json={"access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": 3600})


@responses.activate
def test_a_key_is_made_with_a_token_from_the_oauth_client():
    _token_answers()
    responses.post(KEYS_URL, json={"id": "k123", "key": KEY})

    issued = _client().create_key("the-max-mix-4")

    assert (issued.id, issued.key) == ("k123", KEY)
    assert KEY not in repr(issued)

    asked_token, asked_key = (call.request for call in responses.calls)
    assert dict(parse_qsl(_body(0))) == {"client_id": "client-id", "client_secret": CLIENT_SECRET}
    assert "Authorization" not in asked_token.headers
    assert asked_key.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert json.loads(_body(1)) == {
        "capabilities": {
            "devices": {
                "create": {"reusable": False, "ephemeral": False, "preauthorized": False, "tags": ["tag:kiosk"]}
            }
        },
        "expirySeconds": KEY_TTL_SECONDS,
        "description": "kiosk the-max-mix-4",
    }


@responses.activate
def test_a_key_approves_its_device_beforehand_only_when_told_to():
    _token_answers()
    responses.post(KEYS_URL, json={"id": "k123", "key": KEY})

    _client(preauthorized=True).create_key("abc")

    assert json.loads(_body(1))["capabilities"]["devices"]["create"]["preauthorized"] is True


def test_a_description_is_what_tailscale_takes():
    assert description_for("the_max_mix-4") == "kiosk the-max-mix-4"
    assert len(description_for("x" * 64)) == 50


@pytest.mark.parametrize(
    ("client_id", "secret", "tag"),
    [("", CLIENT_SECRET, "tag:kiosk"), ("id", "", "tag:kiosk"), ("id", CLIENT_SECRET, "")],
)
def test_a_client_with_something_missing_is_not_configured(client_id, secret, tag):
    with pytest.raises(TailscaleNotConfiguredError):
        TailscaleClient(client_id, secret, tag)


@responses.activate
def test_a_refused_token_names_its_status_and_no_secret():
    responses.post(TOKEN_URL, json={"message": f"bad secret {CLIENT_SECRET}"}, status=401)

    with pytest.raises(TailscaleError) as raised:
        _client().create_key("abc")

    assert str(raised.value) == "Tailscale token: HTTP 401"
    assert len(responses.calls) == 1


@responses.activate
def test_a_refused_key_names_its_status_and_no_secret():
    _token_answers()
    responses.post(KEYS_URL, json={"message": f"no, {ACCESS_TOKEN}"}, status=403)

    with pytest.raises(TailscaleError) as raised:
        _client().create_key("abc")

    assert str(raised.value) == "Tailscale create key: HTTP 403"


@responses.activate
@pytest.mark.parametrize("answer", [{"id": "k123"}, {"id": "k123", "key": ""}, {"id": "k123", "key": 7}])
def test_an_answer_with_no_key_is_an_error(answer):
    _token_answers()
    responses.post(KEYS_URL, json=answer)

    with pytest.raises(TailscaleError, match="no key in the answer"):
        _client().create_key("abc")


@responses.activate
def test_an_answer_that_is_not_json_is_an_error():
    responses.post(TOKEN_URL, body="<html>")

    with pytest.raises(TailscaleError, match="no access_token in the answer"):
        _client().create_key("abc")


@responses.activate
def test_an_unreachable_tailscale_names_the_errors_type_only():
    responses.post(TOKEN_URL, body=requests.ConnectionError(f"could not send {CLIENT_SECRET}"))

    with pytest.raises(TailscaleError) as raised:
        _client().create_key("abc")

    assert str(raised.value) == "Tailscale POST /oauth/token: ConnectionError"
    assert raised.value.__cause__ is None


@responses.activate
@pytest.mark.parametrize("answer", [{"key": KEY}, ["key"]])
def test_an_answer_with_no_id_is_an_error(answer):
    _token_answers()
    responses.post(KEYS_URL, json=answer)

    with pytest.raises(TailscaleError, match="no id in the answer"):
        _client().create_key("abc")


@responses.activate
def test_a_key_is_revoked_by_its_id_with_the_token_asked_for_once():
    _token_answers()
    responses.delete(f"{KEYS_URL}/k%2F1", status=200)
    responses.post(KEYS_URL, json={"id": "k2", "key": KEY})
    client = _client()

    client.revoke_key("k/1")
    client.create_key("abc")

    assert [call.request.method for call in responses.calls] == ["POST", "DELETE", "POST"]
    assert responses.calls[1].request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"


@responses.activate
def test_a_key_tailscale_no_longer_has_is_as_good_as_revoked():
    _token_answers()
    responses.delete(f"{KEYS_URL}/k1", status=404)

    _client().revoke_key("k1")


@responses.activate
def test_a_key_that_wont_be_revoked_names_its_status():
    _token_answers()
    responses.delete(f"{KEYS_URL}/k1", json={"message": ACCESS_TOKEN}, status=500)

    with pytest.raises(TailscaleError) as raised:
        _client().revoke_key("k1")

    assert str(raised.value) == "Tailscale revoke key: HTTP 500"


@responses.activate
def test_a_node_is_removed_once_it_is_seen_to_be_a_touchscreens():
    _token_answers()
    responses.get(f"{API}/device/n1CNTRL", json={"tags": ["tag:kiosk"]})
    removed = responses.delete(f"{API}/device/n1CNTRL", status=200)

    _client().remove_node("n1CNTRL")

    assert removed.call_count == 1


@responses.activate
def test_a_node_that_is_gone_already_is_as_good_as_removed():
    _token_answers()
    responses.get(f"{API}/device/n1CNTRL", status=404)

    _client().remove_node("n1CNTRL")


@responses.activate
@pytest.mark.parametrize("tags", [["tag:server"], [], None])
def test_a_node_that_is_no_touchscreens_is_left(tags):
    _token_answers()
    responses.get(f"{API}/device/n1CNTRL", json={"tags": tags} if tags is not None else {})

    # A DELETE would fail the test: none is mocked.
    with pytest.raises(TailscaleNotAKioskError):
        _client().remove_node("n1CNTRL")
