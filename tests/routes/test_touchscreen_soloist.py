"""Test a touchscreen's Spotify Soloist API key: one for each touchscreen, its owner's, saved from the phone wizard.

Soloist runs on the touchscreen's Pi and takes a key at every start. The owner pastes it on their phone in the setup
wizard's key step (POST /device/<id>/setup/api/soloist-key), during the setup or after it, or makes it on the
touchscreen, which saves it itself (PUT /api/devices/soloist/key), and the touchscreen asks
whether it has one (GET /api/devices/soloist) and for the key itself (GET /api/devices/soloist/key). A touchscreen is
only ever sent the key saved for it, as registering a device is open to anyone.
"""

import logging
from datetime import UTC, datetime

from countdown_api.models import SoloistApiKey, SoloistKeyStatus
from cryptography.fernet import Fernet
from flask_migrate import downgrade, upgrade

from broker.db import db
from broker.models import Device, SoloistKey
from broker.services import pairing, soloist
from tests.conftest import USER
from tests.routes.test_touchscreens import SECRET, TOUCHSCREEN, _auth, _paired, _register, _registered

STATUS_URL = "/api/devices/soloist"
KEY_URL = "/api/devices/soloist/key"
KEY = TOUCHSCREEN["soloist_key"]["api_key"]


def _save(client, device_id, key=KEY):
    """Save the touchscreen's key as the phone wizard does: JSON, from the site's own page, with the owner's login."""
    return client.post(
        f"/device/{device_id}/setup/api/soloist-key",
        json={"api_key": key},
        headers={"Sec-Fetch-Site": "same-origin"},
    )


def _saved(client, device_id, key=KEY):
    assert _save(client, device_id, key).status_code == 204


def _key(client, secret=SECRET):
    return client.get(KEY_URL, headers=_auth(secret))


def _has_key(client, secret=SECRET):
    response = client.get(STATUS_URL, headers=_auth(secret))
    assert response.status_code == 200
    return SoloistKeyStatus.model_validate(response.get_json()).saved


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


# --- the routes -------------------------------------------------------------------------------------


def test_every_route_needs_the_devices_secret(app, client):
    _paired(app, client)

    assert client.get(STATUS_URL).status_code == 401
    assert client.get(KEY_URL).status_code == 401
    assert _key(client, secret="not-the-devices-secret").status_code == 401


def test_an_unpaired_touchscreen_or_an_epaper_screen_has_no_key(app, client):
    _registered(app, client)
    epaper = TOUCHSCREEN["epaper_registration"]["secret"]
    assert _register(client, TOUCHSCREEN["epaper_registration"]).status_code == 201
    assert epaper != SECRET

    for secret in (SECRET, epaper):
        assert client.get(STATUS_URL, headers=_auth(secret)).status_code == 409
        assert _key(client, secret=secret).status_code == 409


def test_the_codes_and_the_peoples_keys_are_gone(app, client):
    _paired(app, client)

    assert client.post(f"{STATUS_URL}/codes", json={"person": "wizzler"}, headers=_auth()).status_code in {404, 405}
    assert client.get(f"{STATUS_URL}/keys", headers=_auth()).status_code == 404
    assert client.delete(f"{STATUS_URL}/keys/wizzler", headers=_auth()).status_code == 404
    assert client.get("/soloist", query_string={"code": "f" * 32}).status_code == 404


# --- saving it --------------------------------------------------------------------------------------


def _save_from_the_touchscreen(client, key=KEY, secret=SECRET):
    return client.put(KEY_URL, json={"api_key": key}, headers=_auth(secret))


def test_the_touchscreen_saves_a_key_made_on_its_own_screen(app, client, caplog):
    device_id = _paired(app, client)
    _saved(client, device_id, "the-key-from-the-phone")

    with caplog.at_level(logging.DEBUG):
        saved = _save_from_the_touchscreen(client, f" {KEY}\n")

    assert (saved.status_code, saved.get_data()) == (204, b"")
    assert _key(client).get_json() == TOUCHSCREEN["soloist_key"]
    assert KEY not in caplog.text


def test_a_touchscreen_saves_no_key_that_cant_be_one(app, client):
    _paired(app, client)

    for key in ("", " ", "two words", "k" * (soloist.MAX_KEY + 1), "nøkkel"):
        assert _save_from_the_touchscreen(client, key).status_code == 400
    assert client.put(KEY_URL, json={"key": KEY}, headers=_auth()).status_code == 400

    assert _has_key(client) is False


def test_only_a_paired_touchscreen_saves_its_own_key(app, client):
    _registered(app, client)
    assert _save_from_the_touchscreen(client).status_code == 409
    epaper = TOUCHSCREEN["epaper_registration"]["secret"]
    assert _register(client, TOUCHSCREEN["epaper_registration"]).status_code == 201
    assert _save_from_the_touchscreen(client, secret=epaper).status_code == 409
    assert client.put(KEY_URL, json={"api_key": KEY}).status_code == 401
    assert _save_from_the_touchscreen(client, secret="not-the-devices-secret").status_code == 401


def test_a_touchscreen_with_no_key_says_so(app, client):
    _paired(app, client)

    assert _has_key(client) is False
    assert _key(client).status_code == 404


