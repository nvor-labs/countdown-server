"""Test the tablets' clips (routes/clips.py, services/clips.py) against a fake homeserver (tests/fake_matrix.py).

A paired touchscreen sends a voice or video clip to other paired touchscreens; each finds it in its inbox, plays its
file, marks it heard or deletes it, and after a week it's gone. Matrix keeps the files and messages: the broker acts as
each touchscreen's own Matrix user, one room a pair. The answers are checked against the contract's example
(countdown_api's clips.json).
"""

import io
from datetime import UTC, datetime, timedelta

import pytest
from countdown_api import fixtures
from countdown_api.models import ClipInbox, ClipRecipients, ClipSent
from sqlalchemy import update

from broker.auth import hash_secret
from broker.db import db
from broker.models import Clip, ClipKiosk, ClipRoom, Device, DeviceConfig
from broker.services import clips
from tests import fake_matrix
from tests.fake_matrix import BOT, SERVER, FakeHomeserver

EXAMPLE = fixtures.load("clips.json")
ME = EXAMPLE["device_id"]
# The example's other touchscreens, by id: what they're called (None: no name of their own).
OTHERS = {"1b2c3d4e5f60": "Kitchen", "2c3d4e5f6071": None, "3d4e5f607182": "hallway"}
URL = "/api/devices/clips"
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 1000


def _secret(device_id: str) -> str:
    return f"secret-of-{device_id}-long-enough"


def _auth(device_id: str = ME) -> dict[str, str]:
    return {"Authorization": f"Bearer {_secret(device_id)}"}


def _add(device_id: str, name: str | None, *, kind: str = "touchscreen", paired: bool = True) -> None:
    device = Device(
        device_id=device_id,
        display_secret_hash=hash_secret(_secret(device_id)),
        created_at=datetime.now(UTC),
        paired_at=datetime.now(UTC) if paired else None,
        device_name=name,
        type=kind,
    )
    db.session.add(device)
    db.session.add(DeviceConfig(device_id=device_id))
    if paired:
        device.owner = f"owner-{device_id}"
    db.session.commit()


@pytest.fixture
def homeserver(app):
    """Turn clips on, against a fake homeserver whose bot is an admin, with the example's touchscreens paired."""
    server = FakeHomeserver()
    server.make_bot_admin()
    app.config.update(MATRIX_AS_TOKEN=fake_matrix.AS_TOKEN, MATRIX_SERVER_NAME=SERVER, MATRIX_URL="http://matrix")
    app.extensions["matrix_session"] = server
    with app.app_context():
        _add(ME, "Living room")
        for device_id, name in OTHERS.items():
            _add(device_id, name)
    return server


def _send(
    client, *, recipients=("1b2c3d4e5f60", "2c3d4e5f6071"), kind="video", duration_ms="42850", data=WEBM, sender=ME
):
    form = {"kind": kind, "duration_ms": duration_ms, "recipients": list(recipients)}
    if data is not None:
        form["file"] = (io.BytesIO(data), "clip.webm", f"{kind}/webm")
    return client.post(URL, data=form, headers=_auth(sender), content_type="multipart/form-data")


def _inbox(client, device_id: str) -> list[dict]:
    response = client.get(URL, headers=_auth(device_id))
    assert response.status_code == 200
    return response.get_json()["clips"]


# --- who it can send to --------------------------------------------------------------------------


def test_the_recipients_are_every_other_paired_touchscreen_by_name_as_the_contract_says(app, client, homeserver):
    with app.app_context():
        _add("4e5f60718293", "Attic", paired=False)
        _add("5f6071829304", "Board", kind="epaper")

    response = client.get(f"{URL}/recipients", headers=_auth())

    assert response.status_code == 200
    assert response.get_json() == EXAMPLE["recipients"]
    ClipRecipients.model_validate(response.get_json())


