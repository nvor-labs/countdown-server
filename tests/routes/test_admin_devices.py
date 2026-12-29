"""Test touchscreens' update channels: the column, the config's update_channel, and the admin's routes and page.

Every touchscreen starts on stable. Its config answers the channel, read-only: neither a whole save (putConfig) nor a
section's (putConfigSection) changes it. Only an admin, a member of ADMIN_GROUP, moves one
(setTouchscreenUpdateChannel), and lists every touchscreen, paired or not (listAdminDevices).
"""

import logging
import time
from datetime import UTC, datetime

import pytest
from countdown_api import fixtures
from countdown_api.models import AdminDevices, AdminTouchscreen, UpdateChannelChange
from flask_migrate import downgrade, upgrade

from broker.db import db
from broker.models import Device
from broker.services import pairing
from tests.conftest import name_screen
from tests.routes.test_device_oauth_client import issuing
from tests.test_oauth import PERSON

TOUCHSCREEN = fixtures.load("touchscreen.json")
ADMIN_DEVICES = fixtures.load("admin_devices.json")
SECRET = TOUCHSCREEN["registration"]["secret"]
OTHER_SECRET = "another-touchscreens-secret-0123456789"
CONFIG_URL = "/api/devices/config"
DEVICES_URL = "/api/admin/devices"
ADMIN, ADMIN_GROUP = "admin-user", "admins"
DEVI_TOKEN = "devis-own-token"
# Devi's OAuth client in Pocket ID, as the server is told it (OAUTH_DEVI_CLIENT_ID).
DEVI_CLIENT = "devi"


def _channel_url(device_id):
    return f"{DEVICES_URL}/{device_id}/update-channel"


def _auth(secret=SECRET):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def admin_client(app):
    """Return a browser signed in as ADMIN, a member of the ADMIN_GROUP the server is set up with."""
    app.config["ADMIN_GROUP"] = ADMIN_GROUP
    client = app.test_client()
    client.environ_base["HTTP_REMOTE_SUB"] = ADMIN
    client.environ_base["HTTP_REMOTE_GROUPS"] = f"countdown, {ADMIN_GROUP}"
    return client


def _register(client, secret=SECRET, **extra):
    response = client.post("/api/devices/register", json={**TOUCHSCREEN["registration"], "secret": secret, **extra})
    assert response.status_code == 201
    return response.get_json()["device_id"]


def _paired(app, client, secret=SECRET):
    """Register a touchscreen and pair the client's user with it by a code; return its device id."""
    device_id = _register(client, secret)
    with app.app_context():
        name_screen(device_id)
        code = pairing.issue_code(device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302
    return device_id


def _channel_of(app, device_id):
    with app.app_context():
        return db.session.get_one(Device, device_id).update_channel


def _set_channel(app, device_id, channel):
    with app.app_context():
        db.session.get_one(Device, device_id).update_channel = channel
        db.session.commit()


# --- the column ----------------------------------------------------------------------------------


def test_every_device_starts_on_stable(app, client, register_device):
    touchscreen = _register(client)
    epaper, _ = register_device()

    assert _channel_of(app, touchscreen) == "stable"
    assert _channel_of(app, epaper) == "stable"


def test_0051_puts_every_touchscreen_already_registered_on_stable(app, client):
    with app.app_context():
        downgrade(revision="0050")
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO devices (device_id, created_at, type) VALUES ('0a1b2c3d4e5f', ?, 'touchscreen')",
                (datetime.now(UTC).isoformat(),),
            )
        upgrade()
        with db.engine.begin() as conn:
            channel = conn.exec_driver_sql(
                "SELECT update_channel FROM devices WHERE device_id = '0a1b2c3d4e5f'"
            ).scalar_one()
    assert channel == "stable"


# --- the config ----------------------------------------------------------------------------------


def test_a_touchscreens_config_answers_its_channel(app, client):
    device_id = _register(client)

    assert client.get(CONFIG_URL, headers=_auth()).get_json()["update_channel"] == "stable"
    _set_channel(app, device_id, "beta")
    assert client.get(CONFIG_URL, headers=_auth()).get_json()["update_channel"] == "beta"


def test_an_epaper_screens_config_has_no_channel(client):
    secret = TOUCHSCREEN["epaper_registration"]["secret"]
    assert client.post("/api/devices/register", json=TOUCHSCREEN["epaper_registration"]).status_code == 201

    assert "update_channel" not in client.get(CONFIG_URL, headers=_auth(secret)).get_json()


