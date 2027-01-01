"""A new touchscreen's setup on its owner's phone, as one visit from a single QR code.

The touchscreen shows one code: the pairing page with its token and the version it runs. Once the owner has signed in
and the screen is theirs, their phone goes on to /device/<id>/setup, which sends it to that version's phone wizard
(services/wizard_bundles.py): the-max-mix's own pages, served here, which ask this module where the setup stands and
act on it through the wizard's API (routes/setup_api.py).

The touchscreen reports on its own setup (PUT /api/devices/setup, `report`), so that it and the phone show the same
step. It has a row (TouchscreenSetup) from its first report, which it sends as soon as it has registered, with the
PKCE challenge for its first person's Spotify sign-in. The step (`status`, the contract's SetupStep) is the first of
these not done:

1. `account`: someone owns it.
2. `spotify`: its first person has signed in to Spotify on the phone. The broker makes the sign-in from the reported
   challenge when the phone gets there (`sign_in_for_phone`), so the phone doesn't wait for the touchscreen to ask. The
   touchscreen takes Spotify's code, exchanges it with its verifier, and reports that it has (`spotify_signed_in`),
   which is what says this step is done. The touchscreen may meanwhile sign them in on its own screen instead, with a
   sign-in it starts itself (POST /api/devices/spotify/sign-ins) and another verifier: that one is never the phone's.
   One that does says so (`spotify_on_screen`), and the phone asks for the email and the code it signs in with
   (services/spotify_login.py) rather than going to Spotify, which it still can.
3. `soloist_key`: the touchscreen has its one Soloist API key, which the owner pastes on the phone
   (services/soloist.py). One that already has a key skips it.
4. `soloist_sign_in`: its Soloist has signed in, which the touchscreen reports.
5. `location`: the owner has said on the phone where it is, or skipped that (`location_done`).
6. `presence`: the phone is paired over Bluetooth, which the touchscreen reports.
7. `done`: all of those, or the touchscreen has reported that it finished.

Claude may run the setup instead (`guided`, as the touchscreen reports), in whatever order suits. Nothing goes by the
step there: the phone shows the one thing the touchscreen has it ask for (`phone_request`), which waits until the phone
has left it (`answered`), and the setup finishes only with every part done (`parts_done`), the location included.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal, get_args

from countdown_api.models import SetupPart, SetupPhoneRequest, SetupReport, SetupStatus, SetupStep
from countdown_api.models import SpotifySignIn as SignInAnswer
from sqlalchemy import select

from broker.db import db
from broker.models import Device, SpotifySignIn, TouchscreenSetup
from broker.services import soloist, spotify_sign_in
from broker.services.soloist import is_paired_touchscreen

# How long the phone waits, back from Spotify, for the touchscreen to take the code and report it has signed in: a few
# seconds as a rule. Past it something went wrong on the touchscreen, and the phone signs in again.
ANSWER_WAIT = timedelta(seconds=60)

# What the owner's phone leaves, and the kinds of request (the contract's SetupPhoneRequest) each answers.
type Left = Literal["email", "code", "location"]
ANSWERS: dict[Left, frozenset[str]] = {
    "email": frozenset({"spotify_email", "spotify_email_known"}),
    "code": frozenset({"spotify_code"}),
    "location": frozenset({"location"}),
}


def follows(device_id: str) -> bool:
    """Whether the touchscreen has reported on its own setup, so that it and the phone show the same step."""
    return db.session.get(TouchscreenSetup, device_id) is not None


def in_setup(device_id: str) -> bool:
    """Whether the touchscreen is still being set up.

    One that reports on its setup is until it says it has finished. One that has reported nothing (yet) is while
    someone owns it and it has no Soloist key.
    """
    device = db.session.get(Device, device_id)
    if device is None or not is_paired_touchscreen(device):
        return False
    if device.setup is not None:
        return device.setup.finished_at is None
    return not soloist.has_key(device_id)


def is_guided(device_id: str) -> bool:
    """Whether Claude runs the touchscreen's setup, so that its owner's phone may do any part of it at any time."""
    setup = db.session.get(TouchscreenSetup, device_id)
    return setup is not None and setup.guided


def report(device: Device, reported: SetupReport) -> None:
    """Keep what a touchscreen reports of its own setup, and commit: each field sent, the rest as they were.

    Its first report makes its row. `finished` is kept as when it first said so, and from a guided setup only with every
    part done.
    """
    setup = device.setup
    if setup is None:
        setup = device.setup = TouchscreenSetup()
    if reported.spotify is not None:
        setup.spotify_client_id = reported.spotify.client_id
        setup.spotify_code_challenge = reported.spotify.code_challenge
        setup.spotify_scope = reported.spotify.scope
    for fact in (
        "spotify_on_screen",
        "spotify_signed_in",
        "soloist_device",
        "soloist_signed_in",
        "phone_paired",
        "guided",
    ):
        value = getattr(reported, fact)
        if value is not None:
            setattr(setup, fact, value)
    # Sent as null, it takes back the one waiting. One answered already is no request again, however often it is sent.
    asked = reported.phone_request
    if "phone_request" in reported.model_fields_set and (asked is None or asked.id != setup.phone_answered_id):
        setup.phone_request_id = asked.id if asked is not None else None
        setup.phone_request_kind = asked.kind if asked is not None else None
    if reported.finished is not None:
        if not reported.finished:
            setup.finished_at = None
        elif setup.finished_at is None and (not setup.guided or len(parts_done(device)) == len(get_args(SetupPart))):
            setup.finished_at = datetime.now(UTC)
    db.session.commit()


def status(device: Device, redirect_uri: str) -> SetupStatus | None:
    """Return where the touchscreen's setup stands (the contract's SetupStatus); None for one that has reported nothing.

    `redirect_uri` is the settings site's Spotify callback, as the touchscreen is told it with a sign-in.
    """
    setup = device.setup
    if setup is None:
        return None
    step = step_of(device)
    sign_in = _open_sign_in(setup, unanswered=False) if step == "spotify" else None
    answer = SetupStatus(
        step=step,
        spotify_sign_in=(
            SignInAnswer(
                id=sign_in.id,
                redirect_uri=redirect_uri,
                expires_in=max(0, int((sign_in.expires_at - datetime.now(UTC)).total_seconds())),
            )
            if sign_in is not None
            else None
        ),
        soloist_device=setup.soloist_device,
        spotify_on_screen=setup.spotify_on_screen or None,
    )
    if setup.guided:
        _say_guided(answer, device, setup)
    return answer


def _say_guided(answer: SetupStatus, device: Device, setup: TouchscreenSetup) -> None:
    """Add to a guided setup's status what its touchscreen and its owner's phone go by there.

    Its step says `done` only once it has finished: with every part done before that it stays at the last one, as the
    touchscreen may still ask the phone for something.
    """
    answer.guided = True
    answer.done = parts_done(device)
    if setup.phone_request_id is not None:
        answer.phone_request = SetupPhoneRequest.model_validate(
            {"id": setup.phone_request_id, "kind": setup.phone_request_kind}
        )
    answer.phone_answered = setup.phone_answered_id
    if answer.step == "done" and setup.finished_at is None:
        answer.step = "presence"


def parts_done(device: Device) -> list[SetupPart]:
    """Return the parts of the touchscreen's setup that are done, which a guided one needs all of to finish."""
    setup = device.setup
    if setup is None:  # pragma: no cover -- callers ask only for one that reports
        return []
    parts: dict[SetupPart, bool] = {
        "account": is_paired_touchscreen(device),
        "spotify": setup.spotify_signed_in,
        "soloist_key": soloist.has_key(device.device_id),
        "soloist_sign_in": setup.soloist_signed_in,
        "location": has_location(device),
        "presence": setup.phone_paired,
    }
    return [part for part, is_done in parts.items() if is_done]


