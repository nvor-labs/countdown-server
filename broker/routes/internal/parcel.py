"""The internal API of the parcel provider (broker/providers/parcel.py), at /internal/providers/parcel.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("parcel", __name__, url_prefix="/parcel")