def test_a_whole_save_sending_its_channel_back_saves_the_rest(app, client):
    device_id = _paired(app, client)
    sent = {**client.get(CONFIG_URL, headers=_auth()).get_json(), "clock_format": "12h"}

    response = client.put(CONFIG_URL, json=sent, headers=_auth())

    assert response.status_code == 200
    assert response.get_json() == sent
    assert _channel_of(app, device_id) == "stable"


@pytest.mark.parametrize(("saved", "sent"), [("stable", "beta"), ("beta", "stable")])
def test_a_whole_save_never_changes_the_channel(app, client, saved, sent):
    """Not when it sends another, as one made before an admin's change does: the rest is saved, the channel kept."""
    device_id = _paired(app, client)
    _set_channel(app, device_id, saved)
    body = {**client.get(CONFIG_URL, headers=_auth()).get_json(), "clock_format": "12h", "update_channel": sent}

    response = client.put(CONFIG_URL, json=body, headers=_auth())

    assert response.status_code == 200
    assert response.get_json()["update_channel"] == saved
    assert response.get_json()["clock_format"] == "12h"
    assert _channel_of(app, device_id) == saved


def test_a_whole_save_with_a_channel_the_contract_doesnt_have_is_refused(app, client):
    device_id = _paired(app, client)
    body = {**client.get(CONFIG_URL, headers=_auth()).get_json(), "update_channel": "nightly"}

    assert client.put(CONFIG_URL, json=body, headers=_auth()).status_code == 400
    assert _channel_of(app, device_id) == "stable"


def test_the_channel_is_no_section_to_save(app, client):
    device_id = _paired(app, client)
    etag = client.get(CONFIG_URL, headers=_auth()).headers["ETag"]

    for headers in (_auth(), {}):
        response = client.put(
            f"{CONFIG_URL}/update_channel",
            json="beta",
            headers={**headers, "If-Match": etag},
            query_string={} if headers else {"device_id": device_id},
        )
        assert response.status_code == 404
    assert _channel_of(app, device_id) == "stable"


def test_a_sections_save_keeps_the_channel(app, client):
    device_id = _paired(app, client)
    _set_channel(app, device_id, "beta")
    etag = client.get(CONFIG_URL, headers=_auth()).headers["ETag"]

    response = client.put(
        f"{CONFIG_URL}/lyrics", json={"size": "large", "align": "center"}, headers={**_auth(), "If-Match": etag}
    )

    assert response.status_code == 200
    assert response.get_json()["update_channel"] == "beta"
    assert _channel_of(app, device_id) == "beta"


# --- who may -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url"), [("get", DEVICES_URL), ("put", _channel_url("0a1b2c3d4e5f")), ("get", "/admin")]
)
def test_the_admins_routes_need_a_login(app, anonymous_client, method, url):
    app.config["ADMIN_GROUP"] = ADMIN_GROUP

    response = getattr(anonymous_client, method)(url, json={"update_channel": "beta"} if method == "put" else None)

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("method", "url"), [("get", DEVICES_URL), ("put", _channel_url("0a1b2c3d4e5f")), ("get", "/admin")]
)
def test_the_admins_routes_are_a_403_for_anyone_else_signed_in(app, client, method, url):
    app.config["ADMIN_GROUP"] = ADMIN_GROUP
    client.environ_base["HTTP_REMOTE_GROUPS"] = "countdown, podcasts"

    response = getattr(client, method)(url, json={"update_channel": "beta"} if method == "put" else None)

    assert response.status_code == 403


def test_a_touchscreens_secret_doesnt_make_an_admin(app, anonymous_client):
    app.config["ADMIN_GROUP"] = ADMIN_GROUP
    _register(app.test_client())

    assert anonymous_client.get(DEVICES_URL, headers=_auth()).status_code == 401


def test_with_no_admin_group_set_no_one_is_an_admin(app, admin_client):
    app.config["ADMIN_GROUP"] = ""

    assert admin_client.get(DEVICES_URL).status_code == 403


def test_a_non_admin_cant_change_a_channel(app, client):
    app.config["ADMIN_GROUP"] = ADMIN_GROUP
    device_id = _paired(app, client)

    assert client.put(_channel_url(device_id), json={"update_channel": "beta"}).status_code == 403
    assert _channel_of(app, device_id) == "stable"


# --- the list ------------------------------------------------------------------------------------


