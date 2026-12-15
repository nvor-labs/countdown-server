"""The NRK provider (broker/providers/nrk.py), with NRK (tests/fake_nrk.py), Redis and the broker's internal API faked.

It reads no database: it asks the broker for its targets and its owners' tokens (routes/internal/nrk.py). The store
contract's podcasts.json is the stored shape: the example touchscreen's owner's favourite (Dagsnytt 18), then its
pinned show (Abels tårn), as touchscreen.json's config pins it. The last tests run it against the broker's real routes,
the database and all.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import fakeredis
import pytest
import responses
from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_api.models import StoredPodcasts
from flask import Flask

from broker import create_app
from broker.clients import nrk as client
from broker.db import db
from broker.models import Device, DeviceConfig, NrkSession
from broker.providers import nrk
from broker.providers.internal_client import InternalApiError, InternalClient
from broker.providers.nrk import NrkProvider
from tests import fake_nrk

PODCASTS = fixtures.load("podcasts.json")
TOUCHSCREEN = fixtures.load("touchscreen.json")
DEVICE = PODCASTS["device_id"]
OTHER_DEVICE = "0000000000b2"
OWNER = "owner-1"
OTHER_OWNER = "owner-2"
NOW = datetime.fromisoformat(PODCASTS["value"]["fetched_at"])
PINNED = TOUCHSCREEN["config"]["podcasts"]["pinned"]
TARGETS = "/internal/providers/nrk/targets"
SECRETS = (fake_nrk.COOKIE, fake_nrk.TOKEN, fake_nrk.NRK_USER, "stale-token")


def token_path(owner):
    return f"/internal/providers/nrk/owners/{owner}/token"


class FakeClient:
    """The broker's internal API as the provider calls it: what it answers, scripted, and what it was asked."""

    def __init__(self) -> None:
        self.targets = [{"device_id": DEVICE, "owner_id": OWNER, "pinned": PINNED}]
        # By owner: the token answered, or an InternalApiError to raise. A renewal answers `renewed`'s.
        self.tokens: dict[str, object] = {OWNER: fake_nrk.TOKEN, OTHER_OWNER: fake_nrk.TOKEN}
        self.renewed: dict[str, object] = {}
        self.fail_targets: InternalApiError | None = None
        self.calls: list[tuple] = []

    def get_json(self, path):
        self.calls.append(("GET", path))
        assert path == TARGETS
        if self.fail_targets is not None:
            raise self.fail_targets
        return {"targets": self.targets}

    def post_json(self, path, body):
        self.calls.append(("POST", path, body))
        owner = path.removeprefix("/internal/providers/nrk/owners/").removesuffix("/token")
        answer = self.renewed.get(owner, self.tokens[owner]) if body["renew"] else self.tokens[owner]
        if isinstance(answer, InternalApiError):
            raise answer
        return {"access_token": answer, "nrk_user_id": fake_nrk.NRK_USER}

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


def not_linked():
    return InternalApiError("Internal API: POST answered 404", status=404, error="not_linked")


@pytest.fixture
def store():
    store = fakeredis.FakeRedis(decode_responses=True)
    store.sadd(store_keys.subscription(store_keys.NRK), DEVICE)
    return store


@pytest.fixture
def fake(monkeypatch):
    return fake_nrk.FakeNrk().install(monkeypatch)


@pytest.fixture
def broker():
    return FakeClient()


@pytest.fixture
def provider(store, fake, broker):
    # A bare app: the provider reads nothing from the database.
    return NrkProvider(Flask(__name__), store, clock=NOW.timestamp, client=broker)


def stored(store, device_id=DEVICE):
    value = store.get(store_keys.podcasts(device_id))
    return None if value is None else StoredPodcasts.model_validate_json(value)


def refuse(monkeypatch, fake, token="stale-token"):  # noqa: S107 -- a fake one
    """Have NRK refuse `token` for the favourites and progress, as it does an expired one; return what it refused."""
    refused = []
    for name in ("favourites", "progresses"):
        real = getattr(fake, name)

        def refusing(given, *args, real=real, name=name):
            if given == token:
                refused.append(name)
                msg = f"NRK refused the {name} (401)"
                raise client.SessionRefusedError(msg)
            return real(given, *args)

        monkeypatch.setattr(client, name, refusing)
    return refused


