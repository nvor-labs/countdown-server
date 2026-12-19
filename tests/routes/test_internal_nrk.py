"""The NRK provider's internal API (broker/routes/internal/nrk.py): its targets, and its owners' NRK tokens.

The tokens are renewed here, in the broker (services/nrk_session.py): the session's cookies never leave it.
"""

from datetime import datetime

import fakeredis
import pytest
from countdown_api import fixtures
from countdown_api import keys as store_keys

from broker.clients import nrk, pocket_id
from broker.db import db
from broker.models import Device, DeviceConfig, NrkSession
from tests import fake_nrk
from tests.query_count import count_queries

TOKEN = "internal-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TOUCHSCREEN = fixtures.load("touchscreen.json")
PINNED = TOUCHSCREEN["config"]["podcasts"]["pinned"]
NOW = datetime.fromisoformat("2026-11-30T12:00:00+00:00")
OWNER = "owner-1"
TARGETS = "/internal/providers/nrk/targets"


def token_path(owner=OWNER):
    return f"/internal/providers/nrk/owners/{owner}/token"


@pytest.fixture
def store(app):
    store = fakeredis.FakeRedis(decode_responses=True)
    # What an unlinking deletes, it deletes in the app's store.
    app.extensions["redis"] = store
    return store


@pytest.fixture
def internal(app, store):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


def add_device(device_id, *, owner=OWNER, type="touchscreen", pinned=(), enabled=True):  # noqa: A002 -- the column's name
    device = Device(device_id=device_id, type=type, created_at=NOW, paired_at=NOW, owner=owner)
    device.config = DeviceConfig(podcasts_pinned=list(pinned), podcasts_enabled=enabled)
    db.session.add(device)
    db.session.commit()


@pytest.fixture
def linked(app):
    with app.app_context():
        fake_nrk.link(OWNER)


def renewed(token="token-2", cookie="cookie-2"):  # noqa: S107 -- a fake one
    return nrk.Session(cookie=cookie, access_token=token, expires_at=4_000_000_000, user_id=fake_nrk.NRK_USER)


