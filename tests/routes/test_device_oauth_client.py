"""Test a device's own OAuth client: POST /api/devices/oauth-client, the pairing that waits for it, and its removal.

A device someone owns asks for a client in Pocket ID with its secret, and sends tokens for it from then on
(tests/test_auth.py). A touchscreen that asks while it waits to be paired isn't said to be paired, to itself or to its
owner's phone, until the client is made. Removing a screen deletes its client. Pocket ID's admin API is faked
(Clients), and its tokens are a stand-in's (tests/test_oauth.py's PocketId).
"""

import logging
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from countdown_api import fixtures
from countdown_api.models import DeviceOAuthClient

from broker.auth import hash_secret
from broker.clients import pocket_id
from broker.clients.pocket_id import PocketIdError
from broker.db import db
from broker.models import Device
from broker.oauth import OAuthError
from broker.services import config_store, oauth_clients, pairing, registration, wizard_bundles
from tests.conftest import USER
from tests.test_oauth import AUDIENCE, KEY_ID, PocketId

# The contract's example of the route: each answer by what happened, for the touchscreen of touchscreen.json.
OAUTH_CLIENT = fixtures.load("device_oauth_client.json")
ANSWERS = OAUTH_CLIENT["answers"]
TOUCHSCREEN = fixtures.load("touchscreen.json")
SECRET = OAUTH_CLIENT["secret"]
OTHER_SECRET = "another-screens-secret-0123456789"
URL = "/api/devices/oauth-client"
ACCOUNT_URL = "/api/devices/account"
TAG = "v2.54.0-beta"


@contextmanager
def issuing(app, monkeypatch):
    """Have the app take tokens for the devices' API from a stand-in Pocket ID, and give the stand-in.

    Each request has an app context of its own, as on the server (tests/test_oauth.py's own fixture holds one open).
    """
    # urllib would send the request for the keys through a proxy the environment names.
    monkeypatch.setenv("no_proxy", "*")
    with PocketId() as stand_in:
        stand_in.add_key(KEY_ID, "RS256")
        app.config.update(OAUTH_ISSUER=stand_in.url, OAUTH_JWKS_URL="", OAUTH_DEVICE_AUDIENCE=AUDIENCE)
        yield stand_in


class Clients:
    """Stands in for Pocket ID's admin API (clients/pocket_id.py): the clients made, by ID, and those deleted.

    `fail`, when set, is raised in place of making or deleting one. `making`, when set, is called as one is made.
    """

    def __init__(self):
        self.made: dict[str, dict] = {}
        self.asked: list[str] = []
        self.deleted: list[str] = []
        self.fail: Exception | None = None
        self.making = None

    def create(self, client_id, name, secret, audience):
        self.asked.append(client_id)
        if self.making is not None:
            self.making()
        if self.fail is not None:
            raise self.fail
        self.made[client_id] = {"name": name, "secret": secret, "audience": audience}

    def delete(self, client_id):
        self.deleted.append(client_id)
        if self.fail is not None:
            raise self.fail
        self.made.pop(client_id, None)


def faked_clients(monkeypatch) -> Clients:
    """Put a stand-in in place of Pocket ID's admin API, and return it."""
    clients = Clients()
    monkeypatch.setattr(pocket_id, "create_oauth_client", clients.create)
    monkeypatch.setattr(pocket_id, "delete_oauth_client", clients.delete)
    return clients


@pytest.fixture
def issuer(app, monkeypatch):
    """Return a stand-in Pocket ID, which the app takes tokens from: the server has OAuth set up."""
    with issuing(app, monkeypatch) as stand_in:
        yield stand_in


@pytest.fixture
def clients(monkeypatch):
    """Return the stand-in for Pocket ID's admin API, which makes and deletes the clients."""
    return faked_clients(monkeypatch)


