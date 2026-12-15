"""The music area's data in the shapes the screen reads, which the music provider (broker/providers/music.py) stores.

Spotify's are Spotify's own (broker/clients/spotify_api.py hands them over as they come); Apple Music's are made to
look like them (broker/clients/apple_music_api.py), so the screen draws both with the same panels. Nothing here needs
the broker's app or database: the provider runs without them.
"""

# How many of the tracks before the last played the screen gets, in place of Spotify's queue.
EARLIER = 5


def nothing_playing() -> dict[str, object]:
    """Return a queue with nothing playing and nothing up next, in the shape of Spotify's /me/player/queue."""
    return {"currently_playing": None, "queue": []}
