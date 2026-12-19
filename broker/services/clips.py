"""The tablets' voice and video clips: one touchscreen records a clip, sends it to others, and theirs play it.

The homeserver (Matrix, Continuwuity) keeps the clips; the broker is an application service there (clients/matrix.py)
and the tablets never hold Matrix credentials: they call the broker's routes with their own secret, and only paired
touchscreens may.

- Each touchscreen gets a Matrix user of its own, `@kiosk-<device id>`, made the first time it sends or is sent a clip
  (_kiosk), with its name as the display name (set again when it's renamed).
- Each pair of touchscreens has one unencrypted private room (_room), made by whichever sends first, which invites
  the other and joins it at once.
- A clip is uploaded once, as its sender, and sent into the room of each recipient as an m.audio or m.video message
  with the same mxc:// URI. Each recipient's copy is a Clip row, which the inbox, heard and delete read and write.
- After RETENTION a clip is gone. So is one its recipient deletes, which only marks the row at once: every
  PURGE_S, purge() redacts the message of each such row, has the homeserver delete the file once no row that's kept
  has it, and drops the rows. Deleting media takes a homeserver admin, which the appservice's bot is made by hand
  (see the README's Tablet clips); until then, the rows wait.

Off (enabled() is False, and the routes answer 503) without MATRIX_AS_TOKEN.
"""

import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from flask import Flask, current_app
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from broker.auth import screen_label
from broker.clients.matrix import Download, MatrixClient, MatrixError
from broker.db import db
from broker.models import CLIP_KINDS, Clip, ClipKind, ClipKiosk, ClipRoom, Device
from broker.services import soloist

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.sql.elements import ColumnElement

logger = logging.getLogger(__name__)

# How long a clip stays: its file, its message and its row.
RETENTION = timedelta(days=7)
# The most clips an inbox holds, which bounds what the homeserver keeps for one touchscreen (1 GB at MAX_BYTES each).
MAX_INBOX = 50
# The most a clip may be (the contract's 20 MB), under Continuwuity's default max_request_size (20 MiB), which caps an
# upload's body.
MAX_BYTES = 20_000_000
# The longest a clip may be, as the tablet records it (it stops at 60 s), with a second to spare for its timing (the
# contract's ClipDurationMs).
MAX_DURATION_MS = 60_000
DURATION_TOLERANCE_MS = 1_000
# How every WebM file starts: an EBML header's id.
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"
# What the files are, by kind: WebM, Opus in a voice clip, VP8 or VP9 and Opus in a video clip.
CONTENT_TYPES: dict[ClipKind, str] = {"audio": "audio/webm", "video": "video/webm"}
# What each kind's message says, for a Matrix client (Element) that shows it.
BODIES: dict[ClipKind, str] = {"audio": "Voice message", "video": "Video message"}
# How often each broker process purges (gunicorn.conf.py starts it). A deleted clip's message and file stay until then.
PURGE_S = 15 * 60
# A clip's id: random, so one tablet can't guess another's.
ID_BYTES = 12


class ClipError(Exception):
    """A clip that can't be sent as asked: bad fields, a recipient that isn't one. The text is the 400's `error`."""


class UnknownRecipientError(ClipError):
    """A recipient that isn't another paired touchscreen."""

    def __init__(self, device_ids: list[str]) -> None:
        """Name the ids the request gave that aren't another paired touchscreen."""
        super().__init__(f"not a tablet to send to: {', '.join(device_ids)}")
        # The ids the request named that aren't one, for the route's answer (not the exception's text).
        self.device_ids = device_ids


def enabled() -> bool:
    """Whether clips are on: the broker has the appservice's token."""
    return bool(current_app.config["MATRIX_AS_TOKEN"])


def matrix() -> MatrixClient:
    """Return a client for the homeserver, as the appservice (needs an app context, and clips on)."""
    config = current_app.config
    return MatrixClient(
        config["MATRIX_URL"],
        config["MATRIX_AS_TOKEN"],
        config["MATRIX_SERVER_NAME"],
        session=current_app.extensions.get("matrix_session"),
    )


def localpart(device_id: str) -> str:
    """Return the localpart of a touchscreen's Matrix user (in the appservice's namespace, `kiosk-.*`)."""
    return f"kiosk-{device_id}"


def tablet_name(device: Device | None, device_id: str) -> str:
    """Return what a touchscreen is called to the others, as the settings site calls it (auth.screen_label).

    `device` is None for one that has been forgotten since it sent a clip: "Screen" and a piece of its id.
    """
    return screen_label(device) if device is not None else f"Screen {device_id[:6]}"


