"""Apple Music's web API calls (broker/clients/apple_music_api.py), made with the two tokens and nothing else.

They need no app and no database: the music provider makes them with the tokens the broker hands it.
"""

from unittest.mock import Mock, patch

import pytest

from broker.clients import apple_music_api
from tests.conftest import apple_song as song


def test_as_track_is_in_spotifys_shape():
    assert apple_music_api.as_track(song("1")) == {
        "name": "Efecto",
        "duration_ms": 213061,
        "artists": [{"name": "Bad Bunny"}],
        "album": {
            "name": "Un Verano Sin Ti",
            "images": [{"width": 300, "height": 300, "url": "https://is5-ssl.mzstatic.com/x/300x300bb.jpg"}],
        },
    }


def test_as_track_without_artwork_has_no_images():
    resource = song("1")
    del resource["attributes"]["artwork"]

    assert apple_music_api.as_track(resource)["album"]["images"] == []


@pytest.mark.parametrize(
    ("seen", "recent", "new"),
    [
        ([], ["a", "b"], ["a", "b"]),
        (["a", "b", "c"], ["a", "b", "c"], []),
        (["a", "b", "c"], ["d", "a", "b"], ["d"]),
        (["a", "b", "c"], ["e", "d", "a"], ["e", "d"]),
        # The same song again straight after: it's ahead of where the last list picks up.
        (["a", "b", "c"], ["a", "a", "b"], ["a"]),
        # More plays than a page: none of the last list is left.
        (["a", "b"], ["x", "y"], ["x", "y"]),
    ],
)
def test_new_plays(seen, recent, new):
    assert apple_music_api.new_plays(seen, recent) == new


def _response(status, body=None):
    return Mock(status_code=status, json=Mock(return_value=body), raise_for_status=Mock())


def test_recently_played_reads_two_pages_with_both_tokens():
    pages = [
        _response(200, {"data": [song("1")], "next": "/v1/me/recent/played/tracks?offset=10"}),
        _response(200, {"data": [song("2"), {"id": "ra.1", "type": "stations"}]}),
    ]
    with patch("broker.clients.apple_music_api.requests.get", side_effect=pages) as get:
        songs = apple_music_api.recently_played("user-token", "developer-token")

    assert [s["id"] for s in songs] == ["1", "2"]
    assert get.call_args_list[1].args[0] == f"{apple_music_api.API_URL}/me/recent/played/tracks?offset=10"
    assert get.call_args.kwargs["headers"]["Music-User-Token"] == "user-token"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer developer-token"


def test_recently_played_calls_with_the_developer_token_its_given():
    """The music provider's, which the broker signed: it needs no app and no MusicKit key of its own."""
    with patch(
        "broker.clients.apple_music_api.requests.get", return_value=_response(200, {"data": [song("1")]})
    ) as get:
        songs = apple_music_api.recently_played("user-token", "signed-by-the-broker")

    assert [s["id"] for s in songs] == ["1"]
    assert get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer signed-by-the-broker",
        "Music-User-Token": "user-token",
    }


@pytest.mark.parametrize("status", [401, 403])
def test_recently_played_raises_refused_when_apple_refuses_the_user_token(status):
    with (
        patch("broker.clients.apple_music_api.requests.get", return_value=_response(status)),
        pytest.raises(apple_music_api.AppleMusicRefusedError),
    ):
        apple_music_api.recently_played("expired", "developer-token")
