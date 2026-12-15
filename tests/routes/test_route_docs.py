"""The routes' docs at /apidoc (broker/app.py): every route the broker serves, from its view's docstring."""

import re

import pytest

from broker.api_docs import ROUTE_DOCS_PATH, spec

# `/api` routes with no schemas, each with why. The last test fails once one has them (or is gone), so this only
# shrinks: give a new route its schemas with spec.validate rather than add it here.
WITHOUT_SCHEMAS = {
    "devices.device_feed": "streams server-sent events, which SpecTree would read whole to check",
    "clips.get_clip_media": "streams the clip from the homeserver, which SpecTree would read whole to check",
    "devices.get_bikes_map": "passes the map's file through in byte ranges, which SpecTree would read whole to check",
}

DOC_PAGES = ["/apidoc/openapi.json", "/apidoc/swagger/", "/apidoc/redoc/", "/apidoc/scalar/"]


def _document(client) -> dict:
    response = client.get("/apidoc/openapi.json")
    assert response.status_code == 200
    return response.get_json()


@pytest.mark.parametrize("page", DOC_PAGES)
def test_the_docs_are_for_someone_signed_in(client, page):
    assert client.get(page).status_code == 200


@pytest.mark.parametrize("page", DOC_PAGES)
def test_the_docs_turn_away_a_request_that_did_not_come_through_the_login(anonymous_client, page):
    assert anonymous_client.get(page).status_code == 401


def test_every_route_the_broker_serves_is_in_the_docs(app, client):
    documented = {(method.upper(), path) for path, item in _document(client)["paths"].items() for method in item}
    served = set()
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static" or rule.rule.startswith(f"/{ROUTE_DOCS_PATH}/"):
            continue
        # Flask's <device_id> (or <string:device_id>) is OpenAPI's {device_id}.
        path = re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule.rule)
        served |= {(method, path) for method in rule.methods - {"HEAD", "OPTIONS"}}
    assert sorted(served - documented) == []


def test_a_route_is_described_by_its_views_docstring(client):
    operation = _document(client)["paths"]["/api/devices/register"]["post"]
    assert operation["summary"] == "Give a device its identity."
    assert "Throttled per IP" in operation["description"]


def test_a_path_parameter_is_in_the_docs(client):
    operation = _document(client)["paths"]["/device/{device_id}"]["get"]
    assert [parameter["name"] for parameter in operation["parameters"]] == ["device_id"]


def _api_endpoints(app) -> set[str]:
    return {rule.endpoint for rule in app.url_map.iter_rules() if rule.rule.startswith("/api/")}


def test_every_api_route_declares_its_schemas(app):
    missing = sorted(
        endpoint
        for endpoint in _api_endpoints(app) - WITHOUT_SCHEMAS.keys()
        if spec.get_function_metadata(app.view_functions[endpoint]) is None
    )
    assert missing == [], "an /api route without @spec.validate: declare its request and response schemas"


def test_every_route_kept_without_schemas_still_needs_to_be(app):
    """Once a route on WITHOUT_SCHEMAS has its schemas (or is gone), take it off."""
    stale = sorted(
        endpoint
        for endpoint in WITHOUT_SCHEMAS
        if endpoint not in _api_endpoints(app) or spec.get_function_metadata(app.view_functions[endpoint]) is not None
    )
    assert stale == []
