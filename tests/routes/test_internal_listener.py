"""The internal listener (broker/internal_auth.py): gunicorn's second port, which serves /internal/* and nothing else.

It's published on the host's loopback for countdown's providers, which run on the host's network. Nothing there goes
through Caddy, which is what strips and sets the login's Remote-* headers, so no other route may answer on it. The
port is the socket's (gunicorn's SERVER_PORT), never the Host header's.
"""

import pytest

from broker.internal_auth import INTERNAL_PORT

TOKEN = "internal-token"
TARGETS = "/internal/providers/developer/targets"
AUTHORIZED = {"Authorization": f"Bearer {TOKEN}"}
ON_THE_INTERNAL_PORT = {"SERVER_PORT": INTERNAL_PORT}
ON_THE_MAIN_PORT = {"SERVER_PORT": "5000"}
# What a host process could send to pass for a signed-in admin, were the login's headers trusted on this port.
SIGNED_IN = {"Remote-Sub": "user-1", "Remote-Name": "tester", "Remote-Groups": "admins,countdown"}


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


def test_the_internal_port_is_not_the_main_one():
    assert INTERNAL_PORT.isdigit()
    assert INTERNAL_PORT != "5000"


def test_the_internal_api_answers_on_the_internal_port(internal):
    response = internal.get(TARGETS, headers=AUTHORIZED, environ_overrides=ON_THE_INTERNAL_PORT)

    assert response.status_code == 200
    assert response.get_json() == {"targets": []}


def test_the_internal_api_still_wants_its_token_on_the_internal_port(internal):
    assert internal.get(TARGETS, environ_overrides=ON_THE_INTERNAL_PORT).status_code == 401


# Routes that answer a signed-in admin on the main port (the test below shows they do).
ROUTES = ["/", "/about", "/account", "/admin", "/api/status/health", "/apidoc/openapi.json", "/static/pair.js"]


@pytest.mark.parametrize("path", ROUTES)
def test_every_other_route_answers_a_signed_in_admin_on_the_main_port(internal, path):
    response = internal.get(path, headers={**SIGNED_IN, **AUTHORIZED}, environ_overrides=ON_THE_MAIN_PORT)

    assert response.status_code != 404


@pytest.mark.parametrize("path", [*ROUTES, "/internal/../api/status/health", "/internals"])
def test_nothing_else_answers_on_the_internal_port_even_signed_in(internal, path):
    response = internal.get(path, headers={**SIGNED_IN, **AUTHORIZED}, environ_overrides=ON_THE_INTERNAL_PORT)

    assert response.status_code == 404


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_no_write_reaches_another_route_on_the_internal_port(internal, method):
    response = internal.open(
        "/api/devices/config", method=method, headers=SIGNED_IN, environ_overrides=ON_THE_INTERNAL_PORT
    )

    assert response.status_code == 404


def test_a_host_or_forwarded_header_naming_the_main_port_doesnt_open_the_internal_one(internal):
    """Only the socket's port counts: gunicorn sets SERVER_PORT from the listener; ProxyFix trusts no port header."""
    headers = {**SIGNED_IN, "Host": "countdown-server:5000", "X-Forwarded-Port": "5000", "X-Forwarded-Host": "x:5000"}

    response = internal.get("/api/status/health", headers=headers, environ_overrides=ON_THE_INTERNAL_PORT)

    assert response.status_code == 404


def test_the_main_port_is_unchanged_whatever_the_host_header_says(internal):
    headers = {"Host": f"127.0.0.1:{INTERNAL_PORT}", "X-Forwarded-Port": INTERNAL_PORT}

    assert internal.get("/api/status/health", headers=headers, environ_overrides=ON_THE_MAIN_PORT).status_code == 200
    assert internal.get("/about", headers=headers, environ_overrides=ON_THE_MAIN_PORT).status_code == 200


def test_the_brokers_own_providers_still_reach_the_internal_api_on_the_main_port(internal):
    response = internal.get(TARGETS, headers=AUTHORIZED, environ_overrides=ON_THE_MAIN_PORT)

    assert response.status_code == 200
    assert response.get_json() == {"targets": []}


def test_a_signed_in_page_still_answers_on_the_main_port(client):
    response = client.get("/", environ_overrides=ON_THE_MAIN_PORT)

    assert response.status_code == 302
