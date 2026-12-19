"""NRK faked for the routes' tests: answers in psapi's shapes that make podcasts.json's example.

The manifest is psapi.nrk.no's own shape; the progress is the shape the broker reads, which NRK doesn't publish.
FakeNrk.install() puts it in place of broker.clients.nrk's calls.
"""

from typing import Any

from countdown_api import fixtures

from broker.clients import nrk
from broker.db import db
from broker.models import NrkSession

PODCASTS = fixtures.load("podcasts.json")
NRK_USER = "nrk-sub-1"
TOKEN = "nrk-access-token"
COOKIE = "nrk.login=1; nrk-auth-v2=session-1"


MANIFEST = {
    "id": PODCASTS["episode_id"],
    "playability": "playable",
    "playable": {
        "duration": "PT58M59S",
        "assets": [{"url": PODCASTS["playback"]["url"], "format": "MP3", "mimeType": "audio/mp3"}],
    },
}
EPISODE_PROGRESS = {
    "progress": "inProgress",
    "inProgress": {"time": "PT17M7S"},
    "reportInterval": {"notBefore": "PT5S", "interval": "PT30S"},
}


class FakeNrk:
    """NRK's calls, answering the example, and what was asked of it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.puts: list[tuple[str, str, str]] = []
        self.fail: dict[str, Exception] = {}

    def _call(self, name: str, *args: str) -> None:
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def manifest(self, episode_id: str) -> dict[str, Any]:
        self._call("manifest", episode_id)
        return MANIFEST

    def episode_progress(self, token: str, user_id: str, podcast_id: str, episode_id: str) -> Any:
        self._call("episode_progress", token, user_id, podcast_id, episode_id)
        return EPISODE_PROGRESS

    def put_progress(self, token: str, user_id: str, podcast_id: str, episode_id: str, position: str) -> None:
        self._call("put_progress", token, user_id, podcast_id, episode_id, position)
        self.puts.append((podcast_id, episode_id, position))

    def search(self, query: str) -> dict[str, Any]:
        self._call("search", query)
        return {
            "results": {
                "series": {
                    "results": [
                        {
                            "seriesId": "abels_taarn",
                            "type": "podcast",
                            "title": "Abels tårn",
                            "images_1_1": [{"uri": "https://gfx.nrk.no/abels-600", "width": 600}],
                        },
                        {"seriesId": "lordagsrevyen", "type": "series", "title": "Lørdagsrevyen"},
                    ]
                },
                "episodes": {"results": []},
            }
        }

    def install(self, monkeypatch) -> FakeNrk:
        """Put this in place of broker.clients.nrk's NRK calls (renewal stays unfaked)."""
        for name in (
            "manifest",
            "episode_progress",
            "put_progress",
            "search",
        ):
            monkeypatch.setattr(nrk, name, getattr(self, name))
        return self


def link(user_id: str, *, expires_at: float = 4_000_000_000) -> None:
    """Give the user's account an NRK session, as a sign-in leaves it (app context)."""
    session = db.session.get(NrkSession, user_id) or NrkSession(user_id=user_id)
    session.nrk_user_id = NRK_USER
    session.cookie = COOKIE
    session.access_token = TOKEN
    session.expires_at = expires_at
    db.session.add(session)
    db.session.commit()
