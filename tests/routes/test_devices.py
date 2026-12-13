import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from countdown_api.models import ConfigResponse
from pydantic import TypeAdapter
from sqlalchemy import func, select, update

from broker.db import db
from broker.models import Device, DeviceConfig, GitHubToken, GlowmarktCredentials, PairingCode, ParcelKey
from broker.services import pairing, renderer_config
from tests import new_york
from tests.conftest import account_of


def _config(app, device_id):
    """Return the device's config as the render pool reads it, wrapped like a test client's response."""
    with app.app_context():
        body = renderer_config.build(db.session.get_one(DeviceConfig, device_id), pairing_code=None).model_dump(
            mode="json"
        )
    return SimpleNamespace(status_code=200, data=json.dumps(body).encode(), get_json=lambda: body)


def _issue(app, device_id):
    """Issue the device a pairing code, as `flask devices code` does; return it."""
    with app.app_context():
        return pairing.issue_code(device_id)


def test_the_per_screen_routes_are_gone(client, register_device):
    device_id, secret = register_device()
    headers = {"Authorization": f"Bearer {secret}"}

    assert client.post("/api/devices/pairing-code", headers=headers).status_code == 404
    assert client.put("/api/frame", data=b"0" * 48_000, headers=headers).status_code == 405
    assert client.post("/api/renderers/claim", json={"secret": "x" * 20, "claim_token": "t"}).status_code == 404
    assert client.get("/api/orchestrator/assignments", headers=headers).status_code == 404
    assert client.post(f"/api/displays/{device_id}/renderer", json={"slug": "lisa"}).status_code == 404


def test_register_creates_device(client):
    secret = "a-very-long-device-secret-value"
    response = client.post(
        "/api/devices/register", json={"secret": secret, "width": 480, "height": 800, "format": "mono-1bpp-packed"}
    )
    assert response.status_code == 201
    assert "device_id" in response.get_json()


def test_register_starts_a_device_with_the_name_it_was_given(app, client):
    response = client.post(
        "/api/devices/register",
        json={
            "secret": "a-very-long-device-secret-value",
            "type": "touchscreen",
            "width": 1280,
            "height": 800,
            "name": "  Lucas   Loops ",
        },
    )
    assert response.status_code == 201
    with app.app_context():
        device = db.session.get_one(Device, response.get_json()["device_id"])
        assert device.device_name == "Lucas Loops"


def test_register_leaves_a_device_without_a_name_unnamed(app, client):
    response = client.post(
        "/api/devices/register",
        json={"secret": "a-very-long-device-secret-value", "type": "touchscreen", "width": 1280, "height": 800},
    )
    with app.app_context():
        assert db.session.get_one(Device, response.get_json()["device_id"]).device_name is None


@pytest.mark.parametrize("name", [42, "x" * 41])
def test_register_rejects_a_name_that_isnt_one(client, name):
    response = client.post(
        "/api/devices/register",
        json={
            "secret": "a-very-long-device-secret-value",
            "type": "touchscreen",
            "width": 1280,
            "height": 800,
            "name": name,
        },
    )
    assert response.status_code == 400


def test_register_rejects_short_secret(client):
    response = client.post("/api/devices/register", json={"secret": "short"})
    assert response.status_code == 400


def test_register_rejects_missing_body(client):
    response = client.post("/api/devices/register")
    assert response.status_code == 400


def test_pairing_code_uses_unambiguous_alphabet(app, register_device):
    device_id, _secret = register_device()
    code = _issue(app, device_id)
    assert len(code) == 6
    assert timedelta(minutes=10) == pairing.CODE_TTL
    for ambiguous_char in "0O1IL":
        assert ambiguous_char not in code


def test_requesting_new_pairing_code_invalidates_old_one(app, client, register_device):
    device_id, _secret = register_device()

    first = _issue(app, device_id)
    _issue(app, device_id)

    response = client.post("/pair/add", data={"code": first})
    assert b"invalid or has expired" in response.data


