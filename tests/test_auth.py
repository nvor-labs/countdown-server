import pytest
from flask import Response, g, jsonify

from broker import create_app
from broker.auth import _require_bearer_token, require_device_auth, require_user, require_user_id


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


@pytest.mark.parametrize("token", ["é", "wrong-é", "test-tokén"])
def test_a_bearer_token_that_isnt_ascii_is_refused_not_an_error(app, token):
    app.config["TEST_TOKEN"] = "test-token"

    @_require_bearer_token("TEST_TOKEN")
    def view():
        raise AssertionError

    with app.test_request_context(headers={"Authorization": f"Bearer {token}"}):
        response, status = view()

    assert status == 401
    assert response.get_json() == {"error": "unauthorized"}