def test_an_admin_lists_every_touchscreen_paired_or_not(app, client, admin_client, register_device):
    paired = _paired(app, client)
    with app.app_context():
        db.session.get_one(Device, paired).device_name = "Kitchen"
        db.session.commit()
    # Seen when it calls with its secret.
    assert client.get(CONFIG_URL, headers=_auth()).status_code == 200
    with app.app_context():
        seen = db.session.get_one(Device, paired).last_seen_at
    # Registered itself, with no name and no owner, and never seen since.
    unpaired = _register(app.test_client(), OTHER_SECRET)
    with app.app_context():
        db.session.get_one(Device, unpaired).last_seen_at = None
        db.session.commit()
    register_device()  # an e-paper screen, which isn't listed

    response = admin_client.get(DEVICES_URL)

    assert response.status_code == 200
    listed = AdminDevices.model_validate(response.get_json())
    assert [touchscreen.device_id for touchscreen in listed.touchscreens] == sorted([paired, unpaired])
    by_id = {touchscreen.device_id: touchscreen for touchscreen in listed.touchscreens}
    assert by_id[paired].name == "Kitchen"
    assert by_id[paired].paired
    assert by_id[paired].last_seen == seen is not None
    assert by_id[unpaired] == AdminTouchscreen(
        device_id=unpaired, name=None, paired=False, last_seen=None, update_channel="stable"
    )
    # Every field the contract's example has, and no more.
    assert all(set(entry) == set(ADMIN_DEVICES["changed"]) for entry in response.get_json()["touchscreens"])


def test_a_touchscreen_is_named_as_it_registered(app, admin_client):
    _register(app.test_client(), name="Hallway")

    assert admin_client.get(DEVICES_URL).get_json()["touchscreens"][0]["name"] == "Hallway"


def test_with_no_touchscreen_the_list_is_empty(admin_client):
    assert admin_client.get(DEVICES_URL).get_json() == {"touchscreens": []}


# --- changing a channel --------------------------------------------------------------------------


def test_an_admin_moves_an_unpaired_touchscreen_to_beta_and_its_config_says_so(app, admin_client):
    device_id = _register(app.test_client())
    with app.app_context():
        db.session.get_one(Device, device_id).last_seen_at = None
        db.session.commit()
    UpdateChannelChange.model_validate(ADMIN_DEVICES["change"])

    response = admin_client.put(_channel_url(device_id), json=ADMIN_DEVICES["change"])

    assert response.status_code == 200
    assert response.get_json() == {**ADMIN_DEVICES["changed"], "device_id": device_id}
    assert _channel_of(app, device_id) == "beta"
    assert admin_client.get(CONFIG_URL, headers=_auth()).get_json()["update_channel"] == "beta"


def test_an_admin_moves_a_touchscreen_back_to_stable(app, client, admin_client):
    device_id = _paired(app, client)
    _set_channel(app, device_id, "beta")

    response = admin_client.put(_channel_url(device_id), json={"update_channel": "stable"})

    assert response.status_code == 200
    assert response.get_json()["update_channel"] == "stable"
    assert _channel_of(app, device_id) == "stable"


def test_the_channel_its_on_already_is_a_200(app, admin_client):
    device_id = _register(app.test_client())

    response = admin_client.put(_channel_url(device_id), json={"update_channel": "stable"})

    assert response.status_code == 200
    assert _channel_of(app, device_id) == "stable"


@pytest.mark.parametrize("body", [{"update_channel": "nightly"}, {}, {"update_channel": "beta", "extra": 1}, "beta"])
def test_a_body_that_isnt_a_channel_change_is_a_400(app, admin_client, body):
    device_id = _register(app.test_client())

    assert admin_client.put(_channel_url(device_id), json=body).status_code == 400
    assert _channel_of(app, device_id) == "stable"


def test_no_such_device_is_a_404(admin_client):
    assert admin_client.put(_channel_url("0a1b2c3d4e5f"), json={"update_channel": "beta"}).status_code == 404


def test_an_epaper_screen_has_no_channel_to_change(app, admin_client, register_device):
    device_id, _ = register_device()

    assert admin_client.put(_channel_url(device_id), json={"update_channel": "beta"}).status_code == 409
    assert _channel_of(app, device_id) == "stable"


# --- the page ------------------------------------------------------------------------------------


def test_the_admins_page_lists_the_touchscreens_with_their_channels(app, admin_client):
    stable = _register(app.test_client())
    beta = _register(app.test_client(), OTHER_SECRET, name="Hallway")
    _set_channel(app, beta, "beta")

    page = admin_client.get("/admin").get_data(as_text=True)

    assert "Hallway" in page
    assert "Unnamed touchscreen" in page
    assert f'id="channel_{stable}_stable" name="channel_{stable}" value="stable" checked' in page
    assert f'id="channel_{beta}_beta" name="channel_{beta}" value="beta" checked' in page
    assert _channel_url(beta) in page


