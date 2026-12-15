"""broker/clients/apple_music_api.py: Apple Music's songs in Spotify's shapes, and the new plays in a played list."""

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
