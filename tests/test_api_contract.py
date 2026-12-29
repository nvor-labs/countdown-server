"""The broker's HTTP routes against the contract's: countdown-api's store.yaml `paths` (vendor/countdown-api).

Both ways: every route and method the contract has, the broker serves, and every `/api` route the broker serves is in
the contract. So a route renamed on one side only (`/device` for `/devices`), or one added without its contract, fails
here. The pages outside `/api` are the settings site's own: only those the contract names (/register, a device's page)
are checked, one way. A route goes into the contract in the same PR that adds it to the broker; the contract's PR
merges first and the submodule is bumped to it.
"""

import importlib.resources
import json
import re

CONTRACT = json.loads(importlib.resources.files("countdown_api").joinpath("store.json").read_text())

OPERATIONS = frozenset({"get", "put", "post", "delete", "patch"})

# `/api` routes not in the contract yet, each with why. The last test fails once one is in it (or gone from the
# broker), so this only shrinks: add the route to the contract rather than here.
NOT_IN_CONTRACT = {
    ("GET", "/api/status/health"): "the health check, for monitoring",
}

# How a device says which one it is, in the contract's securitySchemes: its secret, or a token from Pocket ID for its
# own OAuth client. The broker checks both in one place (auth.require_device_auth), so a route behind either is behind
# that.
DEVICE_SCHEMES = frozenset({"deviceSecret", "deviceOAuth"})
# Where a device gets its OAuth client. The one device route that takes the secret and no token: the broker makes the
# client with the secret the request carries.
CREATE_OAUTH_CLIENT = ("POST", "/api/devices/oauth-client")


def _contract_routes() -> dict[tuple[str, str], dict]:
    return {
        (method.upper(), path): operation
        for path, item in CONTRACT["paths"].items()
        for method, operation in item.items()
        if method in OPERATIONS
    }


def _schemes(operation: dict) -> frozenset[str]:
    """Return every security scheme an operation names, alone or beside another."""
    return frozenset(name for requirement in operation.get("security", []) for name in requirement)


def _broker_routes(app) -> dict[tuple[str, str], str]:
    """Return each route and method the broker serves, its path in the contract's spelling, and the endpoint."""
    routes = {}
    for rule in app.url_map.iter_rules():
        # Flask's <device_id> (or <string:device_id>) is OpenAPI's {device_id}.
        path = re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            routes[method, path] = rule.endpoint
    return routes


def test_the_contract_has_routes():
    assert len(_contract_routes()) > 1


def test_the_broker_serves_every_route_in_the_contract(app):
    missing = sorted(_contract_routes().keys() - _broker_routes(app).keys())
    assert missing == [], "in the contract, but the broker doesn't serve them"


def test_every_api_route_is_in_the_contract(app):
    unlisted = sorted(
        route
        for route in _broker_routes(app).keys() - _contract_routes().keys() - NOT_IN_CONTRACT.keys()
        if route[1] == "/api" or route[1].startswith("/api/")
    )
    assert unlisted == [], "served under /api, but not in the contract: add them to countdown-api's store.yaml"


def test_the_contract_has_both_of_a_devices_schemes():
    assert CONTRACT["securitySchemes"].keys() >= DEVICE_SCHEMES


def test_a_devices_secret_or_token_guards_exactly_the_routes_the_contract_says(app):
    """A route the contract puts behind `deviceSecret`, `deviceOAuth` or both has require_device_auth, and only those.

    A route the broker doesn't serve has no view to look at: the test above is the one that says so.
    """
    broker = _broker_routes(app)
    contract = _contract_routes()
    assert any(_schemes(operation) == DEVICE_SCHEMES for operation in contract.values())
    guarded = {route for route in contract if getattr(app.view_functions.get(broker.get(route)), "device_auth", False)}
    named = {route for route, operation in contract.items() if _schemes(operation) & DEVICE_SCHEMES}
    wrong = sorted(route for route in guarded ^ named if route in broker)
    assert wrong == [], "guarded by require_device_auth where the contract names no device scheme, or the other way"


def test_the_contract_puts_the_route_that_makes_a_devices_client_behind_its_secret_alone():
    """The broker makes the client with the secret the request carries, so a token is no use there."""
    operation = _contract_routes()[CREATE_OAUTH_CLIENT]

    assert operation["operationId"] == "createDeviceOAuthClient"
    assert _schemes(operation) == {"deviceSecret"}


def test_the_broker_serves_the_route_that_makes_a_devices_client_behind_its_secret(app):
    """createDeviceOAuthClient: the screens can't get a client, and so no token, from a broker without it."""
    endpoint = _broker_routes(app).get(CREATE_OAUTH_CLIENT)

    assert endpoint is not None, "the broker doesn't serve POST /api/devices/oauth-client"
    assert getattr(app.view_functions[endpoint], "device_auth", False), "it isn't behind require_device_auth"


def test_every_route_kept_out_of_the_contract_still_needs_to_be(app):
    """Once a route is in the contract (or the broker drops it), take it off NOT_IN_CONTRACT."""
    stale = sorted(
        route for route in NOT_IN_CONTRACT if route in _contract_routes() or route not in _broker_routes(app)
    )
    assert stale == []