def test_an_admin_with_a_screen_finds_the_page_in_the_sidebar(app, client):
    _paired(app, client)
    app.config["ADMIN_GROUP"] = ADMIN_GROUP

    assert 'href="/admin"' not in client.get("/account").get_data(as_text=True)
    client.environ_base["HTTP_REMOTE_GROUPS"] = ADMIN_GROUP
    assert 'href="/admin"' in client.get("/account").get_data(as_text=True)


# --- Devi ----------------------------------------------------------------------------------------


@pytest.fixture
def devi(app):
    """Return a client without a login, as Devi is, for the server that has its token."""
    app.config["DEVI_TOKEN"] = DEVI_TOKEN
    client = app.test_client()
    client.environ_base.pop("HTTP_REMOTE_SUB", None)
    return client


@pytest.mark.usefixtures("fake_redis")
def test_devi_moves_a_touchscreen_with_its_token(app, client, devi):
    device_id = _register(client)

    response = devi.put(_channel_url(device_id), json={"update_channel": "beta"}, headers=_auth(DEVI_TOKEN))

    assert response.status_code == 200
    assert AdminTouchscreen.model_validate(response.get_json()).update_channel == "beta"
    assert _channel_of(app, device_id) == "beta"


@pytest.mark.parametrize("token", ["wrong", "", SECRET, "é", "wrong-é", "devis-own-tokén"])
def test_another_token_moves_none(app, client, devi, token):
    """A touchscreen's own secret neither, and one that isn't ASCII is refused like the rest, not an error."""
    device_id = _register(client)

    response = devi.put(_channel_url(device_id), json={"update_channel": "beta"}, headers=_auth(token))

    assert response.status_code == 401
    assert _channel_of(app, device_id) == "stable"


def test_without_a_token_set_none_works(app, client, devi):
    app.config["DEVI_TOKEN"] = ""
    device_id = _register(client)

    response = devi.put(_channel_url(device_id), json={"update_channel": "beta"}, headers=_auth(""))

    assert response.status_code == 404
    assert _channel_of(app, device_id) == "stable"


def test_devis_token_is_for_nothing_else(devi):
    assert devi.get(DEVICES_URL, headers=_auth(DEVI_TOKEN)).status_code == 401
    assert devi.get(CONFIG_URL, headers=_auth(DEVI_TOKEN)).status_code == 401


# --- Devi's token from Pocket ID -----------------------------------------------------------------


@pytest.fixture
def issuer(app, monkeypatch):
    """Return a stand-in Pocket ID, which the app takes tokens from, with Devi's client set as Devi's."""
    with issuing(app, monkeypatch) as stand_in:
        app.config["OAUTH_DEVI_CLIENT_ID"] = DEVI_CLIENT
        yield stand_in


def _devis(issuer, **claims):
    """Return the header of a token for Devi's own client, for the devices' API; `claims` replace its own."""
    return _auth(issuer.token(**{"sub": f"client-{DEVI_CLIENT}"} | claims))


def _move(devi, device_id, headers):
    return devi.put(_channel_url(device_id), json={"update_channel": "beta"}, headers=headers)


@pytest.mark.usefixtures("fake_redis")
def test_devi_moves_a_touchscreen_with_a_token_for_its_own_client(app, client, devi, issuer):
    device_id = _register(client)

    response = _move(devi, device_id, _devis(issuer))

    assert response.status_code == 200
    assert AdminTouchscreen.model_validate(response.get_json()).update_channel == "beta"
    assert _channel_of(app, device_id) == "beta"


@pytest.mark.parametrize("client_id", ["screen-0a1b2c3d4e5f", "countdown-provider-glow", "devi-2", "Devi"])
def test_a_token_for_another_client_moves_none(app, client, devi, issuer, client_id):
    """A good token, for a client that isn't Devi's: a screen's own, a provider's."""
    device_id = _register(client)

    response = _move(devi, device_id, _devis(issuer, sub=f"client-{client_id}"))

    assert (response.status_code, response.get_json()) == (403, {"error": "forbidden"})
    assert _channel_of(app, device_id) == "stable"


