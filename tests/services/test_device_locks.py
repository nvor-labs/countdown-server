"""Test the devices' locks: one holder at a time for a device, none kept for a device no one holds."""

import threading

import pytest

from broker.services import device_locks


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
