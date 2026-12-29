"""The internal API of the NRK provider (countdown's, countdown_providers/nrk), at /internal/providers/nrk.

Each route takes require_internal_auth (broker/internal_auth.py), as the NRK provider's.

- GET /targets: the devices the provider reads podcasts for, each with its owner and its pinned shows: every
  touchscreen with podcasts on whose owner has NRK linked and may use Podcasts (accounts.may_use_podcasts).
- POST /owners/<owner id>/token, `{"renew": false}`: an access token for the owner's NRK and their NRK id, renewed
  first if it's about to expire, or if `renew` (NRK refused the last one). 404 `not_linked` for an owner without a
  session, or whose session NRK has just refused to renew, which unlinks it and deletes what the provider made from it
  (services/nrk_session.py); 502 when NRK can't be asked. The session's cookies, which renew the token, never leave
  the broker.
"""

from typing import TYPE_CHECKING

from flask import Blueprint, current_app, jsonify, request

from broker.clients import nrk
from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig
from broker.services import accounts, nrk_session

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("nrk", __name__, url_prefix="/nrk")


@bp.get("/targets")
@require_internal_auth("nrk")
def targets() -> ResponseReturnValue:
    """Answer the touchscreens with podcasts on whose owner has NRK linked and may use Podcasts, with their pins."""
    owners = [owner for owner in nrk_session.owners() if accounts.may_use_podcasts(owner)]
    rows = db.session.execute(
        db.select(Device.device_id, Device.owner, DeviceConfig.podcasts_pinned)
        .join(DeviceConfig, DeviceConfig.device_id == Device.device_id)
        .where(Device.type == "touchscreen", Device.owner.in_(owners), DeviceConfig.podcasts_enabled)
        .order_by(Device.device_id)
    )
    found = [{"device_id": device_id, "owner_id": owner, "pinned": list(pinned)} for device_id, owner, pinned in rows]
    return jsonify(targets=found)


@bp.post("/owners/<owner_id>/token")
@require_internal_auth("nrk")
def token(owner_id: str) -> ResponseReturnValue:
    """Answer an access token for the owner's NRK and their NRK id, renewed first if asked to or about to expire."""
    body = request.get_json(silent=True) if request.get_data() else {}
    renew = body.get("renew", False) if isinstance(body, dict) else None
    if not isinstance(renew, bool):
        return jsonify(error="bad_request"), 400
    try:
        access_token, nrk_user_id = nrk_session.access(owner_id, renew=renew)
    except nrk_session.NotLinkedError:
        return jsonify(error="not_linked"), 404
    except nrk.NrkError as error:
        # NRK's errors never hold anything personal (clients/nrk.py); a refusal is a NotLinkedError by now.
        current_app.logger.warning("Internal API: couldn't renew an NRK session: %s", error)
        return jsonify(error="nrk_unavailable"), 502
    return jsonify(access_token=access_token, nrk_user_id=nrk_user_id)
