"""Pairing a logged-in user with a device, which makes them its owner and marks it paired.

There are two ways in:

- A pairing token: a device that sends its owner's browser to /pair right after WiFi setup puts a
  token in the URL, derived from its secret (token_for), so the browser can pair with a device that
  hasn't registered yet by waiting for it. This is the main path.
- A code: the device shows a short-lived code, which the user enters at /pair (or a link puts in ?code=,
  for the page to send as if typed). It's the fallback for when that redirect doesn't happen.
"""

import hashlib
import secrets
import string
from datetime import UTC, datetime, timedelta

from countdown_api import keys as store_keys
from flask import current_app
from sqlalchemy import delete, or_, select

from broker.db import db
from broker.models import Device, PairingCode, PendingPairing
from broker.services import (
    assignments,
    device_keys,
    device_locks,
    pairing_key,
    render_jobs,
    render_screens,
    screen_defaults,
    soloist,
    touchscreen_setup,
)

# Excludes visually ambiguous characters (0/O, 1/I/L) since this gets typed in by hand.
CODE_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1IL")
CODE_LENGTH = 6
# Ten minutes: the store contract's TTL of the code's key (services/pairing_key.py), which lapses with it.
CODE_TTL = timedelta(seconds=store_keys.PAIRING_TTL_S)


def token_for(secret_hash: str) -> str:
    """Return the token a device derives from its secret to send its owner's browser.

    It's the hex SHA-256 of "pairing:" plus the hex SHA-256 of the secret (auth.hash_secret). One-way
    from the secret, so it's safe in a URL; the device computes the same two hashes and sends nothing
    extra to register.
    """
    return hashlib.sha256(f"pairing:{secret_hash}".encode()).hexdigest()


def pair_by_token(user: str, token: str, wizard_tag: str | None = None) -> str:
    """Make the user the owner of the device this token belongs to.

    Returns "paired", or "waiting" if no such device has registered yet (try again shortly), or "taken"
    if someone else owns it. Pairing again as the same user is fine. `wizard_tag` is the release the link said a
    touchscreen runs (wizard_bundles.tag_of), kept for its phone wizard in place of whatever an earlier pairing left.
    """
    device_id = db.session.scalar(select(Device.device_id).where(Device.pairing_token == token))
    if device_id is None:
        return "waiting"
    with device_locks.held(device_id):
        device = db.session.get_one(Device, device_id)
        if device.owner not in (None, user):
            return "taken"
        previous = _pair(device, user)
        _set_wizard(device, wizard_tag)
        db.session.commit()
    _after_pairing(device_id, previous, user)
    return "paired"


def _set_wizard(device: Device, wizard_tag: str | None) -> None:
    """Keep the release a touchscreen was paired at (not committed); an e-paper screen has no wizard."""
    device.wizard_tag = wizard_tag if device.type == "touchscreen" else None


def is_touchscreen_token(token: str) -> bool:
    """Whether `token` is the pairing token of a touchscreen that has registered, whoever owns it.

    For how the pairing page looks (routes/pages.py), nothing more: a token says nothing of its screen until the screen
    has registered, and an e-paper screen's owner often arrives before it has.
    """
    if not token:
        return False
    return db.session.scalar(select(Device.type).where(Device.pairing_token == token)) == "touchscreen"


def _pair(device: Device, user: str) -> str | None:
    """Make `user` the device's owner and drop its codes (not committed); return the owner it had.

    A device paired for the first time takes the settings its owner saved for new screens (services/screen_defaults).

    A code is only for handing the device to an owner, so once it has one there's none left to show: without this a
    code issued before pairing by token stayed on the screen until it expired.
    """
    db.session.execute(delete(PairingCode).where(PairingCode.device_id == device.device_id))
    previous = device.owner
    device.owner = user
    if previous != user:
        # Its Soloist key was its last owner's, not the new owner's, and its setup starts over for them.
        soloist.forget(device)
        touchscreen_setup.forget(device)
        # And the wizard it was set up with: the pairing that follows says which it runs now.
        device.wizard_tag = None
    if device.paired_at is None:
        # New to its owner: it starts with the settings they saved for new screens of its type, if any.
        screen_defaults.apply(device, user)
        device.paired_at = datetime.now(UTC)
    # Its stable name, so the render pool lists it (and draws it) at once; the owner can call it anything later.
    assignments.auto_name(device)
    return previous