@pytest.fixture
def clock(monkeypatch):
    """Return the monotonic clock the asking touchscreens are kept by, which a test moves on."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def _auth(secret=SECRET):
    return {"Authorization": f"Bearer {secret}"}


def _register(client, secret=SECRET, **said):
    registration_ = {**TOUCHSCREEN["registration"], "secret": secret, **said}
    response = client.post("/api/devices/register", json=registration_)
    assert response.status_code == 201
    return response.get_json()["device_id"]


def _register_epaper(client, secret=SECRET):
    response = client.post("/api/devices/register", json={**TOUCHSCREEN["epaper_registration"], "secret": secret})
    assert response.status_code == 201
    return response.get_json()["device_id"]


def _token(secret=SECRET):
    return pairing.token_for(hash_secret(secret))


def _pair(client, secret=SECRET, **said):
    """Pair the client's user with the device by its pairing token, as the pairing page does."""
    return client.post("/pair/token", json={"token": _token(secret), **said})


def _ask(client, secret=SECRET):
    return client.post(URL, headers=_auth(secret))


def _device(app, device_id, read):
    with app.app_context():
        device = db.session.get(Device, device_id)
        return None if device is None else read(device)


def _client_of(app, device_id):
    return _device(app, device_id, lambda device: device.oauth_client_id)


def _owned(app, client, secret=SECRET, **said):
    """Register a touchscreen that never asked for a client and pair the client's user with it; return its id."""
    device_id = _register(client, secret, **said)
    assert _pair(client, secret).status_code == 200
    return device_id


def _with_client(app, client, secret=SECRET, **said):
    """Register a touchscreen, pair it and have it pick up its client; return its id."""
    device_id = _owned(app, client, secret, **said)
    assert _ask(client, secret).status_code == 200
    return device_id


def _elsewhere(act):
    """Run `act` in a thread of its own and return what it returns: a request made while another is under way."""
    results = []
    thread = threading.Thread(target=lambda: results.append(act()))
    thread.start()
    thread.join(timeout=30)
    assert results, "the other request didn't finish"
    return results[0]


def _browser(app, user=USER):
    """Return another browser signed in as `user`."""
    browser = app.test_client()
    browser.environ_base["HTTP_REMOTE_SUB"] = user
    return browser


def _matches(response, answer):
    """Check a response is the contract's answer: its status, and each header the contract names."""
    assert response.status_code == answer["status"]
    for name, value in answer["headers"].items():
        assert response.headers[name] == value
    if "answer" in answer:
        assert response.get_json() == answer["answer"]


# --- the route ----------------------------------------------------------------------------------------------------


def test_a_device_someone_owns_is_made_its_client(app, client, issuer, clients):
    device_id = _owned(app, client)

    response = _ask(client)

    client_id = f"screen-{device_id}"
    _matches(response, ANSWERS["created"] | {"answer": {"client_id": client_id}})
    assert DeviceOAuthClient.model_validate(response.get_json()).client_id == client_id
    # In Pocket ID with the secret the request carried, for the devices' API; here, only the client's ID is kept.
    assert clients.made == {
        client_id: {"name": f"Countdown touchscreen {device_id}", "secret": SECRET, "audience": AUDIENCE}
    }
    assert _client_of(app, device_id) == client_id


def test_the_contracts_example_is_the_answer_for_its_device(app, client, issuer, clients):
    """The fixture's `created` names its own device: `screen-` and the device id, whatever the id."""
    assert ANSWERS["created"]["answer"] == {"client_id": f"screen-{OAUTH_CLIENT['device_id']}"}
    assert oauth_clients.client_id_of(OAUTH_CLIENT["device_id"]) == ANSWERS["created"]["answer"]["client_id"]


def test_asking_again_straight_away_answers_the_same_client_without_asking_pocket_id(
    app, client, issuer, clients, clock
):
    device_id = _with_client(app, client)
    clock[0] += oauth_clients.REMAKE_AFTER_S - 1

    again = _ask(client)

    _matches(again, ANSWERS["created"] | {"answer": {"client_id": f"screen-{device_id}"}})
    assert clients.asked == [f"screen-{device_id}"]


