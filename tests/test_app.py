"""The guards create_app puts on every request: the body limit, same-origin posts for a browser's login, and headers."""

import pytest
from countdown_api import fixtures
from flask import Blueprint, jsonify

from broker.internal_auth import require_internal_auth
from broker.services import pairing
from tests.conftest import DEVICE_SECRET, name_screen

TOUCHSCREEN = fixtures.load("touchscreen.json")
APP_ORIGIN = "https://the-max-mix.countdown.build"
INTERNAL_TOKEN = "internal-token"

internal_bp = Blueprint("internal_post_test", __name__, url_prefix="/internal/providers/post-test")


@internal_bp.post("/echo")
@require_internal_auth("post-test")
def echo():
    return jsonify(ok=True)


def _without_origin(client):
    """Take out the Origin the tests' clients send (conftest.SiteClient), as a device or an old browser would."""
    client.environ_base.pop("HTTP_ORIGIN")
    return client


# --- the body limit ---------------------------------------------------------------------------------


def test_a_body_over_the_limit_is_a_413(app, client):
    too_big = b"x" * (app.config["MAX_CONTENT_LENGTH"] + 1)

    response = client.post("/pair/add", data={"code": too_big.decode()})

    assert response.status_code == 413


def test_the_limit_is_two_megabytes(app):
    assert app.config["MAX_CONTENT_LENGTH"] == 2 * 1024 * 1024


# --- same-origin posts for a browser's login --------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "none"},
        {"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost"},
        {"Origin": "https://evil.example"},
        {"Origin": "http://localhost.evil.example"},
        {"Origin": "null"},
        {"Origin": ""},
    ],
)
@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_a_signed_in_browsers_change_from_elsewhere_is_refused(client, headers, method):
    response = getattr(client, method)("/pair/add", data={"code": "123456"}, headers=headers)

    assert response.status_code == 403


def test_a_signed_in_browsers_change_that_says_nothing_of_where_it_is_from_is_refused(app):
    browser = _without_origin(app.test_client())

    response = browser.post("/pair/add", data={"code": "123456"}, headers={"Remote-Sub": "user-1"})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://localhost"},
        {"Sec-Fetch-Site": "same-origin", "Origin": ""},
    ],
)
def test_a_signed_in_browsers_change_from_this_site_goes_through(app, headers):
    browser = _without_origin(app.test_client())

    response = browser.post("/pair/add", data={"code": "123456"}, headers={"Remote-Sub": "user-1", **headers})

    assert response.status_code != 403


def test_a_session_cookie_counts_as_a_browsers_login(app):
    browser = _without_origin(app.test_client())
    browser.set_cookie(app.config["SESSION_COOKIE_NAME"], "anything")

    assert browser.post("/pair/add", data={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


@pytest.mark.parametrize("method", ["get", "head", "options"])
def test_a_read_is_never_refused_for_where_it_is_from(app, client, method):
    response = getattr(client, method)("/pair/add", headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code != 403


def test_a_touchscreen_registers_and_reads_cross_origin_without_a_login(app):
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({APP_ORIGIN})
    tablet = _without_origin(app.test_client())
    cross = {"Origin": APP_ORIGIN, "Sec-Fetch-Site": "cross-site"}

    registered = tablet.post("/api/devices/register", json=TOUCHSCREEN["registration"], headers=cross)
    auth = {"Authorization": f"Bearer {TOUCHSCREEN['registration']['secret']}"}
    config = tablet.get("/api/devices/config", headers={**cross, **auth})

    assert registered.status_code == 201
    assert config.status_code != 403


def test_a_devices_own_change_is_never_refused_for_where_it_is_from(app, client):
    """A device's secret is its login, which another site can't send, so a signed-in browser's headers don't matter."""
    device_id = client.post("/api/devices/register", json=TOUCHSCREEN["registration"]).get_json()["device_id"]
    with app.app_context():
        name_screen(device_id)
        code = pairing.issue_code(device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302
    auth = {"Authorization": f"Bearer {TOUCHSCREEN['registration']['secret']}", "Sec-Fetch-Site": "cross-site"}

    response = client.post("/api/devices/health", json={"version": "2026.12.1", "update_failure": None}, headers=auth)

    assert response.status_code == 204


def test_an_epaper_screen_registers_pairs_and_polls_without_saying_where_it_is_from(app, client):
    screen = _without_origin(app.test_client())

    registered = screen.post(
        "/api/devices/register",
        json={"secret": DEVICE_SECRET, "width": 480, "height": 800, "format": "mono-1bpp-packed"},
    )
    device_id = registered.get_json()["device_id"]
    with app.app_context():
        name_screen(device_id)
        code = pairing.issue_code(device_id)
    paired = client.post("/pair/add", data={"code": code})
    polled = screen.post("/api/frame", json={"metrics": ""}, headers={"Authorization": f"Bearer {DEVICE_SECRET}"})

    assert registered.status_code == 201
    assert paired.status_code == 302
    assert polled.status_code == 404  # no frame yet, but let in


def test_an_internal_change_is_never_refused_for_where_it_is_from(app):
    app.config["INTERNAL_API_TOKEN"] = INTERNAL_TOKEN
    app.register_blueprint(internal_bp)

    response = _without_origin(app.test_client()).post(
        "/internal/providers/post-test/echo", headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"}
    )

    assert response.status_code == 200


# --- headers ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/about", "/pair", "/api/status/health"])
def test_every_answer_says_not_to_sniff_frame_or_refer_elsewhere(client, path):
    response = client.get(path)

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "same-origin"
    assert response.headers["X-Frame-Options"] == "DENY"


def test_a_routes_own_header_is_kept(app):
    bp = Blueprint("own_header_test", __name__)

    @bp.get("/own-header-test")
    def own():
        return "", 200, {"Referrer-Policy": "no-referrer", "X-Frame-Options": "SAMEORIGIN"}

    app.register_blueprint(bp)

    response = app.test_client().get("/own-header-test")

    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
