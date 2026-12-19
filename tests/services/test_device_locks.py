"""Test the devices' locks: one holder at a time for a device, none kept for a device no one holds."""

import threading

import pytest

from broker.db import db
from broker.models import Device, DeviceConfig
from broker.services import device_locks, registration


def test_a_device_is_held_by_one_at_a_time_and_its_lock_is_dropped_after():
    waiting = threading.Event()
    order = []

    def second():
        waiting.set()
        with device_locks.held("a"):
            order.append("second")

    with device_locks.held("a"):
        thread = threading.Thread(target=second)
        thread.start()
        waiting.wait()
        thread.join(timeout=0.2)
        assert thread.is_alive()  # waiting for the first
        order.append("first")
        assert device_locks.count() == 1
    thread.join()

    assert order == ["first", "second"]
    assert device_locks.count() == 0


def test_another_device_isnt_held_up():
    done = threading.Event()

    def other():
        with device_locks.held("b"):
            done.set()

    with device_locks.held("a"):
        threading.Thread(target=other).start()
        assert done.wait(timeout=1)


class _SaveFailedError(Exception):
    pass


def test_a_lock_let_go_by_an_error_is_dropped():
    with pytest.raises(_SaveFailedError), device_locks.held("a"):
        raise _SaveFailedError

    assert device_locks.count() == 0


# --- saving a device's settings ---------------------------------------------------------------------


def _elsewhere(app, work):
    """Run `work` in a session of its own, as a request racing the test's would, and commit it."""

    def run():
        with app.app_context():
            work()
            db.session.commit()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()


def _set_postcode(device_id, postcode):
    db.session.get_one(DeviceConfig, device_id).postcode = postcode


def test_saving_reads_the_device_afresh(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        device = db.session.get_one(Device, device_id)
        assert device.update_channel == "stable"

        _elsewhere(app, lambda: setattr(db.session.get_one(Device, device_id), "update_channel", "beta"))

        with device_locks.saving(device_id) as config:
            assert config.device is device
            assert device.update_channel == "beta"


def test_saving_a_device_that_is_gone_says_so(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        registration.forget(db.session.get_one(Device, device_id))

        with pytest.raises(device_locks.DeviceGoneError), device_locks.saving(device_id):
            pass
        with pytest.raises(device_locks.DeviceGoneError):
            device_locks.save(device_id, lambda _config: None, keep=bool)
        assert device_locks.count() == 0


def test_a_change_runs_without_holding_the_lock_and_what_it_set_is_saved(app, register_device):
    device_id, _ = register_device()
    changed = threading.Event()

    def change(config):
        changed.set()
        config.postcode = "SW1A 1AA"
        return "done"

    def save():
        with app.app_context():
            assert device_locks.save(device_id, change, keep=bool) == "done"

    with device_locks.held(device_id):
        thread = threading.Thread(target=save)
        thread.start()
        # It ran while the lock was held: what it asks others for holds up no other save.
        assert changed.wait(timeout=1)
    thread.join()

    with app.app_context():
        assert db.session.get_one(DeviceConfig, device_id).postcode == "SW1A 1AA"


def test_a_change_not_kept_saves_nothing(app, register_device):
    device_id, _ = register_device()
    with app.app_context():
        before = db.session.get_one(DeviceConfig, device_id).postcode

        def change(config):
            config.postcode = "SW1A 1AA"
            return False

        assert device_locks.save(device_id, change, keep=bool) is False
        db.session.expire_all()
        assert db.session.get_one(DeviceConfig, device_id).postcode == before


def test_a_change_made_to_settings_saved_over_meanwhile_runs_again_on_the_new_ones(app, register_device):
    device_id, _ = register_device()
    seen = []

    def change(config):
        seen.append(config.postcode)
        if len(seen) == 1:
            _elsewhere(app, lambda: _set_postcode(device_id, "N1 9GU"))
        config.language = "nb"
        return True

    with app.app_context():
        device_locks.save(device_id, change, keep=bool)
        db.session.expire_all()
        config = db.session.get_one(DeviceConfig, device_id)
        assert (config.postcode, config.language) == ("N1 9GU", "nb")
    assert seen[1] == "N1 9GU"


def test_settings_saved_over_every_time_give_up(app, register_device):
    device_id, _ = register_device()
    tries = []

    def change(config):
        tries.append(None)
        _elsewhere(app, lambda: _set_postcode(device_id, f"N{len(tries)} 9GU"))
        config.language = "nb"
        return True

    with app.app_context(), pytest.raises(device_locks.ChangedError):
        device_locks.save(device_id, change, keep=bool)
    assert len(tries) == device_locks.ATTEMPTS
    assert device_locks.count() == 0
