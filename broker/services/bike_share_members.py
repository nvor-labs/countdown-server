"""The bike-share positions the paired touchscreens are around: v1:sub:bikes, read from the broker's database.

Apart from bike_share.py, which the providers import and which needs no database.
"""

from countdown_api.models import TouchscreenBikes
from sqlalchemy import select

from broker.db import db
from broker.models import Device, DeviceConfig
from broker.services import bike_share


def members() -> set[str]:
    """Return v1:sub:bikes: the positions the paired touchscreens with bike share on are around, by member()."""
    saved = db.session.scalars(
        select(DeviceConfig.bikes)
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .where(
            Device.type == "touchscreen",
            Device.paired_at.is_not(None),
            Device.display_secret_hash.is_not(None),
            DeviceConfig.bikes.is_not(None),
        )
    )
    found = {bike_share.position_member(TouchscreenBikes.model_validate(bikes)) for bikes in saved}
    return {position for position in found if position is not None}
