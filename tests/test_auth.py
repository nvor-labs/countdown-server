import logging
import time

import pytest
from flask import Response, g, jsonify

from broker import create_app
from broker.auth import hash_secret, require_device_auth, require_user, require_user_id
from broker.db import db
from broker.models import Device
from broker.services import pairing
from tests.routes.test_device_oauth_client import faked_clients, issuing
from tests.test_oauth import AUDIENCE, PERSON

FRAME_URL = "/api/frame"
CONFIG_URL = "/api/devices/config"
CLIENT_URL = "/api/devices/oauth-client"
STOPS_URL = "/api/stops/search"


def test_require_device_auth_rejects_missing_header(client, register_device):
    _device_id, _ = register_device()
    response = client.post("/api/frame")
    assert response.status_code == 401


def test_require_device_auth_rejects_non_bearer_header(client, register_device):
    _device_id, secret = register_device()
    response = client.post("/api/frame", headers={"Authorization": secret})
    assert response.status_code == 401


def test_require_device_auth_accepts_correct_secret(client, register_device):
    _device_id, secret = register_device()
    response = client.post("/api/frame", headers={"Authorization": f"Bearer {secret}"})
    # Let in: there's just no frame yet.
    assert response.status_code == 404
    assert response.get_json() == {"error": "no frame yet"}


def test_require_paired_user_redirects_when_unpaired(client):
    response = client.get("/device")
    assert response.status_code == 302
    assert response.headers["Location"] == "/pair/add"


def test_require_paired_user_allows_the_paired_user(paired_client):
    client, _, _ = paired_client
    response = client.get("/device")
    assert response.status_code == 200


def test_require_device_auth_rejects_an_empty_bearer_secret(client, register_device):
    _device_id, _ = register_device()
    response = client.post("/api/frame", headers={"Authorization": "Bearer "})
    assert response.status_code == 401


def test_require_device_auth_sets_device_id(app, register_device):
    device_id, secret = register_device()

    @require_device_auth
    def view(device_id):
        return jsonify(device_id=g.device_id)

    with app.test_request_context(headers={"Authorization": f"Bearer {secret}"}):
        response = view()
        assert isinstance(response, Response)
        assert response.get_json() == {"device_id": device_id}


def test_session_cookie_domain_comes_from_the_environment(monkeypatch, app):
    monkeypatch.setenv("SESSION_COOKIE_DOMAIN", ".example.com")
    assert create_app().config["SESSION_COOKIE_DOMAIN"] == ".example.com"


def test_session_cookie_is_secure_and_lax_as_the_environment_says(monkeypatch, app):
    """The cluster's manifests set both on the broker; Flask reads neither from the environment by itself."""
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SESSION_COOKIE_SAMESITE", "Strict")
    config = create_app().config
    assert config["SESSION_COOKIE_SECURE"] is True
    assert config["SESSION_COOKIE_SAMESITE"] == "Strict"