def test_writes_the_favourites_then_the_pinned_shows_as_the_contracts_example(provider, store):
    assert provider.run_cycle() == 1

    assert stored(store) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert 0 < store.ttl(store_keys.podcasts(DEVICE)) <= nrk.TTL_S == PODCASTS["ttl_s"]


def test_asks_the_broker_for_the_targets_and_the_owners_token_once(provider, broker, store):
    store.sadd(store_keys.subscription(store_keys.NRK), OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OWNER, "pinned": []})

    assert provider.run_cycle() == 2

    assert broker.calls == [("GET", TARGETS), ("POST", token_path(OWNER), {"renew": False})]


def test_asks_nrk_as_the_owner_for_their_favourites_and_progress(provider, fake):
    provider.run_cycle()

    assert ("favourites", fake_nrk.TOKEN, fake_nrk.NRK_USER) in fake.calls
    assert ("episodes", "dagsnytt_atten", "20") in fake.calls
    progress = [call for call in fake.calls if call[0] == "progresses"]
    assert [call[3].split("?")[0] for call in progress] == [
        "/radio/userdata/{userId}/progress/podcast/dagsnytt_atten",
        "/radio/userdata/{userId}/progress/podcast/abels_taarn",
    ]


def test_only_the_targets_in_the_subscription_are_read(provider, broker, store):
    """The settings site leaves out of `v1:sub:nrk` an owner who may not use Podcasts; the targets don't."""
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": []})

    assert provider.run_cycle() == 1

    assert stored(store, OTHER_DEVICE) is None
    assert ("POST", token_path(OTHER_OWNER), {"renew": False}) not in broker.calls


def test_no_subscription_asks_nothing(provider, broker, store, fake):
    store.delete(store_keys.subscription(store_keys.NRK))

    assert provider.run_cycle() == 0
    assert broker.calls == []
    assert fake.calls == []


def test_a_pinned_favourite_is_listed_once_as_a_favourite(provider, broker, store):
    broker.targets[0]["pinned"] = ["dagsnytt_atten"]

    provider.run_cycle()

    assert [(show.id, show.pinned) for show in stored(store).shows] == [("dagsnytt_atten", False)]


def test_a_show_nrk_hasnt_is_left_out(provider, broker, store):
    broker.targets[0]["pinned"] = ["gone_show", "abels_taarn"]

    provider.run_cycle()

    assert [show.id for show in stored(store).shows] == ["dagsnytt_atten", "abels_taarn"]


def test_nrk_down_keeps_what_was_stored(provider, store, fake):
    provider.run_cycle()
    before = store.get(store_keys.podcasts(DEVICE))
    fake.fail["episodes"] = client.NrkError("NRK answered a show's episodes with 503")

    assert provider.run_cycle() == 0

    assert store.get(store_keys.podcasts(DEVICE)) == before


def test_a_nudge_reads_only_the_devices_that_changed(provider, broker, fake):
    provider.run_cycle()
    asked = len(fake.calls)
    provider.nudged = True

    provider.run_cycle()
    assert len(fake.calls) == asked

    broker.targets[0]["pinned"] = []
    provider.run_cycle()
    assert len(fake.calls) > asked


def test_a_nudge_reads_a_device_whose_list_a_new_link_deleted(provider, store):
    provider.run_cycle()
    # Signing in to NRK again (or unlinking and linking) deletes the list but changes nothing the device wants.
    store.delete(store_keys.podcasts(DEVICE))
    provider.nudged = True

    assert provider.run_cycle() == 1
    assert stored(store) == StoredPodcasts.model_validate(PODCASTS["value"])


