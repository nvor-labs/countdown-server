"""A user's NRK session (models.NrkSession): linking it from the Account page, keeping its token fresh, and unlinking.

The Account page's NRK page (/account/nrk, the contract's connectNrkPage) takes radio.nrk.no's session cookies from a
browser signed in there (NRK's own sign-in asks a check only its page can pass), checks it by swapping it for a token
(clients/nrk.renew), and keeps the session that leaves. Whatever calls NRK as the person (a touchscreen's playback and
progress routes, and the NRK provider through the internal API, routes/internal/nrk.py) gets the token from access(),
which renews it with the session cookies a few minutes before it expires, as radio.nrk.no does. A session NRK refuses
to renew is deleted, so the account shows NRK unlinked (getAccount's nrk.linked) until the owner signs in again, and
what the provider made from it is deleted with it.

A renewal spends the session's cookies for new ones, so one owner's are renewed one at a time: the NRK provider's
token requests and the touchscreens' podcast routes use the same sessions, in the same process, and a second renewal
with the cookies the first has just spent would be refused, unlinking the account. Linking and unlinking take the
same lock, so a renewal never saves a session over one just linked or unlinked. The lock is in memory, which is
enough while the broker is one process of many threads (gunicorn.conf.py's `workers = 1`). One that waited for
another's renewal answers with its token rather than renewing again.

The cookies and the token are encrypted at rest and never logged, nor is the person's NRK id or anything NRK says.
"""

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NoReturn

from cryptography.fernet import InvalidToken

from broker.clients import nrk
from broker.db import db
from broker.models import NrkSession
from broker.services import accounts, device_keys

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

logger = logging.getLogger(__name__)

# A token with less than this left is renewed before it's used.
RENEW_MARGIN_S = 5 * 60


class NotLinkedError(Exception):
    """The account has no NRK session (never linked, unlinked, or refused by NRK since)."""


@dataclass
class _Lock:
    # Re-entrant: a renewal NRK refuses unlinks the session while it holds it.
    lock: threading.RLock = field(default_factory=threading.RLock)
    users: int = 0  # the callers holding it or waiting for it


_registry = threading.Lock()
# By user id: kept while a caller holds it or waits for it, so never more than there are callers at once.
_locks: dict[str, _Lock] = {}


def linked(user_id: str) -> bool:
    """Whether the account has an NRK session, without decrypting it."""
    return db.session.get(NrkSession, user_id) is not None


def owners() -> set[str]:
    """Return the accounts that have NRK linked."""
    return set(db.session.scalars(db.select(NrkSession.user_id)))


def link(user_id: str, cookie: str) -> None:
    """Keep the user's radio.nrk.no session (its `Cookie` header), for all their screens, once NRK takes it.

    Raises clients.nrk.SessionRefusedError for cookies NRK doesn't take, and NrkError when NRK can't be asked.
    """
    with _held(user_id):
        _store(user_id, nrk.renew(cookie))
    # What a session before it made, if there was one: the provider writes the new one's.
    accounts.forget_keys(user_id, device_keys.podcasts)


def unlink(user_id: str) -> bool:
    """Forget the account's NRK session, and what the provider made from it; return whether there was one.

    After any renewal under way, which would otherwise save the session again.
    """
    with _held(user_id):
        row = db.session.get(NrkSession, user_id, populate_existing=True)
        if row is None:
            return False
        db.session.delete(row)
        db.session.commit()
    accounts.forget_keys(user_id, device_keys.podcasts)
    return True


def access(user_id: str, *, renew: bool = False) -> tuple[str, str]:
    """Return an access token for the user's NRK and their NRK id, renewed first if it's about to expire (or `renew`).

    Raises NotLinkedError without a session, or once NRK refuses to renew it (which unlinks it), and NrkError when NRK
    can't be asked about one that needs renewing.
    """
    row = db.session.get(NrkSession, user_id)
    if row is None:
        raise NotLinkedError(user_id)
    if not renew and row.expires_at - RENEW_MARGIN_S > time.time():
        return _decrypted(user_id, row)
    seen = row.access_token_encrypted
    with _held(user_id):
        # Read again: another renewal may have spent the cookies read above (or unlinked it) while this one waited.
        row = db.session.get(NrkSession, user_id, populate_existing=True)
        if row is None:
            raise NotLinkedError(user_id)
        if row.access_token_encrypted != seen:
            return _decrypted(user_id, row)
        try:
            cookie = row.cookie
        except InvalidToken:
            _undecryptable(user_id)
        try:
            session = nrk.renew(cookie)
        except nrk.SessionRefusedError:
            logger.info("NRK refused to renew a session; unlinking it until its owner signs in again")
            _refused(user_id)
            raise NotLinkedError(user_id) from None
        _store(user_id, session)
    return session.access_token, session.user_id


def busy() -> int:
    """Return how many accounts' sessions are being renewed, linked or unlinked, or waited for: the locks kept."""
    with _registry:
        return len(_locks)


@contextmanager
def _held(user_id: str) -> Generator[None]:
    """Hold the user's session lock for the block, waiting for any renewal, link or unlink of theirs under way."""
    with _registry:
        entry = _locks.setdefault(user_id, _Lock())
        entry.users += 1
    try:
        with entry.lock:
            yield
    finally:
        with _registry:
            entry.users -= 1
            if not entry.users:
                del _locks[user_id]


def _decrypted(user_id: str, row: NrkSession) -> tuple[str, str]:
    """Return the row's access token and NRK id; raise NotLinkedError (unlinking it) if it won't decrypt."""
    try:
        return row.access_token, row.nrk_user_id
    except InvalidToken:
        _undecryptable(user_id)


def _undecryptable(user_id: str) -> NoReturn:
    # CREDENTIAL_ENCRYPTION_KEY changed since it was saved: as good as none, until they sign in again.
    logger.warning("An NRK session won't decrypt; unlinking it")
    _refused(user_id)
    raise NotLinkedError(user_id) from None


def call[T](user_id: str, ask: Callable[[str, str], T]) -> T:
    """Return what `ask(token, NRK id)` answers for the user, with the token renewed and asked again once if refused.

    Raises NotLinkedError as access() does, and clients.nrk's errors as `ask` raises them.
    """
    token, nrk_user_id = access(user_id)
    try:
        return ask(token, nrk_user_id)
    except nrk.SessionRefusedError:
        token, nrk_user_id = access(user_id, renew=True)
        return ask(token, nrk_user_id)


def _store(user_id: str, session: nrk.Session) -> None:
    row = db.session.get(NrkSession, user_id) or NrkSession(user_id=user_id)
    row.nrk_user_id = session.user_id
    row.cookie = session.cookie
    row.access_token = session.access_token
    row.expires_at = session.expires_at
    db.session.add(row)
    db.session.commit()


def _refused(user_id: str) -> None:
    """Unlink a session NRK won't renew, and take the account's touchscreens out of the NRK provider's set."""
    if unlink(user_id):
        # The subscriptions are the settings site's to write (routes/pages.py), which imports this module.
        from broker.routes.pages import _write_subscriptions_to_redis  # noqa: PLC0415 -- see above

        _write_subscriptions_to_redis()
