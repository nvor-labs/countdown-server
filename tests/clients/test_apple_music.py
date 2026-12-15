import base64
import json
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from broker.clients import apple_music, apple_music_api
from broker.db import db
from broker.models import AppleMusicPlay, AppleMusicToken
from tests.conftest import account_of
from tests.conftest import apple_song as song


def _unb64(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_not_configured_without_a_key(app):
    with app.app_context():
        assert not apple_music.configured()


def test_developer_token_is_an_es256_jwt_signed_by_the_key(app, musickit):
    with app.app_context():
        assert apple_music.configured()
        token = apple_music.developer_token()

    header, claims, signature = token.split(".")
    assert json.loads(_unb64(header)) == {"alg": "ES256", "kid": "KEY456"}
    body = json.loads(_unb64(claims))
    assert body["iss"] == "TEAM123"
    assert body["exp"] - body["iat"] == 12 * 3600
    raw = _unb64(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    musickit.verify(der, f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


def test_developer_token_is_reused(app, musickit):
    with app.app_context():
        assert apple_music.developer_token() == apple_music.developer_token()


def _link(app, device_id, seen=()):
    with app.app_context():
        stored = AppleMusicToken(user_id=account_of(device_id), seen_ids=list(seen))
        stored.token = "user-token"
        db.session.add(stored)
        db.session.commit()


def _play(device_id, song_id, artist, days_ago):
    return AppleMusicPlay(
        user_id=account_of(device_id),
        played_at=datetime.now(UTC) - timedelta(days=days_ago),
        song_id=song_id,
        artist=artist,
        track=apple_music_api.as_track(song(song_id, name=f"Song {song_id}", artist=artist)),
    )


def test_top_counts_the_logged_plays_over_the_time_range(app, register_device):
    device_id, _ = register_device()
    _link(app, device_id)
    with app.app_context():
        db.session.add_all(
            [
                _play(device_id, "1", "Flume", 1),
                _play(device_id, "2", "Beach Bunny", 2),
                _play(device_id, "2", "Beach Bunny", 3),
                _play(device_id, "3", "Flume", 4),
                # Older than four weeks: only the longer ranges count it.
                _play(device_id, "1", "Flume", 60),
                _play(device_id, "1", "Flume", 61),
            ]
        )
        db.session.commit()

        tracks = apple_music.top(device_id, "tracks", "short_term", 5)
        artists = apple_music.top(device_id, "artists", "short_term", 5)
        long_tracks = apple_music.top(device_id, "tracks", "long_term", 1)

    assert [t["name"] for t in tracks["items"]] == ["Song 2", "Song 1", "Song 3"]
    assert artists == {"items": [{"name": "Flume"}, {"name": "Beach Bunny"}]}
    assert [t["name"] for t in long_tracks["items"]] == ["Song 1"]


def test_top_is_empty_when_not_linked(app, register_device):
    device_id, _ = register_device()

    with app.app_context():
        assert apple_music.top(device_id, "tracks", "short_term", 5) == {"items": []}
