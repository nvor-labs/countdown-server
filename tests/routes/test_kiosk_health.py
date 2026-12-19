"""A touchscreen kiosk's health report (POST /api/devices/health): a ping, and a failed update's logs.

The forwarding itself (best-effort, in the background, a failing destination logged) is services/telemetry.py's, which
tests/routes/test_frames.py covers through the screens' polls; here, what a kiosk's report becomes.
"""

import copy
import json

import pytest
from countdown_api import fixtures

from broker.services import pairing, telemetry
from tests.conftest import name_screen

REPORT = fixtures.load("kiosk_health.json")["report"]
TOUCHSCREEN = fixtures.load("touchscreen.json")
URL = "/api/devices/health"
LOGS_URL = "http://127.0.0.1:9428/insert/jsonline?_stream_fields=service,host&_msg_field=_msg&_time_field=_time"
METRICS_URL = "http://127.0.0.1:8428/write"


class _Response:
    def raise_for_status(self):
        pass


class _Inline:
    """Stands in for the executor, so forwarding has finished by the time the response is back."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def shipped(monkeypatch):
    """Run forwarding inline and record each (url, kwargs) the broker posts."""
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _Response()

    monkeypatch.setattr(telemetry, "_executor", _Inline())
    monkeypatch.setattr(telemetry.requests, "post", fake_post)
    return calls


@pytest.fixture
def unpaired_kiosk(client):
    """Register the contract's touchscreen; return (its device id, its secret)."""
    response = client.post("/api/devices/register", json=TOUCHSCREEN["registration"])
    assert response.status_code == 201
    return response.get_json()["device_id"], TOUCHSCREEN["registration"]["secret"]


@pytest.fixture
def kiosk(app, client, unpaired_kiosk):
    """Register the contract's touchscreen and pair the client's user with it; return (its device id, its secret)."""
    device_id, _ = unpaired_kiosk
    with app.app_context():
        name_screen(device_id)
        code = pairing.issue_code(device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302
    return unpaired_kiosk


def _report(client, secret, body=REPORT):
    return client.post(URL, json=body, headers={"Authorization": f"Bearer {secret}"})


def _metrics(shipped):
    [call] = [kwargs for url, kwargs in shipped if url == METRICS_URL]
    assert call["headers"] == {"Content-Type": "text/plain"}
    return call["data"].decode()


def _logs(shipped):
    [call] = [kwargs for url, kwargs in shipped if url == LOGS_URL]
    assert call["headers"] == {"Content-Type": "application/json"}
    return [json.loads(line) for line in call["data"].decode().split("\n")]


def test_a_ping_is_one_kiosk_up_line_for_the_device_and_no_logs(client, kiosk, shipped):
    device_id, secret = kiosk

    response = _report(client, secret, {"version": "2026.12.1", "update_failure": None})

    assert response.status_code == 204
    assert response.data == b""
    assert [url for url, _ in shipped] == [METRICS_URL]
    assert _metrics(shipped) == f"kiosk,device_id={device_id} up=1i"


def test_a_failed_update_is_a_ping_and_its_logs(client, kiosk, shipped):
    device_id, secret = kiosk

    assert _report(client, secret).status_code == 204

    assert _metrics(shipped) == f"kiosk,device_id={device_id} up=1i"
    summary, *lines = _logs(shipped)
    stamp = {
        "service": "countdown-kiosk",
        "host": device_id,
        "device_id": device_id,
        "version": "2026.12.2",
        "update_result": "rolled_back",
    }
    assert summary == {
        **stamp,
        "_time": "2026-12-05T03:12:44.000+00:00",
        "_msg": "nightly update to 2026.12.2 rolled back",
        "level": "info",
    }
    assert lines == [
        {
            **stamp,
            "_time": "2026-12-05T03:02:10.000+00:00",
            "_msg": "Installing 2026.12.2 into the other slot",
            "level": "info",
            "unit": "kiosk-update-nightly.service",
        },
        {
            **stamp,
            "_time": "2026-12-05T03:11:58.000+00:00",
            "_msg": "kiosk-health: 2026.12.2 didn't answer /health in 120 seconds",
            "level": "error",
            "unit": "kiosk-health.service",
        },
        {
            **stamp,
            "_time": "2026-12-05T03:12:40.000+00:00",
            "_msg": "Rolled back to 2026.12.1",
            "level": "warn",
            "unit": "kiosk-health.service",
        },
    ]


def test_a_failure_before_the_kiosk_knew_the_version_leaves_it_out(client, kiosk, shipped):
    body = copy.deepcopy(REPORT)
    body["update_failure"].update(version=None, result="failed", logs=[])

    _report(client, kiosk[1], body)

    [summary] = _logs(shipped)
    assert summary["_msg"] == "nightly update failed"
    assert summary["update_result"] == "failed"
    assert "version" not in summary


def test_a_report_needs_the_devices_secret(client, kiosk, shipped):
    assert client.post(URL, json=REPORT).status_code == 401
    assert _report(client, "not-a-secret-anyone-registered").status_code == 401
    assert shipped == []


def test_a_kiosk_no_one_has_paired_is_refused(client, unpaired_kiosk, shipped):
    _, secret = unpaired_kiosk

    response = _report(client, secret)

    assert response.status_code == 403
    assert shipped == []


def test_an_epaper_screen_reports_with_its_poll_instead(client, register_device, shipped):
    _, secret = register_device()

    response = _report(client, secret)

    assert response.status_code == 409
    assert "POST /api/frame" in response.get_json()["error"]
    assert shipped == []


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda body: body.pop("version"), id="missing-version"),
        pytest.param(lambda body: body.update(version=""), id="empty-version"),
        pytest.param(lambda body: body["update_failure"].update(result="installed"), id="not-a-failure"),
        pytest.param(lambda body: body["update_failure"]["logs"][0].update(level="notice"), id="unknown-level"),
        pytest.param(
            lambda body: body["update_failure"].update(logs=body["update_failure"]["logs"] * 167), id="too-many-logs"
        ),
        pytest.param(lambda body: body.update(extra=1), id="unknown-field"),
    ],
)
def test_a_report_the_contract_does_not_allow_is_a_400_and_forwards_nothing(client, kiosk, shipped, change):
    body = copy.deepcopy(REPORT)
    change(body)

    response = _report(client, kiosk[1], body)

    assert response.status_code == 400
    assert set(response.get_json()) == {"error"}
    assert shipped == []
