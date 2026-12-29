from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from broker.db import db
from broker.models import Device


def _poll(client, device_id, secret, path="/api/frame"):
    return client.post(path.format(device_id), headers={"Authorization": f"Bearer {secret}"})


def _last_seen(app, device_id):
    with app.app_context():
        return db.session.get_one(Device, device_id).last_seen_at


def test_health_is_open_and_says_nothing_about_the_data(client, register_device):
    register_device()  # something to leak, if it did

    response = client.get("/api/status/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_health_fails_when_the_database_is_not_migrated(client, app):
    app.config["PROPAGATE_EXCEPTIONS"] = False  # as in production, where an error is a 500, not a raise
    with app.app_context(), db.engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE devices RENAME TO devices_gone")

    assert client.get("/api/status/health").status_code == 500


def test_the_health_checks_answer_is_in_the_route_docs(client):
    paths = client.get("/apidoc/openapi.json").get_json()["paths"]

    assert "200" in paths["/api/status/health"]["get"]["responses"]


def test_last_seen_at_is_unset_until_the_device_authenticates(app, client, register_device):
    device_id, _ = register_device()
    assert _last_seen(app, device_id) is None

    client.post("/api/frame", headers={"Authorization": "Bearer wrong-secret"})

    assert _last_seen(app, device_id) is None


@pytest.mark.parametrize("path", ["/api/frame"])
def test_any_authenticated_device_request_sets_last_seen_at(app, client, register_device, path):
    device_id, secret = register_device()
    before = datetime.now(UTC)

    _poll(client, device_id, secret, path)

    assert before <= _last_seen(app, device_id) <= datetime.now(UTC)


def test_last_seen_at_is_updated_at_most_once_a_minute(app, client, register_device):
    device_id, secret = register_device()
    _poll(client, device_id, secret)
    first = _last_seen(app, device_id)

    with patch("broker.auth.datetime") as mocked:
        mocked.now.return_value = first + timedelta(seconds=59)
        _poll(client, device_id, secret)
        assert _last_seen(app, device_id) == first

        mocked.now.return_value = first + timedelta(minutes=1)
        _poll(client, device_id, secret)
        assert _last_seen(app, device_id) == first + timedelta(minutes=1)
