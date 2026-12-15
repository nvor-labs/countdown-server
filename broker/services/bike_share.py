"""A touchscreen's bike share: the position its bikes card and Bikes tab are around, as the store names it.

The broker subscribes each paired touchscreen with bike share on to `v1:sub:bikes` (routes/pages.py), and answers it
`v1:bikes:<position>` (getBikes, services/panels.py), both by member(), so the position subscribed and the key read
can't drift apart. A position says where someone lives: nothing here logs one. Which positions the touchscreens are
around is read from the database (bike_share_members.py), apart from this, which the providers import without it.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from countdown_api.models import TouchscreenBikes


def member(latitude: float, longitude: float) -> str:
    """Return a position as v1:sub:bikes has it: each degree rounded to 4 decimal places, joined by a comma.

    "40.7580,-73.9855": about 11 metres, so two touchscreens in one building share a member. A degree that rounds to
    zero is "0.0000", never "-0.0000", whichever side of it the position is.
    """
    return f"{_degree(latitude)},{_degree(longitude)}"


def _degree(value: float) -> str:
    # Adding 0.0 turns a negative zero into a positive one.
    return f"{round(value, 4) + 0.0:.4f}"


def position_member(bikes: TouchscreenBikes | None) -> str | None:
    """Return the member a touchscreen's bike share is around, or None while it's off or has no position yet."""
    if bikes is None or not bikes.enabled or bikes.position is None:
        return None
    return member(bikes.position.latitude, bikes.position.longitude)