# --- refusals ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/recipients"),
        ("post", ""),
        ("get", ""),
        ("get", "/abc/media"),
        ("post", "/abc/heard"),
        ("delete", "/abc"),
    ],
)
def test_every_route_needs_a_paired_touchscreen_and_clips_on(app, client, homeserver, method, path):
    with app.app_context():
        _add("aaaaaaaaaaaa", "Unpaired", paired=False)
        _add("bbbbbbbbbbbb", "E-paper", kind="epaper")
    call = getattr(client, method)

    assert call(URL + path).status_code == 401
    assert call(URL + path, headers={"Authorization": "Bearer nobody"}).status_code == 401
    assert call(URL + path, headers=_auth("aaaaaaaaaaaa")).status_code == 409
    assert call(URL + path, headers=_auth("bbbbbbbbbbbb")).status_code == 409
    app.config["MATRIX_AS_TOKEN"] = ""
    assert call(URL + path, headers=_auth()).status_code == 503


# --- sending -------------------------------------------------------------------------------------


def test_a_clip_lands_in_each_recipients_inbox_and_the_answer_is_the_contracts(app, client, homeserver):
    response = _send(client, recipients=EXAMPLE["send"]["recipients"], duration_ms=str(EXAMPLE["send"]["duration_ms"]))

    assert response.status_code == 201
    assert response.get_json() == EXAMPLE["sent"]
    ClipSent.model_validate(response.get_json())
    for device_id in EXAMPLE["send"]["recipients"]:
        [clip] = _inbox(client, device_id)
        assert clip["from"] == {"device_id": ME, "name": "Living room"}
        assert (clip["kind"], clip["duration_ms"], clip["heard"]) == ("video", 42850, False)
    assert _inbox(client, "3d4e5f607182") == []
    assert _inbox(client, ME) == []


def test_a_clip_is_one_upload_and_a_message_in_each_pairs_room(app, client, homeserver):
    assert _send(client).status_code == 201

    [(mxc, (content_type, data, uploader))] = homeserver.media.items()
    assert (content_type, data, uploader) == ("video/webm", WEBM, f"@kiosk-{ME}:{SERVER}")
    messages = homeserver.messages()
    assert len(messages) == 2
    assert {message.sender for message in messages} == {f"@kiosk-{ME}:{SERVER}"}
    assert all(message.content["msgtype"] == "m.video" and message.content["url"] == mxc for message in messages)
    assert messages[0].content["info"] == {"mimetype": "video/webm", "size": len(WEBM), "duration": 42850}
    rooms = {message.room_id for message in messages}
    assert len(rooms) == 2
    for room_id in rooms:
        room = homeserver.rooms[room_id]
        assert room.is_direct
        assert not room.encrypted
        assert len(room.members) == 2
        assert not room.invited


def test_each_touchscreen_gets_a_matrix_user_once_named_as_it_is(app, client, homeserver):
    assert _send(client).status_code == 201
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201

    assert [call for call in homeserver.calls if call[0] == "register"] == [
        ("register", BOT),
        ("register", BOT),
        ("register", BOT),
    ]
    assert homeserver.displaynames == {
        f"@kiosk-{ME}:{SERVER}": "Living room",
        f"@kiosk-1b2c3d4e5f60:{SERVER}": "Kitchen",
        f"@kiosk-2c3d4e5f6071:{SERVER}": "Screen 2c3d4e",
    }
    with app.app_context():
        assert db.session.query(ClipKiosk).count() == 3
        assert db.session.query(ClipRoom).count() == 2


def test_the_pair_shares_one_room_whichever_way_a_clip_goes(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    assert _send(client, recipients=[ME], sender="1b2c3d4e5f60").status_code == 201

    assert len({message.room_id for message in homeserver.messages()}) == 1
    assert len(_inbox(client, ME)) == 1


def test_a_renamed_touchscreens_matrix_user_is_renamed(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    with app.app_context():
        db.session.get_one(Device, ME).device_name = "Lounge"
        db.session.commit()

    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201

    assert homeserver.displaynames[f"@kiosk-{ME}:{SERVER}"] == "Lounge"
    assert {clip["from"]["name"] for clip in _inbox(client, "1b2c3d4e5f60")} == {"Lounge"}


def test_a_voice_clip_is_a_voice_message(app, client, homeserver):
    assert _send(client, kind="audio", recipients=["1b2c3d4e5f60"], duration_ms="8320").status_code == 201

    [message] = homeserver.messages()
    assert message.content["msgtype"] == "m.audio"
    assert message.content["org.matrix.msc3245.voice"] == {}
    assert next(iter(homeserver.media.values()))[0] == "audio/webm"


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ({"kind": "image"}, "kind"),
        ({"duration_ms": "0"}, "duration_ms"),
        ({"duration_ms": "61001"}, "duration_ms"),
        ({"duration_ms": "4.5"}, "duration_ms"),
        ({"duration_ms": ""}, "duration_ms"),
        ({"data": None}, "file"),
        ({"data": b"RIFF not a webm"}, "WebM"),
        ({"recipients": []}, "recipients"),
        ({"recipients": ["1b2c3d4e5f60", "1b2c3d4e5f60"]}, "once"),
        ({"recipients": [ME]}, ME),
        ({"recipients": ["1b2c3d4e5f60", "ffffffffffff"]}, "ffffffffffff"),
    ],
)
def test_a_clip_it_cant_send_as_asked_is_a_400_and_goes_nowhere(app, client, homeserver, fields, why):
    response = _send(client, **fields)

    assert response.status_code == 400
    assert why in response.get_json()["error"]
    assert homeserver.media == {}
    assert homeserver.messages() == []


