"""The internal API of the bikes map provider (broker/providers/bikes_map.py), at /internal/providers/bikes-map.

Each route takes require_internal_auth (broker/internal_auth.py), as the bikes map provider's.
"""

from typing import TYPE_CHECKING

from flask import Blueprint, jsonify

from broker.internal_auth import require_internal_auth
from broker.services import bike_share_members

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("bikes_map", __name__, url_prefix="/bikes-map")


@bp.get("/positions")
@require_internal_auth("bikes-map")
def positions() -> ResponseReturnValue:
    """Return the positions to keep a map for: `{"positions": [...]}`, bike_share_members.members() sorted.

    Read from the database, not v1:sub:bikes: Redis keeps nothing on disk, and an empty set after its restart would
    have the provider delete every map.
    """
    return jsonify(positions=sorted(bike_share_members.members()))
