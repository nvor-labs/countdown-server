"""A New York device's notices (GET /api/devices/notices): NWS alerts at its ZIP code, MTA alerts about its stations.

device_notices_new_york.json is what getNotices answers a Manhattan touchscreen: the National Weather Service's alerts
stored for 10036, the bin collection days stored for its household's address (bins.json's), and the MTA's subway
alerts narrowed to those in force about its station (Times Sq-42 St) or the whole of a line that stops there, which
the broker knows from the subway's static GTFS (tests/new_york.py's stations). The server's clock is the fixtures'
time, mta_alerts.json's fetched_at; which alerts are kept is in tests/services/test_mta_alerts.py.
"""

import json
from datetime import datetime

import pytest
from countdown_api import fixtures
from countdown_api.models import DeviceNotices

from broker.services import panels
from tests import new_york
from tests.routes.test_touchscreen_panels import PANELS, _stored
from tests.routes.test_touchscreens import _auth, _paired

NEW_YORK = fixtures.load("device_notices_new_york.json")
NWS = {place["postcode"]: place for place in fixtures.load("nws.json")["places"]}
MTA_ALERTS = fixtures.load("mta_alerts.json")


@pytest.fixture
def device(app, client, monkeypatch):
    """Return a paired touchscreen's id, at the time the fixtures' MTA alerts were fetched."""
    monkeypatch.setattr(panels, "clock", lambda: datetime.fromisoformat(MTA_ALERTS["value"]["fetched_at"]))
    return _paired(app, client)


def _manhattan(app, tmp_path, device_id: str, **changes) -> None:
    """Store device_notices_new_york.json's touchscreen (10036, its address, Times Sq-42 St) and the alerts' values."""
    app.config["GEODATA_DIR"] = str(new_york.write(tmp_path))
    config = {
        **PANELS["config"],
        "arrivals": {"stops": [{"source": "mta", "id": stop_id} for stop_id in NEW_YORK["mta_stops"]]},
        "notice_board": {"postcode": NEW_YORK["postcode"], "country": "US", "address": NEW_YORK["address"]},
        "parcels": {"enabled": False},
        **changes,
    }
    store = _stored(app, device_id, config)
    for place in NWS.values():
        store[place["key"]] = json.dumps(place["value"])
    store[MTA_ALERTS["key"]] = json.dumps(MTA_ALERTS["value"])


def test_a_new_york_device_has_its_nws_alerts_and_the_mta_alerts_about_its_station(app, client, device, tmp_path):
    _manhattan(app, tmp_path, device)

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices == NEW_YORK["notices"]
    read = DeviceNotices.model_validate(notices)
    assert read.nws is not None
    assert read.bins is not None
    assert read.bins.provider == "NYC Department of Sanitation"


def test_a_new_york_device_without_an_address_has_no_bins(app, client, device, tmp_path):
    _manhattan(app, tmp_path, device, notice_board={"postcode": NEW_YORK["postcode"], "country": "US"})

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices == {**NEW_YORK["notices"], "bins": None}


def test_the_subway_status_has_every_line_alert_in_force_wherever_it_is(app, client, device, tmp_path):
    # The N, Q, R and W's part suspension isn't about Times Sq-42 St, but the status panel shows the whole subway; the
    # elevator notice names no line, and the A and C's planned work hasn't started.
    _manhattan(app, tmp_path, device)

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert [alert["id"] for alert in notices["mta_network"]["alerts"]] == [
        "lmm:alert:449781",
        "lmm:planned_work:23902",
    ]
    assert "lmm:planned_work:23902" not in [alert["id"] for alert in notices["mta_alerts"]["alerts"]]


def test_an_alert_about_a_platform_is_about_its_station(app, client, device, tmp_path):
    # Without the place data the station's lines aren't known, so only the alert naming its platform (127N) is left.
    _manhattan(app, tmp_path, device)
    app.config["GEODATA_DIR"] = str(tmp_path / "none")

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert [alert["stop_ids"] for alert in notices["mta_alerts"]["alerts"]] == [["127N"]]


def test_a_new_york_device_without_subway_stops_has_no_mta_alerts(app, client, device, tmp_path):
    _manhattan(app, tmp_path, device, arrivals={"stops": []})

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert (notices.get("mta_alerts"), notices.get("mta_network")) == (None, None)
    assert notices["nws"] == NWS[NEW_YORK["postcode"]]["value"]
    assert (notices["floods"], notices["metalerts"], notices["tfl_network"]) == (None, None, None)


def test_a_london_device_reads_no_new_york_alerts(app, client, device, tmp_path):
    _manhattan(app, tmp_path, device, notice_board={"postcode": "SE17 3LL", "country": "GB"}, arrivals={"stops": []})

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert notices.get("nws") is None
    assert notices.get("mta_alerts") is None


def test_the_mta_alerts_not_in_force_are_left_out(app, client, device, tmp_path, monkeypatch):
    # A week on, the 1, 2 and 3's delays are still on (no end) but the elevator at 127N is back.
    _manhattan(app, tmp_path, device)
    monkeypatch.setattr(panels, "clock", lambda: datetime.fromisoformat("2026-12-08T17:00:00Z"))

    notices = client.get("/api/devices/notices", headers=_auth()).get_json()

    assert [alert["id"] for alert in notices["mta_alerts"]["alerts"]] == ["lmm:alert:449781"]