@pytest.mark.parametrize(("method", "path"), [("GET", TARGETS), ("POST", token_path())], ids=["targets", "token"])
@pytest.mark.parametrize("authorization", [None, "Bearer wrong"])
def test_a_missing_or_wrong_token_is_401(internal, linked, method, path, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = internal.open(path, method=method, json={"renew": False}, headers=headers)
    assert response.status_code == 401
    assert response.get_json() == {"error": "unauthorized"}


@pytest.mark.parametrize(("method", "path"), [("GET", TARGETS), ("POST", token_path())], ids=["targets", "token"])
def test_with_no_internal_token_set_both_are_503(internal, app, linked, method, path):
    app.config["INTERNAL_API_TOKEN"] = ""
    assert internal.open(path, method=method, json={"renew": False}, headers=AUTH).status_code == 503


def test_the_targets_are_the_touchscreens_with_podcasts_on_whose_owner_has_nrk_linked(internal, app, linked):
    with app.app_context():
        add_device("0000000000b1", pinned=PINNED)
        add_device("0000000000a1")
        add_device("0000000000c1", enabled=False)
        add_device("0000000000d1", type="epaper")
        add_device("0000000000e1", owner="owner-2")
        add_device("0000000000f1", owner=None)

    response = internal.get(TARGETS, headers=AUTH)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {
        "targets": [
            {"device_id": "0000000000a1", "owner_id": OWNER, "pinned": []},
            {"device_id": "0000000000b1", "owner_id": OWNER, "pinned": PINNED},
        ]
    }


def test_an_owner_who_may_not_use_podcasts_has_no_targets(internal, app, linked, monkeypatch):
    app.config["PODCASTS_GROUP"] = "podcasts"
    with app.app_context():
        fake_nrk.link("owner-2")
        add_device("0000000000a1")
        add_device("0000000000b1", owner="owner-2")
    monkeypatch.setattr(pocket_id, "groups_of", lambda user_id: frozenset({"podcasts"} if user_id == OWNER else ()))

    assert [t["device_id"] for t in internal.get(TARGETS, headers=AUTH).get_json()["targets"]] == ["0000000000a1"]


def test_the_targets_take_the_same_few_queries_however_many_screens(internal, app, linked):
    def queries_for(count):
        with app.app_context():
            for n in range(count):
                add_device(f"{len(added) + n:012x}")
            added.extend(range(count))
            with count_queries(db.engine) as statements:
                assert internal.get(TARGETS, headers=AUTH).status_code == 200
        return len(statements)

    added: list[int] = []
    assert queries_for(1) == queries_for(5)


def test_no_one_linked_is_no_targets(internal, app):
    with app.app_context():
        add_device("0000000000a1")

    assert internal.get(TARGETS, headers=AUTH).get_json() == {"targets": []}


def test_a_fresh_token_is_answered_as_it_is(internal, linked, monkeypatch):
    monkeypatch.setattr(nrk, "renew", lambda _cookie: pytest.fail("renewed a fresh token"))

    response = internal.post(token_path(), json={"renew": False}, headers=AUTH)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.get_json() == {"access_token": fake_nrk.TOKEN, "nrk_user_id": fake_nrk.NRK_USER}


def test_no_body_is_no_renewal(internal, linked):
    response = internal.post(token_path(), headers=AUTH)

    assert response.get_json() == {"access_token": fake_nrk.TOKEN, "nrk_user_id": fake_nrk.NRK_USER}


def test_renew_renews_it_with_the_cookies_and_keeps_the_new_session(internal, app, linked, monkeypatch):
    asked = []
    monkeypatch.setattr(nrk, "renew", lambda cookie: asked.append(cookie) or renewed())

    response = internal.post(token_path(), json={"renew": True}, headers=AUTH)

    assert response.status_code == 200
    assert response.get_json() == {"access_token": "token-2", "nrk_user_id": fake_nrk.NRK_USER}
    assert asked == [fake_nrk.COOKIE]
    with app.app_context():
        session = db.session.get_one(NrkSession, OWNER)
        assert (session.access_token, session.cookie) == ("token-2", "cookie-2")


def test_a_token_about_to_expire_is_renewed_without_being_asked(internal, app, monkeypatch):
    with app.app_context():
        fake_nrk.link(OWNER, expires_at=0)
    monkeypatch.setattr(nrk, "renew", lambda _cookie: renewed())

    response = internal.post(token_path(), json={"renew": False}, headers=AUTH)

    assert response.get_json()["access_token"] == "token-2"


def test_the_cookies_never_leave_the_broker(internal, linked, monkeypatch):
    monkeypatch.setattr(nrk, "renew", lambda _cookie: renewed())

    for renew in (False, True):
        response = internal.post(token_path(), json={"renew": renew}, headers=AUTH)
        assert set(response.get_json()) == {"access_token", "nrk_user_id"}
        assert fake_nrk.COOKIE not in response.get_data(as_text=True)
        assert "cookie-2" not in response.get_data(as_text=True)


def test_an_owner_without_nrk_is_404_not_linked(internal):
    response = internal.post(token_path("owner-2"), json={"renew": False}, headers=AUTH)

    assert response.status_code == 404
    assert response.get_json() == {"error": "not_linked"}


def test_a_session_nrk_wont_renew_is_unlinked_with_its_podcasts_and_is_404(internal, app, store, monkeypatch, caplog):
    with app.app_context():
        add_device("0000000000a1", pinned=PINNED)
        fake_nrk.link(OWNER)
    store.set(store_keys.podcasts("0000000000a1"), "{}")
    store.sadd(store_keys.subscription(store_keys.NRK), "0000000000a1")

    def refused(cookie):
        msg = "NRK refused the token (401)"
        raise nrk.SessionRefusedError(msg)

    monkeypatch.setattr(nrk, "renew", refused)

    response = internal.post(token_path(), json={"renew": True}, headers=AUTH)

    assert response.status_code == 404
    assert response.get_json() == {"error": "not_linked"}
    with app.app_context():
        assert db.session.get(NrkSession, OWNER) is None
    assert store.get(store_keys.podcasts("0000000000a1")) is None
    assert "0000000000a1" not in store.smembers(store_keys.subscription(store_keys.NRK))
    assert internal.get(TARGETS, headers=AUTH).get_json() == {"targets": []}
    for secret in (fake_nrk.COOKIE, fake_nrk.TOKEN, fake_nrk.NRK_USER):
        assert secret not in caplog.text


def test_nrk_unreachable_is_502_and_keeps_the_session(internal, app, linked, monkeypatch, caplog):
    def down(cookie):
        msg = "Couldn't reach NRK for the token's renewal (ConnectTimeout)"
        raise nrk.NrkError(msg)

    monkeypatch.setattr(nrk, "renew", down)

    response = internal.post(token_path(), json={"renew": True}, headers=AUTH)

    assert response.status_code == 502
    assert response.get_json() == {"error": "nrk_unavailable"}
    with app.app_context():
        assert db.session.get(NrkSession, OWNER) is not None
    for secret in (fake_nrk.COOKIE, fake_nrk.TOKEN, fake_nrk.NRK_USER, OWNER):
        assert secret not in caplog.text


@pytest.mark.parametrize("body", [{"renew": "yes"}, {"renew": 1}, {"renew": None}, ["renew"], "true"])
def test_a_body_that_isnt_a_renew_flag_is_400(internal, linked, body):
    response = internal.post(token_path(), json=body, headers=AUTH)

    assert response.status_code == 400
    assert response.get_json() == {"error": "bad_request"}


def test_a_body_that_isnt_json_is_400(internal, linked):
    response = internal.post(token_path(), data="renew", content_type="application/json", headers=AUTH)

    assert response.status_code == 400