def test_the_config_returns_defaults(app, register_device):
    device_id, _secret = register_device()
    response = _config(app, device_id)
    assert response.status_code == 200
    body = response.get_json()
    assert body == {
        "device_id": device_id,
        "type": "epaper",
        "width": 480,
        "height": 800,
        "format": "mono-1bpp-packed",
        "interval": 60,
        "clock_format": "24h",
        "language": "en",
        "timezone": "Europe/London",
        "style": {"orientation": "vertical", "drawing": "airy", "weather": "columns", "layout": None},
        "weather": {"location": "", "key": None},
        "notice_board": {"postcode": None, "country": None, "address": None},
        "arrivals": {"stops": [], "group_by_route": False},
        "spotify": {"enabled": False},
        "glowmarkt": {"enabled": False},
        "developer": {"enabled": False},
        "parcels": {"enabled": False, "days_ahead": None, "kept_hours": 4},
        "apple_music": {"enabled": False},
        "pairing_code": None,
    }


def test_the_config_never_sends_the_tfl_key(app, client, register_device):
    """The broker keeps TfL's key for its stop lookups; the providers have their own, and the pool reads the store."""
    device_id, _secret = register_device()
    _set_config(app, device_id, tfl_stop_ids=["940GZZLUEUS"])

    response = _config(app, device_id)

    assert response.get_json()["arrivals"] == {
        "stops": [{"source": "tfl", "id": "940GZZLUEUS"}],
        "group_by_route": False,
    }
    assert app.config["TFL_APP_KEY"] == "test-tfl-key"
    assert b"test-tfl-key" not in response.data


def test_the_config_sends_no_weather_api_key(app, register_device):
    """Nothing uses one: the weather provider calls Open-Meteo, which needs none, and the pool reads the store."""
    device_id, _secret = register_device()

    response = _config(app, device_id)

    assert "api_key" not in response.get_json()["weather"]


def test_the_config_sends_the_developer_switch_but_never_the_github_token(app, client, register_device):
    device_id, _secret = register_device()
    _set_config(app, device_id, developer_enabled=True)
    with app.app_context():
        token = GitHubToken(user_id=account_of(device_id))
        token.token = "github_pat_secret"
        db.session.add(token)
        db.session.commit()

    response = _config(app, device_id)

    assert response.get_json()["developer"] == {"enabled": True}
    assert b"github_pat_secret" not in response.data


def test_the_config_switches_glowmarkt_off_on_a_screen_not_showing_energy(app, paired_client):
    """The login is the account's; a screen with its energy switch off doesn't show it."""
    client, device_id, _secret = paired_client
    client.post("/account", data={"glowmarkt_username": "someone@example.com", "glowmarkt_password": "hunter2"})

    assert _config(app, device_id).get_json()["glowmarkt"] == {"enabled": False}


def test_the_config_sends_the_parcels_switch_but_never_the_parcel_key(app, client, register_device):
    device_id, _secret = register_device()
    assert _config(app, device_id).get_json()["parcels"] == {"enabled": False, "days_ahead": None, "kept_hours": 4}
    _set_config(app, device_id, parcels_enabled=True)
    with app.app_context():
        key = ParcelKey(user_id=account_of(device_id))
        key.key = "parcel-secret"
        db.session.add(key)
        db.session.commit()

    response = _config(app, device_id)

    assert response.get_json()["parcels"] == {"enabled": True, "days_ahead": None, "kept_hours": 4}
    assert b"parcel-secret" not in response.data
    # The switch alone isn't enough: without the account's key there's nothing to show.
    with app.app_context():
        db.session.delete(db.session.get_one(ParcelKey, account_of(device_id)))
        db.session.commit()
    assert _config(app, device_id).get_json()["parcels"] == {"enabled": False, "days_ahead": None, "kept_hours": 4}


def test_the_config_sends_the_key_the_weather_is_subscribed_under(app, client, register_device):
    """The renderer reads v1:weather:<key>: the picked place's, beside its name."""
    device_id, _secret = register_device()
    _set_config(
        app,
        device_id,
        weather_location="London",
        weather_place_id=2643743,
        weather_place_name="London",
        weather_place_label="London, England, United Kingdom",
        weather_country_code="GB",
        weather_lat=51.50853,
        weather_lon=-0.12574,
    )

    body = _config(app, device_id).get_json()

    assert body["weather"] == {"location": "London", "key": "london-gb-2643743"}


