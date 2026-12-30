"""Test what a touchscreen signs its owner in to Spotify with: the phone leaves it, the touchscreen fetches it once.

Spotify's passwordless sign-in takes an email, and emails or texts a six-digit code. The owner types both into the
phone wizard (POST /device/<id>/setup/api/spotify/login-email and login-code), and the touchscreen fetches each (GET
/api/devices/spotify/login-email and login-code) to sign them in on its own screen. Each is answered once, short-lived,
encrypted at rest and never logged; a touchscreen is only ever answered what was left for it.
"""

import logging
from datetime import UTC, datetime

import pytest
from countdown_api.models import SpotifyLoginCode, SpotifyLoginEmail
from cryptography.fernet import Fernet
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect

from broker.db import db
from broker.models import Device, SpotifyLogin
from broker.services import pairing
from tests.conftest import USER
from tests.routes.test_touchscreens import SECRET, TOUCHSCREEN, _auth, _paired, _register, _registered

VALUES = {
    "code": TOUCHSCREEN["spotify_login_code"]["code"],
    "email": TOUCHSCREEN["spotify_login_email"]["email"],
}
CODE = VALUES["code"]
OTHER_VALUES = {"code": "654321", "email": "grace@example.com"}

both_kinds = pytest.mark.parametrize("kind", ["code", "email"])


def _fetch_url(kind):
    return f"/api/devices/spotify/login-{kind}"


def _deposit(client, device_id, kind="code", value=None, site="same-origin"):
    """Deposit one as the phone wizard does: JSON, from the site's own page, with the owner's login."""
    return client.post(
        f"/device/{device_id}/setup/api/spotify/login-{kind}",
        json={kind: VALUES[kind] if value is None else value},
        headers={"Sec-Fetch-Site": site},
    )


def _fetch(client, kind="code", secret=SECRET):
    return client.get(_fetch_url(kind), headers=_auth(secret))


def _left():
    """Return every row, whoever's."""
    return db.session.scalars(db.select(SpotifyLogin)).all()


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


# --- the fetch routes -------------------------------------------------------------------------------


@both_kinds
def test_the_fetch_needs_the_devices_secret(app, client, kind):
    _paired(app, client)

    assert client.get(_fetch_url(kind)).status_code == 401
    assert _fetch(client, kind, secret="not-the-devices-secret").status_code == 401


@both_kinds
def test_an_unpaired_touchscreen_or_an_epaper_screen_has_none(app, client, kind):
    _registered(app, client)
    epaper = TOUCHSCREEN["epaper_registration"]["secret"]
    assert _register(client, TOUCHSCREEN["epaper_registration"]).status_code == 201
    assert epaper != SECRET

    for secret in (SECRET, epaper):
        assert _fetch(client, kind, secret=secret).status_code == 409


@both_kinds
def test_a_touchscreen_with_none_waiting_keeps_polling(app, client, kind):
    _paired(app, client)

    assert _fetch(client, kind).status_code == 404


# --- depositing -------------------------------------------------------------------------------------


@both_kinds
def test_the_deposit_needs_the_owners_login_from_the_sites_own_page(app, client, anonymous_client, kind):
    device_id = _paired(app, client)

    # Not signed in through the login proxy.
    assert _deposit(anonymous_client, device_id, kind).status_code == 401
    # Signed in, but a POST that didn't come from this site's own page.
    assert _deposit(client, device_id, kind, site="cross-site").status_code == 403
    # Not one of the signed-in person's devices.
    assert _deposit(client, "ffffffffffff", kind).status_code == 404


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        *(("code", typed) for typed in ("", "49205", "4920570", "49205a", "abcdef")),
        *(
            ("email", typed)
            for typed in ("", "ada", "@example.com", "ada@", "a b@example.com", "ada@ex\nample.com", "å@example.com")
        ),
        ("email", f"{'a' * 250}@b.no"),
    ],
)
def test_what_cant_be_one_is_invalid(app, client, kind, typed):
    device_id = _paired(app, client)

    response = _deposit(client, device_id, kind, typed)

    assert response.status_code == 422
    assert response.get_json()["error"] == "invalid"
    with app.app_context():
        assert _left() == []


# --- relaying ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "model"), [("code", SpotifyLoginCode), ("email", SpotifyLoginEmail)])
def test_what_the_owner_left_relays_to_the_touchscreen_once(app, client, kind, model):
    device_id = _paired(app, client)

    # The owner may paste it with spaces; the server trims it.
    assert _deposit(client, device_id, kind, f" {VALUES[kind]} ").status_code == 204

    response = _fetch(client, kind)
    assert response.status_code == 200
    assert response.get_json() == TOUCHSCREEN[f"spotify_login_{kind}"]
    model.model_validate(response.get_json())
    assert response.headers["Cache-Control"] == "no-store"
    # Once answered it's gone, so the next ask is a 404.
    assert _fetch(client, kind).status_code == 404
    with app.app_context():
        assert _left() == []