def test_a_client_pocket_id_has_lost_is_made_again_when_its_screen_asks(app, client, issuer, clients, clock):
    device_id = _with_client(app, client)
    clients.made.clear()
    clock[0] += oauth_clients.REMAKE_AFTER_S

    again = _ask(client)

    _matches(again, ANSWERS["created"] | {"answer": {"client_id": f"screen-{device_id}"}})
    assert clients.made[f"screen-{device_id}"]["secret"] == SECRET
    assert _client_of(app, device_id) == f"screen-{device_id}"


def test_a_client_that_cant_be_made_again_is_still_the_screens(app, client, issuer, clients, clock):
    """Pocket ID being down says nothing of the client the screen has, whose tokens go on opening the API."""
    device_id = _with_client(app, client)
    clock[0] += oauth_clients.REMAKE_AFTER_S
    clients.fail = PocketIdError("Pocket ID create client: ConnectTimeout")

    _matches(_ask(client), ANSWERS["unavailable"])

    assert _client_of(app, device_id) == f"screen-{device_id}"
    # The phone isn't sent back to wait for a pairing that is done.
    assert client.get("/api/devices/account", headers=_auth()).status_code == 200


def test_an_epaper_screen_gets_a_client_too(app, client, issuer, clients):
    device_id = _register_epaper(client)
    assert _pair(client).status_code == 200

    assert _ask(client).get_json() == {"client_id": f"screen-{device_id}"}
    assert clients.made[f"screen-{device_id}"]["name"] == f"Countdown e-paper screen {device_id}"


def test_the_clients_name_is_one_pocket_id_takes_and_never_the_owners_name_for_the_screen(app, client, issuer, clients):
    device_id = _owned(app, client)
    with app.app_context():
        db.session.get_one(Device, device_id).device_name = "The kitchen at 10 Downing Street, by the window" * 3
        db.session.commit()

    assert _ask(client).status_code == 200

    name = clients.made[f"screen-{device_id}"]["name"]
    assert len(name) <= 50
    assert "Downing" not in name


def test_a_device_no_one_owns_gets_no_client(app, client, issuer, clients):
    device_id = _register(client)

    response = _ask(client)

    _matches(response, ANSWERS["not_paired"])
    assert response.get_json() == {"error": "the device isn't paired yet"}
    assert clients.asked == []
    assert _client_of(app, device_id) is None


@pytest.mark.parametrize("headers", [_auth("not-a-registered-secret-0000"), {}, {"Authorization": SECRET}, _auth("")])
def test_a_missing_or_unknown_secret_is_refused(app, client, issuer, clients, headers):
    _owned(app, client)

    response = client.post(URL, headers=headers)

    _matches(response, ANSWERS["unknown_secret"])
    assert clients.asked == []


def test_a_token_isnt_taken_even_the_devices_own(app, client, issuer, clients):
    device_id = _with_client(app, client)
    token = issuer.token(sub=f"client-screen-{device_id}")
    # Good everywhere else.
    assert client.get(ACCOUNT_URL, headers=_auth(token)).status_code == 200

    _matches(client.post(URL, headers=_auth(token)), ANSWERS["unknown_secret"])


@pytest.mark.parametrize("headers", [_auth(), _auth("not-a-registered-secret-0000"), {}])
def test_a_server_with_no_oauth_set_up_makes_no_clients_whoever_asks(app, client, clients, headers):
    """As a server from before the route answers: a 404 before the request is looked at."""
    device_id = _owned(app, client)

    response = client.post(URL, headers=headers)

    _matches(response, ANSWERS["no_oauth"])
    assert clients.asked == []
    assert _client_of(app, device_id) is None


def test_a_server_that_takes_no_tokens_for_the_devices_api_makes_no_clients_either(app, client, issuer, clients):
    """With an issuer and no audience a client's token would open nothing."""
    app.config["OAUTH_DEVICE_AUDIENCE"] = ""
    _owned(app, client)

    _matches(_ask(client), ANSWERS["no_oauth"])
    assert clients.asked == []