def is_touchscreen(device: Device) -> bool:
    """Whether the device can send and get clips: a paired touchscreen someone owns."""
    return soloist.is_paired_touchscreen(device)


def recipients(device_id: str) -> list[Device]:
    """Return every paired touchscreen but `device_id`, which it may send clips to, by name."""
    found = db.session.scalars(
        select(Device).where(Device.type == "touchscreen", Device.paired_at.is_not(None), Device.device_id != device_id)
    )
    return sorted(
        (device for device in found if is_touchscreen(device)),
        key=lambda device: (tablet_name(device, device.device_id).casefold(), device.device_id),
    )


def check(kind: str, duration_ms: str, data: bytes, recipient_ids: Sequence[str]) -> str | None:
    """Return what's wrong with a clip's form (a 400's `error`), or None. The recipients are checked by send()."""
    if kind not in CLIP_KINDS:
        return "kind is audio or video"
    if not duration_ms.isascii() or not duration_ms.isdigit() or not 0 < int(duration_ms) <= max_duration_ms():
        return f"duration_ms is the clip's length in milliseconds, at most {max_duration_ms()}"
    if not data.startswith(WEBM_MAGIC):
        return "the file is a WebM clip"
    if not recipient_ids:
        return "recipients names at least one tablet"
    if len(set(recipient_ids)) != len(recipient_ids):
        return "each recipient is named once"
    return None


def max_duration_ms() -> int:
    """Return the longest duration_ms a clip may say it is."""
    return MAX_DURATION_MS + DURATION_TOLERANCE_MS


def send(sender: Device, recipient_ids: Sequence[str], data: bytes, kind: ClipKind, duration_ms: int) -> list[str]:
    """Send a clip from `sender` to each of `recipient_ids`, and return them: it reaches every one or none.

    Raises UnknownRecipientError (before anything is sent) for a recipient that isn't another paired touchscreen,
    and MatrixError when the homeserver can't take it. Every user and room is made first, then the file uploaded,
    then a message sent into each room; should one of those fail, the messages already sent are marked deleted, so
    purge() redacts them and deletes the file.
    """
    allowed = {device.device_id: device for device in recipients(sender.device_id)}
    if unknown := [device_id for device_id in recipient_ids if device_id not in allowed]:
        raise UnknownRecipientError(unknown)

    client = matrix()
    sender_user = _kiosk(client, sender)
    rooms = {device_id: _room(client, sender, sender_user, allowed[device_id]) for device_id in recipient_ids}
    mxc = client.upload(sender_user, data, CONTENT_TYPES[kind], f"clip-{datetime.now(UTC):%Y%m%d-%H%M%S}.webm")
    content = _content(kind, mxc, len(data), duration_ms)
    sent: list[Clip] = []
    try:
        for device_id in recipient_ids:
            event_id = client.send_message(sender_user, rooms[device_id], content)
            clip = Clip(
                id=secrets.token_urlsafe(ID_BYTES),
                sender_device_id=sender.device_id,
                recipient_device_id=device_id,
                room_id=rooms[device_id],
                event_id=event_id,
                mxc=mxc,
                kind=kind,
                duration_ms=duration_ms,
                size=len(data),
                sent_at=datetime.now(UTC),
            )
            db.session.add(clip)
            db.session.commit()
            sent.append(clip)
    except MatrixError as error:
        logger.warning("Couldn't send a clip from %s to all of its recipients: %s", sender.device_id, error)
        _take_back(client, sent, mxc)
        raise
    for device_id in recipient_ids:
        _make_room(device_id)
    return list(recipient_ids)


def _make_room(device_id: str) -> None:
    """Take the clips over MAX_INBOX out of the touchscreen's inbox: heard ones first, the oldest first."""
    now = datetime.now(UTC)
    newest_unheard_first = (Clip.heard_at.is_not(None), Clip.sent_at.desc())
    over = list(
        db.session.scalars(
            select(Clip)
            .where(Clip.recipient_device_id == device_id, _live(now))
            .order_by(*newest_unheard_first)
            .offset(MAX_INBOX)
        )
    )
    for clip in over:
        clip.deleted_at = now
    if over:
        db.session.commit()


