"""The internal API of the glow provider (countdown's, countdown_providers/glow), at /internal/providers/glow.

Each route takes require_internal_auth (broker/internal_auth.py), as the glow provider's.
"""

from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from flask import Blueprint, current_app, jsonify
from sqlalchemy import select

from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig, GlowmarktCredentials
from broker.services.renderer_config import timezone

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("glow", __name__, url_prefix="/glow")


@bp.get("/targets")
@require_internal_auth("glow")
def get_targets() -> ResponseReturnValue:
    """Return the Glowmarkt accounts the glow provider fetches energy readings with, by device, decrypted.

    Each device showing energy whose owner has a usable Glowmarkt account (a blank username or password isn't), with
    the time zone its screen goes by, in device id order: `{"targets": [{"device_id", "username", "password",
    "timezone"}]}`. A password that won't decrypt (CREDENTIAL_ENCRYPTION_KEY changed) is logged and its device left out.
    """
    rows = db.session.execute(
        select(GlowmarktCredentials, DeviceConfig)
        .select_from(DeviceConfig)
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .join(GlowmarktCredentials, GlowmarktCredentials.user_id == Device.owner)
        .where(GlowmarktCredentials.password_encrypted.is_not(None), DeviceConfig.energy_enabled)
        .order_by(DeviceConfig.device_id)
    ).all()
    targets = []
    for creds, config in rows:
        # The same rule as the config's glowmarkt.enabled, which turns the renderer's panel on.
        try:
            sign_in = creds.sign_in()
        except InvalidToken:
            current_app.logger.warning("Can't decrypt the Glowmarkt password of device %s's owner", config.device_id)
            continue
        if sign_in is None:
            continue
        username, password = sign_in
        targets.append(
            {
                "device_id": config.device_id,
                "username": username,
                "password": password,
                "timezone": timezone(config.postcode, config.tfl_stop_ids),
            }
        )
    return jsonify(targets=targets)
