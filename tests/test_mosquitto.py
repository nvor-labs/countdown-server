"""The tablets' and the providers' latest states on a real Mosquitto: the cluster's own, started as its manifest does.

What is published (services/device_status.py, services/provider_state.py, clients/mqtt.py) and what Devi gets of it: who
may do what, that a late subscriber still gets each tablet's last state, and that neither a restart nor an outage loses
or brings back one. The container runs the manifest's command, which writes the config and the access rules, with its
environment, volumes and security settings (scripts/cluster_manifests.py). Skipped where there's no Docker or no
checkout of the cluster's manifests; CI has both.
"""

import re
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field

import pytest
from paho.mqtt.client import Client, MQTTv5
from paho.mqtt.enums import CallbackAPIVersion

from broker.clients.mqtt import MAX_PAYLOAD_BYTES, Publisher
from broker.providers import loop
from broker.services import device_status, provider_state, update_channels
from scripts import cluster_manifests
from tests import cluster

# Each user's, with what would end a line, a field or a word in a password file, a config or a shell.
PASSWORDS = {user: f' {user}:pa:ss "$HOME" #\\ é' for user in ("countdown-server", "devi", "providers")}
SECRET = {
    "MQTT_PASSWORD": PASSWORDS["countdown-server"],
    "MQTT_DEVI_PASSWORD": PASSWORDS["devi"],
    "MQTT_PROVIDERS_PASSWORD": PASSWORDS["providers"],
}
STATE = b'{"received_at": "2026-12-22T09:15:00Z"}'
# A tablet that always has a state: once a subscriber has this one, it has what it subscribed to before it.
MARKER = device_status.topic("ffffffffffff")


def _manifest():
    """Return the pod and the container the cluster runs Mosquitto in."""
    cluster.needs_checkout()
    pod = cluster_manifests.pod_of(
        cluster_manifests.find(cluster_manifests.read("countdown/mosquitto.yaml"), "Deployment", "mosquitto")
    )
    return pod, pod["containers"][0]


def _secrets():
    """Return the Secrets the cluster gives it. One it has for a user that no test here is gets any password."""
    keys = cluster_manifests.secret_keys(cluster_manifests.read("countdown/secrets.yaml"))["mosquitto"]
    # Telegraf's is generated in the cluster, under the one key its generator has.
    return {
        "mosquitto": dict.fromkeys(keys, "another's") | SECRET,
        "mosquitto-telegraf": {"password": "another's"},
    }


def _docker(*arguments):
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607


@dataclass
class Mosquitto:
    name: str
    # This host's port for each of the container's, the same ones for as long as the container is there.
    ports: dict[int, int]
    # Its two listeners: 1883 for the cluster (countdown-server), and the other for Devi, from outside it.
    inside: int
    outside: int
    is_ready: list[str]

    def docker(self, command: str, *arguments: str) -> str:
        done = _docker(command, *arguments, self.name)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def start(self) -> None:
        self.docker("start")
        self.wait()

    def wait(self) -> None:
        """Wait until its readiness probe passes, as the cluster does before it sends anyone there."""
        deadline = time.monotonic() + 30
        while _docker("exec", self.name, *self.is_ready).returncode != 0:
            assert time.monotonic() < deadline, _docker("logs", self.name)
            time.sleep(0.1)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def mosquitto(tmp_path_factory):
    """Start the cluster's Mosquitto, under a name of its own and on ports of this host's loopback."""
    pod, container = _manifest()
    cluster.needs_docker()
    options, command = cluster_manifests.docker_run(pod, container, _secrets(), tmp_path_factory.mktemp("mosquitto"))
    ports = {port["containerPort"]: _free_port() for port in container["ports"]}
    [outside] = ports.keys() - {1883}
    probe = container["readinessProbe"]["exec"]["command"]
    name = f"countdown-test-{secrets.token_hex(4)}"
    mosquitto = Mosquitto(name, ports, ports[1883], ports[outside], probe)
    publish = [f"--publish=127.0.0.1:{host}:{port}" for port, host in ports.items()]
    try:
        run = _docker("run", "--detach", "--name", name, *publish, *options, container["image"], *command)
        assert run.returncode == 0, run.stderr
        mosquitto.wait()
        publisher = Publisher(
            "127.0.0.1", mosquitto.inside, username="countdown-server", password=PASSWORDS["countdown-server"]
        )
        publisher.publish(MARKER, STATE)
        assert publisher.flush(10)
        yield mosquitto
    finally:
        # This one's own, by the name above.
        _docker("rm", "--force", "--volumes", name)


