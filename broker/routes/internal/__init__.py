"""The broker's internal API, /internal/providers/*: what the providers read and write through the broker.

The bikes map provider is this repository's; the glow, music, developer, parcel and NRK providers are countdown's
(nvor-labs/countdown), which call it over a Docker network (internal_auth.py).

Each provider's routes are in a module of its own, on a blueprint registered here, so adding one provider's touches no
other's. Every route takes require_internal_auth (internal_auth.py) with the name of the provider that calls it, as the
contract has it (the route's `x-provider`): that provider's own token opens it and no other provider's. Each is outside
/api: not in the contract's `paths`, not on the screens' API, and with no CORS headers.
"""

from flask import Blueprint

from broker.internal_auth import no_store

from . import bikes_map, developer, glow, music, nrk, parcel

bp = Blueprint("internal", __name__, url_prefix="/internal/providers")
for provider in (bikes_map, developer, glow, music, nrk, parcel):
    bp.register_blueprint(provider.bp)
bp.after_app_request(no_store)