@pytest.mark.parametrize(
    "failure", [PocketIdError("Pocket ID create client: HTTP 500"), OAuthError("OAuth token: the request failed")]
)
def test_when_pocket_id_cant_make_the_client_nothing_is_saved_and_the_next_call_tries_again(
    app, client, issuer, clients, failure
):
    device_id = _owned(app, client)
    clients.fail = failure

    response = _ask(client)

    _matches(response, ANSWERS["unavailable"])
    assert response.get_json() == {"error": "Pocket ID couldn't make the client"}
    assert _client_of(app, device_id) is None

    clients.fail = None
    assert _ask(client).get_json() == {"client_id": f"screen-{device_id}"}
    assert clients.asked == [f"screen-{device_id}"] * 2
    assert _client_of(app, device_id) == f"screen-{device_id}"


def test_the_secret_opens_the_route_for_a_paired_device_with_legacy_auth_off(app, client, issuer, clients):
    device_id = _owned(app, client)
    app.config["ALLOW_LEGACY_AUTH"] = False
    # Refused everywhere else.
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 401

    assert _ask(client).get_json() == {"client_id": f"screen-{device_id}"}


def test_the_secret_is_never_logged(app, client, issuer, clients, caplog):
    _register(client)
    with caplog.at_level(logging.DEBUG):
        assert _ask(client).status_code == 409
        assert _pair(client).status_code == 202
        clients.fail = PocketIdError("Pocket ID create client: HTTP 500")
        assert _ask(client).status_code == 503
        clients.fail = None
        assert _ask(client).status_code == 200
        assert _ask(client).status_code == 200

    assert caplog.messages
    assert all(SECRET not in message for message in caplog.messages)
    # What Pocket ID's client said was wrong is logged, as it says nothing secret.
    assert any("HTTP 500" in message for message in caplog.messages)


def test_the_route_is_a_device_route_as_the_contracts_tests_find_them(app):
    assert app.view_functions["devices.create_oauth_client"].device_auth is True


def test_a_device_is_made_one_client_at_a_time(app, client, issuer, clients):
    """Two calls at once: the second waits for the first, and is answered the client it made."""
    device_id = _owned(app, client)
    started, finish = threading.Event(), threading.Event()

    def making():
        started.set()
        assert finish.wait(timeout=10)

    clients.making = making
    answers = []

    def ask():
        answers.append(_ask(app.test_client()).get_json())

    first = threading.Thread(target=ask)
    first.start()
    assert started.wait(timeout=10)
    second = threading.Thread(target=ask)
    second.start()
    # The second is waiting on the first: Pocket ID is asked for one client, once.
    second.join(timeout=0.3)
    assert second.is_alive()
    finish.set()
    first.join(timeout=10)
    second.join(timeout=10)

    assert answers == [{"client_id": f"screen-{device_id}"}] * 2
    assert clients.asked == [f"screen-{device_id}"]


def test_a_request_doesnt_wait_long_for_another_that_is_making_the_client(app, client, issuer, clients, monkeypatch):
    """Pocket ID may take its time, and each request that waits holds one of the broker's threads: it asks again."""
    monkeypatch.setattr(oauth_clients, "MAKING_WAIT_S", 0.05)
    device_id = _owned(app, client)
    started, finish = threading.Event(), threading.Event()

    def making():
        started.set()
        assert finish.wait(timeout=10)

    clients.making = making
    answers = []
    first = threading.Thread(target=lambda: answers.append(_ask(app.test_client()).get_json()))
    first.start()
    assert started.wait(timeout=10)

    told = _ask(client)

    _matches(told, ANSWERS["unavailable"])
    assert told.get_json() == {"error": "the client is still being made"}
    finish.set()
    first.join(timeout=10)
    # The one client, made once, which the next call answers.
    assert answers == [{"client_id": f"screen-{device_id}"}]
    assert clients.asked == [f"screen-{device_id}"]
    assert _ask(client).get_json() == {"client_id": f"screen-{device_id}"}


def _unlink(app, device_id):
    """Unlink the device as its owner does on its page."""
    assert _browser(app).post(f"/device/{device_id}/display/unlink").status_code == 302


def _forget(app, device_id):
    with app.app_context():
        registration.forget(db.session.get_one(Device, device_id))


