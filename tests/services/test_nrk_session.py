"""An owner's NRK session (broker/services/nrk_session.py): one renewal at a time, as NRK rotates the cookies.

The NRK provider asks the broker for its owners' tokens (routes/internal/nrk.py), while the touchscreens' podcast
routes use the same sessions, all in the broker's one process. A renewal spends the session's cookies for new ones, so
two at once would have the second renew with cookies NRK has already rotated: refused, and the account unlinked.
"""

import threading
import time

import pytest

from broker.clients import nrk
from broker.db import db
from broker.models import NrkSession
from broker.services import nrk_session
from tests import fake_nrk

OWNER = "owner-1"


def _callers(user_id):
    """Return how many callers hold or wait for the user's session lock."""
    entry = nrk_session._locks.get(user_id)
    return 0 if entry is None else entry.users


class RotatingNrk:
    """NRK's renewal: it takes only the newest cookies, and rotates them. Records whether two ever overlap."""

    def __init__(self) -> None:
        self.current = fake_nrk.COOKIE
        self.calls = 0
        self.inside = 0
        self.overlapped = False
        self.second_arrived = threading.Event()
        self._lock = threading.Lock()

    def renew(self, cookie: str) -> nrk.Session:
        with self._lock:
            self.calls += 1
            self.inside += 1
            self.overlapped |= self.inside > 1
            first = self.calls == 1
            if not first:
                self.second_arrived.set()
        if first:
            # Until a second caller has come in, or has read the session and waits for the lock (if there is one).
            deadline = time.monotonic() + 5
            while not self.second_arrived.is_set() and _callers(OWNER) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
        with self._lock:
            self.inside -= 1
            if cookie != self.current:
                msg = "NRK refused the token's renewal (401)"
                raise nrk.SessionRefusedError(msg)
            self.current = f"cookie-{self.calls + 1}"
            return nrk.Session(
                cookie=self.current,
                access_token=f"token-{self.calls + 1}",
                expires_at=4_000_000_000,
                user_id=fake_nrk.NRK_USER,
            )


@pytest.fixture
def linked(app):
    with app.app_context():
        fake_nrk.link(OWNER)


def renew_in_threads(app, count):
    answers: list[object] = [None] * count

    def renew(index):
        with app.app_context():
            try:
                answers[index] = nrk_session.access(OWNER, renew=True)
            except Exception as error:  # noqa: BLE001 -- the test asserts on it
                answers[index] = error

    threads = [threading.Thread(target=renew, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    return answers


def test_two_renewals_at_once_renew_it_once_and_both_get_the_new_token(app, linked, monkeypatch):
    fake = RotatingNrk()
    monkeypatch.setattr(nrk, "renew", fake.renew)

    answers = renew_in_threads(app, 2)

    assert not fake.overlapped
    assert fake.calls == 1
    assert answers == [("token-2", fake_nrk.NRK_USER)] * 2
    with app.app_context():
        session = db.session.get_one(NrkSession, OWNER)
        assert (session.access_token, session.cookie) == ("token-2", "cookie-2")


def test_one_owners_renewal_doesnt_hold_up_anothers(app, monkeypatch):
    with app.app_context():
        fake_nrk.link(OWNER)
        fake_nrk.link("owner-2")
    started = threading.Event()
    release = threading.Event()

    def slow_renew(cookie):
        started.set()
        release.wait(timeout=5)
        return nrk.Session(cookie="c", access_token="t", expires_at=4_000_000_000, user_id=fake_nrk.NRK_USER)

    monkeypatch.setattr(nrk, "renew", slow_renew)

    def renew_owner():
        with app.app_context():
            nrk_session.access(OWNER, renew=True)

    thread = threading.Thread(target=renew_owner)
    thread.start()
    try:
        assert started.wait(timeout=5)
        with app.app_context():
            # Fresh, so not renewed: but it mustn't wait for the first owner's renewal either.
            assert nrk_session.access("owner-2") == (fake_nrk.TOKEN, fake_nrk.NRK_USER)
    finally:
        release.set()
        thread.join(timeout=5)


def test_a_session_unlinked_while_waiting_is_not_linked(app, linked, monkeypatch):
    fake = RotatingNrk()

    def refuse_and_unlink(cookie):
        fake.renew("spent")  # counts the call, and lets the second in if nothing stops it

    monkeypatch.setattr(nrk, "renew", refuse_and_unlink)

    answers = renew_in_threads(app, 2)

    assert fake.calls == 1
    assert all(isinstance(answer, nrk_session.NotLinkedError) for answer in answers)
    with app.app_context():
        assert db.session.get(NrkSession, OWNER) is None


def test_no_lock_is_kept_once_no_one_renews(app, linked, monkeypatch):
    monkeypatch.setattr(nrk, "renew", RotatingNrk().renew)

    renew_in_threads(app, 3)

    assert nrk_session.busy() == 0


def test_an_unlink_during_a_renewal_waits_for_it_and_stays_unlinked(app, linked, monkeypatch):
    """Else the renewal would save the session again after the owner unlinked it."""
    renewing = threading.Event()
    release = threading.Event()

    def slow_renew(cookie):
        renewing.set()
        release.wait(timeout=5)
        return nrk.Session(cookie="c", access_token="t", expires_at=4_000_000_000, user_id=fake_nrk.NRK_USER)

    monkeypatch.setattr(nrk, "renew", slow_renew)
    unlinked = threading.Event()

    def renew():
        with app.app_context():
            nrk_session.access(OWNER, renew=True)

    def unlink():
        with app.app_context():
            nrk_session.unlink(OWNER)
        unlinked.set()

    renewal = threading.Thread(target=renew)
    renewal.start()
    assert renewing.wait(timeout=5)
    unlinking = threading.Thread(target=unlink)
    unlinking.start()
    try:
        assert not unlinked.wait(timeout=0.3)  # waiting for the renewal
    finally:
        release.set()
        renewal.join(timeout=5)
        unlinking.join(timeout=5)

    assert unlinked.is_set()
    with app.app_context():
        assert db.session.get(NrkSession, OWNER) is None
    assert nrk_session.busy() == 0
