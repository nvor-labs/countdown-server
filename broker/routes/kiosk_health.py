"""A touchscreen kiosk's health report: a ping, how it is now, what it logged, and a failed nightly update's logs.

The kiosk's web app sends it (POST /api/devices/health, the store contract's reportHealth, a KioskHealthReport) every
15 minutes or so. A kiosk on a version from before `status`, `vitals` and `errors` sends none of the three. The broker
stamps the device's id on it, publishes it as the kiosk's latest state, for Devi (services/device_status.py), and
forwards the rest (services/telemetry.py):

- to VictoriaMetrics, one line a report, `kiosk,device_id=<id>,version=<version> up=1i,...`: `up` always (vmui's
  `kiosk_up`), so the last sample is when the kiosk was last seen, then each of the vitals it could read and, with a
  status, what it says as 0s and 1s (status_fields);
- to VictoriaLogs, as `service=countdown-kiosk`, `host=<device id>`: each of `errors` at its own level and time; a line
  when the status's `problem` isn't the last report's, one that cleared included; and with a failed update, a line
  saying so, then each of the update's journal lines at its own level and time, all with the failed `version` and the
  `update_result`.

It also keeps which Pi the kiosk is and its node on the tailnet, for when it is set up again (services/replacement.py).

An e-paper screen reports with its poll instead (routes/frames.py): here it's a 409.
"""

from datetime import UTC, datetime
from typing import Any

from countdown_api.models import KioskHealthReport, KioskLogLine, KioskStatus, KioskUpdateFailure
from flask import Blueprint, jsonify
from flask import Response as FlaskResponse

from broker.api_docs import ErrorBody, Response, parsed_json, spec
from broker.auth import require_device_auth
from broker.db import db
from broker.models import Device, DeviceConfig
from broker.services import device_status, replacement, stops, telemetry

bp = Blueprint("kiosk_health", __name__, url_prefix="/api/devices")

KIOSK_MEASUREMENT = "kiosk"
KIOSK_LOG_SERVICE = "countdown-kiosk"


# The view's return type is spelled out, not ResponseReturnValue: spec.validate resolves its annotations at run time.
@bp.post("/health")
@require_device_auth
@spec.validate(json=KioskHealthReport, resp=Response(HTTP_204=None, HTTP_403=ErrorBody, HTTP_409=ErrorBody))
def report_health(device_id: str) -> tuple[FlaskResponse | str, int]:
    """Take a touchscreen kiosk's health report: publish its latest state, and forward its numbers and logs.

    204 once taken, whether or not it could be published or forwarded: both are best-effort. An e-paper screen reports
    with its poll (POST /api/frame), so is a 409, and a touchscreen no one has paired a 403.
    """
    device = db.session.get_one(Device, device_id)
    if device.type != "touchscreen":
        return jsonify(error="an e-paper screen reports with its poll, POST /api/frame"), 409
    if device.paired_at is None:
        return jsonify(error="the device isn't paired yet"), 403
    report = parsed_json(KioskHealthReport)
    received_at = datetime.now(UTC)
    state = device_status.of(
        report, name=device.device_name, received_at=received_at, shows_tfl=shows_tfl(device.config)
    )
    device_status.publish(device_id, state)
    telemetry.forward_metrics(
        telemetry.metric_line(
            KIOSK_MEASUREMENT,
            tags={telemetry.DEVICE_ID_TAG: device_id, "version": report.version},
            fields={
                "up": 1,
                **(report.vitals.model_dump(exclude_none=True) if report.vitals is not None else {}),
                **(status_fields(report.status) if report.status is not None else {}),
            },
        )
    )
    records = [line_record(line, device_id) for line in report.errors or []]
    if (problem := device_status.problem_change(device_id, report.status)) is not None:
        records.append(problem_record(problem, device_id, received_at))
    if report.update_failure is not None:
        records += failure_records(report.update_failure, device_id)
    # One request, or none.
    telemetry.forward_logs(records)
    replacement.saw_pi(device, report.serial, report.tailscale_node_id)
    return "", 204


def shows_tfl(config: DeviceConfig | None) -> bool | None:
    """Return whether a kiosk shows any of TfL's stops; None for one with no settings."""
    return None if config is None else any(stops.source_of(stop_id) == "tfl" for stop_id in config.tfl_stop_ids)


def status_fields(status: KioskStatus) -> dict[str, bool]:
    """Return what a kiosk's status says that a metric can: each a 0 or a 1."""
    return {
        "player_ready": status.player_ready,
        "player_active": status.player_active,
        "spotify_signed_in": status.spotify_signed_in,
        "screen_awake": status.screen == "awake",
        "tailscale_joined": status.tailscale == "joined",
        "has_problem": status.problem is not None,
    }


def line_record(line: KioskLogLine, device_id: str, **fields: str) -> dict[str, Any]:
    """Return a line of the kiosk's journal as a VictoriaLogs record, with `fields` beside its own."""
    entry: dict[str, Any] = {"_msg": line.msg, "level": line.level, **fields}
    if line.unit:
        entry["unit"] = line.unit
    return telemetry.log_record(entry, service=KIOSK_LOG_SERVICE, device_id=device_id, at=_aware(line.at))


def problem_record(change: device_status.ProblemChange, device_id: str, at: datetime) -> dict[str, Any]:
    """Return a kiosk's new problem, or the last one having cleared, as a VictoriaLogs record."""
    if change.now is None:
        entry = {"_msg": f"problem cleared: {change.before}", "level": "info"}
    else:
        entry = {"_msg": f"problem: {change.now}", "level": "warn"}
    return telemetry.log_record(entry, service=KIOSK_LOG_SERVICE, device_id=device_id, at=at)


def failure_records(failure: KioskUpdateFailure, device_id: str) -> list[dict[str, Any]]:
    """Return a failed update as VictoriaLogs records: a line saying so, then each of its logs at its own time."""
    fields = {"version": failure.version, "update_result": failure.result}
    # VictoriaLogs has no null: a field with no value is left out.
    fields = {key: value for key, value in fields.items() if value is not None}
    update = f"nightly update to {failure.version}" if failure.version else "nightly update"
    summary = f"{update} {failure.result.replace('_', ' ')}"
    said = telemetry.log_record(
        {"_msg": summary, "level": "info", **fields},
        service=KIOSK_LOG_SERVICE,
        device_id=device_id,
        at=_aware(failure.at),
    )
    return [said, *(line_record(line, device_id, **fields) for line in failure.logs)]


def _aware(at: datetime) -> datetime:
    """Return `at` with a time zone: one sent without is taken as UTC."""
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
