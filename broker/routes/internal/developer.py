"""The internal API of the developer provider (broker/providers/developer.py), at /internal/providers/developer.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("developer", __name__, url_prefix="/developer")