def test_a_refused_token_is_renewed_once_and_asked_again(provider, broker, store, fake, monkeypatch, caplog):
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = fake_nrk.TOKEN
    refused = refuse(monkeypatch, fake)

    assert provider.run_cycle() == 1

    assert stored(store) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert broker.posts() == [
        ("POST", token_path(OWNER), {"renew": False}),
        ("POST", token_path(OWNER), {"renew": True}),
    ]
    assert refused == ["favourites"]
    assert [call[1] for call in fake.calls if call[0] == "favourites"] == [fake_nrk.TOKEN]
    for secret in SECRETS:
        assert secret not in caplog.text


def test_a_token_refused_after_its_renewal_isnt_renewed_again(provider, broker, store, fake, monkeypatch, caplog):
    store.sadd(store_keys.subscription(store_keys.NRK), OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OWNER, "pinned": []})
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = "stale-token"
    refused = refuse(monkeypatch, fake)

    assert provider.run_cycle() == 0

    # Asked again once with the renewed token; its other device isn't asked for at all once it's refused again.
    assert refused == ["favourites", "favourites"]
    # One renewal for the owner in the cycle, however many of their devices or calls are refused.
    assert [call[2] for call in broker.posts()] == [{"renew": False}, {"renew": True}]
    for secret in SECRETS:
        assert secret not in caplog.text


def test_a_progress_refusal_renews_too(provider, broker, store, fake, monkeypatch):
    broker.tokens[OWNER] = "progress-stale"
    broker.renewed[OWNER] = fake_nrk.TOKEN
    real = fake.progresses

    def progresses(token, user_id, href):
        if token == "progress-stale":
            msg = "NRK refused the progresses (401)"
            raise client.SessionRefusedError(msg)
        return real(token, user_id, href)

    # The favourites take any token: only the progress refuses the first.
    monkeypatch.setattr(client, "progresses", progresses)

    assert provider.run_cycle() == 1
    assert stored(store) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert [call[2] for call in broker.posts()] == [{"renew": False}, {"renew": True}]


def test_an_owner_not_linked_is_skipped_and_the_others_still_read(provider, broker, store, fake, caplog):
    store.sadd(store_keys.subscription(store_keys.NRK), OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": []})
    broker.tokens[OWNER] = not_linked()

    assert provider.run_cycle() == 1

    assert stored(store) is None
    assert stored(store, OTHER_DEVICE) is not None
    assert OWNER not in caplog.text


def test_an_owner_whose_renewal_finds_it_unlinked_is_skipped(provider, broker, store, fake, monkeypatch):
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = not_linked()
    refuse(monkeypatch, fake)

    assert provider.run_cycle() == 0
    assert stored(store) is None


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: POST answered 502", status=502, error="nrk_unavailable"),
        InternalApiError("Internal API: POST failed (ReadTimeout)"),
        InternalApiError("Internal API: POST couldn't connect (ConnectionError)"),
        # A broker without the route yet, mid-deploy: not the owner unlinked.
        InternalApiError("Internal API: POST answered 404", status=404),
    ],
    ids=["502", "timeout", "unreachable", "404-without-not-linked"],
)
def test_a_token_the_broker_cant_give_keeps_what_was_stored(provider, broker, store, error, caplog):
    provider.run_cycle()
    before = store.get(store_keys.podcasts(DEVICE))
    broker.tokens[OWNER] = error

    assert provider.run_cycle() == 0

    assert store.get(store_keys.podcasts(DEVICE)) == before
    assert len(broker.posts()) == 2  # once a cycle
    assert "couldn't get an owner's NRK token" in caplog.text
    assert OWNER not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: GET answered 502", status=502),
        InternalApiError("Internal API: GET failed (ReadTimeout)"),
    ],
    ids=["502", "timeout"],
)
def test_targets_the_broker_cant_give_end_the_cycle_keeping_what_was_stored(provider, broker, store, fake, error):
    provider.run_cycle()
    before = store.get(store_keys.podcasts(DEVICE))
    asked = len(fake.calls)
    broker.fail_targets = error

    assert provider.run_cycle() == 0

    assert store.get(store_keys.podcasts(DEVICE)) == before
    assert len(fake.calls) == asked
    # And a nudge after it still knows what the device was read for.
    broker.fail_targets = None
    provider.nudged = True
    assert provider.run_cycle() == 0
    assert len(fake.calls) == asked


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"targets": "x"},
        {"targets": [{"device_id": DEVICE}]},
        {"targets": [{"device_id": DEVICE, "owner_id": 1, "pinned": []}]},
    ],
    ids=["no-targets", "not-a-list", "no-owner", "not-strings"],
)
def test_targets_not_as_expected_end_the_cycle(provider, broker, store, monkeypatch, answer, fake):
    monkeypatch.setattr(broker, "get_json", lambda _path: answer)

    assert provider.run_cycle() == 0
    assert fake.calls == []