def _unpair(app, device_id):
    """Take the device from its owner, as `flask devices unpair` does: it keeps its secret."""
    assert app.test_cli_runner().invoke(args=["devices", "unpair", device_id]).exit_code == 0


@pytest.mark.parametrize("remove", [_unlink, _forget, _unpair])
def test_a_device_removed_while_its_client_is_being_made_is_left_without_one(app, client, issuer, clients, remove):
    """An unlinked screen mustn't end up with a client its secret still opens Pocket ID with, nor one no one owns."""
    device_id = _owned(app, client)
    # By another request, while this one waits on Pocket ID.
    clients.making = lambda: _elsewhere(lambda: remove(app, device_id))

    response = _ask(client)

    assert response.status_code == 409
    assert _client_of(app, device_id) is None
    # Made in Pocket ID before the device went, so deleted from it again.
    assert clients.deleted == [f"screen-{device_id}"]
    assert clients.made == {}


@pytest.mark.parametrize("remove", [_unlink, _forget])
def test_a_client_saved_while_the_device_is_being_removed_goes_with_it(
    app, client, issuer, clients, monkeypatch, remove
):
    """The removal looked the device up before its client was saved, and takes the client off it all the same.

    Left on an unlinked screen, the client would go on opening the API: the screen's secret still gets it tokens.
    Unpairing isn't tried: it has written to the device by then, so here the other request would wait for it for good.
    """
    device_id = _owned(app, client)
    forget = oauth_clients.forget

    def forget_once_the_client_is_saved(device):
        # By another request, between the removal's look at the device and its write.
        assert device.oauth_client_id is None
        assert _elsewhere(lambda: _ask(app.test_client()).status_code) == 200
        return forget(device)

    monkeypatch.setattr(oauth_clients, "forget", forget_once_the_client_is_saved)

    remove(app, device_id)

    assert clients.deleted == [f"screen-{device_id}"]
    assert _client_of(app, device_id) is None
    assert _lets_in(client, issuer, device_id) == 401


# --- pairing waits for the client -----------------------------------------------------------------------------------


def test_a_touchscreen_that_asks_isnt_paired_until_its_client_is_made(app, client, issuer, clients):
    """Neither it nor its owner's phone is told so: both setups start together."""
    device_id = _register(client)
    assert _ask(client).status_code == 409

    waiting = _pair(client)

    assert (waiting.status_code, waiting.get_json()) == (202, {"status": "finishing"})
    # It is the user's all the same, and asks as one that is owned.
    assert _device(app, device_id, lambda device: device.owner) == USER
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 409
    assert _pair(client).status_code == 202

    assert _ask(client).status_code == 200

    paired = _pair(client)
    assert paired.status_code == 200
    assert paired.get_json() == {"status": "paired", "type": "touchscreen", "device_id": device_id}
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200


def test_a_touchscreen_that_never_asks_pairs_as_it_always_did(app, client, issuer, clients):
    """Every app from before the clients, on a server that makes them."""
    device_id = _register(client)

    paired = _pair(client)

    assert paired.status_code == 200
    assert paired.get_json()["device_id"] == device_id
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200
    assert clients.asked == []


def test_with_no_oauth_set_up_pairing_is_as_it_was(app, client, clients):
    _register(client)
    assert _ask(client).status_code == 404

    assert _pair(client).status_code == 200
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200


def test_an_epaper_screen_that_asks_isnt_waited_for(app, client, issuer, clients):
    """It has no setup on a phone: its owner goes on to its settings at once."""
    _register_epaper(client)
    assert _ask(client).status_code == 409

    assert _pair(client).status_code == 200
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200


def test_the_pairing_page_is_told_when_pocket_id_cant_make_the_client(app, client, issuer, clients):
    device_id = _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).get_json() == {"status": "finishing"}
    clients.fail = PocketIdError("Pocket ID create client: HTTP 503")

    assert _ask(client).status_code == 503

    failing = _pair(client)
    assert (failing.status_code, failing.get_json()) == (202, {"status": "failing"})
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 409

    # Still failing while the next try is on its way to Pocket ID: the page isn't told otherwise in between.
    seen = []
    clients.fail = None
    clients.making = lambda: seen.append(_elsewhere(lambda: _pair(_browser(app)).get_json()))
    assert _ask(client).status_code == 200
    assert seen == [{"status": "failing"}]
    assert _pair(client).get_json() == {"status": "paired", "type": "touchscreen", "device_id": device_id}


