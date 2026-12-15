"""The internal API of the glow provider (broker/providers/glow.py), at /internal/providers/glow.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("glow", __name__, url_prefix="/glow")