def _set_config(app, device_id, **values):
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        for key, value in values.items():
            setattr(config, key, value)
        db.session.commit()


def test_the_config_gives_each_stop_its_source(app, client, register_device):
    device_id, _secret = register_device()
    _set_config(app, device_id, tfl_stop_ids=["490000254W", "NSR:StopPlace:58366", "NSR:Quay:11145"], language="nb")
    body = _config(app, device_id).get_json()

    assert body["arrivals"]["stops"] == [
        {"source": "tfl", "id": "490000254W"},
        {"source": "entur", "id": "NSR:StopPlace:58366"},
        {"source": "entur", "id": "NSR:Quay:11145"},
    ]
    assert body["language"] == "nb"
    # No postcode: the first stop says where the screen is.
    assert body["timezone"] == "Europe/London"


@pytest.mark.parametrize(
    ("postcode", "stop_ids", "country", "timezone"),
    [
        ("0150", [], "NO", "Europe/Oslo"),
        ("0150", ["490000254W"], "NO", "Europe/Oslo"),
        ("SW1A 1AA", ["NSR:StopPlace:58366"], "GB", "Europe/London"),
        ("", ["NSR:StopPlace:58366", "490000254W"], None, "Europe/Oslo"),
        # A US ZIP code's is where it is (tests/new_york.py's ZIP codes), whatever the stops.
        ("10036", ["490000254W"], "US", "America/New_York"),
        ("90012", [], "US", "America/Los_Angeles"),
        ("60601", ["MTA:127"], "US", "America/Chicago"),
        ("80202", [], "US", "America/Denver"),
        ("85004", [], "US", "America/Phoenix"),
        # One the data doesn't have is New York's.
        ("99999", [], "US", "America/New_York"),
        ("", ["MTA:127"], None, "America/New_York"),
        # LA Metro's stops are in Los Angeles: a screen with them and no ZIP code keeps Pacific time.
        ("", ["LAMETRO:bus:3976", "MTA:127"], None, "America/Los_Angeles"),
        ("", ["LAMETRO:rail:80122S"], None, "America/Los_Angeles"),
        ("10036", ["LAMETRO:rail:80122S"], "US", "America/New_York"),
    ],
)
def test_the_config_time_zone_follows_postcode_then_first_stop(
    app, client, register_device, tmp_path, postcode, stop_ids, country, timezone
):
    app.config["GEODATA_DIR"] = str(new_york.write(tmp_path))
    device_id, _secret = register_device()
    _set_config(app, device_id, postcode=postcode, tfl_stop_ids=stop_ids)
    body = _config(app, device_id).get_json()

    assert body["notice_board"] == {"postcode": postcode or None, "country": country, "address": None}
    assert body["timezone"] == timezone