def has_location(device: Device) -> bool:
    """Whether the touchscreen's owner has said in the setup where it is, rather than skipped that.

    Not for one nobody owns: once unpaired, where it was is its last owner's.
    """
    located = device.setup is not None and device.setup.location_done_at is not None
    return located and is_paired_touchscreen(device) and device.config is not None and bool(device.config.postcode)


def step_of(device: Device) -> SetupStep:  # noqa: PLR0911 -- a return per step
    """Return the step a touchscreen that reports on its setup is at: the first not done (see the module's list)."""
    setup = device.setup
    if setup is None:  # pragma: no cover -- callers ask only for one that reports
        msg = "the touchscreen has reported nothing of its setup"
        raise ValueError(msg)
    if setup.finished_at is not None:
        return "done"
    if not is_paired_touchscreen(device):
        return "account"
    if not setup.spotify_signed_in:
        return "spotify"
    if not soloist.has_key(device.device_id):
        return "soloist_key"
    if not setup.soloist_signed_in:
        return "soloist_sign_in"
    if setup.location_done_at is None:
        return "location"
    if not setup.phone_paired:
        return "presence"
    return "done"


def sign_in_for_phone(device: Device, redirect_uri: str) -> str | None:
    """Return the id of the Spotify sign-in to send the owner's phone to, at the `spotify` step; None to wait.

    The one still open if there is one, else a new one made from the challenge the touchscreen reported. The phone
    waits instead while the touchscreen has nothing reported to sign in with, and for ANSWER_WAIT after it came back
    from Spotify, while the touchscreen takes the code and catches up.
    """
    setup = device.setup
    if setup is None or not (setup.spotify_client_id and setup.spotify_code_challenge and setup.spotify_scope):
        return None
    answered = setup.spotify_answered_at
    if answered is not None and datetime.now(UTC) - answered < ANSWER_WAIT:
        return None
    sign_in = _open_sign_in(setup, unanswered=True)
    if sign_in is None:
        sign_in = spotify_sign_in.start(
            device, setup.spotify_client_id, setup.spotify_code_challenge, setup.spotify_scope, redirect_uri
        )
    return sign_in.id


