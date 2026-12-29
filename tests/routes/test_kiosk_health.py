"""A touchscreen kiosk's health report (POST /api/devices/health): how it is now, and what it logged.

Its latest state, for Devi, is tests/services/test_device_status.py's; here, that a report publishes it. The forwarding
itself (best-effort, in the background, a failing destination logged) is services/telemetry.py's, which
tests/routes/test_frames.py covers through the screens' polls; here, what a kiosk's report becomes.
"""

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest
from countdown_api import fixtures

from broker.db import db
from broker.models import Device, DeviceConfig
from broker.services import device_keys, pairing, telemetry
from tests.conftest import name_screen

# From a kiosk on a version from before status, vitals and errors, with a failed update; and an ordinary one with all
# three.
REPORT = fixtures.load("kiosk_health.json")["report"]
STATUS_REPORT = fixtures.load("kiosk_health.json")["status_report"]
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


def _problems(shipped):
    """Return the log lines about the kiosk's problem: those with no systemd unit, which its own lines have."""
    calls = [kwargs for url, kwargs in shipped if url == LOGS_URL]
    lines = [json.loads(line) for call in calls for line in call["data"].decode().split("\n")]
    return [(line["level"], line["_msg"]) for line in lines if "unit" not in line]


def _with_problem(problem):
    body = copy.deepcopy(STATUS_REPORT)
    body["status"]["problem"] = problem
    return body


def test_a_ping_is_one_kiosk_up_line_for_the_device_and_no_logs(client, kiosk, shipped):
    device_id, secret = kiosk

    response = _report(client, secret, {"version": "2026.12.1", "update_failure": None})

    assert response.status_code == 204
    assert response.data == b""
    assert [url for url, _ in shipped] == [METRICS_URL]
    assert _metrics(shipped) == f"kiosk,device_id={device_id},version=2026.12.1 up=1i"


def test_a_failed_update_is_a_ping_and_its_logs(client, kiosk, shipped):
    device_id, secret = kiosk

    assert _report(client, secret).status_code == 204

    assert _metrics(shipped) == f"kiosk,device_id={device_id},version=2026.12.1 up=1i"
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


def test_the_status_and_vitals_are_fields_of_the_kiosk_line(client, kiosk, shipped):
    device_id, secret = kiosk

    assert _report(client, secret, STATUS_REPORT).status_code == 204

    assert _metrics(shipped) == (
        f"kiosk,device_id={device_id},version=2026.12.3 up=1i,cpu_temp_c=61.3,cpu_percent=37.5,throttled=0i,"
        "under_voltage=1i,uptime_s=432010i,disk_free_mb=20480i,memory_available_mb=5120i,memory_total_mb=8443i,"
        "wifi_rssi_dbm=-58i,player_ready=1i,player_active=0i,spotify_signed_in=1i,screen_awake=0i,tailscale_joined=1i,"
        "has_problem=1i"
    )


def test_a_vital_the_kiosk_couldnt_read_is_left_out(client, kiosk, shipped):
    device_id, secret = kiosk
    body = {**STATUS_REPORT, "status": None, "vitals": {**dict.fromkeys(STATUS_REPORT["vitals"]), "throttled": True}}

    _report(client, secret, body)

    assert _metrics(shipped) == f"kiosk,device_id={device_id},version=2026.12.3 up=1i,throttled=1i"


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity"])
def test_a_vital_that_is_no_number_is_left_out(client, kiosk, shipped, number):
    # Python's JSON reads these, and VictoriaMetrics would drop the whole line, the ping with it.
    device_id, secret = kiosk
    vitals = {**dict.fromkeys(STATUS_REPORT["vitals"]), "cpu_temp_c": 12345.5}
    body = json.dumps({"version": "1", "update_failure": None, "vitals": vitals}).replace("12345.5", number)

    response = client.post(
        URL, data=body, headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    )

    assert response.status_code == 204
    assert _metrics(shipped) == f"kiosk,device_id={device_id},version=1 up=1i"