@pytest.mark.parametrize(("secure", "samesite"), [(None, None), ("false", ""), ("", "")])
def test_session_cookie_defaults_to_not_secure_and_lax(monkeypatch, app, secure, samesite):
    """Unset (local development over plain http), the cookie still works; SameSite is Lax unless told otherwise."""
    for name, value in (("SESSION_COOKIE_SECURE", secure), ("SESSION_COOKIE_SAMESITE", samesite)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    config = create_app().config
    assert config["SESSION_COOKIE_SECURE"] is False
    assert config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_require_user_id_passes_the_signed_in_user_to_the_view(app):
    @require_user_id
    def view(user_id):
        return jsonify(user_id=user_id)

    with app.test_request_context(headers={app.config["USER_HEADER"]: " user-1 "}):
        response = view()
        assert isinstance(response, Response)
        assert response.get_json() == {"user_id": "user-1"}


def test_require_user_id_keeps_the_urls_own_arguments(app):
    @require_user_id
    def view(name, user_id):
        return f"{user_id}/{name}"

    with app.test_request_context(headers={app.config["USER_HEADER"]: "user-1"}):
        assert view(name="project") == "user-1/project"


@pytest.mark.parametrize("headers", [{}, {"Remote-Sub": ""}, {"Remote-Sub": "  "}])
def test_require_user_id_turns_away_a_request_without_the_login_header(app, headers):
    @require_user_id
    def view(user_id):
        raise AssertionError

    with app.test_request_context(headers=headers):
        assert view() == ("Sign in required.", 401)


def test_require_user_lets_the_view_run_without_the_users_id(app):
    @require_user
    def view():
        return "ok"

    with app.test_request_context(headers={app.config["USER_HEADER"]: "user-1"}):
        assert view() == "ok"


@pytest.mark.parametrize("headers", [{}, {"Remote-Sub": "  "}])
def test_require_user_turns_away_a_request_without_the_login_header(app, headers):
    @require_user
    def view():
        raise AssertionError

    with app.test_request_context(headers=headers):
        assert view() == ("Sign in required.", 401)


# --- a device's token, and what its secret still opens ----------------------------------------------------------------


@pytest.fixture
def issuer(app, monkeypatch):
    """Return a stand-in Pocket ID, which the app takes tokens from for the devices' API."""
    with issuing(app, monkeypatch) as stand_in:
        yield stand_in


def _bearer(value):
    return {"Authorization": f"Bearer {value}"}


def _let_in(response):
    """Whether device auth let a poll for a frame in: there's just no frame yet."""
    return response.status_code == 404 and response.get_json() == {"error": "no frame yet"}


@pytest.fixture
def screen(app, client, register_device, monkeypatch):
    """Return (device id, secret, client id) of a paired screen that has picked up its OAuth client."""
    faked_clients(monkeypatch)
    device_id, secret = register_device()
    assert client.post("/pair/token", json={"token": pairing.token_for(hash_secret(secret))}).status_code == 200
    made = client.post(CLIENT_URL, headers=_bearer(secret))
    assert made.status_code == 200, "the server has OAuth set up: ask for `issuer` first"
    return device_id, secret, made.get_json()["client_id"]


def _token(issuer, client_id, **claims):
    return issuer.token(sub=f"client-{client_id}", **claims)


def test_a_token_for_the_devices_own_client_lets_it_in(app, client, issuer, screen):
    device_id, _secret, client_id = screen

    response = client.post(FRAME_URL, headers=_bearer(_token(issuer, client_id)))

    assert _let_in(response)
    with app.app_context():
        assert db.session.get_one(Device, device_id).last_seen_at is not None


def test_a_token_says_which_device_it_is(app, issuer, screen):
    device_id, _secret, client_id = screen

    @require_device_auth
    def view(device_id):
        return jsonify(device_id=device_id, g=g.device_id)

    with app.test_request_context(headers=_bearer(_token(issuer, client_id))):
        response = view()
        assert isinstance(response, Response)
        assert response.get_json() == {"device_id": device_id, "g": device_id}


def test_a_token_opens_the_routes_the_settings_site_shares_too(client, issuer, screen):
    """Each of the decorators a device route has takes it (require_device_or_owner, require_paired_device_or_user)."""
    _device_id, _secret, client_id = screen
    token = _bearer(_token(issuer, client_id))

    assert client.get(CONFIG_URL, headers=token).status_code == 200
    # Let in: a search for nothing finds nothing.
    found = client.get(STOPS_URL, headers=token)
    assert (found.status_code, found.get_json()) == (200, [])
    assert client.get(STOPS_URL, headers=_bearer("not-a-registered-secret")).status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": int(time.time()) - 3600},
        {"aud": "https://internal.countdown.example"},
        {"aud": "screen-0a1b2c3d4e5f"},
        {"iss": "https://id.someone-else.example"},
        {"sub": PERSON},
    ],
    ids=["expired", "the internal API's", "its own client's", "another issuer's", "a person's"],
)
def test_a_token_that_doesnt_check_out_is_refused(client, issuer, screen, claims):
    _device_id, _secret, client_id = screen

    response = client.post(FRAME_URL, headers=_bearer(issuer.token(**{"sub": f"client-{client_id}"} | claims)))

    assert (response.status_code, response.get_json()) == (401, {"error": "unauthorized"})
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("client_id", ["screen-ffffffffffff", "devi", "countdown-provider-glow"])
def test_a_token_for_a_client_no_device_has_is_refused(client, issuer, screen, client_id):
    """A removed screen's client, Devi's, a provider's: good tokens all, and no device's."""
    response = client.post(FRAME_URL, headers=_bearer(_token(issuer, client_id)))

    assert (response.status_code, response.get_json()) == (401, {"error": "unauthorized"})


