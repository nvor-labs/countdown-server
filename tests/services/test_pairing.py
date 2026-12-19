"""Test pairing by code against a redemption racing it, and that pairing holds the device's lock while it saves."""

import threading

from broker.db import db
from broker.models import Device, PairingCode
from broker.services import device_locks, pairing


def _redeemed_elsewhere(app, code):
    """Redeem the code in a session of its own, as a request racing the test's would."""
    found = []

    def redeem():
        with app.app_context():
            found.append(pairing.redeem_code(code, "first"))

    thread = threading.Thread(target=redeem)
    thread.start()
    thread.join()
    return found[0]


def test_a_code_redeemed_by_a_racing_request_is_spent(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        code = pairing.issue_code(device_id)
        # This request has read the code, live, before the other redeems it.
        read = db.session.get(PairingCode, code)
        assert read is not None

        assert _redeemed_elsewhere(app, code) == device_id
        assert pairing.redeem_code(code, "second") is None

        db.session.expire_all()
        assert db.session.get_one(Device, device_id).owner == "first"


def test_pairing_waits_for_a_save_of_the_devices_config(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        code = pairing.issue_code(device_id)
    finished = threading.Event()

    def pair():
        with app.app_context():
            pairing.redeem_code(code, "someone")
        finished.set()

    with device_locks.held(device_id):
        thread = threading.Thread(target=pair)
        thread.start()
        assert not finished.wait(timeout=0.2)
    thread.join()

    assert finished.is_set()