def test_a_touchscreen_that_stops_asking_pairs_as_one_that_never_asked(app, client, issuer, clients, clock):
    """Switched off since: its owner's phone isn't kept waiting for it."""
    _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).status_code == 202

    clock[0] += oauth_clients.ASKING_WINDOW_S - 1
    assert _pair(client).status_code == 202
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 409

    clock[0] += 1
    assert _pair(client).status_code == 200
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200


def test_a_touchscreen_that_asks_again_after_it_stopped_isnt_waited_for_again(app, client, issuer, clients, clock):
    """It was told it is paired meanwhile, as its owner's phone was: a failure then leaves both as they are."""
    _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).status_code == 202
    clock[0] += oauth_clients.ASKING_WINDOW_S
    assert _pair(client).status_code == 200
    clients.fail = PocketIdError("Pocket ID create client: HTTP 503")
    during = []
    clients.making = lambda: during.append(_elsewhere(lambda: _pair(_browser(app)).status_code))

    assert _ask(client).status_code == 503

    assert during == [200]
    assert _pair(client).status_code == 200
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200


def test_a_touchscreen_that_goes_on_asking_is_waited_for_however_long_pocket_id_is_down(
    app, client, issuer, clients, clock
):
    _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).status_code == 202
    clients.fail = PocketIdError("Pocket ID create client: HTTP 503")

    for _ in range(20):
        clock[0] += oauth_clients.ASKING_WINDOW_S - 1
        assert _ask(client).status_code == 503
        assert _pair(client).get_json() == {"status": "failing"}


def test_a_touchscreen_whose_client_takes_pocket_id_long_to_make_is_waited_for_meanwhile(
    app, client, issuer, clients, clock
):
    """One try may outlast the time a touchscreen is given to ask again in: it is asking for all of it."""
    _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).status_code == 202
    meanwhile = []

    def making():
        clock[0] += oauth_clients.ASKING_WINDOW_S + 1
        meanwhile.append(_elsewhere(lambda: _pair(_browser(app)).get_json()))

    clients.making = making
    clients.fail = PocketIdError("Pocket ID create client: no answer")

    assert _ask(client).status_code == 503

    assert meanwhile == [{"status": "finishing"}]
    assert _pair(client).get_json() == {"status": "failing"}


def test_a_touchscreen_paired_before_it_first_asks_is_never_waited_for(app, client, issuer, clients):
    """Every touchscreen in the field after its update: a failure leaves it paired, to ask again."""
    device_id = _owned(app, client)
    clients.fail = PocketIdError("Pocket ID create client: HTTP 503")

    assert _ask(client).status_code == 503

    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 200
    assert _pair(client).status_code == 200
    # Its setup page is its own, not the wait for a client.
    assert client.get(f"/device/{device_id}/setup").status_code == 200


def test_someone_elses_touchscreen_is_theirs_whatever_it_waits_for(app, client, issuer, clients):
    _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).status_code == 202
    stranger = _browser(app, "someone-else")

    assert (_pair(stranger).status_code, _pair(stranger).get_json()) == (409, {"status": "taken"})


def test_the_release_it_was_paired_at_is_kept_while_the_page_waits(app, client, issuer, clients):
    device_id = _register(client)
    assert _ask(client).status_code == 409

    assert _pair(client, version=f"{TAG}+5e8c0aa").status_code == 202
    assert _pair(client, version=f"{TAG}+5e8c0aa").status_code == 202

    assert _device(app, device_id, lambda device: device.wizard_tag) == TAG