def test_a_refused_token_is_never_tried_as_a_secret(app, client, issuer, register_device):
    """A secret that happens to look like a token finds no device where a token is taken."""
    looks_like_a_token = issuer.token()
    register_device(looks_like_a_token)

    assert client.post(FRAME_URL, headers=_bearer(looks_like_a_token)).status_code == 401


def test_a_token_is_neither_taken_nor_refused_while_pocket_ids_keys_cant_be_fetched(client, issuer, screen):
    """It may be good, so the device asks again rather than fall back or register again."""
    _device_id, _secret, client_id = screen
    token = _bearer(_token(issuer, client_id))
    issuer.answer = lambda _path: (503, {}, b"")

    for url, method in ((FRAME_URL, client.post), (CONFIG_URL, client.get), (STOPS_URL, client.get)):
        response = method(url, headers=token)

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "10"
        assert response.get_json() == {"error": "the token can't be checked right now"}


def test_a_server_with_no_oauth_set_up_takes_no_tokens(app, client, issuer, screen):
    _device_id, secret, client_id = screen
    token = _token(issuer, client_id)
    app.config["OAUTH_ISSUER"] = ""

    assert client.post(FRAME_URL, headers=_bearer(token)).status_code == 401
    # Its devices carry on with their secrets.
    assert _let_in(client.post(FRAME_URL, headers=_bearer(secret)))


def test_a_server_with_no_audience_for_the_devices_api_takes_no_tokens_for_it(app, client, issuer, screen):
    _device_id, _secret, client_id = screen
    token = _token(issuer, client_id)
    app.config["OAUTH_DEVICE_AUDIENCE"] = ""

    assert client.post(FRAME_URL, headers=_bearer(token)).status_code == 401


def test_the_secret_opens_everything_while_legacy_auth_is_on(app, client, issuer, screen):
    """The default: a paired screen with a client is still let in by its secret."""
    _device_id, secret, _client_id = screen
    assert app.config["ALLOW_LEGACY_AUTH"] is True

    assert _let_in(client.post(FRAME_URL, headers=_bearer(secret)))
    assert client.get(CONFIG_URL, headers=_bearer(secret)).status_code == 200


def test_with_legacy_auth_off_a_paired_devices_secret_is_refused_and_its_token_taken(app, client, issuer, screen):
    _device_id, secret, client_id = screen
    app.config["ALLOW_LEGACY_AUTH"] = False

    for url, method in ((FRAME_URL, client.post), (CONFIG_URL, client.get), (STOPS_URL, client.get)):
        response = method(url, headers=_bearer(secret))
        assert response.status_code == 401
        assert response.get_json() == {
            "error": "a paired device's secret isn't taken any more: send a token for its client"
        }
    assert _let_in(client.post(FRAME_URL, headers=_bearer(_token(issuer, client_id))))
    # The secret still gets it its client, which is how it comes by a token.
    assert client.post(CLIENT_URL, headers=_bearer(secret)).get_json() == {"client_id": client_id}