def claim(device: Device, user: str) -> str | None:
    """Make `user` the device's owner (not committed), as pairing does; return the owner it had.

    For registering and claiming in one transaction (registration.register_and_claim); call after_claim once committed.
    """
    return _pair(device, user)


def after_claim(device_id: str, previous: str | None, user: str) -> None:
    """After claim's commit: what pairing does once the device is someone's (_after_pairing)."""
    _after_pairing(device_id, previous, user)


def _after_pairing(device_id: str, previous: str | None, user: str) -> None:
    """After the commit: take the device's code out of the store, and what it has from before a change of owner.

    So nothing written for its last owner (or before it was unpaired) shows on the new owner's screen, and a pooled
    screen stops showing its code.
    """
    if previous != user:
        device_keys.forget(device_id)  # its pairing key too
    else:
        pairing_key.delete(device_id)
    # So a pooled screen goes back to its dashboard now, not at the next tick.
    render_jobs.enqueue(current_app.extensions["redis"], [device_id])


def issue_code(device_id: str) -> str:
    """Return a fresh code for the device, replacing any it already had.

    Also clears out every device's expired codes, which would otherwise linger for devices that never
    ask for a new one.
    """
    now = datetime.now(UTC)
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    # Same cutoff as redeem_code: a code is usable up to and including its expires_at.
    db.session.execute(delete(PairingCode).where(or_(PairingCode.device_id == device_id, PairingCode.expires_at < now)))
    expires_at = now + CODE_TTL
    db.session.add(PairingCode(code=code, device_id=device_id, expires_at=expires_at))
    db.session.commit()
    # The pool reads only the store, so this code goes there too, over the key of any code it replaces.
    pairing_key.write(device_id, code, expires_at)
    # A screen waiting to be paired is in the pool's list only while it has a code (this one, now), and is drawn
    # at once if that just listed it.
    render_screens.write()
    # And draws it now, after the key's written, if it was listed already.
    render_jobs.enqueue(current_app.extensions["redis"], [device_id])
    return code


def ensure_code(device_id: str) -> None:
    """Issue the device a code if it is waiting to be paired and has none live, so its screen always shows one.

    A code lapses after CODE_TTL and a screen may wait for its owner much longer, so the screen's own polls call this.
    """
    device = db.session.get(Device, device_id)
    if device is None or device.paired_at is not None or live_code(device_id) is not None:
        return
    issue_code(device_id)


def looks_like_code(value: str) -> bool:
    """Whether `value` has the shape of a code (any case, spaces around ignored), so /pair fills in nothing else."""
    value = value.strip().upper()
    return len(value) == CODE_LENGTH and all(c in CODE_ALPHABET for c in value)


def live_code(device_id: str) -> str | None:
    """Return the device's unexpired code, if it has one."""
    return db.session.scalar(
        select(PairingCode.code).where(PairingCode.device_id == device_id, PairingCode.expires_at > datetime.now(UTC))
    )


def redeem_code(code: str, user: str, wizard_tag: str | None = None) -> str | None:
    """Use up a live code and pair the device with the user, returning the device_id.

    None if the code is unknown or expired. Each code works once. A code is proof of being at the
    device, so it also hands a device that already has an owner to a new one. `wizard_tag` is as pair_by_token's.
    """
    device_id = db.session.scalar(select(PairingCode.device_id).where(PairingCode.code == code))
    if device_id is None:
        return None
    # The lock before the first write: a save holding it may be waiting to write too.
    with device_locks.held(device_id):
        # Conditional, so of two redeems racing on one code only one gets the device.
        spent = db.session.scalar(
            delete(PairingCode)
            .where(PairingCode.code == code, PairingCode.expires_at >= datetime.now(UTC))
            .returning(PairingCode.device_id)
        )
        if spent is None:
            db.session.rollback()
            return None
        device = db.session.get_one(Device, device_id)
        previous = _pair(device, user)  # and the device's other codes
        _set_wizard(device, wizard_tag)
        db.session.commit()
    _after_pairing(device_id, previous, user)
    return device_id


# How long a sign-up's device waits for its new user to first sign in: they have to add a passkey first.
PENDING_TTL = timedelta(hours=1)