def test_a_page_that_waits_pairs_the_touchscreen_once(app, client, issuer, clients, monkeypatch):
    """Its later calls only ask: they'd else write every screen's config to the store again, every two seconds."""
    published = []
    monkeypatch.setattr(config_store, "publish_all", lambda: published.append(True))
    _register(client)
    assert _ask(client).status_code == 409

    assert [_pair(client).status_code for _ in range(3)] == [202, 202, 202]

    assert published == [True]


def test_a_touchscreen_paired_by_a_code_sends_the_phone_to_wait_on_the_pairing_page(
    app, client, issuer, clients, monkeypatch
):
    """No setup starts on the phone before the touchscreen's, whichever way it was paired."""
    # The phone wizard's bundle is never fetched.
    monkeypatch.setattr(wizard_bundles, "_start", lambda _app, _tag: None)
    device_id = _register(client)
    assert _ask(client).status_code == 409
    with app.app_context():
        code = pairing.issue_code(device_id)

    paired = client.post("/pair/add", data={"code": code, "version": f"{TAG}+5e8c0aa"})
    assert paired.headers["Location"] == f"/device/{device_id}/setup"

    held = client.get(f"/device/{device_id}/setup")
    assert held.status_code == 302
    assert held.headers["Location"] == f"/pair/add?t={_token()}&v={TAG}"
    # That page is the touchscreen's own pairing page, which asks until the client is made.
    page = client.get(held.headers["Location"]).get_data(as_text=True)
    assert f'data-token="{_token()}"' in page
    assert "Connecting to your device" in page
    assert _pair(client, version=TAG).get_json() == {"status": "finishing"}

    assert _ask(client).status_code == 200

    assert _pair(client, version=TAG).status_code == 200
    assert _device(app, device_id, lambda device: device.wizard_tag) == TAG
    # And from there on to the wait for its phone wizard, as any touchscreen just paired.
    setup = client.get(f"/device/{device_id}/setup")
    assert setup.status_code == 200
    assert "Getting the setup ready for your touchscreen." in setup.get_data(as_text=True)


def test_a_replaced_pi_ends_with_its_old_client_deleted_and_its_new_one_made(app, client, issuer, clients):
    """The same Pi set up again: the earlier registration goes with its client, and the new one waits for its own."""
    old = _with_client(app, client, OTHER_SECRET)
    new = _register(client)
    assert _ask(client).status_code == 409
    assert _pair(client).get_json()["status"] == "registered"

    replacing = _pair(client, replace=True)

    # Replaced at once, as the Pi is the user's from then on; the page waits for the new client.
    assert (replacing.status_code, replacing.get_json()) == (202, {"status": "finishing"})
    assert _device(app, old, lambda device: device) is None
    assert clients.deleted == [f"screen-{old}"]

    assert _ask(client).get_json() == {"client_id": f"screen-{new}"}
    assert _pair(client, replace=True).status_code == 200
    assert clients.made.keys() == {f"screen-{new}"}
    assert _client_of(app, new) == f"screen-{new}"


# --- removing a screen ----------------------------------------------------------------------------------------------


def _lets_in(client, issuer, device_id):
    """Return the status of a request with a token for the device's client."""
    return client.get(ACCOUNT_URL, headers=_auth(issuer.token(sub=f"client-screen-{device_id}"))).status_code


def test_unlinking_a_screen_deletes_its_client_and_its_token_opens_nothing(app, client, issuer, clients):
    device_id = _with_client(app, client)
    assert _lets_in(client, issuer, device_id) == 200

    assert client.post(f"/device/{device_id}/display/unlink").status_code == 302

    assert clients.deleted == [f"screen-{device_id}"]
    assert _client_of(app, device_id) is None
    assert _lets_in(client, issuer, device_id) == 401
    assert client.get(ACCOUNT_URL, headers=_auth()).status_code == 401
    assert _ask(client).status_code == 401


def test_a_screen_is_unlinked_even_if_pocket_id_wont_delete_its_client(app, client, issuer, clients, caplog):
    device_id = _with_client(app, client)
    clients.fail = PocketIdError("Pocket ID delete client: HTTP 500")

    with caplog.at_level(logging.WARNING):
        assert client.post(f"/device/{device_id}/display/unlink").status_code == 302

    assert _device(app, device_id, lambda device: device.display_secret_hash) is None
    assert _client_of(app, device_id) is None
    # The client is still in Pocket ID, and opens nothing: no device has it.
    assert f"screen-{device_id}" in clients.made
    assert _lets_in(client, issuer, device_id) == 401
    assert any(f"screen-{device_id}" in message and "HTTP 500" in message for message in caplog.messages)


