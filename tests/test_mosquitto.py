"""The tablets' latest states on a real Mosquitto: docker-compose.yml's own service, started by Docker Compose.

What the broker publishes (services/device_status.py, clients/mqtt.py) and what Devi gets of it: who may do what, that
a late subscriber still gets each tablet's last state, and that neither a restart nor an outage loses or brings back
one. Skipped where there's no Docker; CI has it.
"""

import json
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from paho.mqtt.client import Client, MQTTv5
from paho.mqtt.enums import CallbackAPIVersion

from broker.clients.mqtt import MAX_PAYLOAD_BYTES, Publisher
from broker.services import device_status
from tests import staged_compose

if TYPE_CHECKING:
    from pathlib import Path

# Both users' here, with what would end a line, a field or a word in a password file, a config or a shell.
PASSWORD = ' pa:ss "$HOME" #\\ é'
STATE = b'{"received_at": "2026-12-22T09:15:00Z"}'
# A tablet that always has a state: once a subscriber has this one, it has what it subscribed to before it.
MARKER = device_status.topic("ffffffffffff")


@dataclass
class Mosquitto:
    directory: Path
    port: int

    def compose(self, *arguments: str) -> str:
        return staged_compose.compose(self.directory, *arguments)

    def start(self) -> None:
        self.compose("up", "--detach", "--wait", "mosquitto")


@pytest.fixture(scope="module")
def mosquitto(tmp_path_factory):
    """Start the compose file's Mosquitto, under names of its own and on a port of this host's loopback."""
    staged_compose.needs("compose", "version")
    staged_compose.needs("info")
    directory = tmp_path_factory.mktemp("mosquitto")
    staged_compose.stage(directory, "dev", secret=PASSWORD)
    project = f"countdown-test-{secrets.token_hex(4)}"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    override = {
        "name": project,
        "services": {"mosquitto": {"container_name": project, "ports": [f"127.0.0.1:{port}:1883"]}},
        "volumes": {name: {"name": f"{project}_{name}"} for name in ("mosquitto_data", "mosquitto_socket")},
    }
    (directory / "docker-compose.override.yml").write_text(json.dumps(override))
    mosquitto = Mosquitto(directory, port)
    try:
        mosquitto.start()
        publisher = Publisher("127.0.0.1", port, username="countdown-server", password=PASSWORD)
        publisher.publish(MARKER, STATE)
        assert publisher.flush(10)
        yield mosquitto
    finally:
        # This project's own, by the names above.
        mosquitto.compose("down", "--volumes", "--timeout", "5")


@pytest.fixture
def broker(mosquitto):
    """Return the broker's publisher."""
    return Publisher("127.0.0.1", mosquitto.port, username="countdown-server", password=PASSWORD)


@pytest.fixture
def topic():
    """Return the topic of a tablet no other test has."""
    return device_status.topic(secrets.token_hex(6))


@dataclass
class Subscriber:
    """A client that keeps what it's sent: each message's topic, payload, whether it was retained, and its expiry."""

    port: int
    username: str | None = "devi"
    password: str | None = PASSWORD
    subscribe_to: str = "#"
    messages: list = field(default_factory=list)

    def __enter__(self):
        self.answered = threading.Event()
        self.reason = None
        self.client = Client(CallbackAPIVersion.VERSION2, protocol=MQTTv5, reconnect_on_failure=False)
        if self.username is not None:
            self.client.username_pw_set(self.username, self.password)
        self.client.on_connect = self._on_connect
        self.client.on_message = lambda _client, _userdata, message: self.messages.append(message)
        self.client.connect("127.0.0.1", self.port)
        self.client.loop_start()
        assert self.answered.wait(5)
        return self

    def _on_connect(self, client, _userdata, _flags, reason, _properties):
        self.reason = reason
        self.answered.set()
        if not reason.is_failure:
            client.subscribe(self.subscribe_to, qos=1)

    def __exit__(self, *_):
        self.client.disconnect()
        self.client.loop_stop()

    def payloads(self, topic: str) -> list[bytes]:
        return [message.payload for message in self.messages if message.topic == topic]

    def publish(self, topic: str, payload: bytes) -> str:
        """Publish as this client; return Mosquitto's answer."""
        answered, answers = threading.Event(), []

        def on_publish(_client, _userdata, _mid, reason, _properties):
            answers.append(str(reason))
            answered.set()

        self.client.on_publish = on_publish
        self.client.publish(topic, payload, qos=1, retain=True)
        assert answered.wait(5)
        return answers[0]


def _until(condition, timeout_s=10):
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.02)


def _retained(mosquitto, topic: str) -> list[bytes]:
    """Return what a new subscriber gets of the topic."""
    with Subscriber(mosquitto.port, subscribe_to=topic) as devi:
        devi.client.subscribe(MARKER, qos=1)
        _until(lambda: devi.payloads(MARKER))
        return devi.payloads(topic)


