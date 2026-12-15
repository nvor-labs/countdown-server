"""The internal API of the NRK provider (broker/providers/nrk.py), at /internal/providers/nrk.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("nrk", __name__, url_prefix="/nrk")