def _expire_codes(device_id):
    db.session.execute(
        update(PairingCode)
        .where(PairingCode.device_id == device_id)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    db.session.commit()


def _codes_for(device_id):
    return db.session.scalars(select(PairingCode.code).where(PairingCode.device_id == device_id)).all()


def test_issuing_a_code_purges_other_devices_expired_codes(app, register_device):
    abandoned_id, _ = register_device()
    waiting_id, _ = register_device("another-very-long-device-secret")
    new_id, _ = register_device("a-third-very-long-device-secret")
    _issue(app, abandoned_id)
    waiting_code = _issue(app, waiting_id)
    with app.app_context():
        _expire_codes(abandoned_id)

    _issue(app, new_id)

    with app.app_context():
        assert _codes_for(abandoned_id) == []
        assert _codes_for(waiting_id) == [waiting_code]  # a live code is left alone


def test_purge_keeps_a_code_up_to_its_expiry(app, register_device):
    """The purge uses redeem_code's cutoff, so a code that can still be redeemed is never deleted."""
    device_id, _ = register_device()
    other_id, _ = register_device("another-very-long-device-secret")
    code = _issue(app, device_id)
    expiry = datetime.now(UTC) + timedelta(minutes=1)
    with app.app_context():
        db.session.execute(update(PairingCode).where(PairingCode.code == code).values(expires_at=expiry))
        db.session.commit()

    with patch("broker.services.pairing.datetime") as mocked:
        mocked.now.return_value = expiry
        _issue(app, other_id)

    with app.app_context():
        assert _codes_for(device_id) == [code]


def test_the_config_switches_glowmarkt_on_but_never_sends_its_credentials(app, paired_client):
    client, device_id, _secret = paired_client
    client.post("/account", data={"glowmarkt_username": "someone@example.com", "glowmarkt_password": "hunter2"})
    client.post("/device", data={"energy_enabled": "on"})

    response = _config(app, device_id)

    assert response.get_json()["glowmarkt"] == {"enabled": True}
    assert b"someone@example.com" not in response.data
    assert b"hunter2" not in response.data


@pytest.mark.parametrize(
    "credentials",
    [
        {"username": "someone@example.com"},  # no password
        {"username": "  ", "password": "hunter2"},
        {"username": "someone@example.com", "password": "   "},
        {"username": "someone@example.com", "password_encrypted": "not-a-fernet-token"},  # won't decrypt
    ],
)
def test_the_config_leaves_glowmarkt_off_without_an_account_the_provider_can_use(
    app, client, register_device, credentials
):
    device_id, _secret = register_device()
    _set_config(app, device_id, energy_enabled=True)
    with app.app_context():
        creds = GlowmarktCredentials(user_id=account_of(device_id), **credentials)
        db.session.add(creds)
        db.session.commit()

    response = _config(app, device_id)

    assert response.status_code == 200
    assert response.get_json()["glowmarkt"] == {"enabled": False}


def test_pairing_spends_the_code(app, client, register_device):
    device_id, _secret = register_device()
    code = _issue(app, device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302

    with app.app_context():
        assert pairing.live_code(device_id) is None
        assert db.session.get_one(Device, device_id).paired_at
        assert db.session.scalar(select(func.count()).where(PairingCode.device_id == device_id)) == 0


def test_a_failed_pairing_attempt_does_not_mark_the_device_paired(app, client, register_device):
    device_id, _secret = register_device()
    _issue(app, device_id)

    client.post("/pair/add", data={"code": "WRONG1"})

    with app.app_context():
        assert db.session.get_one(Device, device_id).paired_at is None


def test_the_config_is_valid_with_no_location_postcode_or_stops(app, client, register_device):
    device_id, _secret = register_device()
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        config.weather_location, config.postcode, config.tfl_stop_ids = "", "", []
        db.session.commit()

    body = _config(app, device_id).get_json()

    TypeAdapter(ConfigResponse).validate_python(body)
    assert "setup_missing" not in body
    assert body["weather"] == {"location": "", "key": None}
    assert body["notice_board"] == {"postcode": None, "country": None, "address": None}
    assert body["arrivals"]["stops"] == []


def test_the_config_returns_the_saved_postcode(app, client, register_device):
    device_id, _secret = register_device()
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).postcode = "SW1A 1AA"
        db.session.commit()

    response = _config(app, device_id)
    assert response.get_json()["notice_board"] == {"postcode": "SW1A 1AA", "country": "GB", "address": None}


@pytest.mark.parametrize("design", ["columns", "timeline", "overview", "poster"])
def test_the_config_sends_the_weather_design(app, register_device, design):
    """As stored, whatever the screen's size: only an HD screen's renderer draws it, and the others ignore it."""
    device_id, _secret = register_device()
    _set_config(app, device_id, weather_design=design)

    assert _config(app, device_id).get_json()["style"]["weather"] == design


def test_the_config_sends_no_layout_by_default(app, register_device):
    """Null, the screen's default, for a screen whose owner never picked one."""
    device_id, _secret = register_device()

    assert _config(app, device_id).get_json()["style"]["layout"] is None


@pytest.mark.parametrize(
    "layout",
    [
        "classic",
        "masthead",
        "column",
        "lockscreen",
        "timeline",
        "board",
        "pages",
        "sidebar",
        "focus",
        "newspaper",
        "track",
        "ledger",
        "queue",
    ],
)
def test_the_config_sends_the_layout(app, register_device, layout):
    """As stored, whatever the screen's size: a renderer draws a layout its size doesn't have as its default."""
    device_id, _secret = register_device()
    _set_config(app, device_id, layout=layout)

    assert _config(app, device_id).get_json()["style"]["layout"] == layout


def test_the_config_returns_the_saved_orientation(app, client, register_device):
    device_id, _secret = register_device()
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).orientation = "horizontal"
        db.session.commit()

    response = _config(app, device_id)
    assert response.get_json()["style"]["orientation"] == "horizontal"


