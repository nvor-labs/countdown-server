"""Test a touchscreen's one-time Spotify login code: the phone leaves it, the touchscreen fetches it once.

Spotify's passwordless sign-in emails or texts the owner a six-digit code. They type it into the phone wizard (POST
/device/<id>/setup/api/spotify/login-code), and the touchscreen fetches it (GET /api/devices/spotify/login-code) to
finish signing a person in, instead of a code to scan. The code is single-use, short-lived, encrypted at rest and
never logged; a touchscreen is only ever answered the code left for it.
"""

import logging
from datetime import UTC, datetime

from countdown_api.models import SpotifyLoginCode
from cryptography.fernet import Fernet
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect

from broker.db import db
from broker.models import Device
from broker.models import SpotifyLoginCode as LoginCodeRow
from broker.services import pairing
from tests.conftest import USER
from tests.routes.test_touchscreens import SECRET, TOUCHSCREEN, _auth, _paired, _register, _registered

FETCH_URL = "/api/devices/spotify/login-code"
CODE = TOUCHSCREEN["spotify_login_code"]["code"]


def _deposit(client, device_id, code=CODE):
    """Deposit the code as the phone wizard does: JSON, from the site's own page, with the owner's login."""
    return client.post(
        f"/device/{device_id}/setup/api/spotify/login-code",
        json={"code": code},
        headers={"Sec-Fetch-Site": "same-origin"},
    )


def _fetch(client, secret=SECRET):
    return client.get(FETCH_URL, headers=_auth(secret))


def _other_touchscreen(app, client):
    """Register and pair a second touchscreen, someone else's; return its secret."""
    secret = "another-touchscreens-secret-0001"
    response = _register(client, {**TOUCHSCREEN["registration"], "secret": secret})
    assert response.status_code == 201
    with app.app_context():
        device = db.session.get_one(Device, response.get_json()["device_id"])
        device.owner = "someone-else"
        device.paired_at = datetime.now(UTC)
        db.session.commit()
    return secret


# --- the fetch route --------------------------------------------------------------------------------


def test_the_fetch_needs_the_devices_secret(app, client):
    _paired(app, client)

    assert client.get(FETCH_URL).status_code == 401
    assert _fetch(client, secret="not-the-devices-secret").status_code == 401


def test_an_unpaired_touchscreen_or_an_epaper_screen_has_no_login_code(app, client):
    _registered(app, client)
    epaper = TOUCHSCREEN["epaper_registration"]["secret"]
    assert _register(client, TOUCHSCREEN["epaper_registration"]).status_code == 201
    assert epaper != SECRET

    for secret in (SECRET, epaper):
        assert _fetch(client, secret=secret).status_code == 409


def test_a_touchscreen_with_no_code_waiting_keeps_polling(app, client):
    _paired(app, client)

    assert _fetch(client).status_code == 404


# --- depositing it ----------------------------------------------------------------------------------