def test_with_legacy_auth_off_a_paired_device_with_no_client_yet_is_refused_too(app, client, issuer, paired_client):
    """It can get one: the route its client is made by still takes its secret."""
    _client, _device_id, secret = paired_client
    app.config["ALLOW_LEGACY_AUTH"] = False

    assert client.post(FRAME_URL, headers=_bearer(secret)).status_code == 401


def test_with_legacy_auth_off_a_device_no_one_owns_is_still_let_in_by_its_secret(app, client, issuer, register_device):
    """It has no client, and gets none until someone owns it; registering is as it was."""
    app.config["ALLOW_LEGACY_AUTH"] = False
    _device_id, secret = register_device()

    assert _let_in(client.post(FRAME_URL, headers=_bearer(secret)))
    assert client.get(CONFIG_URL, headers=_bearer(secret)).status_code == 200
    again = client.post(
        "/api/devices/register", json={"secret": secret, "width": 480, "height": 800, "format": "mono-1bpp-packed"}
    )
    assert again.status_code == 200


def _auth_lines(caplog):
    """Return what each request that device auth let in was logged as: its line, and its `auth` field."""
    return [(record.getMessage(), record.fields["auth"]) for record in caplog.records if hasattr(record, "fields")]


def test_the_log_says_what_let_each_request_in(app, client, issuer, register_device, monkeypatch, caplog):
    """So the logs show who still depends on a secret before those are turned off."""
    faked_clients(monkeypatch)
    device_id, secret = register_device()
    token = pairing.token_for(hash_secret(secret))

    with caplog.at_level(logging.INFO):
        # No one owns it: its secret stays good.
        client.post(FRAME_URL, headers=_bearer(secret))
        assert client.post("/pair/token", json={"token": token}).status_code == 200
        # Someone does: what ALLOW_LEGACY_AUTH=false will refuse.
        client.post(FRAME_URL, headers=_bearer(secret))
        # The route its client is made by, where its secret stays good.
        client_id = client.post(CLIENT_URL, headers=_bearer(secret)).get_json()["client_id"]
        client.post(FRAME_URL, headers=_bearer(_token(issuer, client_id)))

    line = f"device={device_id} ({device_id})"
    assert _auth_lines(caplog) == [
        (f"POST {FRAME_URL} {line} auth=secret", "secret"),
        (f"POST {FRAME_URL} {line} auth=legacy-secret", "legacy-secret"),
        (f"POST {CLIENT_URL} {line} auth=secret", "secret"),
        (f"POST {FRAME_URL} {line} auth=token", "token"),
    ]


def test_a_refusal_is_logged_without_the_token_or_the_secret(app, client, issuer, screen, caplog):
    device_id, secret, client_id = screen
    expired = _token(issuer, client_id, exp=int(time.time()) - 3600)
    no_devices = _token(issuer, "screen-ffffffffffff")
    app.config["ALLOW_LEGACY_AUTH"] = False

    with caplog.at_level(logging.DEBUG):
        assert client.post(FRAME_URL, headers=_bearer(expired)).status_code == 401
        assert client.post(FRAME_URL, headers=_bearer(no_devices)).status_code == 401
        assert client.post(FRAME_URL, headers=_bearer(secret)).status_code == 401
        assert client.post(FRAME_URL, headers=_bearer(_token(issuer, client_id))).status_code == 404

    assert f"POST {FRAME_URL} refused: OAuth token refused: ExpiredSignatureError" in caplog.messages
    assert f"POST {FRAME_URL} refused: a token for the client screen-ffffffffffff, which is no device's" in (
        caplog.messages
    )
    assert f"POST {FRAME_URL} device={device_id} refused: a paired device's secret isn't taken any more" in (
        caplog.messages
    )
    logged = "\n".join(caplog.messages)
    for said in (secret, expired, no_devices, AUDIENCE):
        assert said not in logged
