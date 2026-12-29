"""The broker's health check, which the cluster's readiness probe asks."""

from typing import TYPE_CHECKING, Literal

from flask import Blueprint, jsonify
from pydantic import BaseModel
from sqlalchemy import func, select

from broker.api_docs import Response, spec
from broker.db import db
from broker.models import Device

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("status", __name__, url_prefix="/api/status")


class Health(BaseModel):
    """The broker is up."""

    status: Literal["ok"]


@bp.get("/health")
@spec.validate(resp=Response(HTTP_200=Health))
def health() -> ResponseReturnValue:
    """Say the broker is up and its database is migrated and readable: the container's healthcheck.

    Open to anyone (it is under /api/status, which Caddy doesn't put behind the login), so it says nothing about the
    data. A missing table (the migration didn't come through) or an unreadable file makes it a 500.
    """
    db.session.scalar(select(func.count()).select_from(Device))
    return jsonify({"status": "ok"})
