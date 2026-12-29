"""Each tablet's latest state over MQTT, which Devi shows live.

Devi (nvor-labs/devi) is another app, which subscribes to these topics on Mosquitto (nvor-labs/cluster,
countdown/mosquitto.yaml) as a user of its own, `devi`. That user may read them and nothing else. So the layout below
is between this server and Devi. It is not in the store contract (countdown-api), which is what this server shares with
countdown; countdown has no part in it. Change it here and in Devi together.

Topic `v1/devices/<device id>/status`, for each paired touchscreen that has reported its health
(routes/kiosk_health.py), by its device id, 12 hex digits. MQTT 5, QoS 1, retained, so that a new subscriber gets each
tablet's last at once. The payload is a JSON object, always with all eight keys (DeviceStatus):

    received_at  when the broker took the report, by its own clock: ISO 8601, UTC
    name         what its owner calls it (devices.device_name); null if they haven't said, or it's blank
    version      the version it runs
    status       what it is doing: the report's KioskStatus object as it is, or null if it sent none
    vitals       its Raspberry Pi: the report's KioskVitals object as it is, or null if it sent none
    tailscale_name      its full name on the tailnet, where Devi reaches it, or null if it sent none
    registry_device_id  its id on the production server, which keeps its update channel, or null if it sent none
    shows_tfl    whether any of the stops it shows is TfL's, but never which; null if it has no settings

Each report replaces its tablet's message. An empty message means the tablet was removed: it was unpaired, got another
owner or was forgotten (forget, which device_keys.forget calls). Each message lapses after 30 days (EXPIRY_S), which is
the backstop for a removal that never reached Mosquitto.

Publishing is best effort (clients/mqtt.py): a Mosquitto that is down or slow never delays or fails a report or an
unpairing. It's off, and all of this does nothing, where the setting MQTT is.

What a tablet said was wrong in its last report is kept here too, in memory, for its log to say when that changes
(problem_change).
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from countdown_api.models import KioskStatus, KioskVitals  # noqa: TC002 -- pydantic reads the model's annotations
from flask import current_app
from pydantic import AwareDatetime, BaseModel

if TYPE_CHECKING:
    from datetime import datetime

    from countdown_api.models import KioskHealthReport

    from broker.clients.mqtt import Publisher

EXPIRY_S = 30 * 24 * 60 * 60
# How long a command waits for Mosquitto as it ends (flush).
FLUSH_S = 5


class DeviceStatus(BaseModel):
    """A tablet's latest state, as its topic has it."""

    received_at: AwareDatetime
    name: str | None
    version: str
    status: KioskStatus | None
    vitals: KioskVitals | None
    tailscale_name: str | None
    registry_device_id: str | None
    shows_tfl: bool | None


@dataclass(frozen=True)
class ProblemChange:
    """What a tablet said was wrong (KioskStatus.problem) in the report before, and what it says now; None: nothing."""

    before: str | None
    now: str | None


def topic(device_id: str) -> str:
    """Return the topic a tablet's state is on."""
    return f"v1/devices/{device_id}/status"


def of(report: KioskHealthReport, *, name: str | None, received_at: datetime, shows_tfl: bool | None) -> DeviceStatus:
    """Return the state a health report gives of the tablet called `name`; `shows_tfl` is from its settings."""
    return DeviceStatus(
        received_at=received_at,
        name=name if name and name.strip() else None,
        version=report.version,
        status=report.status,
        vitals=report.vitals,
        tailscale_name=report.tailscale_name,
        registry_device_id=report.registry_device_id,
        shows_tfl=shows_tfl,
    )


def publish(device_id: str, state: DeviceStatus) -> None:
    """Make `state` the tablet's latest. Needs an app context; never waits for Mosquitto."""
    if (publisher := _publisher()) is not None:
        publisher.publish(topic(device_id), state.model_dump_json().encode(), expiry_s=EXPIRY_S)


def forget(device_id: str) -> None:
    """Remove a device's state (one that has none too), and forget its problem. Needs an app context, as publish."""
    _problems().pop(device_id, None)
    if (publisher := _publisher()) is not None:
        publisher.publish(topic(device_id), b"")


def flush() -> bool:
    """Wait a few seconds for Mosquitto to have all that was published; return whether it has.

    For a command (cli.py), whose process would take what is still waiting with it as it ends.
    """
    publisher = _publisher()
    return publisher is None or publisher.flush(FLUSH_S)


def problem_change(device_id: str, status: KioskStatus | None) -> ProblemChange | None:
    """Return how a tablet's problem differs from the one in its last report; None if it doesn't.

    A report with no status says nothing of one. The last ones are in this process's memory, so the first report after a
    restart with a problem tells it again, and one with none tells nothing.
    """
    if status is None:
        return None
    problems = _problems()
    change = ProblemChange(before=problems.get(device_id), now=status.problem)
    if status.problem is None:
        problems.pop(device_id, None)
    else:
        problems[device_id] = status.problem
    return change if change.before != change.now else None


def _publisher() -> Publisher | None:
    return current_app.extensions["mqtt"]


def _problems() -> dict[str, str]:
    return current_app.extensions["kiosk_problems"]
