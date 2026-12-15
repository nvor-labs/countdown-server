"""The internal API of the music provider (broker/providers/music.py), at /internal/providers/music.

Each route takes require_internal_auth (broker/internal_auth.py).
"""

from flask import Blueprint

bp = Blueprint("music", __name__, url_prefix="/music")