def _take_back(client: MatrixClient, sent: list[Clip], mxc: str) -> None:
    """Undo a clip that didn't reach everyone: purge() redacts what was sent, and deletes the file with it."""
    if not sent:
        # No row has the file, so purge() would never find it.
        try:
            client.delete_media([mxc])
        except MatrixError as error:
            logger.warning("Couldn't delete the file of a clip that reached no one: %s", error)
        return
    now = datetime.now(UTC)
    for clip in sent:
        clip.deleted_at = now
    db.session.commit()


def _content(kind: ClipKind, mxc: str, size: int, duration_ms: int) -> dict[str, Any]:
    """Return the m.room.message a clip is sent as: m.audio (marked a voice message, MSC3245) or m.video."""
    content: dict[str, Any] = {
        "msgtype": f"m.{kind}",
        "body": BODIES[kind],
        "url": mxc,
        "info": {"mimetype": CONTENT_TYPES[kind], "size": size, "duration": duration_ms},
    }
    if kind == "audio":
        content["org.matrix.msc1767.audio"] = {"duration": duration_ms}
        content["org.matrix.msc3245.voice"] = {}
    return content


def _kiosk(client: MatrixClient, device: Device) -> str:
    """Return the touchscreen's Matrix user id, making the user first if the broker hasn't yet.

    Its display name is set to the touchscreen's name whenever that has changed; a failure there is only logged.
    """
    user_id = client.user_id(localpart(device.device_id))
    kiosk = db.session.get(ClipKiosk, device.device_id)
    if kiosk is None:
        client.register(localpart(device.device_id))
        kiosk = ClipKiosk(device_id=device.device_id)
        db.session.add(kiosk)
        db.session.commit()
    name = tablet_name(device, device.device_id)
    if kiosk.displayname != name:
        try:
            client.set_displayname(user_id, name)
        except MatrixError as error:
            logger.warning("Couldn't set %s's Matrix display name: %s", device.device_id, error)
        else:
            kiosk.displayname = name
            db.session.commit()
    return user_id


def _room(client: MatrixClient, sender: Device, sender_user: str, recipient: Device) -> str:
    """Return the id of the room between two touchscreens, making it (as the sender, the recipient joined) if need be.

    Of two first sends racing, both make a room and the first saved wins; the other's stays empty.
    """
    pair = tuple(sorted((sender.device_id, recipient.device_id)))
    if (room := db.session.get(ClipRoom, pair)) is not None:
        return room.room_id
    recipient_user = _kiosk(client, recipient)
    room_id = client.create_direct_room(sender_user, recipient_user)
    client.join(recipient_user, room_id)
    db.session.add(ClipRoom(device_a=pair[0], device_b=pair[1], room_id=room_id))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return db.session.get_one(ClipRoom, pair).room_id
    return room_id


@dataclass(frozen=True)
class InboxClip:
    """A clip in a touchscreen's inbox, as the inbox shows it."""

    id: str
    sender_device_id: str
    sender_name: str
    kind: ClipKind
    duration_ms: int
    sent_at: datetime
    expires_at: datetime
    heard: bool


def _live(now: datetime) -> ColumnElement[bool]:
    """Whether a clip is still in its recipient's inbox: not deleted, and not past RETENTION."""
    return (Clip.deleted_at.is_(None)) & (Clip.sent_at > now - RETENTION)


def inbox(device_id: str, now: datetime | None = None) -> list[InboxClip]:
    """Return the clips the touchscreen has been sent that are still there, newest first."""
    now = now or datetime.now(UTC)
    clips = list(
        db.session.scalars(
            select(Clip).where(Clip.recipient_device_id == device_id, _live(now)).order_by(Clip.sent_at.desc(), Clip.id)
        )
    )
    senders = {clip.sender_device_id for clip in clips}
    devices = {
        device.device_id: device for device in db.session.scalars(select(Device).where(Device.device_id.in_(senders)))
    }
    return [
        InboxClip(
            id=clip.id,
            sender_device_id=clip.sender_device_id,
            sender_name=tablet_name(devices.get(clip.sender_device_id), clip.sender_device_id),
            kind=clip.kind,
            duration_ms=clip.duration_ms,
            sent_at=clip.sent_at,
            expires_at=clip.sent_at + RETENTION,
            heard=clip.heard_at is not None,
        )
        for clip in clips
    ]


def find(device_id: str, clip_id: str, now: datetime | None = None) -> Clip | None:
    """Return a clip in the touchscreen's inbox, or None for one that isn't (anyone else's, deleted or expired)."""
    clip = db.session.get(Clip, clip_id)
    now = now or datetime.now(UTC)
    if clip is None or clip.recipient_device_id != device_id:
        return None
    if clip.deleted_at is not None or clip.sent_at <= now - RETENTION:
        return None
    return clip


