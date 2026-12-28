"""The broker's connection to Mosquitto, which keeps the last message of each topic for whoever subscribes.

It also hears what is published on topics it's asked to listen to (`listen`): what Devi asks for
(services/update_channels.py).

One connection for the life of the process, made at the first message and made again by itself whenever it is lost. The
caller never waits for it and never hears of it: `publish` only notes the message, and a thread of the publisher's own
sends it. The messages are states, each of which replaces the one before it on its topic, so only the last of each topic
is kept while it waits, and there are never more than there are topics.

One message is sent at a time, the next once Mosquitto has said it has the last (QoS 1). The client library (paho) would
queue them itself, but could then send a new message ahead of one it sends again after a reconnect: a tablet's removal,
say, before the state it removes. And its queue, once full, would drop the newest message rather than the oldest.
"""

import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from paho.mqtt.client import Client, MQTTv5, topic_matches_sub
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

if TYPE_CHECKING:
    from collections.abc import Callable

    from paho.mqtt.client import MQTTMessage
    from paho.mqtt.reasoncodes import ReasonCode

logger = logging.getLogger(__name__)

# The longest message sent, well under Mosquitto's max_packet_size (nvor-labs/cluster, countdown/mosquitto.yaml): it
# cuts off a client that sends more than that, and the message would be sent again on every new connection, with the
# rest waiting behind it.
MAX_PAYLOAD_BYTES = 16 * 1024
# How many topics may have a message waiting.
MAX_WAITING = 1000
# How long to wait before connecting again, doubled from the first to the second at each failure.
RECONNECT_MIN_S, RECONNECT_MAX_S = 1, 60


@dataclass(frozen=True)
class Message:
    """A message for a topic: retained, and lapsing after `expiry_s` seconds (None: never)."""

    topic: str
    payload: bytes
    expiry_s: int | None


class Publisher:
    """Publishes retained messages to one Mosquitto, in the background, and listens to others' there."""

    def __init__(self, host: str, port: int, *, username: str, password: str) -> None:
        """Keep where Mosquitto is and who to be there; the first message connects."""
        self.waiting: dict[str, Message] = {}
        self.sending: Message | None = None
        self._address = (host, port)
        # Held for waiting and sending, and told of each change to them.
        self._changed = threading.Condition()
        self._acknowledged = threading.Event()
        self._started = False
        self._is_down = False
        # What to do with a message, by the topics (with wildcards) it's asked for on.
        self._listeners: dict[str, Callable[[str, bytes], None]] = {}
        # No client id: Mosquitto makes one up. The admin commands (cli.py) connect beside the broker as the same user,
        # and of two clients with one id each would cut the other off.
        self._client = Client(CallbackAPIVersion.VERSION2, protocol=MQTTv5)
        self._client.username_pw_set(username, password)
        self._client.reconnect_delay_set(RECONNECT_MIN_S, RECONNECT_MAX_S)
        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_disconnect = self._on_disconnect
        self._client.on_publish = self._on_publish
        self._client.on_message = self._on_message

    def publish(self, topic: str, payload: bytes, *, expiry_s: int | None = None) -> None:
        """Make `payload` the topic's retained message, once Mosquitto can be reached; an empty one leaves it none.

        It takes the place of one still waiting for the topic. Never waits and never raises: a message that can't be
        kept is logged and dropped.
        """
        if len(payload) > MAX_PAYLOAD_BYTES:
            logger.warning("Dropped a message for Mosquitto: it's too long (%d bytes)", len(payload))
            return
        with self._changed:
            if topic not in self.waiting and len(self.waiting) >= MAX_WAITING:
                logger.warning("Dropped a message for Mosquitto: %d are waiting for Mosquitto", MAX_WAITING)
                return
            self.waiting[topic] = Message(topic, payload, expiry_s)
            if not self._started:
                self._start()
            self._changed.notify_all()

    def listen(self, topics: str, heard: Callable[[str, bytes], None]) -> None:
        """Call `heard` with the topic and the payload of each message on `topics`, for as long as the process lives.

        Never waits, and connects by itself. `heard` runs on the client's own thread, one message at a time; what it
        raises is logged. One published while there is no connection is lost, unless it's retained.
        """
        with self._changed:
            self._listeners[topics] = heard
            if self._started:
                # Without a connection yet, _on_connect does it.
                self._client.subscribe(topics, qos=1)
            else:
                self._start()

    def flush(self, timeout_s: float) -> bool:
        """Wait until Mosquitto has every message, for up to `timeout_s`; return whether it has."""
        with self._changed:
            return self._changed.wait_for(lambda: not self.waiting and self.sending is None, timeout_s)

    def _start(self) -> None:
        # Here, not in __init__: a process that publishes nothing connects to nothing, and gunicorn's worker, which is
        # forked with the app or before it, starts threads of its own.
        self._started = True
        self._client.connect_async(*self._address)
        self._client.loop_start()
        threading.Thread(target=self._send_forever, name="mqtt-publisher", daemon=True).start()

    def _send_forever(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self.waiting)
                message = self.sending = self.waiting.pop(next(iter(self.waiting)))
            properties = Properties(PacketTypes.PUBLISH)
            if message.expiry_s is not None:
                properties.MessageExpiryInterval = message.expiry_s
            self._acknowledged.clear()
            # Without a connection the client keeps it, and sends it, again if need be, once there is one.
            self._client.publish(message.topic, message.payload, qos=1, retain=True, properties=properties)
            self._acknowledged.wait()
            with self._changed:
                self.sending = None
                self._changed.notify_all()

    # The client's own thread calls these.

    def _on_publish(
        self, _client: Client, _userdata: object, _mid: int, reason: ReasonCode, _properties: object
    ) -> None:
        if reason.is_failure:
            logger.warning("Mosquitto refused a message (%s)", reason)
        self._acknowledged.set()

    def _on_connect(
        self, _client: Client, _userdata: object, _flags: object, reason: ReasonCode, _properties: object
    ) -> None:
        if reason.is_failure:
            self._say_down(str(reason))
            return
        # On every connection, as Mosquitto forgets who listened on the last one.
        for topics in list(self._listeners):
            self._client.subscribe(topics, qos=1)
        if self._is_down:
            self._is_down = False
            logger.info("Connected to Mosquitto again")

    def _on_message(self, _client: Client, _userdata: object, message: MQTTMessage) -> None:
        for topics, heard in list(self._listeners.items()):
            if topic_matches_sub(topics, message.topic):
                try:
                    heard(message.topic, bytes(message.payload))
                except Exception:
                    # It would end the client's thread, and with it everything sent and heard here.
                    logger.exception("Couldn't handle a message on %s", message.topic)

    def _on_connect_fail(self, _client: Client, _userdata: object) -> None:
        self._say_down("can't connect")

    def _on_disconnect(
        self, _client: Client, _userdata: object, _flags: object, reason: ReasonCode, _properties: object
    ) -> None:
        self._say_down(str(reason))

    def _say_down(self, why: str) -> None:
        # Once, not at each try.
        if not self._is_down:
            self._is_down = True
            logger.warning("No connection to Mosquitto (%s); the tablets' states wait for it", why)