@pytest.mark.parametrize("folder", ["countdown", "prod/countdown"])
def test_both_environments_publish_the_tablets_states_to_it(folder):
    """Devi shows both's: the tablets on the stable channel report to production."""
    objects = cluster.built(folder)
    server = cluster_manifests.pod_of(cluster_manifests.find(objects, "Deployment", "countdown-server"))
    [container] = [container for container in server["containers"] if container["name"] == "countdown-server"]
    env = {variable["name"]: variable["value"] for variable in container["env"]}

    assert env["MQTT"] == "true"
    # At the port the broker goes to unless MQTT_PORT says another.
    service = cluster_manifests.find(objects, "Service", env["MQTT_HOST"])
    assert "MQTT_PORT" not in env
    assert 1883 in [port["port"] for port in service["spec"]["ports"]]


@pytest.mark.parametrize("folder", ["countdown", "prod/countdown"])
def test_both_environments_have_the_bikes_maps_provider_say_how_it_is(folder):
    objects = cluster.built(folder)
    [container] = cluster_manifests.pod_of(cluster_manifests.find(objects, "Deployment", "bikes-map-provider"))[
        "containers"
    ]
    env = {variable["name"]: variable for variable in container["env"]}

    service = cluster_manifests.find(objects, "Service", env["MQTT_HOST"]["value"])
    assert loop.MQTT_PORT in [port["port"] for port in service["spec"]["ports"]]
    assert env["MQTT_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "MQTT_PROVIDERS_PASSWORD"


@pytest.fixture
def broker(mosquitto):
    """Return the broker's publisher."""
    return Publisher("127.0.0.1", mosquitto.inside, username="countdown-server", password=PASSWORDS["countdown-server"])


@pytest.fixture
def topic():
    """Return the topic of a tablet no other test has."""
    return device_status.topic(secrets.token_hex(6))


@dataclass
class Subscriber:
    """A client that keeps what it's sent: each message's topic, payload, whether it was retained, and its expiry."""

    port: int
    username: str | None = "devi"
    password: str | None = PASSWORDS["devi"]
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


def _as(port: int, username: str) -> Subscriber:
    return Subscriber(port, username=username, password=PASSWORDS[username])


def _until(condition, timeout_s=10):
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.02)


def _retained(mosquitto, topic: str) -> list[bytes]:
    """Return what a new subscriber gets of the topic."""
    with Subscriber(mosquitto.outside, subscribe_to=topic) as devi:
        devi.client.subscribe(MARKER, qos=1)
        _until(lambda: devi.payloads(MARKER))
        return devi.payloads(topic)


def test_devi_gets_a_tablets_last_state_whenever_it_subscribes(mosquitto, broker, topic):
    broker.publish(topic, b"{}", expiry_s=device_status.EXPIRY_S)
    broker.publish(topic, STATE, expiry_s=device_status.EXPIRY_S)
    assert broker.flush(10)

    with Subscriber(mosquitto.outside) as devi:
        _until(lambda: devi.payloads(topic))

        [message] = [message for message in devi.messages if message.topic == topic]
        assert (message.payload, message.retain, message.qos) == (STATE, True, 1)
        assert 0 <= device_status.EXPIRY_S - message.properties.MessageExpiryInterval <= 60


def test_a_removal_reaches_devi_and_leaves_nothing_for_the_next(mosquitto, broker, topic):
    broker.publish(topic, STATE)
    assert broker.flush(10)
    with Subscriber(mosquitto.outside) as devi:
        _until(lambda: devi.payloads(topic))

        broker.publish(topic, b"")

        _until(lambda: devi.payloads(topic) == [STATE, b""])
    assert _retained(mosquitto, topic) == []


def test_what_was_published_while_mosquitto_was_down_arrives_once_it_is_up(mosquitto, broker, topic):
    removed = device_status.topic("0f9e8d7c6b5a")
    broker.publish(topic, b"{}")
    broker.publish(removed, b"{}")
    assert broker.flush(10)
    mosquitto.docker("stop")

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

    mosquitto.docker("kill")
    mosquitto.start()

    assert _retained(mosquitto, topic) == [STATE]
    assert _retained(mosquitto, removed) == []