def test_a_minute_and_a_second_is_long_enough(app, client, homeserver):
    assert _send(client, duration_ms="61000").status_code == 201


def test_a_file_over_20_mb_is_a_413(app, client, homeserver):
    response = _send(client, data=WEBM + b"\x00" * (clips.MAX_BYTES - len(WEBM) + 1))

    assert response.status_code == 413
    assert homeserver.media == {}


def test_a_file_of_20_mb_is_sent(app, client, homeserver):
    assert _send(client, data=WEBM + b"\x00" * (clips.MAX_BYTES - len(WEBM))).status_code == 201


def test_a_homeserver_that_cant_be_reached_is_a_502(app, client, homeserver):
    homeserver.down = True

    assert _send(client).status_code == 502
    homeserver.down = False
    assert _inbox(client, "1b2c3d4e5f60") == []


def test_a_clip_that_cant_reach_every_recipient_reaches_none(app, client, homeserver):
    assert _send(client, recipients=["2c3d4e5f6071"]).status_code == 201  # their room is made
    sent = homeserver.media.copy()
    real_send = homeserver._send
    calls = []

    def second_send_fails(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            return fake_matrix._answer(500, {"errcode": "M_UNKNOWN"})
        return real_send(*args, **kwargs)

    homeserver._send = second_send_fails

    assert _send(client).status_code == 502
    assert len(_inbox(client, "1b2c3d4e5f60")) == 0
    assert len(_inbox(client, "2c3d4e5f6071")) == 1  # the first clip only
    homeserver._send = real_send
    with app.app_context():
        clips.purge()
    assert homeserver.media == sent  # the second clip's file, and its one message, are gone
    assert len(homeserver.messages()) == 1


def test_a_clip_whose_room_cant_be_made_isnt_uploaded(app, client, homeserver):
    homeserver.failing.add("createRoom")

    assert _send(client).status_code == 502
    assert homeserver.media == {}


# --- the inbox -----------------------------------------------------------------------------------


def _sent_at(app, clip_id: str, at: datetime) -> None:
    with app.app_context():
        db.session.get_one(Clip, clip_id).sent_at = at
        db.session.commit()


def test_the_inbox_is_newest_first_as_the_contracts(app, client, homeserver, monkeypatch):
    now = datetime.fromisoformat(EXAMPLE["now"])
    expected = EXAMPLE["inbox"]["clips"]
    # The example's clips, oldest first, sent by the touchscreens it names.
    for clip in reversed(expected):
        response = _send(
            client,
            kind=clip["kind"],
            duration_ms=str(clip["duration_ms"]),
            recipients=[ME],
            sender=clip["from"]["device_id"],
        )
        assert response.status_code == 201
    with app.app_context():
        rows = sorted(db.session.query(Clip).all(), key=lambda row: row.sent_at)
        for row, clip in zip(rows, reversed(expected), strict=True):
            db.session.execute(
                update(Clip)
                .where(Clip.id == row.id)
                .values(id=clip["id"], sent_at=datetime.fromisoformat(clip["sent_at"]))
            )
        db.session.commit()
    # The example's clock, before the heard call too: by the wall clock its clips are past RETENTION.
    monkeypatch.setattr(clips, "datetime", _frozen(now))
    assert client.post(f"{URL}/{expected[1]['id']}/heard", headers=_auth()).status_code == 204

    response = client.get(URL, headers=_auth())

    # The same instants: the broker writes UTC as `Z`, the example as `+00:00`.
    assert ClipInbox.model_validate(response.get_json()) == ClipInbox.model_validate(EXAMPLE["inbox"])


def _frozen(now: datetime):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ARG003
            return now

    return Frozen


def test_an_empty_inbox_is_the_contracts(app, client, homeserver):
    assert client.get(URL, headers=_auth()).get_json() == EXAMPLE["empty_inbox"]


def test_a_clip_is_gone_from_the_inbox_after_a_week(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")

    _sent_at(app, clip["id"], datetime.now(UTC) - timedelta(days=7, seconds=1))

    assert _inbox(client, "1b2c3d4e5f60") == []
    assert client.get(f"{URL}/{clip['id']}/media", headers=_auth("1b2c3d4e5f60")).status_code == 404


def test_a_full_inbox_makes_room_by_dropping_the_oldest_heard_clip_then_the_oldest(
    app, client, homeserver, monkeypatch
):
    monkeypatch.setattr(clips, "MAX_INBOX", 3)
    kitchen = "1b2c3d4e5f60"
    now = datetime.now(UTC)
    ids = []
    for age in (3, 2, 1):
        assert _send(client, recipients=[kitchen, "2c3d4e5f6071"]).status_code == 201
        ids.append(_inbox(client, kitchen)[0]["id"])
        _sent_at(app, ids[-1], now - timedelta(hours=age))
    assert client.post(f"{URL}/{ids[1]}/heard", headers=_auth(kitchen)).status_code == 204

    assert _send(client, recipients=[kitchen]).status_code == 201
    after_one = [clip["id"] for clip in _inbox(client, kitchen)]
    assert _send(client, recipients=[kitchen]).status_code == 201
    after_two = [clip["id"] for clip in _inbox(client, kitchen)]

    assert after_one[1:] == [ids[2], ids[0]]
    assert after_two[1:] == [after_one[0], ids[2]]
    assert len(_inbox(client, "2c3d4e5f6071")) == 3


def test_a_forgotten_senders_clip_names_it_by_its_id(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    with app.app_context():
        db.session.delete(db.session.get_one(Device, ME))
        db.session.commit()

    assert _inbox(client, "1b2c3d4e5f60")[0]["from"] == {"device_id": ME, "name": f"Screen {ME[:6]}"}


# --- a clip --------------------------------------------------------------------------------------


def test_a_clips_file_is_its_bytes_as_its_kind_and_isnt_marked_heard(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")

    response = client.get(f"{URL}/{clip['id']}/media", headers=_auth("1b2c3d4e5f60"))

    assert response.status_code == 200
    assert response.content_type == EXAMPLE["media_content_type"]
    assert response.data == WEBM
    assert response.headers["Cache-Control"] == "no-store"
    assert ("download", f"@kiosk-1b2c3d4e5f60:{SERVER}") in homeserver.calls
    assert _inbox(client, "1b2c3d4e5f60")[0]["heard"] is False


def test_another_touchscreens_clip_is_a_404(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")

    assert client.get(f"{URL}/{clip['id']}/media", headers=_auth("2c3d4e5f6071")).status_code == 404
    assert client.post(f"{URL}/{clip['id']}/heard", headers=_auth("2c3d4e5f6071")).status_code == 404
    assert client.delete(f"{URL}/{clip['id']}", headers=_auth("2c3d4e5f6071")).status_code == 204
    assert len(_inbox(client, "1b2c3d4e5f60")) == 1


def test_a_file_the_homeserver_cant_hand_over_is_a_502(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")
    homeserver.failing.add("download")

    assert client.get(f"{URL}/{clip['id']}/media", headers=_auth("1b2c3d4e5f60")).status_code == 502


def test_marking_a_clip_heard_is_idempotent(app, client, homeserver):
    assert _send(client, recipients=["1b2c3d4e5f60"]).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")

    for _ in range(2):
        assert client.post(f"{URL}/{clip['id']}/heard", headers=_auth("1b2c3d4e5f60")).status_code == 204
    assert _inbox(client, "1b2c3d4e5f60")[0]["heard"] is True
    assert client.post(f"{URL}/nope/heard", headers=_auth("1b2c3d4e5f60")).status_code == 404


def test_a_deleted_clip_leaves_the_inbox_and_the_others_keep_theirs(app, client, homeserver):
    assert _send(client).status_code == 201
    [clip] = _inbox(client, "1b2c3d4e5f60")

    for _ in range(2):
        assert client.delete(f"{URL}/{clip['id']}", headers=_auth("1b2c3d4e5f60")).status_code == 204

    assert _inbox(client, "1b2c3d4e5f60") == []
    assert len(_inbox(client, "2c3d4e5f6071")) == 1
    assert client.get(f"{URL}/{clip['id']}/media", headers=_auth("1b2c3d4e5f60")).status_code == 404


# --- from the kiosk's own page (CORS) ------------------------------------------------------------

KIOSK_ORIGIN = "http://127.0.0.1:7341"


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/recipients", "GET"),
        ("", "POST"),
        ("", "GET"),
        ("/abc/media", "GET"),
        ("/abc/heard", "POST"),
        ("/abc", "DELETE"),
    ],
)
def test_the_kiosks_page_may_call_every_clip_route_with_its_secret(app, client, homeserver, path, method):
    """The Max Mix calls them cross-origin with the Authorization header, so each needs a preflight first."""
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({KIOSK_ORIGIN})

    response = client.options(
        URL + path,
        headers={
            "Origin": KIOSK_ORIGIN,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    )

    assert response.headers["Access-Control-Allow-Origin"] == KIOSK_ORIGIN
    assert method in response.headers["Access-Control-Allow-Methods"]
    allowed = response.headers["Access-Control-Allow-Headers"].lower()
    assert "authorization" in allowed
    assert "content-type" in allowed


def test_the_clip_routes_answers_carry_the_cors_headers_failures_included(app, client, homeserver):
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({KIOSK_ORIGIN})
    origin = {"Origin": KIOSK_ORIGIN}

    sent = client.post(
        URL,
        data={
            "kind": "audio",
            "duration_ms": "1000",
            "recipients": ["1b2c3d4e5f60"],
            "file": (io.BytesIO(WEBM), "c.webm"),
        },
        headers={**_auth(), **origin},
        content_type="multipart/form-data",
    )
    [clip] = _inbox(client, "1b2c3d4e5f60")
    answers = [
        sent,
        client.get(f"{URL}/{clip['id']}/media", headers={**_auth("1b2c3d4e5f60"), **origin}),
        client.delete(f"{URL}/{clip['id']}", headers={**_auth("1b2c3d4e5f60"), **origin}),
        client.get(f"{URL}/nope/media", headers={**_auth("1b2c3d4e5f60"), **origin}),
    ]

    assert [answer.status_code for answer in answers] == [201, 200, 204, 404]
    assert all(answer.headers["Access-Control-Allow-Origin"] == KIOSK_ORIGIN for answer in answers)
    assert (
        client.get(URL, headers={**_auth(), "Origin": "https://elsewhere.example"}).headers.get(
            "Access-Control-Allow-Origin"
        )
        is None
    )


def _schema(operation: dict, status: str) -> str:
    return operation["responses"][status]["content"]["application/json"]["schema"]["$ref"]


@pytest.mark.parametrize(
    ("path", "method", "status", "model"),
    [
        ("/api/devices/clips/recipients", "get", "200", "ClipRecipients"),
        ("/api/devices/clips", "post", "201", "ClipSent"),
        ("/api/devices/clips", "post", "413", "ErrorBody"),
        ("/api/devices/clips", "get", "200", "ClipInbox"),
        ("/api/devices/clips/{id}/heard", "post", "404", "ErrorBody"),
        ("/api/devices/clips/{id}", "delete", "503", "ErrorBody"),
    ],
)
def test_the_clip_routes_answers_are_in_the_docs_as_the_contract_has_them(client, path, method, status, model):
    operation = client.get("/apidoc/openapi.json").get_json()["paths"][path][method]

    assert _schema(operation, status).startswith(f"#/components/schemas/{model}.")
    assert {"409", "503"} <= set(operation["responses"])


def test_a_clips_file_is_streamed_unchecked_so_has_no_schemas(client):
    responses = client.get("/apidoc/openapi.json").get_json()["paths"]["/api/devices/clips/{id}/media"]["get"]

    assert "400" not in responses["responses"]
