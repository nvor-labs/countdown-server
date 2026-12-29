"""The internal API of the parcel provider (countdown's, countdown_providers/parcel), at /internal/providers/parcel.

Each route takes require_internal_auth (broker/internal_auth.py), as the parcel provider's.
"""

from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from flask import Blueprint, current_app, jsonify

from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig, ParcelKey
from broker.services.renderer_config import timezone

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("parcel", __name__, url_prefix="/parcel")


@bp.get("/targets")
@require_internal_auth("parcel")
def targets() -> ResponseReturnValue:
    """List the screens the provider polls: those showing parcels whose owner has a Parcel API key that decrypts.

    As pages._subscriptions picks `v1:sub:parcel`'s. Each with its owner's key (decrypted), the IANA time zone its
    screen goes by, and which parcels it shows: `days_ahead` (None: any day) and `kept_hours`. By device id.
    """
    rows = db.session.execute(
        db.select(DeviceConfig, ParcelKey)
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .join(ParcelKey, ParcelKey.user_id == Device.owner)
        .where(DeviceConfig.parcels_enabled)
        .order_by(DeviceConfig.device_id)
    ).all()
    found = []
    for config, parcel_key in rows:
        try:
            api_key = parcel_key.key
        except InvalidToken:
            current_app.logger.warning("Parcel: can't decrypt the key of device %s", config.device_id)
            continue
        if not api_key:
            continue
        found.append(
            {
                "device_id": config.device_id,
                "api_key": api_key,
                "timezone": timezone(config.postcode, config.tfl_stop_ids),
                "kept_hours": config.parcels_kept_hours,
                "days_ahead": config.parcels_days_ahead,
            }
        )
    return jsonify(targets=found)
