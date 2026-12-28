"""Setting a touchscreen up again: the same Pi, known by its serial number, replaces its earlier registration.

The pairing page asks before it does (POST /pair/token), and the earlier registration's node goes from the tailnet once
the Pi is known not to be on it. Tailscale is faked.
"""

import logging

import pytest
from countdown_api import fixtures

from broker.auth import hash_secret
from broker.clients.tailscale import API
from broker.db import db
from broker.models import Device, SoloistKey, StaleTailscaleNode
from broker.services import pairing

REGISTRATION = fixtures.load("touchscreen.json")["registration"]
REPORT = {"version": "2026.12.3", "update_failure": None}
SERIAL = REGISTRATION["serial"]
OLD, NEW = "the-secret-it-had-before", "the-secret-it-made-up-now"
OLD_NODE, NEW_NODE = "nOld1CNTRL", "nNew2CNTRL"


class _Answer:
    def __init__(self, status: int, body: object = None) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> object:
        return self._body


class FakeTailnet:
    """Stands in for the client's requests.Session: the tailnet's nodes, by id, with their tags."""

    def __init__(self) -> None:
        self.nodes = {OLD_NODE: ["tag:kiosk"], NEW_NODE: ["tag:kiosk"], "nServerCNTRL": ["tag:server"]}
        self.refuse_removing = False
        self.asked: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **_kwargs: object) -> _Answer:
        path = url.removeprefix(API)
        self.asked.append((method, path))
        if path == "/oauth/token":
            return _Answer(200, {"access_token": "tskey-api-not-a-real-token"})
        if path == "/tailnet/-/keys":
            return _Answer(200, {"id": "k1", "key": "tskey-auth-not-a-real-key"})
        node = path.removeprefix("/device/")
        if node not in self.nodes:
            return _Answer(404)
        if method == "GET":
            return _Answer(200, {"nodeId": node, "tags": self.nodes[node]})
        if self.refuse_removing:
            return _Answer(403)
        del self.nodes[node]
        return _Answer(200)


@pytest.fixture
def tailnet(app):
    """Give the server a Tailscale OAuth client, with the tailnet itself faked."""
    fake = FakeTailnet()
    app.config["TAILSCALE_OAUTH_CLIENT_ID"] = "client-id"
    app.config["TAILSCALE_OAUTH_CLIENT_SECRET"] = "tskey-client-not-a-real-secret"
    app.extensions["tailscale_session"] = fake
    return fake


def _register(client, secret, **said):
    response = client.post("/api/devices/register", json={**REGISTRATION, "secret": secret, **said})
    assert response.status_code == 201
    return response.get_json()["device_id"]


def _pair(client, secret, **said):
    return client.post("/pair/token", json={"token": pairing.token_for(hash_secret(secret)), **said})


def _set_up(client, secret, **said):
    """Register a touchscreen and pair the client's user with it, the first time; return its device id."""
    device_id = _register(client, secret, **said)
    assert _pair(client, secret).status_code == 200
    return device_id


def _set_up_again(client):
    """Register the same Pi with a new secret and replace its earlier registration; return its new device id."""
    device_id = _register(client, NEW)
    assert _pair(client, NEW, replace=True).status_code == 200
    return device_id


def _auth(secret):
    return {"Authorization": f"Bearer {secret}"}


def _report(client, secret, **said):
    response = client.post("/api/devices/health", json={**REPORT, **said}, headers=_auth(secret))
    assert response.status_code == 204


def _ask_for_a_key(client, secret):
    assert client.post("/api/devices/tailscale/key", headers=_auth(secret)).status_code == 200


def _device(app, device_id):
    with app.app_context():
        return db.session.get(Device, device_id)


def _stale(app):
    with app.app_context():
        return [node.node_id for node in db.session.scalars(db.select(StaleTailscaleNode))]


# --- the warning ----------------------------------------------------------------------------------


def test_the_page_is_told_the_pi_is_registered_already_and_nothing_changes(app, client):
    old = _set_up(client, OLD, name="Kitchen")
    new = _register(client, NEW)

    response = _pair(client, NEW)

    assert response.status_code == 409
    assert response.get_json() == {"status": "registered", "name": "Kitchen"}
    assert _device(app, old).owner == "user-1"
    assert _device(app, new).owner is None


def test_a_pi_that_is_new_is_paired_without_a_question(client):
    _set_up(client, OLD)
    _register(client, NEW, serial="10000000ffffffff")

    assert _pair(client, NEW).status_code == 200


def test_touchscreens_that_dont_say_which_pi_they_are_arent_taken_for_one(client):
    unsaid = {key: value for key, value in REGISTRATION.items() if key != "serial"}
    for secret in (OLD, NEW):
        assert client.post("/api/devices/register", json={**unsaid, "secret": secret}).status_code == 201
        assert _pair(client, secret).status_code == 200


def test_pairing_the_same_registration_again_asks_nothing(client):
    _set_up(client, OLD)

    assert _pair(client, OLD).status_code == 200


def test_another_persons_registration_is_neither_named_nor_replaced(app, client):
    # Anyone can register a device with any serial number, so it gets no one at someone else's touchscreen.
    old = _set_up(client, OLD, name="Kitchen")
    other = app.test_client()
    other.environ_base["HTTP_REMOTE_SUB"] = "someone-else"
    _register(client, NEW)

    response = _pair(other, NEW, replace=True)

    assert response.status_code == 200
    assert _device(app, old).owner == "user-1"