def mark_heard(device_id: str, clip_id: str) -> bool:
    """Mark a clip in the touchscreen's inbox heard (once: the first time stays); return whether it is there."""
    clip = find(device_id, clip_id)
    if clip is None:
        return False
    if clip.heard_at is None:
        clip.heard_at = datetime.now(UTC)
        db.session.commit()
    return True


def remove(device_id: str, clip_id: str) -> None:
    """Take a clip out of the touchscreen's inbox, if it's there; purge() cleans up after it."""
    clip = find(device_id, clip_id)
    if clip is not None:
        clip.deleted_at = datetime.now(UTC)
        db.session.commit()


def media(clip: Clip) -> Download:
    """Start streaming a clip's file from the homeserver, as its recipient. Raises MatrixError."""
    client = matrix()
    return client.download(client.user_id(localpart(clip.recipient_device_id)), clip.mxc)


def content_type(clip: Clip) -> str:
    """Return the Content-Type a clip's file is answered with."""
    return CONTENT_TYPES[clip.kind]


def purge(now: datetime | None = None) -> int:
    """Clean up after the clips that are gone (deleted or past RETENTION); return how many rows were dropped.

    Each one's message is redacted, as its sender (once: `redacted_at`); a file whose every row is gone and redacted
    is deleted by the bot's admin command; then the rows go. A row whose redaction or file's deletion fails is kept,
    so the next purge tries again; a message or file the homeserver no longer has counts as done. Needs an app
    context, and clips on.
    """
    now = now or datetime.now(UTC)
    client = matrix()
    gone = list(
        db.session.scalars(select(Clip).where(or_(Clip.deleted_at.is_not(None), Clip.sent_at <= now - RETENTION)))
    )
    _redact(client, gone, now)

    done = {clip.id: clip for clip in gone if clip.redacted_at is not None}
    if not done:
        return 0
    mxcs = {clip.mxc for clip in done.values()}
    # A file stays while any row that isn't done has it: a recipient who hasn't deleted their copy, or one whose
    # redaction failed.
    kept = {
        mxc
        for clip_id, mxc in db.session.execute(select(Clip.id, Clip.mxc).where(Clip.mxc.in_(mxcs)))
        if clip_id not in done
    }
    orphans = sorted(mxcs - kept)
    dropping = [clip for clip in done.values() if clip.mxc in kept]
    if orphans:
        try:
            client.delete_media(orphans)
        except MatrixError as error:
            logger.warning(
                "Couldn't have %d clip files deleted (is the bot a homeserver admin?); trying again later: %s",
                len(orphans),
                error,
            )
        else:
            dropping += [clip for clip in done.values() if clip.mxc not in kept]
    for clip in dropping:
        db.session.delete(clip)
    db.session.commit()
    if dropping:
        logger.info("Purged %d clips", len(dropping))
    return len(dropping)


def _redact(client: MatrixClient, gone: list[Clip], now: datetime) -> None:
    """Redact the message of each clip that's gone and hasn't been, as its sender; a failure leaves it for later."""
    for clip in gone:
        if clip.redacted_at is not None:
            continue
        sender_user = client.user_id(localpart(clip.sender_device_id))
        try:
            client.redact(sender_user, clip.room_id, clip.event_id)
        except MatrixError as error:
            if not error.not_found:
                logger.warning("Couldn't redact a clip's message; trying again later: %s", error)
                continue
        clip.redacted_at = now
        db.session.commit()


def purge_forever(app: Flask, stop: threading.Event, interval_s: float = PURGE_S) -> None:
    """Every `interval_s`, until `stop` is set, purge() the clips that are gone (if clips are on).

    A failure is logged and the next round tries again.
    """
    while not stop.wait(interval_s):
        try:
            with app.app_context():
                if enabled():
                    purge()
        except Exception:
            # The database, say: the thread must outlive it, or nothing would clean up until a restart.
            logger.exception("Couldn't purge the clips that are gone; trying again in %ss", interval_s)


def start_purge(app: Flask) -> threading.Thread:
    """Start purge_forever on `app` in a daemon thread of its own (it ends with the process), and return the thread.

    gunicorn.conf.py starts one in each broker worker; there is one worker (and more would only redo each other's
    work: a redaction or file deletion repeated is harmless).
    """
    thread = threading.Thread(target=purge_forever, args=(app, threading.Event()), name="clips-purge", daemon=True)
    thread.start()
    return thread
