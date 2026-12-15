"""The music area's shapes (broker/services/music.py), which the music provider writes to the store.

Apple Music's queue and top lists are the provider's and the broker's: tests/providers/test_music_provider.py and
tests/clients/test_apple_music.py.
"""

from broker.services import music


def test_nothing_playing_is_spotifys_empty_queue():
    assert music.nothing_playing() == {"currently_playing": None, "queue": []}
