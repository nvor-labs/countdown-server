"""Run the broker for the browser tests (e2e/): a fresh database, an in-memory Redis, and nothing outside reached.

Playwright starts it (e2e/playwright.config.ts) and opens the pages a touchscreen's setup sends its owner's phone
through. Each test plays its own touchscreen over the device API, as a real one would, so the server seeds nothing.
What differs from the local settings site (scripts/dev_server.py):

- No one is signed in. A test's browser sends the login proxy's Remote-Sub header itself, a user of its own, so tests
  share nothing and run side by side.
- No environment banner, so the pages look as production's do.
- The throttles on registering and on wrong pairing codes are out of the way, as every test comes from 127.0.0.1,
  and so is the limit on screens waiting unpaired, as many tests leave theirs so.
- Nothing outside is reached (`responses` answers every request the broker makes): the only one these pages bring
  about is for a release's wizard (next), and a request to anywhere else fails at once.
- There is no place data: GEODATA_DIR is an empty folder, not the checkout's geodata/, so a touchscreen that registers
  is suggested no weather place whatever has been fetched there.
- The phone wizard is a stand-in. GitHub's releases are answered here (WIZARDS says how for each tag), every archive's
  attestation holds up, and the unpacked bundles are served at /wizard/<tag>/ by the server itself, as Caddy serves
  them on a host.
- Spotify's sign-in page is a stand-in here (/__e2e__/spotify/authorize), which sends the phone straight back as
  Spotify does once the person has answered: signed in, or refused where the browser's `e2e_spotify` cookie says
  "declines". A browser test can't answer for Spotify itself, as Playwright doesn't intercept a redirect's target.

Usage: uv run python scripts/e2e_server.py [--port 5100]
"""

import argparse
import io
import os
import re
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock
from urllib.parse import urlencode

import responses
from flask import Blueprint, current_app, redirect, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.clients import attestations
from broker.services import registration, spotify_sign_in, wizard_bundles
from broker.services.pair_throttle import PairThrottle
from scripts.dev_server import make_app

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue
    from requests import PreparedRequest

# More than a whole run registers, mistypes or leaves unpaired.
NO_LIMIT = 1_000_000

# The releases a test's touchscreen may say it runs, and how GitHub answers for each one's wizard: with the archive,
# never (the phone waits), or with a failure the first time and the archive the next (Try again). Any other tag has
# no such release.
WIZARDS = {"v1.0.0": "there", "v1.0.1": "never", "v1.0.2": "second-try"}
WIZARD_PAGE = (
    b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
    b'<meta name="viewport" content="width=device-width, initial-scale=1"><title>Phone wizard</title></head>'
    b"<body><main><h1>Phone wizard stand-in</h1></main></body></html>"
)
# How long the answer that never comes is held: longer than any test waits for it.
NEVER_S = 120
Answer = tuple[int, dict[str, str], str | bytes]


def _wizard_archive() -> bytes:
    """Return a wizard's archive as a release publishes it: the built site at its top, here one page."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        page = tarfile.TarInfo("index.html")
        page.size = len(WIZARD_PAGE)
        tar.addfile(page, io.BytesIO(WIZARD_PAGE))
    return packed.getvalue()


_asked_for: set[str] = set()


def _wizard(asked: PreparedRequest) -> Answer:
    """Answer for a release's wizard archive, as GitHub does, each tag as WIZARDS says."""
    tag = str(asked.url).rsplit("/", 2)[1]
    how = WIZARDS.get(tag)
    first = tag not in _asked_for
    _asked_for.add(tag)
    if how == "never":
        threading.Event().wait(NEVER_S)
        return 504, {}, ""
    if how == "there" or (how == "second-try" and not first):
        return 200, {"Content-Type": "application/gzip"}, _wizard_archive()
    return (503 if how else 404), {}, ""


def answer_for_outside() -> None:
    """Stand in for everything outside the broker that its pages bring it to ask, for as long as the server runs.

    That is GitHub alone, for a release's wizard archive and for whether the archive is the release's own. Any other
    request the broker makes fails at once, without leaving the machine.
    """
    outside = responses.RequestsMock(assert_all_requests_are_fired=False)
    outside.add_callback(responses.GET, re.compile(re.escape(wizard_bundles.RELEASES) + "/.+"), callback=_wizard)
    outside.start()
    # Whether an archive is the release's own is GitHub's and Sigstore's to say: here every one is.
    mock.patch.object(attestations, "verify", return_value=None).start()


stand_ins = Blueprint("e2e", __name__, url_prefix="/__e2e__")


@stand_ins.get("/spotify/authorize")
def spotify_authorize() -> ResponseReturnValue:
    """Answer as Spotify's sign-in page does in the end: back to the redirect address, with a code or an error."""
    declines = request.cookies.get("e2e_spotify") == "declines"
    answer = {"error": "access_denied"} if declines else {"code": "e2e-not-a-real-code"}
    return redirect(f"{request.args['redirect_uri']}?{urlencode({'state': request.args['state']} | answer)}")


wizards = Blueprint("e2e_wizards", __name__)


@wizards.get("/wizard/<tag>/")
def wizard(tag: str) -> ResponseReturnValue:
    """Serve an unpacked wizard's page, as Caddy does on a host."""
    return send_from_directory(Path(current_app.config["WIZARD_ROOT"]) / tag, "index.html")


def main() -> None:
    """Start the broker for the browser tests."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=5100)
    args = parser.parse_args()

    # Registering reads the place data for the weather place a touchscreen's IP suggests (services/geoip.py): here
    # there is none to read.
    os.environ["GEODATA_DIR"] = tempfile.mkdtemp(prefix="countdown-e2e-geodata-")
    os.environ["WIZARD_ROOT"] = tempfile.mkdtemp(prefix="countdown-e2e-wizard-")
    app = make_app(args.port, environment="prod")
    for throttle in ("pair_throttle", "register_throttle"):
        app.extensions[throttle] = PairThrottle(max_events=NO_LIMIT)
    mock.patch.object(registration, "MAX_UNPAIRED_SCREENS", NO_LIMIT).start()
    app.register_blueprint(stand_ins)
    app.register_blueprint(wizards)
    stand_in = f"http://127.0.0.1:{args.port}/__e2e__/spotify/authorize"
    mock.patch.object(spotify_sign_in, "AUTHORIZE_URL", stand_in).start()
    answer_for_outside()
    app.run(port=args.port)


if __name__ == "__main__":
    main()
