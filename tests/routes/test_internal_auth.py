"""The internal API's guard (broker/internal_auth.py) and its blueprints (broker/routes/internal)."""

import pytest
from flask import Blueprint, jsonify

from broker.internal_auth import require_internal_auth

TOKEN = "internal-token"

# A route of the tests' own under /internal/providers: the real blueprints have none yet.
bp = Blueprint("internal_test", __name__, url_prefix="/internal/providers/test")


@bp.get("/ping")
@require_internal_auth
def ping():
    return jsonify(pong=True)


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    app.register_blueprint(bp)
    return app.test_client()


def test_the_right_token_is_let_in(internal):
    response = internal.get("/internal/providers/test/ping", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.get_json() == {"pong": True}


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer ", "Bearer wrong", TOKEN, f"Basic {TOKEN}", f"bearer {TOKEN}", f"Bearer {TOKEN}x", "Bearer é"],
)
def test_a_missing_or_wrong_token_is_401(internal, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = internal.get("/internal/providers/test/ping", headers=headers)
    assert response.status_code == 401
    assert response.get_json() == {"error": "unauthorized"}


def test_the_login_proxys_headers_are_not_a_way_in(internal, app):
    """Nothing on the cluster's network goes through the login, so its headers prove nothing here."""
    headers = {
        app.config["USER_HEADER"]: "user-1",
        app.config["GROUPS_HEADER"]: "admins,countdown",
        "Remote-User": "user-1",
        "X-Authentik-Uid": "user-1",
        "X-Authentik-Username": "user-1",
    }
    assert internal.get("/internal/providers/test/ping", headers=headers).status_code == 401


@pytest.mark.parametrize("token", ["", None])
def test_with_no_token_set_the_internal_api_is_off(internal, app, token):
    """Fail closed: an empty setting must not make an empty Bearer the key."""
    app.config["INTERNAL_API_TOKEN"] = token
    for authorization in ("Bearer ", f"Bearer {TOKEN}", None):
        headers = {} if authorization is None else {"Authorization": authorization}
        assert internal.get("/internal/providers/test/ping", headers=headers).status_code == 503


@pytest.mark.parametrize(
    ("path", "authorization"),
    [
        ("/internal/providers/test/ping", f"Bearer {TOKEN}"),
        ("/internal/providers/test/ping", "Bearer wrong"),
        ("/internal/providers/nothing-here", f"Bearer {TOKEN}"),
        ("/internal/providers", None),
    ],
)
def test_no_internal_answer_is_cached(internal, path, authorization):
    """Whether it worked, was refused or matched no route at all."""
    headers = {} if authorization is None else {"Authorization": authorization}
    assert internal.get(path, headers=headers).headers["Cache-Control"] == "no-store"


def test_other_answers_keep_their_own_caching(client):
    assert client.get("/about").headers.get("Cache-Control") != "no-store"


def test_the_internal_api_sends_no_cors_headers(internal, app):
    """No browser is meant to call it, a touchscreen's app included."""
    origin = next(iter(app.config["TOUCHSCREEN_RETURN_ORIGINS"]), None) or "https://the-max-mix.example"
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({origin})
    for method in ("GET", "OPTIONS"):
        response = internal.open(
            "/internal/providers/test/ping",
            method=method,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Authorization": f"Bearer {TOKEN}",
            },
        )
        assert not [name for name, _ in response.headers if name.lower().startswith("access-control-")]


def test_the_token_comes_from_the_environment(app, monkeypatch):
    from broker import create_app  # noqa: PLC0415 -- beside its one use

    monkeypatch.setenv("INTERNAL_API_TOKEN", "from-the-environment")
    assert create_app().config["INTERNAL_API_TOKEN"] == "from-the-environment"
    monkeypatch.delenv("INTERNAL_API_TOKEN")
    assert create_app().config["INTERNAL_API_TOKEN"] == ""


def test_each_provider_has_a_blueprint_of_its_own_under_internal_providers(app):
    """So each provider's routes go in its own module, and the PRs adding them never touch the same file."""
    from broker.routes import internal  # noqa: PLC0415 -- beside its one use

    children = {child.name: child.url_prefix for child, _ in internal.bp._blueprints}
    assert internal.bp.url_prefix == "/internal/providers"
    assert children == {
        "bikes_map": "/bikes-map",
        "developer": "/developer",
        "glow": "/glow",
        "music": "/music",
        "nrk": "/nrk",
        "parcel": "/parcel",
    }
    assert "internal" in app.blueprints


def test_every_internal_route_needs_the_internal_token(app):
    """A route under /internal without require_internal_auth would be open to anything on the cluster's network."""
    unguarded = [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/internal") and not getattr(app.view_functions[rule.endpoint], "internal_auth", False)
    ]
    assert unguarded == []


def test_the_internal_api_is_outside_the_api_and_its_cors(app):
    from broker import cors  # noqa: PLC0415 -- beside its one use

    assert not [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("internal.") and rule.rule.startswith("/api")
    ]
    assert not any("/internal".startswith(prefix) or prefix.startswith("/internal") for prefix in cors.PATH_PREFIXES)
    assert not [path for path in cors.PATHS if path.startswith("/internal")]