def test_register_stores_the_size_and_format_it_is_given(app, client):
    response = client.post(
        "/api/devices/register",
        json={"secret": "display-secret-0123456789", "width": 1080, "height": 1920, "format": "mono-1bpp-packed"},
    )
    with app.app_context():
        config = db.session.get_one(DeviceConfig, response.get_json()["device_id"])
        assert (config.width, config.height, config.format) == (1080, 1920, "mono-1bpp-packed")


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"width": 100},
        {"height": 100},
        {"width": 100, "height": 0},
        {"width": "100", "height": 100},
        {"width": True, "height": 100},
        {"width": 1.5, "height": 100},
    ],
)
def test_register_rejects_a_missing_or_bad_screen_size(client, extra):
    response = client.post(
        "/api/devices/register", json={"secret": "display-secret-0123456789", "format": "mono-1bpp-packed", **extra}
    )
    assert response.status_code == 400


@pytest.mark.parametrize("frame_format", ["mono-1bpp-packed", "png"])
def test_the_config_sends_the_frame_format_the_screen_registered_with(app, client, frame_format):
    response = client.post(
        "/api/devices/register",
        json={"secret": "display-secret-0123456789", "width": 800, "height": 480, "format": frame_format},
    )
    assert response.status_code == 201
    config = _config(app, response.get_json()["device_id"]).get_json()
    assert (config["width"], config["height"], config["format"]) == (800, 480, frame_format)
    assert config["style"]["orientation"] == "vertical"


@pytest.mark.parametrize(
    "extra", [{}, {"format": None}, {"format": ""}, {"format": "PNG"}, {"format": "1bpp"}, {"format": ["png"]}]
)
def test_register_rejects_a_missing_or_unknown_frame_format(app, client, extra):
    secret = "display-secret-0123456789"
    response = client.post("/api/devices/register", json={"secret": secret, "width": 480, "height": 800, **extra})
    assert response.status_code == 400
    # Missing, the view says which formats there are; an unknown one is refused by its schema, naming the field.
    assert response.get_json()["error"].startswith("format")
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(Device)) == 0


@pytest.mark.parametrize("style", ["airy", "hero", "card"])
def test_the_config_returns_the_saved_style_for_every_panel(app, client, register_device, style):
    """The one style every panel is drawn in."""
    device_id, _secret = register_device()
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).style = style
        db.session.commit()

    config = _config(app, device_id).get_json()
    assert config["style"]["drawing"] == style
    assert "style" not in config["spotify"]
    assert "style" not in config["notice_board"]


def test_the_config_returns_airy_for_a_new_device(app, register_device):
    device_id, _ = register_device()
    config = _config(app, device_id).get_json()
    assert config["style"]["drawing"] == "airy"


@pytest.mark.parametrize("clock_format", ["12h", "24h"])
def test_the_config_returns_the_clock_format_saved_on_the_website(app, paired_client, clock_format):
    client, device_id, _ = paired_client
    assert client.post("/device", data={"clock_format": clock_format}).status_code == 302

    response = _config(app, device_id)

    assert response.status_code == 200
    body = response.get_json()
    assert body["clock_format"] == clock_format
    assert TypeAdapter(ConfigResponse).validate_python(body).clock_format == clock_format