def test_each_user_may_do_only_its_own_part(mosquitto, broker, topic):
    broker.publish(topic, STATE)
    assert broker.flush(10)

    with _as(mosquitto.inside, "countdown-server") as server, Subscriber(mosquitto.outside) as devi:
        _until(lambda: devi.payloads(topic))
        assert devi.publish(topic, b"mine") == "Not authorized"
        assert devi.publish(topic, b"") == "Not authorized"
        assert server.publish("v1/devices/a1b2c3d4e5f6/other", b"{}") == "Not authorized"
        assert server.publish("anything", b"{}") == "Not authorized"
        assert server.publish(topic, b"{}") == "Success"
        _until(lambda: devi.payloads(topic) == [STATE, b"{}"])
        # It may write the states, not read them back.
        assert server.messages == []
        # And devi, subscribed to everything, was sent only what it may read (the other tests' too, which come in any
        # order).
        assert {re.sub(r"[0-9a-f]{12}", "<id>", message.topic) for message in devi.messages} <= {
            "v1/devices/<id>/status",
            "v1/devices/<id>/update-channel",
            "v1/providers/tfl/state",
        }


def test_devi_reads_the_update_channels_and_cant_write_one(mosquitto, broker):
    topic = update_channels.topic(secrets.token_hex(6))
    broker.publish(topic, b'{"update_channel":"stable"}')
    assert broker.flush(10)

    with _as(mosquitto.outside, "devi") as devi:
        _until(lambda: devi.payloads(topic) == [b'{"update_channel":"stable"}'])
        assert devi.publish(topic, b'{"update_channel":"beta"}') == "Not authorized"


def test_the_providers_write_how_they_are_and_devi_reads_it(mosquitto):
    topic = provider_state.topic("tfl")
    providers = Publisher(
        "127.0.0.1", mosquitto.inside, username=loop.MQTT_USERNAME, password=PASSWORDS[loop.MQTT_USERNAME]
    )
    providers.publish(topic, b"{}", expiry_s=provider_state.EXPIRY_S)
    providers.publish(topic, STATE, expiry_s=provider_state.EXPIRY_S)
    assert providers.flush(10)

    # Both subscribe after it was published: devi is sent the last one, and the providers nothing.
    with _as(mosquitto.inside, "providers") as provider, _as(mosquitto.outside, "devi") as devi:
        _until(lambda: devi.payloads(topic))
        [message] = [message for message in devi.messages if message.topic == topic]
        assert (message.payload, message.retain, message.qos) == (STATE, True, 1)
        assert 0 <= provider_state.EXPIRY_S - message.properties.MessageExpiryInterval <= 60

        assert devi.publish(topic, b"mine") == "Not authorized"
        assert provider.publish(device_status.topic("a1b2c3d4e5f6"), STATE) == "Not authorized"
        assert provider.publish(update_channels.topic("a1b2c3d4e5f6"), b"{}") == "Not authorized"
        assert provider.publish(topic, b"{}") == "Success"
        _until(lambda: devi.payloads(topic) == [STATE, b"{}"])
        assert provider.messages == []


@pytest.mark.parametrize(
    ("username", "password"),
    [
        (None, None),
        ("devi", "wrong"),
        ("devi", None),
        ("countdown-server", PASSWORDS["countdown-server"].strip()),
        ("devi", PASSWORDS["countdown-server"]),
        ("providers", PASSWORDS["countdown-server"]),
        ("admin", PASSWORDS["devi"]),
    ],
)
def test_no_one_else_gets_in(mosquitto, username, password):
    for port in mosquitto.ports.values():
        with Subscriber(port, username=username, password=password) as other:
            assert str(other.reason) == "Not authorized"


def test_the_longest_message_the_broker_sends_is_under_mosquittos_limit():
    """max_packet_size counts the topic and the properties too, which are a few dozen bytes: 1 KiB is plenty."""
    _, container = _manifest()
    [limit] = re.findall(r"^max_packet_size (\d+)$", container["command"][-1], flags=re.MULTILINE)

    assert int(limit) >= MAX_PAYLOAD_BYTES + 1024


def test_the_longest_message_the_broker_sends_is_taken(mosquitto, broker, topic):
    broker.publish(topic, b"x" * MAX_PAYLOAD_BYTES, expiry_s=device_status.EXPIRY_S)

    assert broker.flush(10)
    assert [len(payload) for payload in _retained(mosquitto, topic)] == [MAX_PAYLOAD_BYTES]


def test_the_passwords_are_in_no_process_list(mosquitto):
    listed = mosquitto.docker("top")

    assert "mosquitto.conf" in listed
    assert "pa:ss" not in listed
