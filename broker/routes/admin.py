"""The admin's routes, on the settings site: every touchscreen, and the update channel each one's updater follows.

A touchscreen's updater reads which releases to install from its config's `update_channel` (GET /api/devices/config,
with its secret): `stable`, which every touchscreen starts on, or `beta`. Only an admin moves one, never its owner or
a save of its config (routes/devices.py). Admins are the members of the Pocket ID group ADMIN_GROUP names, as the
login says (auth.require_admin): without a login a route is a 401, and for anyone else signed in a 403. Devi
(nvor-labs/devi), the admin's phone app, moves one too, with a token of its own (auth.require_admin_or_devi) and by the
screens' API's address, which has no login.

GET /api/admin/devices lists every touchscreen, paired or not (listAdminDevices), a touchscreen that registered
itself and no one has paired included, so an admin can choose its channel before it has an owner. PUT
/api/admin/devices/<device_id>/update-channel moves one (setTouchscreenUpdateChannel). /admin is the page that does
both.
"""

from countdown_api.models import AdminDevices, AdminTouchscreen, UpdateChannelChange
from flask import Blueprint, jsonify, render_template
from flask import Response as FlaskResponse
from sqlalchemy import select

from broker.api_docs import ErrorBody, Response, parsed_json, spec
from broker.auth import require_admin, require_admin_or_devi
from broker.db import db
from broker.models import Device
from broker.services import update_channels

bp = Blueprint("admin", __name__)


def admin_touchscreen(device: Device) -> AdminTouchscreen:
    """Return a touchscreen as an admin sees it (the contract's AdminTouchscreen)."""
    return AdminTouchscreen(
        device_id=device.device_id,
        # The name its owner gave it, or the one it registered with; a blank one is none.
        name=(device.device_name or "").strip() or None,
        paired=device.paired_at is not None and device.owner is not None,
        last_seen=device.last_seen_at,
        update_channel=device.update_channel,
    )


def _touchscreens() -> list[Device]:
    """Return every touchscreen, whoever owns it and paired or not, by device id."""
    return list(db.session.scalars(select(Device).where(Device.type == "touchscreen").order_by(Device.device_id)))


# The views' return types are spelled out, not ResponseReturnValue: spec.validate resolves its annotations at run time.
@bp.get("/api/admin/devices")
@require_admin
@spec.validate(resp=Response(HTTP_200=AdminDevices, HTTP_401=ErrorBody, HTTP_403=ErrorBody))
def list_admin_devices() -> FlaskResponse:
    """Answer every touchscreen on the server, paired or not (AdminDevices), for an admin.

    Each with its name if it has one, when it was last seen if the server knows, and its update channel. 401 without
    a login, 403 for someone signed in who isn't an admin.
    """
    listed = AdminDevices(touchscreens=[admin_touchscreen(device) for device in _touchscreens()])
    return jsonify(listed.model_dump(mode="json"))


@bp.put("/api/admin/devices/<device_id>/update-channel")
@require_admin_or_devi
@spec.validate(
    json=UpdateChannelChange,
    resp=Response(
        HTTP_200=AdminTouchscreen,
        HTTP_400=ErrorBody,
        HTTP_401=ErrorBody,
        HTTP_403=ErrorBody,
        HTTP_404=ErrorBody,
        HTTP_409=ErrorBody,
    ),
)
def set_touchscreen_update_channel(device_id: str) -> FlaskResponse | tuple[FlaskResponse, int]:
    """Move a touchscreen to the update channel sent (UpdateChannelChange), and answer it as the listing shows it.

    Paired or not; its config answers the new channel from then on, which is where its updater reads it. The channel
    it is on already is a 200 and changes nothing. 404 for no such device, 409 for an e-paper screen, which has no
    updater; 401 without a login or with a wrong token, 403 for someone signed in who isn't an admin.
    """
    device = db.session.get(Device, device_id)
    if device is None:
        return jsonify(error="not found"), 404
    if device.type != "touchscreen":
        return jsonify(error="an e-paper screen has no updater, so no update channel"), 409
    update_channels.change(device, parsed_json(UpdateChannelChange).update_channel)
    return jsonify(admin_touchscreen(device).model_dump(mode="json"))


@bp.get("/admin")
@require_admin
def admin_page() -> str:
    """Show every touchscreen, each with a stable/beta switch for its update channel, for an admin."""
    return render_template("admin.html", touchscreens=[admin_touchscreen(device) for device in _touchscreens()])