def test_a_token_answer_not_as_expected_skips_the_owner(provider, broker, store, monkeypatch, fake):
    monkeypatch.setattr(broker, "post_json", lambda _path, _body: {"access_token": 1})

    assert provider.run_cycle() == 0
    assert stored(store) is None


def test_reads_nothing_from_the_database():
    """Its owners' sessions, and the cookies that renew them, are the broker's alone (routes/internal/nrk.py)."""
    source = Path(nrk.__file__).read_text()
    for module in ("broker.db", "broker.models", "nrk_session", "renderer_config", "app_context"):
        assert module not in source


def test_runs_in_the_brokers_app_until_its_container_drops_the_database():
    """create_app only for docker-compose.yml's writable mount, which tests/test_compose.py ties to it (Wave 3)."""
    served = []

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(nrk.loop, "serve", lambda *args: served.append(args))
        nrk.main()

    assert served == [(NrkProvider, create_app)]


BROKER = "http://countdown-server:5000"


def _answered_by(app, mock):
    """Answer the internal client's requests with the broker's own app: the real client against the real routes."""
    flask = app.test_client()

    def answer(request):
        body = json.loads(request.body) if request.body else None
        response = flask.open(
            urlsplit(request.url).path, method=request.method, json=body, headers=dict(request.headers)
        )
        return response.status_code, {"Content-Type": response.content_type}, response.get_data()

    pattern = re.compile(re.escape(BROKER) + "/.*")
    for method in (responses.GET, responses.POST):
        mock.add_callback(method, pattern, callback=answer)


@pytest.fixture
def through_the_broker(app, store, fake):
    """Return the provider calling the broker's routes, the example touchscreen and its owner's NRK in the database."""
    app.config["INTERNAL_API_TOKEN"] = "internal-token"
    # What an unlinking deletes, it deletes in the app's store.
    app.extensions["redis"] = store
    with app.app_context():
        device = Device(device_id=DEVICE, type="touchscreen", created_at=NOW, paired_at=NOW, owner=OWNER)
        device.config = DeviceConfig(podcasts_pinned=PINNED)
        db.session.add(device)
        db.session.commit()
        fake_nrk.link(OWNER)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        _answered_by(app, mock)
        internal = InternalClient(BROKER, "internal-token", sleep=lambda _seconds: None)
        yield NrkProvider(Flask(__name__), store, clock=NOW.timestamp, client=internal)


def test_through_the_brokers_routes_it_writes_the_contracts_example(through_the_broker, store):
    assert through_the_broker.run_cycle() == 1

    assert stored(store) == StoredPodcasts.model_validate(PODCASTS["value"])


def test_through_the_brokers_routes_a_session_nrk_wont_renew_is_unlinked_with_its_podcasts(
    through_the_broker, app, store, fake, monkeypatch, caplog
):
    through_the_broker.run_cycle()
    with app.app_context():
        fake_nrk.link(OWNER, expires_at=0)

    def refused(cookie):
        msg = "NRK refused the token (401)"
        raise client.SessionRefusedError(msg)

    monkeypatch.setattr(client, "renew", refused)

    assert through_the_broker.run_cycle() == 0

    with app.app_context():
        assert db.session.get(NrkSession, OWNER) is None
    assert stored(store) is None
    assert DEVICE not in store.smembers(store_keys.subscription(store_keys.NRK))
    for secret in SECRETS:
        assert secret not in caplog.text