def test_unlinking_a_screen_with_no_client_asks_pocket_id_nothing(app, client, issuer, clients):
    device_id = _owned(app, client)

    assert client.post(f"/device/{device_id}/display/unlink").status_code == 302

    assert clients.deleted == []


def test_forgetting_a_screen_deletes_its_client(app, client, issuer, clients, cli):
    device_id = _with_client(app, client)

    assert cli("forget", device_id).exit_code == 0

    assert clients.deleted == [f"screen-{device_id}"]
    assert _device(app, device_id, lambda device: device) is None
    assert _lets_in(client, issuer, device_id) == 401


def test_a_screen_is_forgotten_even_if_pocket_id_wont_delete_its_client(app, client, issuer, clients, cli, caplog):
    device_id = _with_client(app, client)
    clients.fail = OAuthError("OAuth token: the request failed")

    with caplog.at_level(logging.WARNING):
        assert cli("forget", device_id).exit_code == 0

    assert _device(app, device_id, lambda device: device) is None
    assert any(f"screen-{device_id}" in message for message in caplog.messages)


def test_devs_forget_this_screen_deletes_its_client(app, client, issuer, clients):
    app.config["ENVIRONMENT_LABEL"] = "DEV"
    device_id = _with_client(app, client)

    assert client.post(f"/device/{device_id}/forget").status_code == 302

    assert clients.deleted == [f"screen-{device_id}"]
    assert _device(app, device_id, lambda device: device) is None


def test_unpairing_a_screen_deletes_its_client_and_it_is_made_one_again_when_next_paired(
    app, client, issuer, clients, cli
):
    device_id = _with_client(app, client)

    assert cli("unpair", device_id).exit_code == 0

    assert clients.deleted == [f"screen-{device_id}"]
    assert _client_of(app, device_id) is None
    assert _lets_in(client, issuer, device_id) == 401
    # No one owns it: its secret is good again, and gets it no client.
    assert _ask(client).status_code == 409

    assert _pair(client).status_code == 202
    assert _ask(client).get_json() == {"client_id": f"screen-{device_id}"}
    assert _lets_in(client, issuer, device_id) == 200


def test_a_screen_handed_to_someone_else_keeps_its_client(app, client, issuer, clients):
    """It is the same screen with the same secret, and is never without an owner."""
    device_id = _with_client(app, client)
    with app.app_context():
        code = pairing.issue_code(device_id)

    assert _browser(app, "someone-else").post("/pair/add", data={"code": code}).status_code == 302

    assert clients.deleted == []
    assert _client_of(app, device_id) == f"screen-{device_id}"
    assert _lets_in(client, issuer, device_id) == 200


def test_a_screen_dropped_for_waiting_too_long_takes_a_client_it_shouldnt_have_with_it(app, client, issuer, clients):
    """A screen no one owns has no client; one that somehow does loses it as it is dropped."""
    stale = _register(client)
    with app.app_context():
        device = db.session.get_one(Device, stale)
        device.oauth_client_id = f"screen-{stale}"
        device.created_at = datetime.now(UTC) - registration.UNPAIRED_TTL - timedelta(minutes=1)
        db.session.commit()

    _register(client, OTHER_SECRET)

    assert _device(app, stale, lambda device: device) is None
    assert clients.deleted == [f"screen-{stale}"]


def test_registering_makes_no_client(app, client, issuer, clients):
    """Anyone can register, and a screen no one owns needs none."""
    device_id = _register(client)
    again = client.post("/api/devices/register", json=TOUCHSCREEN["registration"])

    assert (again.status_code, again.get_json()) == (200, {"device_id": device_id})
    assert clients.asked == []
    assert _client_of(app, device_id) is None