def test_the_deposit_needs_the_owners_login_from_the_sites_own_page(app, client, anonymous_client):
    device_id = _paired(app, client)

    # Not signed in through the login proxy.
    assert (
        anonymous_client.post(
            f"/device/{device_id}/setup/api/spotify/login-code",
            json={"code": CODE},
            headers={"Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 401
    )
    # Signed in, but a POST that didn't come from this site's own page.
    assert (
        client.post(
            f"/device/{device_id}/setup/api/spotify/login-code",
            json={"code": CODE},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    # Not one of the signed-in person's devices.
    assert _deposit(client, "ffffffffffff").status_code == 404


def test_a_code_that_isnt_six_digits_is_invalid(app, client):
    device_id = _paired(app, client)

    for code in ("", "49205", "4920570", "49205a", "abcdef"):
        response = _deposit(client, device_id, code)
        assert response.status_code == 422
        assert response.get_json()["error"] == "invalid"
    with app.app_context():
        assert db.session.get(LoginCodeRow, device_id) is None


# --- relaying it ------------------------------------------------------------------------------------


def test_the_owners_code_relays_to_the_touchscreen_once(app, client):
    device_id = _paired(app, client)

    # The owner may paste it with spaces; the server trims it.
    assert _deposit(client, device_id, f" {CODE} ").status_code == 204

    response = _fetch(client)
    assert response.status_code == 200
    assert response.get_json() == TOUCHSCREEN["spotify_login_code"]
    assert SpotifyLoginCode.model_validate(response.get_json()).code == CODE
    assert response.headers["Cache-Control"] == "no-store"
    # Single-use: once answered it's gone, so the next ask is a 404.
    assert _fetch(client).status_code == 404
    with app.app_context():
        assert db.session.get(LoginCodeRow, device_id) is None


def test_depositing_again_replaces_the_code(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    assert _deposit(client, device_id, "654321").status_code == 204

    # Replaced, not added alongside: one row, holding the newer code, until a fetch consumes it.
    with app.app_context():
        assert len(db.session.scalars(db.select(LoginCodeRow)).all()) == 1
    assert _fetch(client).get_json() == {"code": "654321"}


def test_the_code_is_encrypted_at_rest_and_never_logged(app, client, caplog):
    device_id = _paired(app, client)

    with caplog.at_level(logging.DEBUG):
        deposited = _deposit(client, device_id)
        fetched = _fetch(client)

    assert deposited.status_code == 204
    assert fetched.status_code == 200
    assert CODE not in deposited.get_data(as_text=True)
    assert CODE not in caplog.text


def test_the_code_is_stored_encrypted(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)

    with app.app_context():
        assert CODE not in db.session.get_one(LoginCodeRow, device_id).code_encrypted


def test_a_code_that_wont_decrypt_is_as_good_as_none(app, client, caplog):
    device_id = _paired(app, client)
    with app.app_context():
        # Encrypted under another CREDENTIAL_ENCRYPTION_KEY.
        elsewhere = Fernet(Fernet.generate_key()).encrypt(CODE.encode()).decode()
        db.session.add(
            LoginCodeRow(device_id=device_id, code_encrypted=elsewhere, expires_at=datetime(2999, 1, 1, tzinfo=UTC))
        )
        db.session.commit()

    with caplog.at_level(logging.WARNING):
        response = _fetch(client)

    assert response.status_code == 404
    assert "won't decrypt" in caplog.text
    # Dropped, so it isn't tried again.
    with app.app_context():
        assert db.session.get(LoginCodeRow, device_id) is None


def test_a_lapsed_code_is_gone(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        db.session.get_one(LoginCodeRow, device_id).expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        db.session.commit()

    assert _fetch(client).status_code == 404
    with app.app_context():
        assert db.session.get(LoginCodeRow, device_id) is None


def test_a_touchscreen_is_never_sent_a_code_left_for_another(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    other = _other_touchscreen(app, client)

    response = _fetch(client, secret=other)
    assert response.status_code == 404
    assert CODE not in response.get_data(as_text=True)


# --- forgetting -------------------------------------------------------------------------------------


def test_a_touchscreen_that_changes_hands_loses_its_code(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), "new-owner") == device_id
        assert db.session.get(LoginCodeRow, device_id) is None


def test_pairing_again_as_the_same_owner_keeps_the_code(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), USER) == device_id

    assert _fetch(client).get_json() == {"code": CODE}


def test_unpairing_from_the_command_line_drops_the_code(app, client, cli):
    device_id = _paired(app, client)
    _deposit(client, device_id)

    assert cli("unpair", device_id).exit_code == 0

    with app.app_context():
        assert db.session.get(LoginCodeRow, device_id) is None


def test_forgetting_a_device_takes_its_code(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        db.session.delete(db.session.get_one(Device, device_id))
        db.session.commit()

        assert db.session.scalars(db.select(LoginCodeRow)).all() == []


# --- the migration ----------------------------------------------------------------------------------


def test_the_migration_adds_and_removes_the_table(app):
    with app.app_context():
        assert "spotify_login_codes" in inspect(db.engine).get_table_names()
        downgrade(revision="0062")
        assert "spotify_login_codes" not in inspect(db.engine).get_table_names()
        upgrade()
        assert "spotify_login_codes" in inspect(db.engine).get_table_names()
