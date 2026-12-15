"""The internal API of the bikes map provider (broker/providers/bikes_map.py), at /internal/providers/bikes-map.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("bikes_map", __name__, url_prefix="/bikes-map")