def test_the_email_and_the_code_are_left_and_taken_apart(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id, "email")
    assert _fetch(client, "code").status_code == 404
    _deposit(client, device_id, "code")

    assert _fetch(client, "email").get_json() == {"email": VALUES["email"]}
    assert _fetch(client, "code").get_json() == {"code": CODE}


@both_kinds
def test_depositing_again_replaces_it(app, client, kind):
    device_id = _paired(app, client)
    _deposit(client, device_id, kind)
    assert _deposit(client, device_id, kind, OTHER_VALUES[kind]).status_code == 204

    # Replaced, not added alongside: one row, holding the newer one, until a fetch consumes it.
    with app.app_context():
        assert len(_left()) == 1
    assert _fetch(client, kind).get_json() == {kind: OTHER_VALUES[kind]}


@both_kinds
def test_it_is_encrypted_at_rest_and_never_logged(app, client, caplog, kind):
    device_id = _paired(app, client)

    with caplog.at_level(logging.DEBUG):
        deposited = _deposit(client, device_id, kind)
        with app.app_context():
            stored = db.session.get_one(SpotifyLogin, (device_id, kind)).value_encrypted
        fetched = _fetch(client, kind)

    assert deposited.status_code == 204
    assert fetched.status_code == 200
    assert VALUES[kind] not in stored
    assert VALUES[kind] not in deposited.get_data(as_text=True)
    assert VALUES[kind] not in caplog.text


def test_a_code_that_wont_decrypt_is_as_good_as_none(app, client, caplog):
    device_id = _paired(app, client)
    with app.app_context():
        # Encrypted under another CREDENTIAL_ENCRYPTION_KEY.
        elsewhere = Fernet(Fernet.generate_key()).encrypt(CODE.encode()).decode()
        db.session.add(
            SpotifyLogin(
                device_id=device_id, kind="code", value_encrypted=elsewhere, expires_at=datetime(2999, 1, 1, tzinfo=UTC)
            )
        )
        db.session.commit()

    with caplog.at_level(logging.WARNING):
        response = _fetch(client)

    assert response.status_code == 404
    assert "won't decrypt" in caplog.text
    # Dropped, so it isn't tried again.
    with app.app_context():
        assert _left() == []


def test_a_lapsed_code_is_gone(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        db.session.get_one(SpotifyLogin, (device_id, "code")).expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        db.session.commit()

    assert _fetch(client).status_code == 404
    with app.app_context():
        assert _left() == []


@both_kinds
def test_a_touchscreen_is_never_sent_what_was_left_for_another(app, client, kind):
    device_id = _paired(app, client)
    _deposit(client, device_id, kind)
    other = _other_touchscreen(app, client)

    response = _fetch(client, kind, secret=other)
    assert response.status_code == 404
    assert VALUES[kind] not in response.get_data(as_text=True)


# --- forgetting -------------------------------------------------------------------------------------


def _deposit_both(client, device_id):
    for kind in VALUES:
        assert _deposit(client, device_id, kind).status_code == 204


def test_a_touchscreen_that_changes_hands_loses_both(app, client):
    device_id = _paired(app, client)
    _deposit_both(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), "new-owner") == device_id
        assert _left() == []


def test_pairing_again_as_the_same_owner_keeps_the_code(app, client):
    device_id = _paired(app, client)
    _deposit(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), USER) == device_id

    assert _fetch(client).get_json() == {"code": CODE}


def test_unpairing_from_the_command_line_drops_both(app, client, cli):
    device_id = _paired(app, client)
    _deposit_both(client, device_id)

    assert cli("unpair", device_id).exit_code == 0

    with app.app_context():
        assert _left() == []


def test_forgetting_a_device_takes_both(app, client):
    device_id = _paired(app, client)
    _deposit_both(client, device_id)
    with app.app_context():
        db.session.delete(db.session.get_one(Device, device_id))
        db.session.commit()

        assert _left() == []


# --- the migration ----------------------------------------------------------------------------------


def test_the_migration_replaces_the_codes_table_and_puts_it_back(app):
    with app.app_context():
        assert "spotify_logins" in inspect(db.engine).get_table_names()
        downgrade(revision="0063")
        tables = inspect(db.engine).get_table_names()
        assert "spotify_logins" not in tables
        assert "spotify_login_codes" in tables
        upgrade()
        tables = inspect(db.engine).get_table_names()
        assert "spotify_logins" in tables
        assert "spotify_login_codes" not in tables