def code_is_live(code: str) -> bool:
    """Whether `code` is a code a device shows that hasn't expired, without using it up."""
    pairing_code = db.session.get(PairingCode, code)
    return pairing_code is not None and pairing_code.expires_at >= datetime.now(UTC)


def reserve_for_signup(code: str, user: str, wizard_tag: str | None = None) -> str | None:
    """Use up a live code for a sign-up whose user hasn't signed in yet, returning the device_id (None if it's spent).

    The device isn't the user's until they sign in (claim_pending), so a code alone never makes anyone an owner
    without going through Pocket ID. The code is deleted by a conditional DELETE, so of two sign-ups racing on
    one code only one gets the device. `wizard_tag` is as pair_by_token's, kept for when the device is theirs.
    """
    now = datetime.now(UTC)
    pairing_code = db.session.get(PairingCode, code)
    if pairing_code is None or pairing_code.expires_at < now:
        return None
    device_id = pairing_code.device_id
    deleted = db.session.execute(
        delete(PairingCode).where(PairingCode.code == code, PairingCode.expires_at >= now).returning(PairingCode.code)
    ).first()
    if deleted is None:
        db.session.rollback()
        return None
    _hold_for(user, device_id, now, wizard_tag)
    return device_id


def touchscreen_to_sign_up_for(token: str, code: str) -> str | None:
    """Return the device_id of the touchscreen a sign-up's token (or, without one, its code) names; None otherwise.

    Only for where the sign-up sends the person once they have signed in: it checks neither that the code is live
    nor that the screen is free, which reserving it does.
    """
    if token:
        device = db.session.scalar(select(Device).where(Device.pairing_token == token))
    else:
        pairing_code = db.session.get(PairingCode, code)
        device = pairing_code.device if pairing_code is not None else None
    return device.device_id if device is not None and device.type == "touchscreen" else None


def token_is_open(token: str) -> bool:
    """Whether a device has registered with this pairing token and has no owner yet."""
    device = db.session.scalar(select(Device).where(Device.pairing_token == token))
    return device is not None and device.owner is None


def reserve_for_signup_by_token(token: str, user: str, wizard_tag: str | None = None) -> str | None:
    """Hold the device a pairing token belongs to for a sign-up whose user hasn't signed in yet.

    The token is what the device sent its owner's browser with, so it stands in for the code (as pair_by_token does for
    a signed-in user). Returns the device_id, or None if no device has registered with it or it already has an owner.
    As with a code, the device isn't the user's until they sign in (claim_pending), and `wizard_tag` is kept till then.
    """
    device = db.session.scalar(select(Device).where(Device.pairing_token == token))
    if device is None or device.owner is not None:
        return None
    _hold_for(user, device.device_id, datetime.now(UTC), wizard_tag)
    return device.device_id


def _hold_for(user: str, device_id: str, now: datetime, wizard_tag: str | None) -> None:
    """Reserve the device for the Pocket ID user (replacing any earlier or expired reservation of theirs) and commit."""
    db.session.execute(
        delete(PendingPairing).where(or_(PendingPairing.user_id == user, PendingPairing.expires_at < now))
    )
    db.session.add(
        PendingPairing(user_id=user, device_id=device_id, expires_at=now + PENDING_TTL, wizard_tag=wizard_tag)
    )
    db.session.commit()


def claim_pending(user: str) -> str | None:
    """Make a signed-in user the owner of the device their sign-up reserved, returning its device_id (else None).

    `user` is the Pocket ID user the login proxy says has just signed in. A device someone else
    has since been paired with is left alone. A touchscreen takes the release the sign-up's link said it runs, as
    one paired by a signed-in user does (pair_by_token).
    """
    pending = db.session.get(PendingPairing, user)
    if pending is None:
        return None
    device_id = pending.device_id
    with device_locks.held(device_id):
        db.session.delete(pending)
        device = db.session.get(Device, device_id)
        if pending.expires_at < datetime.now(UTC) or device is None or device.owner not in (None, user):
            db.session.commit()
            return None
        previous = _pair(device, user)
        _set_wizard(device, pending.wizard_tag)
        db.session.commit()
    _after_pairing(device_id, previous, user)
    return device_id
