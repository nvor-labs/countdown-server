"""The parcel provider's internal API (broker/routes/internal/parcel.py): GET /internal/providers/parcel/targets."""

from datetime import UTC, datetime

import pytest

from broker.db import db
from broker.models import Device, DeviceConfig, ParcelKey
from tests.conftest import account_of
from tests.query_count import count_queries

TOKEN = "internal-token"
PATH = "/internal/providers/parcel/targets"
NOW = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)
KEY = "parcel-key-1234567890-secret"


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


def get(internal, token=TOKEN):
    return internal.get(PATH, headers={"Authorization": f"Bearer {token}"})


def add_screen(device_id, *, enabled=True, key=KEY, owned=True, **config):
    """Add a screen with parcels `enabled`, its owner's Parcel `key` (None: none saved), in an app context."""
    db.session.add(Device(device_id=device_id, created_at=NOW))
    db.session.add(DeviceConfig(device_id=device_id, parcels_enabled=enabled, **config))
    db.session.flush()
    if owned:
        user_id = account_of(device_id)
        if key is not None:
            db.session.add(ParcelKey(user_id=user_id, key=key))
    db.session.commit()


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", f"Basic {TOKEN}"])
def test_a_missing_or_wrong_token_is_401(internal, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = internal.get(PATH, headers=headers)
    assert response.status_code == 401
    assert KEY not in response.get_data(as_text=True)


def test_with_no_token_set_it_is_503(internal, app):
    app.config["INTERNAL_API_TOKEN"] = ""
    assert get(internal).status_code == 503


def test_lists_each_screen_showing_parcels_with_its_owners_key_zone_and_window(internal, app):
    with app.app_context():
        add_screen("b-oslo", postcode="0150", parcels_days_ahead=2, parcels_kept_hours=24)
        add_screen("a-london", postcode="SW1A 1AA")

    response = get(internal)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {
        "targets": [
            {"device_id": "a-london", "api_key": KEY, "timezone": "Europe/London", "kept_hours": 4, "days_ahead": None},
            {"device_id": "b-oslo", "api_key": KEY, "timezone": "Europe/Oslo", "kept_hours": 24, "days_ahead": 2},
        ]
    }


def test_screens_off_unowned_or_without_a_key_are_left_out(internal, app):
    with app.app_context():
        add_screen("on")
        add_screen("off", enabled=False)
        add_screen("nokey", key=None)
        add_screen("unowned", owned=False)

    assert [t["device_id"] for t in get(internal).get_json()["targets"]] == ["on"]


def test_a_key_that_wont_decrypt_is_left_out_and_not_logged(internal, app, caplog):
    with app.app_context():
        add_screen("good")
        add_screen("broken")
        db.session.get_one(ParcelKey, account_of("broken")).key_encrypted = "not-a-fernet-token"
        db.session.commit()

    response = get(internal)

    assert response.status_code == 200
    assert [t["device_id"] for t in response.get_json()["targets"]] == ["good"]
    assert "broken" in caplog.text
    assert KEY not in caplog.text
    assert "not-a-fernet-token" not in caplog.text


def test_the_targets_take_the_same_few_queries_however_many_screens(internal, app):
    def queries_for(*device_ids):
        with app.app_context():
            for device_id in device_ids:
                add_screen(device_id)
            with count_queries(db.engine) as statements:
                assert get(internal).status_code == 200
        return len(statements)

    assert queries_for("a") == queries_for("b", "c", "d", "e")


def test_nothing_to_poll_is_an_empty_list(internal):
    assert get(internal).get_json() == {"targets": []}
