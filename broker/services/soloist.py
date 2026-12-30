"""A touchscreen's Spotify Soloist API key: one for each touchscreen, its owner's.

Spotify Soloist runs on a touchscreen's Pi and takes an API key at every start. The touchscreen has one key, which its
owner makes in their Spotify for Developers dashboard and pastes on their phone, in the setup wizard's key step
(routes/setup_api.py): during the setup, or after it from the code the touchscreen shows when it has none
(pages.soloist_key_page). Or they make it in a browser on the touchscreen itself, which then saves it
(PUT /api/devices/soloist/key). Its Soloist daemon plays for each of its people with that one key.

1. The owner's phone, or the touchscreen, saves the key (save), over any the touchscreen had.
2. The touchscreen sees it has one (has_key) and asks for it when it starts Soloist (key_of).

A touchscreen is only ever sent the key saved for it, so a device anyone registers gets no one else's. The key goes
when it changes hands or is unpaired (forget): it was its last owner's.
"""

import re
import unicodedata

from sqlalchemy import exists, select

from broker.db import db
from broker.models import Device, SoloistKey

# Far longer than any key Spotify issues, and short enough to keep a mistaken paste of a whole page out.
MAX_KEY = 512
# What a key is made of: printable ASCII with no space. The touchscreen starts Soloist with nothing else (isToken in
# the-max-mix's server/src/soloist.ts), so a key saved with anything else in it would leave its player off.
_KEY = re.compile(rf"[!-~]{{1,{MAX_KEY}}}")


def is_paired_touchscreen(device: Device) -> bool:
    """Whether the device is a touchscreen someone owns: only those have a key."""
    return device.paired_at is not None and device.type == "touchscreen" and device.owner is not None


def key_from(pasted: str) -> str | None:
    """Return the key in what the owner pasted, or None if it can't be one.

    Copied text can bring characters nobody sees along (Unicode's format characters: a zero-width space, a direction
    mark), which str.strip() leaves: those go wherever they are, and the space around the key with them.
    """
    key = "".join(char for char in pasted if unicodedata.category(char) != "Cf").strip()
    return key if _KEY.fullmatch(key) else None


def save(device_id: str, key: str) -> None:
    """Save `key` as the touchscreen's one key, over any it had, and commit. The key is never logged."""
    saved = db.session.get(SoloistKey, device_id)
    if saved is None:
        saved = SoloistKey(device_id=device_id)
        db.session.add(saved)
    saved.key = key
    db.session.commit()


def has_key(device_id: str) -> bool:
    """Whether the touchscreen has a key saved."""
    return bool(db.session.scalar(select(exists().where(SoloistKey.device_id == device_id))))


def key_of(device_id: str) -> SoloistKey | None:
    """Return the key saved for the touchscreen, if there is one."""
    return db.session.get(SoloistKey, device_id)


def forget(device: Device) -> None:
    """Drop the device's key (not committed): for one that changes hands or is unpaired."""
    device.soloist_key = None