def test_devi_gets_a_tablets_last_state_whenever_it_subscribes(mosquitto, broker, topic):
    broker.publish(topic, b"{}", expiry_s=device_status.EXPIRY_S)
    broker.publish(topic, STATE, expiry_s=device_status.EXPIRY_S)
    assert broker.flush(10)

    with Subscriber(mosquitto.port) as devi:
        _until(lambda: devi.payloads(topic))

        [message] = [message for message in devi.messages if message.topic == topic]
        assert (message.payload, message.retain, message.qos) == (STATE, True, 1)
        assert 0 <= device_status.EXPIRY_S - message.properties.MessageExpiryInterval <= 60


def test_a_removal_reaches_devi_and_leaves_nothing_for_the_next(mosquitto, broker, topic):
    broker.publish(topic, STATE)
    assert broker.flush(10)
    with Subscriber(mosquitto.port) as devi:
        _until(lambda: devi.payloads(topic))

        broker.publish(topic, b"")

        _until(lambda: devi.payloads(topic) == [STATE, b""])
    assert _retained(mosquitto, topic) == []


def test_what_was_published_while_mosquitto_was_down_arrives_once_it_is_up(mosquitto, broker, topic):
    removed = device_status.topic("0f9e8d7c6b5a")
    broker.publish(topic, b"{}")
    broker.publish(removed, b"{}")
    assert broker.flush(10)
    mosquitto.compose("stop", "mosquitto")

    started = time.monotonic()
    broker.publish(topic, STATE)
    broker.publish(removed, b"")
    assert time.monotonic() - started < 0.5

    mosquitto.start()
    assert broker.flush(30)
    assert _retained(mosquitto, topic) == [STATE]
    assert _retained(mosquitto, removed) == []


def test_a_mosquitto_that_was_killed_has_every_state_and_no_removed_one_back(mosquitto, broker, topic):
    """It saves each change as it comes, not only as it stops: else a tablet forgotten just before could come back."""
    removed = device_status.topic("111111111111")
    broker.publish(removed, STATE)
    broker.publish(topic, STATE)
    assert broker.flush(10)
    broker.publish(removed, b"")
    assert broker.flush(10)
    # It writes the file just after it answers.
    time.sleep(1.5)

    mosquitto.compose("kill", "mosquitto")
    mosquitto.start()

    assert _retained(mosquitto, topic) == [STATE]
    assert _retained(mosquitto, removed) == []


def test_each_user_may_do_only_its_own_part(mosquitto, broker, topic):
    broker.publish(topic, STATE)
    assert broker.flush(10)

    with Subscriber(mosquitto.port, username="countdown-server") as server, Subscriber(mosquitto.port) as devi:
        _until(lambda: devi.payloads(topic))
        assert devi.publish(topic, b"mine") == "Not authorized"
        assert devi.publish(topic, b"") == "Not authorized"
        assert server.publish("v1/devices/a1b2c3d4e5f6/other", b"{}") == "Not authorized"
        assert server.publish("anything", b"{}") == "Not authorized"
        assert server.publish(topic, b"{}") == "Success"
        _until(lambda: devi.payloads(topic) == [STATE, b"{}"])
        # It may write the states, not read them back.
        assert server.messages == []
        # And devi, subscribed to everything, was sent only states.
        assert {re.sub(r"[0-9a-f]{12}", "<id>", message.topic) for message in devi.messages} == {
            "v1/devices/<id>/status"
        }


def test_telegraf_may_only_write_the_containers_and_devi_reads_them(mosquitto):
    topic = f"v1/hosts/test-{secrets.token_hex(3)}/containers/web"

    with Subscriber(mosquitto.port, username="telegraf") as telegraf, Subscriber(mosquitto.port) as devi:
        assert telegraf.publish(topic, b"{}") == "Success"
        _until(lambda: devi.payloads(topic) == [b"{}"])
        assert telegraf.publish(device_status.topic("a1b2c3d4e5f6"), b"{}") == "Not authorized"
        assert telegraf.publish("v1/hosts/test/other", b"{}") == "Not authorized"
        assert devi.publish(topic, b"mine") == "Not authorized"
        # It may write the containers, not read them back.
        assert telegraf.messages == []
        # Nothing retained for the tests after this one.
        assert telegraf.publish(topic, b"") == "Success"
    assert _retained(mosquitto, topic) == []


@pytest.mark.parametrize(
    ("username", "password"),
    [
        (None, None),
        ("devi", "wrong"),
        ("devi", None),
        ("countdown-server", PASSWORD.strip()),
        ("telegraf", "wrong"),
        ("admin", PASSWORD),
    ],
)
def test_no_one_else_gets_in(mosquitto, username, password):
    with Subscriber(mosquitto.port, username=username, password=password) as other:
        assert str(other.reason) == "Not authorized"


def test_the_longest_message_the_broker_sends_is_taken(mosquitto, broker, topic):
    broker.publish(topic, b"x" * MAX_PAYLOAD_BYTES)

    assert broker.flush(10)
    assert [len(payload) for payload in _retained(mosquitto, topic)] == [MAX_PAYLOAD_BYTES]


def test_the_passwords_are_in_no_process_list(mosquitto):
    listed = mosquitto.compose("top", "mosquitto")

    assert "mosquitto.conf" in listed
    assert "pa:ss" not in listed