def test_an_epaper_screen_has_no_serial_to_say(client):
    epaper = fixtures.load("touchscreen.json")["epaper_registration"]

    response = client.post("/api/devices/register", json={**epaper, "serial": SERIAL})

    assert response.status_code == 400


# --- replacing ------------------------------------------------------------------------------------


def test_replacing_pairs_the_new_registration_and_removes_the_old_one_with_its_config(app, client):
    old = _set_up(client, OLD)
    with app.app_context():
        key = SoloistKey(device_id=old)
        key.key = "a-soloist-key"
        db.session.add(key)
        db.session.commit()
    new = _register(client, NEW)

    response = _pair(client, NEW, replace=True)

    assert response.status_code == 200
    assert response.get_json() == {"status": "paired", "type": "touchscreen", "device_id": new}
    assert _device(app, new).owner == "user-1"
    assert _device(app, old) is None
    with app.app_context():
        assert db.session.get(SoloistKey, old) is None
    assert client.get("/api/devices/config", headers=_auth(OLD)).status_code == 401


def test_a_pairing_that_fails_removes_nothing(app, client):
    old = _set_up(client, OLD)

    assert _pair(client, NEW, replace=True).status_code == 202  # not registered yet

    assert _device(app, old) is not None


def test_a_touchscreen_registered_before_serials_is_known_by_its_health_report(client):
    unsaid = {key: value for key, value in REGISTRATION.items() if key != "serial"}
    client.post("/api/devices/register", json={**unsaid, "secret": OLD})
    _pair(client, OLD)
    _report(client, OLD, serial=SERIAL)
    _register(client, NEW)

    assert _pair(client, NEW).get_json()["status"] == "registered"


# --- the tailnet ----------------------------------------------------------------------------------


def test_the_old_node_goes_when_the_pi_asks_to_join_again(app, client, tailnet):
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)
    _set_up_again(client)
    assert OLD_NODE in tailnet.nodes  # until the Pi is known to be off it

    _ask_for_a_key(client, NEW)

    assert OLD_NODE not in tailnet.nodes
    assert NEW_NODE in tailnet.nodes
    assert _stale(app) == []
    # Before the Pi joins, so it gets its plain name rather than one with a -1.
    assert tailnet.asked.index(("DELETE", f"/device/{OLD_NODE}")) < tailnet.asked.index(("POST", "/tailnet/-/keys"))


def test_a_pi_still_on_its_old_node_keeps_it(app, client, tailnet):
    # "Register again" on the touchscreen forgets its secret, but leaves Tailscale logged in.
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)
    _set_up_again(client)

    _report(client, NEW, tailscale_node_id=OLD_NODE)

    assert OLD_NODE in tailnet.nodes
    assert _stale(app) == []


def test_a_report_that_says_no_node_removes_none(app, client, tailnet):
    # It may still be on the old one: Tailscale on the Pi just didn't say.
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)
    _set_up_again(client)

    _report(client, NEW)

    assert OLD_NODE in tailnet.nodes
    assert _stale(app) == [OLD_NODE]


def test_a_node_that_wont_go_fails_neither_the_pairing_nor_the_join_and_is_tried_again(app, client, tailnet, caplog):
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)
    tailnet.refuse_removing = True
    _set_up_again(client)

    with caplog.at_level(logging.WARNING):
        _ask_for_a_key(client, NEW)
    assert "HTTP 403" in caplog.text
    assert _stale(app) == [OLD_NODE]

    tailnet.refuse_removing = False
    _report(client, NEW, tailscale_node_id=NEW_NODE)

    assert OLD_NODE not in tailnet.nodes
    assert _stale(app) == []


def test_a_node_waiting_to_go_still_goes_after_the_pi_is_set_up_a_third_time(client, tailnet):
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)
    _set_up_again(client)
    _register(client, "the-secret-of-the-third-time")
    assert _pair(client, "the-secret-of-the-third-time", replace=True).status_code == 200

    _ask_for_a_key(client, "the-secret-of-the-third-time")

    assert OLD_NODE not in tailnet.nodes


def test_only_a_touchscreens_node_is_ever_removed(app, client, tailnet):
    # A node is the touchscreen's own word, so one that isn't tagged as a touchscreen's stays.
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id="nServerCNTRL")
    _set_up_again(client)

    _ask_for_a_key(client, NEW)

    assert "nServerCNTRL" in tailnet.nodes
    assert _stale(app) == []


def test_another_touchscreens_node_is_never_removed(app, client, tailnet):
    _set_up(client, "another-touchscreens-secret", serial="10000000ffffffff")
    _report(client, "another-touchscreens-secret", tailscale_node_id=NEW_NODE)
    _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=NEW_NODE)
    _set_up_again(client)

    _ask_for_a_key(client, NEW)

    assert NEW_NODE in tailnet.nodes
    assert _stale(app) == []


def test_a_server_with_no_oauth_client_still_replaces(app, client):
    old = _set_up(client, OLD)
    _report(client, OLD, tailscale_node_id=OLD_NODE)

    _set_up_again(client)
    _report(client, NEW, tailscale_node_id=NEW_NODE)

    assert _device(app, old) is None
