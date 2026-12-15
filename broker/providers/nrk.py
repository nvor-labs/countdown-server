"""The NRK provider: each touchscreen's podcasts, read from its owner's NRK account and written to the shared store.

    python -m broker.providers.nrk

It runs on providers/loop.py's loop, and reads nothing from the database: the broker's internal API
(routes/internal/nrk.py) gives it its targets, and a short-lived NRK token for each owner, which the broker renews
with the session's cookies; those never leave the broker. For every device in `v1:sub:nrk` (a touchscreen with
podcasts on whose owner has NRK linked, as the broker writes it on every save) that is among the targets, it reads,
every INTERVAL_S:

- the owner's NRK favourites, keeping the podcasts, then the device's pinned shows that aren't among them;
- each show's title and square picture, and its newest MAX_EPISODES episodes, from NRK's catalogue (no login);
- the owner's progress on those episodes, in one call per show (the `progresses` link the episodes page has);

and writes them to `v1:podcasts:<device id>` (StoredPodcasts), with the contract's TTL. A cycle a config save started
(`v1:sub:changed`) only reads the devices that are new, whose owner or pins changed, or whose list is gone (linking
NRK again deletes it). A device whose owner's favourites or a show can't be read keeps what it had until its TTL; a
show NRK no longer has is left out. A token NRK refuses is renewed once a cycle (`{"renew": true}`) and the call asked
again. A session NRK refuses to renew is unlinked by the broker, which deletes its devices' lists with it, and answers
404 `not_linked`: the owner's devices are skipped. When the internal API can't answer, the cycle (for the targets) or
the owner (for a token) is skipped, and what was stored is kept.

What's read in a cycle is shared by the devices it's read for: a show's catalogue by all of them, an owner's
token, favourites and progress by all of theirs.
"""

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from countdown_api import keys as store_keys
from countdown_api.models import PodcastProgress, StoredPodcasts

from broker import create_app
from broker.clients import nrk
from broker.providers import loop
from broker.providers.internal_client import InternalApiError
from broker.providers.loop import ProviderLoop
from broker.services import podcasts

if TYPE_CHECKING:
    from collections.abc import Callable

    import redis
    from flask import Flask

    from broker.providers.internal_client import InternalClient

# Every quarter of an hour: new episodes and progress made elsewhere show within one.
INTERVAL_S = 15 * 60
TTL_S = store_keys.PODCASTS_TTL_S
TARGETS_PATH = "/internal/providers/nrk/targets"


def token_path(owner: str) -> str:
    """Return the internal API's path for the owner's NRK token."""
    return f"/internal/providers/nrk/owners/{quote(owner, safe='')}/token"


@dataclass(frozen=True)
class Wanted:
    """A device in `v1:sub:nrk`: its owner, whose NRK it reads, and the shows pinned to it."""

    device_id: str
    owner: str
    pinned: tuple[str, ...]


class _OwnerSkippedError(Exception):
    """The broker gave no token for the owner: not linked, or the internal API failed. Their devices keep theirs."""


@dataclass
class _Cycle:
    """What one cycle has read, so the devices it's read for share it."""

    # By owner: their token and NRK id, or None when the broker gave none; and whether it's been renewed.
    tokens: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    renewed: set[str] = field(default_factory=set)
    shows: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    favourites: dict[str, list[str] | None] = field(default_factory=dict)
    progress: dict[tuple[str, str], dict[str, PodcastProgress] | None] = field(default_factory=dict)


