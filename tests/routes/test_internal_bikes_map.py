"""The bikes map provider's internal API (broker/routes/internal/bikes_map.py): the positions it keeps maps for."""

from datetime import UTC, datetime

import pytest
from countdown_api import fixtures

from broker.db import db
from broker.models import Device, DeviceConfig
from broker.services import bike_share

TOKEN = "internal-token"
POSITIONS = "/internal/providers/bikes-map/positions"
MIDTOWN = fixtures.load("device_bikes.json")["devices"][0]["bikes_config"]
MIDTOWN_MEMBER = bike_share.member(MIDTOWN["position"]["latitude"], MIDTOWN["position"]["longitude"])
LONDON = {"enabled": True, "position": {"latitude": 51.50072, "longitude": -0.12463}}
LONDON_MEMBER = bike_share.member(51.50072, -0.12463)


def _add_touchscreen(app, device_id: str, bikes, *, paired: bool = True) -> None:
    with app.app_context():
        device = Device(
            device_id=device_id,
            type="touchscreen",
            created_at=datetime.now(UTC),
            paired_at=datetime.now(UTC) if paired else None,
            owner="user-1" if paired else None,
            display_secret_hash=f"hash-of-{device_id}",
        )
        device.config = DeviceConfig(postcode="", bikes=bikes)
        db.session.add(device)
        db.session.commit()


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


def _get(internal, token: str | None = TOKEN):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return internal.get(POSITIONS, headers=headers)


def test_the_positions_are_every_bike_share_position_sorted(app, internal):
    _add_touchscreen(app, "aaaaaaaaaaaa", MIDTOWN)
    _add_touchscreen(app, "bbbbbbbbbbbb", LONDON)

    response = _get(internal)

    assert response.status_code == 200
    assert response.get_json() == {"positions": sorted([MIDTOWN_MEMBER, LONDON_MEMBER])}
    assert response.headers["Cache-Control"] == "no-store"


def test_two_touchscreens_round_one_position_are_one_position(app, internal):
    _add_touchscreen(app, "aaaaaaaaaaaa", MIDTOWN)
    _add_touchscreen(
        app, "bbbbbbbbbbbb", {"enabled": True, "position": {"latitude": 40.758031, "longitude": -73.98547}}
    )

    assert _get(internal).get_json() == {"positions": [MIDTOWN_MEMBER]}


def test_only_paired_touchscreens_with_bike_share_on_have_a_position(app, internal):
    _add_touchscreen(app, "aaaaaaaaaaaa", {"enabled": False, "position": MIDTOWN["position"]})
    _add_touchscreen(app, "bbbbbbbbbbbb", LONDON, paired=False)
    _add_touchscreen(app, "cccccccccccc", None)

    response = _get(internal)

    assert response.status_code == 200
    assert response.get_json() == {"positions": []}


def test_no_touchscreens_is_no_positions(internal):
    response = _get(internal)

    assert response.status_code == 200
    assert response.get_json() == {"positions": []}


@pytest.mark.parametrize("token", [None, "wrong"])
def test_a_missing_or_wrong_token_is_401_and_says_nowhere(app, internal, token):
    _add_touchscreen(app, "aaaaaaaaaaaa", MIDTOWN)

    response = _get(internal, token)

    assert response.status_code == 401
    assert response.get_json() == {"error": "unauthorized"}
    assert "40.75" not in response.get_data(as_text=True)


def test_with_no_token_set_its_off(app, internal):
    app.config["INTERNAL_API_TOKEN"] = ""

    assert _get(internal).status_code == 503
