"""The developer provider's internal API (countdown's, countdown_providers/developer): /internal/providers/developer.

Each route takes require_internal_auth (broker/internal_auth.py), as the developer provider's.
"""

from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from flask import Blueprint, current_app, jsonify
from sqlalchemy import select

from broker.db import db
from broker.internal_auth import require_internal_auth
from broker.models import Device, DeviceConfig, GitHubToken

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("developer", __name__, url_prefix="/developer")


@bp.get("/targets")
@require_internal_auth("developer")
def targets() -> ResponseReturnValue:
    """Return the devices with the developer panel on, each with its owner's GitHub token (decrypted), by device id.

    `{"targets": [{"device_id": ..., "github_token": ... | null}]}`. One whose owner gave no token has null: the
    provider still fetches its plans, which don't need one. One whose token won't decrypt (CREDENTIAL_ENCRYPTION_KEY
    changed) is logged, by device, and left out, so its panel isn't shown as if the owner had never given one.
    """
    rows = db.session.execute(
        select(DeviceConfig.device_id, GitHubToken)
        .join(Device, Device.device_id == DeviceConfig.device_id)
        .outerjoin(GitHubToken, GitHubToken.user_id == Device.owner)
        .where(DeviceConfig.developer_enabled)
        .order_by(DeviceConfig.device_id)
    ).all()
    found = []
    for device_id, token in rows:
        try:
            github_token = token.token if token else None
        except InvalidToken:
            current_app.logger.warning("Developer: can't decrypt the GitHub token of device %s's owner", device_id)
            continue
        found.append({"device_id": device_id, "github_token": github_token})
    return jsonify(targets=found)
