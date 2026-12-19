"""A touchscreen kiosk's health report: a ping, and a failed nightly update's logs.

The kiosk's web app sends it (POST /api/devices/health, the store contract's reportHealth, a KioskHealthReport) every
15 minutes or so. The broker stamps the device's id on it and forwards it (services/telemetry.py), so nothing is
stored here:

- to VictoriaMetrics, one `kiosk,device_id=<id> up=1i` line a report (vmui's `kiosk_up`), so the last sample is
  when the kiosk was last seen;
- to VictoriaLogs, only when the report carries a failed update: a line saying so, then each of the update's journal
  lines at its own level and time, all as `service=countdown-kiosk`, `host=<device id>`, with the failed `version`
  and the `update_result`.

An e-paper screen reports with its poll instead (routes/frames.py): here it's a 409.
"""

from datetime import UTC, datetime
from typing import Any

from countdown_api.models import KioskHealthReport, KioskUpdateFailure
from flask import Blueprint, jsonify
from flask import Response as FlaskResponse

from broker.api_docs import ErrorBody, Response, parsed_json, spec
from broker.auth import require_device_auth
from broker.db import db
from broker.models import Device
from broker.services import telemetry

bp = Blueprint("kiosk_health", __name__, url_prefix="/api/devices")

KIOSK_MEASUREMENT = "kiosk"
KIOSK_LOG_SERVICE = "countdown-kiosk"


# The view's return type is spelled out, not ResponseReturnValue: spec.validate resolves its annotations at run time.
@bp.post("/health")
@require_device_auth
@spec.validate(json=KioskHealthReport, resp=Response(HTTP_204=None, HTTP_403=ErrorBody, HTTP_409=ErrorBody))
def report_health(device_id: str) -> tuple[FlaskResponse | str, int]:
    """Take a touchscreen kiosk's health report: record the ping, and forward a failed update's logs.

    204 once taken, whether or not it could be forwarded: forwarding happens after the answer, best-effort. An
    e-paper screen reports with its poll (POST /api/frame), so is a 409, and a touchscreen no one has paired a 403.
    """
    device = db.session.get_one(Device, device_id)
    if device.type != "touchscreen":
        return jsonify(error="an e-paper screen reports with its poll, POST /api/frame"), 409
    if device.paired_at is None:
        return jsonify(error="the device isn't paired yet"), 403
    report = parsed_json(KioskHealthReport)
    # A device id is hex, so needs no escaping as a tag.
    telemetry.forward_metrics(f"{KIOSK_MEASUREMENT},device_id={device_id} up=1i")
    if report.update_failure is not None:
        telemetry.forward_logs(failure_records(report.update_failure, device_id))
    return "", 204


def failure_records(failure: KioskUpdateFailure, device_id: str) -> list[dict[str, Any]]:
    """Return a failed update as VictoriaLogs records: a line saying so, then each of its logs at its own time."""
    fields = {"version": failure.version, "update_result": failure.result}
    # VictoriaLogs has no null: a field with no value is left out.
    fields = {key: value for key, value in fields.items() if value is not None}
    update = f"nightly update to {failure.version}" if failure.version else "nightly update"
    summary = f"{update} {failure.result.replace('_', ' ')}"
    records = [
        telemetry.log_record(
            {"_msg": summary, "level": "info", **fields},
            service=KIOSK_LOG_SERVICE,
            device_id=device_id,
            at=_aware(failure.at),
        )
    ]
    for line in failure.logs:
        entry: dict[str, Any] = {"_msg": line.msg, "level": line.level, **fields}
        if line.unit:
            entry["unit"] = line.unit
        records.append(telemetry.log_record(entry, service=KIOSK_LOG_SERVICE, device_id=device_id, at=_aware(line.at)))
    return records


def _aware(at: datetime) -> datetime:
    """Return `at` with a time zone: one sent without is taken as UTC."""
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
