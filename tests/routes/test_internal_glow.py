"""The glow provider's internal API (broker/routes/internal/glow.py): the Glowmarkt accounts it fetches with.

The provider is countdown's (providers/src/countdown_providers/glow in nvor-labs/countdown), which asks this path.
"""

from datetime import UTC, datetime

import pytest

from broker.db import db
from broker.models import Device, DeviceConfig, GlowmarktCredentials
from tests.conftest import account_of

TOKEN = "internal-token"
PATH = "/internal/providers/glow/targets"
NOW = datetime(2026, 9, 25, 7, 10, tzinfo=UTC)


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


def get_targets(internal):
    response = internal.get(PATH, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    return response.get_json()


def add_device(
    app,
    device_id,
    *,
    username="me@example.com",
    password="hunter2",  # noqa: S107
    postcode="",
    energy_enabled=True,
    **creds,
):
    with app.app_context():
        db.session.add(Device(device_id=device_id, created_at=NOW))
        db.session.add(DeviceConfig(device_id=device_id, postcode=postcode, energy_enabled=energy_enabled))
        if username is not None:
            stored = GlowmarktCredentials(user_id=account_of(device_id), username=username, **creds)
            if password is not None:
                stored.password = password
            db.session.add(stored)
        db.session.commit()


def test_the_targets_are_the_devices_showing_energy_with_their_account_and_zone(app, internal):
    add_device(app, "london")
    add_device(app, "oslo", username="other@example.com", password="secret", postcode="0150")

    assert get_targets(internal) == {
        "targets": [
            {"device_id": "london", "username": "me@example.com", "password": "hunter2", "timezone": "Europe/London"},
            {"device_id": "oslo", "username": "other@example.com", "password": "secret", "timezone": "Europe/Oslo"},
        ]
    }


def test_devices_without_a_usable_account_or_the_energy_panel_are_left_out(app, internal):
    add_device(app, "no-account", username=None)
    add_device(app, "no-password", password=None)
    add_device(app, "blank-username", username="  ")
    add_device(app, "blank-password", password="  ")
    add_device(app, "energy-off", energy_enabled=False)
    add_device(app, "wanted")

    assert [t["device_id"] for t in get_targets(internal)["targets"]] == ["wanted"]


def test_a_password_that_wont_decrypt_is_logged_and_skipped(app, internal, caplog):
    """CREDENTIAL_ENCRYPTION_KEY changed, say: the device is named in the log, its account isn't."""
    add_device(app, "undecryptable", username="hidden@example.com", password=None, password_encrypted="not-fernet")
    add_device(app, "wanted")

    assert [t["device_id"] for t in get_targets(internal)["targets"]] == ["wanted"]
    assert "undecryptable" in caplog.text
    assert "hidden@example.com" not in caplog.text
    assert "not-fernet" not in caplog.text
    assert "hunter2" not in caplog.text


def test_no_targets_is_an_empty_list(internal):
    assert get_targets(internal) == {"targets": []}


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", TOKEN])
def test_a_missing_or_wrong_token_is_401(app, internal, authorization):
    add_device(app, "london")
    headers = {} if authorization is None else {"Authorization": authorization}

    response = internal.get(PATH, headers=headers)

    assert response.status_code == 401
    assert b"hunter2" not in response.data


def test_with_no_token_set_its_503(app, internal):
    add_device(app, "london")
    app.config["INTERNAL_API_TOKEN"] = ""

    response = internal.get(PATH, headers={"Authorization": "Bearer "})

    assert response.status_code == 503
    assert b"hunter2" not in response.data


def test_the_answer_isnt_cached(internal):
    response = internal.get(PATH, headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.headers["Cache-Control"] == "no-store"
