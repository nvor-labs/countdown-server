"""Apple Music's songs in Spotify's shapes, and which of a recently played list are new plays.

The recently played list is read by countdown's music provider (providers/src/countdown_providers/music in
nvorkinn/countdown), with the developer token the broker signed and the listener's user token, which the broker hands
it. It posts the songs back (broker/routes/internal/music.py), and apple_music.py logs the new plays with these.
"""

# The cover size asked for; the renderer scales it down to its own.
ARTWORK_SIZE = 300


def as_track(song: dict) -> dict:
    """Return Apple's song resource in the shape of a Spotify track, as far as the renderer reads one."""
    attributes = song.get("attributes", {})
    artwork = attributes.get("artwork")
    images = []
    if artwork and artwork.get("url"):
        url = artwork["url"].replace("{w}", str(ARTWORK_SIZE)).replace("{h}", str(ARTWORK_SIZE))
        images.append({"width": ARTWORK_SIZE, "height": ARTWORK_SIZE, "url": url})
    return {
        "name": attributes.get("name", ""),
        "duration_ms": attributes.get("durationInMillis", 0),
        "artists": [{"name": attributes.get("artistName", "")}],
        "album": {"name": attributes.get("albumName", ""), "images": images},
    }


def new_plays(seen: list[str], recent: list[str]) -> list[str]:
    """Return the songs at the head of `recent` that weren't there when it was last read as `seen`; both newest first.

    The list has no times, so a play is found by where the last list picks up again: the first place `recent` carries
    on as `seen` began. The same song played twice in a row is still told apart that way. If `seen` is nowhere in it
    (more plays than a page since last time, or nothing seen yet), all of `recent` is new.
    """
    for start in range(len(recent)):
        overlap = min(len(seen), len(recent) - start)
        if overlap and recent[start : start + overlap] == seen[:overlap]:
            return recent[:start]
    return recent