@pytest.mark.parametrize(
    ("version", "tag"),
    [
        pytest.param("v1.2.3+4567abc", ",version=v1.2.3+4567abc", id="ordinary"),
        pytest.param("1,host=other", r",version=1\,host\=other", id="another-tag"),
        pytest.param("1 up=0i,x=1i", r",version=1\ up\=0i\,x\=1i", id="other-fields"),
        pytest.param(
            "1 up=1i\nkiosk,device_id=0 up=1i", r",version=1\ up\=1i\ kiosk\,device_id\=0\ up\=1i", id="newline"
        ),
        pytest.param("1\r\n\t2\u20283\x004", r",version=1\ 2\ 3\ 4", id="other-controls"),
        # A backslash at the end would escape the space before the fields.
        pytest.param("1\\", ",version=1\\\\", id="backslash"),
        pytest.param("\n", "", id="nothing-left"),
    ],
)
def test_the_version_cant_add_tags_fields_or_lines(client, kiosk, shipped, version, tag):
    device_id, secret = kiosk

    assert _report(client, secret, {"version": version, "update_failure": None}).status_code == 204

    assert _metrics(shipped) == f"kiosk,device_id={device_id}{tag} up=1i"


def test_what_the_kiosk_logged_is_forwarded_at_its_own_level_and_time(client, kiosk, shipped):
    device_id, secret = kiosk

    _report(client, secret, _with_problem(None) | {"errors": STATUS_REPORT["errors"]})

    stamp = {
        "service": "countdown-kiosk",
        "host": device_id,
        "device_id": device_id,
        "unit": "kiosk-server.service",
    }
    assert _logs(shipped) == [
        {
            **stamp,
            "_time": "2026-12-22T09:14:02.000+00:00",
            "_msg": "app warn (sonos): the group's coordinator didn't answer",
            "level": "warn",
        },
        {
            **stamp,
            "_time": "2026-12-22T09:14:31.000+00:00",
            "_msg": "app error (player): Spotify isn't answering",
            "level": "error",
        },
    ]


def test_a_line_that_names_no_unit_is_forwarded_without_one(client, kiosk, shipped):
    _, secret = kiosk
    line = {"at": "2026-12-22T09:14:02Z", "level": "warn", "_msg": "low memory", "unit": None}

    _report(client, secret, _with_problem(None) | {"errors": [line]})

    [record] = _logs(shipped)
    assert record["_msg"] == "low memory"
    assert "unit" not in record


def test_a_problem_is_logged_when_it_appears_changes_and_clears(client, kiosk, shipped):
    device_id, secret = kiosk

    for problem in (None, "No sound", "No sound", "No Wi-Fi", None, None):
        _report(client, secret, _with_problem(problem) | {"errors": None})

    assert _problems(shipped) == [
        ("warn", "problem: No sound"),
        ("warn", "problem: No Wi-Fi"),
        ("info", "problem cleared: No Wi-Fi"),
    ]
    first = json.loads(next(kwargs for url, kwargs in shipped if url == LOGS_URL)["data"])
    assert (first["service"], first["host"], first["device_id"]) == ("countdown-kiosk", device_id, device_id)
    assert datetime.now(UTC) - datetime.fromisoformat(first["_time"]) < timedelta(minutes=1)


def test_a_report_with_no_status_says_nothing_of_a_problem(client, kiosk, shipped):
    _, secret = kiosk
    _report(client, secret, _with_problem("No sound"))

    _report(client, secret, STATUS_REPORT | {"status": None, "errors": None})
    assert _problems(shipped) == [("warn", "problem: No sound")]

    _report(client, secret, _with_problem(None))
    assert _problems(shipped)[1:] == [("info", "problem cleared: No sound")]


def test_the_next_owner_isnt_told_of_a_problem_the_last_one_had(app, client, kiosk, shipped):
    device_id, secret = kiosk
    _report(client, secret, _with_problem("No sound"))
    with app.app_context():
        device_keys.forget(device_id)

    _report(client, secret, _with_problem(None))

    assert _problems(shipped) == [("warn", "problem: No sound")]