def is_own_sign_in(device_id: str, code_challenge: str) -> bool:
    """Whether a sign-in with that challenge is one the touchscreen opened on its own screen, not its owner's phone's.

    False for a touchscreen that has reported no challenge: all its sign-ins are for a phone.
    """
    setup = db.session.get(TouchscreenSetup, device_id)
    return setup is not None and setup.spotify_code_challenge not in {None, code_challenge}


def spotify_answered(device_id: str, *, signed_in: bool) -> None:
    """Note that the phone is back from Spotify for a touchscreen that reports on its setup, and commit.

    With Spotify's code the phone then waits for the touchscreen; refused, it may sign in again at once.
    """
    setup = db.session.get(TouchscreenSetup, device_id)
    if setup is None:
        return
    setup.spotify_answered_at = datetime.now(UTC) if signed_in else None
    db.session.commit()


def location_done(device_id: str) -> None:
    """Note that the owner has said where the touchscreen is, or skipped that, and commit."""
    setup = db.session.get(TouchscreenSetup, device_id)
    if setup is not None and setup.location_done_at is None:
        setup.location_done_at = datetime.now(UTC)
        db.session.commit()


def answered(device_id: str, left: Left) -> None:
    """End the phone's waiting request if `left`, which the phone has just left, is what it asks for, and commit."""
    setup = db.session.get(TouchscreenSetup, device_id)
    if setup is not None and setup.phone_request_kind in ANSWERS[left]:
        setup.phone_answered_id = setup.phone_request_id
        setup.phone_request_id = setup.phone_request_kind = None
        db.session.commit()


def stops_offered(device_id: str, stop_ids: list[str]) -> None:
    """Keep the stops the touchscreen was just offered, the only ones it may then save, and commit."""
    db.session.get_one(TouchscreenSetup, device_id).offered_stop_ids = stop_ids
    db.session.commit()


def forget_requests(device: Device) -> None:
    """Drop what the owner's phone is asked for (not committed): for one that changes hands or is unpaired."""
    if device.setup is not None:
        device.setup.phone_request_id = device.setup.phone_request_kind = device.setup.phone_answered_id = None


def forget(device: Device) -> None:
    """Start the setup of a touchscreen that changes hands over (not committed): what it reported was its last owner's.

    The challenge stays, as it is the touchscreen's own, so its new owner's phone can still go straight to Spotify; and
    so do whether it signs them in on its own screen and whether Claude runs the setup, which their phone reads as soon
    as they have paired it.
    """
    setup = device.setup
    if setup is None:
        return
    setup.spotify_answered_at = None
    setup.spotify_signed_in = False
    setup.soloist_signed_in = False
    setup.location_done_at = None
    setup.phone_paired = False
    setup.finished_at = None
    setup.offered_stop_ids = []
    forget_requests(device)


def _open_sign_in(setup: TouchscreenSetup, *, unanswered: bool) -> SpotifySignIn | None:
    """Return the phone's newest Spotify sign-in that hasn't lapsed; with `unanswered`, only one still waiting.

    The phone's are those with the challenge the touchscreen reported. One it started itself has another, and its code
    is given once: named to it as the phone's, it could take that code with the wrong verifier, which Spotify refuses.
    """
    query = select(SpotifySignIn).where(
        SpotifySignIn.device_id == setup.device_id,
        SpotifySignIn.code_challenge == setup.spotify_code_challenge,
        SpotifySignIn.expires_at >= datetime.now(UTC),
    )
    if unanswered:
        query = query.where(SpotifySignIn.code.is_(None), SpotifySignIn.error.is_(None))
    return db.session.scalar(query.order_by(SpotifySignIn.expires_at.desc()).limit(1))
