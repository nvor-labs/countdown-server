"""The broker's connection to Mosquitto (broker/clients/mqtt.py), with no Mosquitto there.

What reaches one is tests/test_mosquitto.py's, on a real Mosquitto. Here: that nothing a caller does waits for it.
"""

import socket
import time

import pytest

from broker.clients.mqtt import MAX_PAYLOAD_BYTES, MAX_WAITING, Publisher


@pytest.fixture
def publisher():
    """Return a publisher whose Mosquitto isn't there: nothing listens on the port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return Publisher("127.0.0.1", port, username="countdown-server", password="pw")


def test_publishing_never_waits_for_a_mosquitto_that_isnt_there(publisher):
    started = time.monotonic()

    for number in range(100):
        publisher.publish("v1/devices/a/status", str(number).encode())

    assert time.monotonic() - started < 1


def test_flush_says_whether_everything_arrived_and_gives_up_in_time(publisher):
    assert publisher.flush(0)

    publisher.publish("v1/devices/a/status", b"{}")

    started = time.monotonic()
    assert not publisher.flush(0.2)
    assert time.monotonic() - started < 1


def test_only_the_last_message_of_each_topic_waits(publisher):
    publisher.publish("first", b"{}")
    _until(lambda: publisher.sending is not None)
    # That one is being sent, so the rest wait behind it.
    for number in range(5):
        for topic in ("a", "b"):
            publisher.publish(topic, str(number).encode())

    assert {topic: message.payload for topic, message in publisher.waiting.items()} == {"a": b"4", "b": b"4"}


def test_what_waits_is_bounded(publisher, caplog):
    for number in range(MAX_WAITING + 10):
        publisher.publish(str(number), b"{}")

    assert len(publisher.waiting) <= MAX_WAITING
    assert "are waiting for Mosquitto" in caplog.text


def test_a_message_mosquitto_would_refuse_is_dropped(publisher, caplog):
    # Mosquitto cuts off who sends one over its limit, and the client would send it again on each new connection.
    publisher.publish("a", b"x" * (MAX_PAYLOAD_BYTES + 1))

    assert publisher.flush(0)
    assert "too long" in caplog.text


def _until(condition, timeout_s=5):
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)
