"""The providers' client for the broker's internal API (broker/providers/internal_client.py)."""

import logging
import traceback
from unittest.mock import Mock

import fakeredis
import pytest
import requests
import responses
from responses import matchers

from broker.providers import internal_client
from broker.providers.internal_client import InternalApiError, InternalClient
from broker.providers.loop import ProviderLoop

BASE = "http://broker.test:5000"
TOKEN = "s3cret-internal-token"
# A path with an id in it, which no log line or error may show.
PATH = "/internal/providers/music/devices/device-1234abcd/spotify-token"
SECRETS = ("device-1234abcd", TOKEN, "refresh-me-not", BASE)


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
def test_post_json_sends_the_body(client):
    responses.post(BASE + PATH, json={"ok": True}, match=[_bearer(), matchers.json_params_matcher({"renew": True})])
    assert client.post_json(PATH, {"renew": True}) == {"ok": True}


@responses.activate
def test_delete_returns_nothing_on_success(client):
    responses.delete(BASE + PATH, status=204, match=[_bearer()])
    assert client.delete(PATH) is None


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
@pytest.mark.parametrize("method", ["post", "delete"])
@pytest.mark.parametrize("failure", [{"status": 503}, {"body": requests.ConnectionError("refused")}])
def test_a_write_is_never_tried_again(client, sleeps, method, failure, caplog):
    """It may have happened: a second POST could renew a token twice."""
    responses.add(method.upper(), BASE + PATH, **failure)
    with pytest.raises(InternalApiError) as raised:
        client.post_json(PATH, {}) if method == "post" else client.delete(PATH)
    assert len(responses.calls) == 1
    assert sleeps == []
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
    assert client.has_token


def test_from_env_needs_neither(monkeypatch):
    """A provider that doesn't call the internal API yet starts without them."""
    monkeypatch.delenv("BROKER_INTERNAL_URL", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    client = InternalClient.from_env()
    assert client.base_url == "http://countdown-server:5000"
    assert not client.has_token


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
    provider = _Provider(Mock(), fakeredis.FakeRedis())
    assert isinstance(provider.client, InternalClient)
    assert not provider.client.has_token


def test_a_provider_can_be_given_its_client(client):
    assert _Provider(Mock(), fakeredis.FakeRedis(), client=client).client is client