def test_with_no_client_set_as_devis_no_token_moves_one(app, client, devi, issuer):
    app.config["OAUTH_DEVI_CLIENT_ID"] = ""
    device_id = _register(client)

    assert _move(devi, device_id, _devis(issuer)).status_code == 403
    assert _move(devi, device_id, _devis(issuer, sub="client-")).status_code == 401
    assert _channel_of(app, device_id) == "stable"


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": int(time.time()) - 3600},
        {"aud": "https://internal.countdown.example"},
        {"aud": DEVI_CLIENT},
        {"iss": "https://id.someone-else.example"},
        {"sub": PERSON},
        {"sub": DEVI_CLIENT},
    ],
    ids=["expired", "the internal API's", "its own client's", "another issuer's", "a person's", "a person called devi"],
)
def test_a_token_that_doesnt_check_out_moves_none(app, client, devi, issuer, claims):
    device_id = _register(client)

    response = _move(devi, device_id, _devis(issuer, **claims))

    assert (response.status_code, response.get_json()) == (401, {"error": "unauthorized"})
    assert _channel_of(app, device_id) == "stable"


def test_devis_token_is_neither_taken_nor_refused_while_pocket_ids_keys_cant_be_fetched(app, client, devi, issuer):
    device_id = _register(client)
    token = _devis(issuer)
    issuer.answer = lambda _path: (503, {}, b"")

    response = _move(devi, device_id, token)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "10"
    assert _channel_of(app, device_id) == "stable"


def test_a_server_with_no_oauth_set_up_takes_no_token_of_devis(app, client, devi, issuer):
    device_id = _register(client)
    token = _devis(issuer)
    app.config["OAUTH_ISSUER"] = ""

    assert _move(devi, device_id, token).status_code == 401
    # The token from before is what it takes.
    assert _move(devi, device_id, _auth(DEVI_TOKEN)).status_code == 200


@pytest.mark.usefixtures("fake_redis")
def test_with_legacy_auth_off_only_devis_pocket_id_token_moves_one(app, client, devi, issuer):
    app.config["ALLOW_LEGACY_AUTH"] = False
    device_id = _register(client)

    refused = _move(devi, device_id, _auth(DEVI_TOKEN))

    assert (refused.status_code, refused.get_json()) == (401, {"error": "unauthorized"})
    assert _channel_of(app, device_id) == "stable"
    assert _move(devi, device_id, _devis(issuer)).status_code == 200
    assert _channel_of(app, device_id) == "beta"


def test_with_legacy_auth_off_and_no_token_set_the_old_token_is_refused_not_missing(app, client, devi):
    app.config.update(ALLOW_LEGACY_AUTH=False, DEVI_TOKEN="")
    device_id = _register(client)

    assert _move(devi, device_id, _auth("")).status_code == 401


def test_a_request_with_a_token_is_judged_by_it_alone_whoever_is_signed_in(app, client, admin_client, issuer):
    """An admin's browser never sends one: with one, no login is read."""
    device_id = _register(client)

    response = _move(admin_client, device_id, _devis(issuer, sub="client-screen-0a1b2c3d4e5f"))

    assert response.status_code == 403
    assert _channel_of(app, device_id) == "stable"


def test_devis_pocket_id_token_is_for_nothing_else(app, client, devi, issuer):
    """It is made out to the devices' API, as a screen's is, and is no screen's."""
    _register(client)

    assert devi.get(DEVICES_URL, headers=_devis(issuer)).status_code == 401
    assert devi.get(CONFIG_URL, headers=_devis(issuer)).status_code == 401
    assert devi.post("/api/devices/oauth-client", headers=_devis(issuer)).status_code == 401


@pytest.mark.usefixtures("fake_redis")
def test_the_log_says_which_of_devis_tokens_let_it_in_and_neither_token(app, client, devi, issuer, caplog):
    device_id = _register(client)
    token = _devis(issuer)
    url = _channel_url(device_id)

    with caplog.at_level(logging.DEBUG):
        assert _move(devi, device_id, _auth(DEVI_TOKEN)).status_code == 200
        assert _move(devi, device_id, token).status_code == 200
        assert _move(devi, device_id, _devis(issuer, sub="client-screen-0a1b2c3d4e5f")).status_code == 403

    assert f"PUT {url} Devi auth=legacy-token" in caplog.messages
    assert f"PUT {url} Devi auth=token" in caplog.messages
    assert f"PUT {url} refused: a token for the client screen-0a1b2c3d4e5f, which isn't Devi's" in caplog.messages
    logged = "\n".join(caplog.messages)
    assert DEVI_TOKEN not in logged
    assert token["Authorization"].removeprefix("Bearer ") not in logged