def test_the_owners_key_is_saved_and_the_touchscreen_gets_it_as_the_contract_has_it(app, client):
    device_id = _paired(app, client)

    saved = _save(client, device_id, f" {KEY}\n")

    assert saved.status_code == 204
    assert KEY not in saved.get_data(as_text=True)
    status = client.get(STATUS_URL, headers=_auth())
    assert status.get_json() == TOUCHSCREEN["soloist_key_status"]
    assert KEY not in status.get_data(as_text=True)
    response = _key(client)
    assert response.status_code == 200
    assert response.get_json() == TOUCHSCREEN["soloist_key"]
    assert SoloistApiKey.model_validate(response.get_json()).api_key == KEY
    assert response.headers["Cache-Control"] == "no-store"


def test_saving_again_replaces_the_key(app, client):
    device_id = _paired(app, client)
    _saved(client, device_id)
    _saved(client, device_id, "a-newer-key")

    assert _key(client).get_json() == {"api_key": "a-newer-key"}
    with app.app_context():
        assert len(db.session.scalars(db.select(SoloistKey)).all()) == 1


def test_a_touchscreen_is_never_sent_a_key_saved_for_another(app, client):
    device_id = _paired(app, client)
    _saved(client, device_id)
    other = _other_touchscreen(app, client)

    # Anyone can register a device and ask for a key: it gets only what was saved for it.
    response = _key(client, secret=other)
    assert response.status_code == 404
    assert KEY not in response.get_data(as_text=True)
    assert _has_key(client, other) is False


def test_the_key_is_encrypted_at_rest_and_never_logged(app, client, caplog):
    device_id = _paired(app, client)
    with caplog.at_level(logging.DEBUG):
        _saved(client, device_id)
        assert _key(client).status_code == 200

    assert KEY not in caplog.text
    with app.app_context():
        assert KEY not in db.session.get_one(SoloistKey, device_id).key_encrypted


def test_a_key_that_wont_decrypt_is_as_good_as_none(app, client, caplog):
    device_id = _paired(app, client)
    with app.app_context():
        # Saved under another CREDENTIAL_ENCRYPTION_KEY.
        elsewhere = Fernet(Fernet.generate_key()).encrypt(b"k").decode()
        db.session.add(SoloistKey(device_id=device_id, key_encrypted=elsewhere))
        db.session.commit()

    with caplog.at_level(logging.WARNING):
        response = _key(client)

    assert response.status_code == 404
    assert "won't decrypt" in caplog.text


# --- forgetting -------------------------------------------------------------------------------------


def test_a_touchscreen_that_changes_hands_loses_its_key(app, client):
    device_id = _paired(app, client)
    _saved(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), "new-owner") == device_id

    assert _key(client).status_code == 404
    assert _has_key(client) is False


def test_pairing_again_as_the_same_owner_keeps_the_key(app, client):
    device_id = _paired(app, client)
    _saved(client, device_id)
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(device_id), USER) == device_id

    assert _key(client).get_json() == {"api_key": KEY}


def test_unpairing_from_the_command_line_drops_the_key(app, client, cli):
    device_id = _paired(app, client)
    _saved(client, device_id)

    assert cli("unpair", device_id).exit_code == 0

    with app.app_context():
        assert not soloist.has_key(device_id)


def test_forgetting_a_device_takes_its_key(app, client):
    device_id = _paired(app, client)
    _saved(client, device_id)
    with app.app_context():
        db.session.delete(db.session.get_one(Device, device_id))
        db.session.commit()

        assert db.session.scalars(db.select(SoloistKey)).all() == []


# --- the migration ----------------------------------------------------------------------------------


def test_the_migration_keeps_each_touchscreens_newest_key_and_marks_setups_past_spotify(app):
    with app.app_context():
        for device_id in ("keyed", "coded", "finished", "fresh"):
            db.session.add(Device(device_id=device_id, type="touchscreen", created_at=datetime.now(UTC)))
        db.session.commit()
        downgrade(revision="0053")
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO soloist_keys (device_id, person, key_encrypted) VALUES "
                "('keyed', 'zed', 'older'), ('keyed', 'ada', 'newer')"
            )
            # A touchscreen that asked for a code had its Spotify sign-in, though no key was saved with it.
            conn.exec_driver_sql(
                "INSERT INTO soloist_codes (code, device_id, person, expires_at) VALUES "
                "('c0de', 'coded', 'bo', '2026-12-10 00:00:00')"
            )
            conn.exec_driver_sql(
                "INSERT INTO touchscreen_setups (device_id, finished_at) VALUES "
                "('keyed', NULL), ('coded', NULL), ('finished', '2026-12-10 00:00:00'), ('fresh', NULL)"
            )
        upgrade()
        with db.engine.connect() as conn:
            keys = conn.exec_driver_sql("SELECT device_id, key_encrypted FROM soloist_keys").all()
            setups = conn.exec_driver_sql(
                "SELECT device_id, spotify_signed_in FROM touchscreen_setups ORDER BY device_id"
            ).all()
        # The key saved last, though its person sorts first.
        assert keys == [("keyed", "newer")]
        assert setups == [("coded", 1), ("finished", 1), ("fresh", 0), ("keyed", 1)]