def test_a_report_is_published_as_the_kiosks_latest_state(app, client, kiosk, mqtt, shipped):
    device_id, secret = kiosk
    with app.app_context():
        db.session.get_one(Device, device_id).device_name = "Kitchen"
        db.session.commit()

    assert _report(client, secret, STATUS_REPORT).status_code == 204

    [(topic, payload, _)] = mqtt.sent
    state = json.loads(payload)
    assert topic == f"v1/devices/{device_id}/status"
    assert datetime.now(UTC) - datetime.fromisoformat(state.pop("received_at")) < timedelta(minutes=1)
    assert state == {
        "name": "Kitchen",
        "version": "2026.12.3",
        "status": STATUS_REPORT["status"],
        "vitals": STATUS_REPORT["vitals"],
        "tailscale_name": "the-max-mix-2.example.ts.net",
        "registry_device_id": "a1b2c3d4e5f6",
        "shows_tfl": False,
    }


@pytest.mark.parametrize(
    ("stop_ids", "shows_tfl"),
    [
        pytest.param(["NSR:StopPlace:58366", "940GZZLUOXC"], True, id="tfl-among-others"),
        pytest.param(["NSR:StopPlace:58366", "MTA:127"], False, id="only-others"),
        pytest.param([], False, id="none"),
    ],
)
def test_the_state_says_whether_the_kiosk_shows_tfl_and_no_stop(app, client, kiosk, mqtt, stop_ids, shows_tfl):
    device_id, secret = kiosk
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).tfl_stop_ids = stop_ids
        db.session.commit()

    _report(client, secret, STATUS_REPORT)

    [(_, payload, _)] = mqtt.sent
    assert json.loads(payload)["shows_tfl"] is shows_tfl
    assert not any(stop_id in payload.decode() for stop_id in stop_ids)


@pytest.mark.parametrize("name", [None, "", "  "])
def test_an_older_kiosk_with_no_name_still_has_every_key(app, client, kiosk, mqtt, shipped, name):
    device_id, secret = kiosk
    with app.app_context():
        db.session.get_one(Device, device_id).device_name = name
        db.session.commit()

    _report(client, secret)

    [(_, payload, _)] = mqtt.sent
    state = json.loads(payload)
    assert state.pop("received_at")
    assert state == {
        "name": None,
        "version": "2026.12.1",
        "status": None,
        "vitals": None,
        "tailscale_name": None,
        "registry_device_id": None,
        "shows_tfl": False,
    }


def test_with_mqtt_off_the_rest_is_forwarded_all_the_same(app, client, kiosk, shipped):
    device_id, secret = kiosk
    assert app.extensions["mqtt"] is None

    assert _report(client, secret, STATUS_REPORT).status_code == 204

    assert _metrics(shipped).startswith(f"kiosk,device_id={device_id},version=2026.12.3 up=1i,")
    assert _problems(shipped) == [("warn", "problem: Spotify isn't answering")]


def test_a_report_needs_the_devices_secret(client, kiosk, shipped):
    assert client.post(URL, json=REPORT).status_code == 401
    assert _report(client, "not-a-secret-anyone-registered").status_code == 401
    assert shipped == []


def test_a_kiosk_no_one_has_paired_is_refused(client, unpaired_kiosk, mqtt, shipped):
    _, secret = unpaired_kiosk

    response = _report(client, secret)

    assert response.status_code == 403
    assert shipped == []
    assert mqtt.sent == []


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
        # Half a surrogate pair, which UTF-8 can't write.
        pytest.param(lambda body: body.update(version="\ud800"), id="version-not-text"),
    ],
)
def test_a_report_the_contract_does_not_allow_is_a_400_and_forwards_nothing(client, kiosk, shipped, change):
    body = copy.deepcopy(REPORT)
    change(body)

    response = _report(client, kiosk[1], body)

    assert response.status_code == 400
    assert set(response.get_json()) == {"error"}
    assert shipped == []