class NrkProvider(ProviderLoop):
    """Reads every subscribed touchscreen's podcasts from NRK each cycle."""

    label = "NRK"

    def __init__(
        self,
        app: Flask,
        store: redis.Redis,
        *,
        interval_s: int = INTERVAL_S,
        clock: Callable[[], float] = time.time,
        client: InternalClient | None = None,
    ) -> None:
        """See ProviderLoop."""
        super().__init__(app, store, clock, client=client)
        self._interval_s = interval_s
        # By device id: what it was last read for, so a nudge reads only the devices that changed.
        self._read_for: dict[str, Wanted] = {}

    def interval_s(self) -> float:
        """Return how far apart the ticks are: INTERVAL_S unless the tests say otherwise."""
        return self._interval_s

    def run_cycle(self) -> int:
        """Read every device that's due and write its podcasts; return how many keys were written."""
        device_ids = {str(d) for d in self.store.smembers(store_keys.subscription(store_keys.NRK))}
        try:
            wanted = self._wanted(device_ids) if device_ids else []
        except InternalApiError as error:
            # What's stored stays, and so does what each device was last read for.
            self.logger.warning("NRK: couldn't get the targets (%s); trying again next tick", error)
            return 0
        written = 0
        cycle = _Cycle()
        for gone in set(self._read_for) - {want.device_id for want in wanted}:
            del self._read_for[gone]
        for want in wanted:
            if self._stopping.is_set():
                break
            if self.nudged and self._unchanged(want):
                continue
            written += self._write(want, cycle)
        self.logger.debug("NRK: wrote %d keys for %d devices", written, len(wanted))
        return written

    def _unchanged(self, want: Wanted) -> bool:
        """Whether the device's list was last read for what it wants now, and is still stored.

        A re-link (or an unlink and link again) deletes the list without changing what the device wants.
        """
        stored = bool(self.store.exists(store_keys.podcasts(want.device_id)))
        return stored and self._read_for.get(want.device_id) == want

    def _wanted(self, device_ids: set[str]) -> list[Wanted]:
        """Return the broker's targets that are in `v1:sub:nrk`, by device id.

        Raises InternalApiError when the broker can't give them, or gives something else.
        """
        answer = self.client.get_json(TARGETS_PATH)
        try:
            targets = answer["targets"]
            if not isinstance(targets, list):
                raise TypeError  # noqa: TRY301 -- handled with the others below
            wanted = [
                Wanted(_text(target["device_id"]), _text(target["owner_id"]), tuple(map(_text, target["pinned"])))
                for target in targets
            ]
        except KeyError, TypeError:
            msg = "Internal API: the NRK targets weren't as expected"
            raise InternalApiError(msg) from None
        return sorted((want for want in wanted if want.device_id in device_ids), key=lambda want: want.device_id)

    def _write(self, want: Wanted, cycle: _Cycle) -> int:
        """Read the device's podcasts and write them; return how many keys were written (0 when they can't be read)."""
        try:
            shows = self._shows(want, cycle)
        except _OwnerSkippedError:
            # Unlinked (its list went with the session), or the broker couldn't say: it keeps what it had.
            return 0
        if shows is None:
            return 0
        now = datetime.fromtimestamp(self.clock(), UTC)
        value = StoredPodcasts.model_validate({"fetched_at": now.isoformat(), "shows": shows})
        self.store.set(store_keys.podcasts(want.device_id), value.model_dump_json(), ex=TTL_S)
        self._read_for[want.device_id] = want
        return 1

    def _shows(self, want: Wanted, cycle: _Cycle) -> list[dict[str, Any]] | None:
        """Return the device's shows, in order, with the owner's progress; None when NRK couldn't be read for them."""
        if want.owner not in cycle.favourites:
            try:
                cycle.favourites[want.owner] = self._call(want.owner, nrk.favourites, cycle)
            except nrk.NrkError as error:
                self.logger.warning("NRK: couldn't read an owner's favourites: %s", error)
                cycle.favourites[want.owner] = None
        answer = cycle.favourites[want.owner]
        if answer is None:
            return None
        favourites = podcasts.favourite_podcasts(answer)
        listed = [(podcast_id, False) for podcast_id in favourites]
        listed += [(podcast_id, True) for podcast_id in want.pinned if podcast_id not in favourites]
        shows = []
        for podcast_id, pinned in listed:
            if podcast_id in cycle.unreadable:
                return None
            try:
                show = self._show(podcast_id, cycle)
            except nrk.NrkError as error:
                self.logger.warning("NRK: couldn't read show %s: %s", podcast_id, error)
                cycle.unreadable.add(podcast_id)
                return None
            if show is None:
                continue
            progress = self._progress(want.owner, podcast_id, show, cycle)
            if progress is None:
                return None
            shows.append(podcasts.with_progress({**show["show"], "pinned": pinned}, progress))
        return shows

    def _show(self, podcast_id: str, cycle: _Cycle) -> dict[str, Any] | None:
        """Return the show's catalogue (its PodcastShow and the episodes page's progresses link); None for none.

        Raises clients.nrk.NrkError when NRK can't be asked.
        """
        if podcast_id not in cycle.shows:
            try:
                episodes = nrk.episodes(podcast_id, podcasts.MAX_EPISODES)
                show = podcasts.show_of(podcast_id, nrk.podcast(podcast_id), episodes, pinned=False)
                cycle.shows[podcast_id] = {"show": show, "progresses": podcasts.progresses_link(episodes)}
            except nrk.NotFoundError:
                self.logger.info("NRK: has no show %s; leaving it out", podcast_id)
                cycle.shows[podcast_id] = None
        return cycle.shows[podcast_id]

    def _progress(
        self, owner: str, podcast_id: str, show: dict[str, Any], cycle: _Cycle
    ) -> dict[str, PodcastProgress] | None:
        """Return the owner's progress on the show's episodes, by episode id; None when NRK couldn't be asked."""
        key = (owner, podcast_id)
        if key not in cycle.progress:
            href = show["progresses"]
            episode_ids = [episode["id"] for episode in show["show"]["episodes"]]
            answer = None
            try:
                if href and episode_ids:
                    answer = self._call(owner, lambda token, user_id: nrk.progresses(token, user_id, href), cycle)
            except nrk.NotFoundError:
                answer = None
            except nrk.NrkError as error:
                self.logger.warning("NRK: couldn't read an owner's progress on %s: %s", podcast_id, error)
                cycle.progress[key] = None
                return None
            cycle.progress[key] = podcasts.progress_by_episode(answer, episode_ids)
        return cycle.progress[key]

    def _call[T](self, owner: str, ask: Callable[[str, str], T], cycle: _Cycle) -> T:
        """Return what `ask(token, NRK id)` answers for the owner; a refused token is renewed and asked again, once.

        Only once a cycle for an owner: each renewal spends their session's cookies. Raises _OwnerSkippedError when
        the broker gives no token, and clients.nrk's errors as `ask` raises them.
        """
        token, nrk_user_id = self._token(owner, cycle)
        try:
            return ask(token, nrk_user_id)
        except nrk.SessionRefusedError:
            if owner in cycle.renewed:
                raise
            cycle.renewed.add(owner)
            cycle.tokens[owner] = self._ask_token(owner, renew=True)
            token, nrk_user_id = self._token(owner, cycle)
            return ask(token, nrk_user_id)

    def _token(self, owner: str, cycle: _Cycle) -> tuple[str, str]:
        """Return the owner's token and NRK id, asked of the broker once a cycle; raise _OwnerSkippedError for none."""
        if owner not in cycle.tokens:
            cycle.tokens[owner] = self._ask_token(owner, renew=False)
        token = cycle.tokens[owner]
        if token is None:
            raise _OwnerSkippedError
        return token

    def _ask_token(self, owner: str, *, renew: bool) -> tuple[str, str] | None:
        """Return the owner's token and NRK id from the broker (renewed first if `renew`); None when it gives none.

        Neither the owner nor anything the broker answered is logged: the internal client's errors have only the
        method and the status.
        """
        try:
            answer = self.client.post_json(token_path(owner), {"renew": renew})
        except InternalApiError as error:
            if error.status == HTTPStatus.NOT_FOUND and error.error == "not_linked":
                self.logger.info("NRK: an owner's NRK isn't linked any more; skipping their devices")
            else:
                self.logger.warning("NRK: couldn't get an owner's NRK token (%s); skipping their devices", error)
            return None
        token, nrk_user_id = answer.get("access_token"), answer.get("nrk_user_id")
        if not isinstance(token, str) or not isinstance(nrk_user_id, str):
            self.logger.warning("NRK: couldn't get an owner's NRK token (not as expected); skipping their devices")
            return None
        return token, nrk_user_id


def _text(value: object) -> str:
    """Return `value` if it's a string; raise TypeError otherwise."""
    if not isinstance(value, str):
        raise TypeError
    return value


def main() -> None:
    """Run the provider until SIGINT or SIGTERM.

    Still in the broker's full app, though it reads and writes nothing in the database: docker-compose.yml mounts the
    data volume writable for it, which tests/test_compose.py allows only a provider that starts create_app. Wave 3 of
    docs/internal-token-api-plan.md drops the mount, and this with it.
    """
    loop.serve(NrkProvider, create_app)


if __name__ == "__main__":
    main()
