"""The developer provider's internal API (broker/routes/internal/developer.py): which devices to poll, with tokens."""

from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from broker.db import db
from broker.models import DeviceConfig, GitHubToken
from tests.conftest import account_of

TOKEN = "internal-token"
PATH = "/internal/providers/developer/targets"
AUTHORIZED = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    return app.test_client()


@pytest.fixture
def device(app, register_device):
    def _make(secret, *, enabled=True, token=None, encrypted=None):
        device_id, _ = register_device(secret)
        with app.app_context():
            db.session.get_one(DeviceConfig, device_id).developer_enabled = enabled
            if token is not None:
                row = GitHubToken(user_id=account_of(device_id))
                row.token = token
                db.session.add(row)
            if encrypted is not None:
                db.session.add(GitHubToken(user_id=account_of(device_id), token_encrypted=encrypted))
            db.session.commit()
        return device_id

    return _make


def test_lists_the_devices_with_the_panel_on_and_their_owners_tokens(internal, device):
    with_token = device("a-very-long-device-secret-1", token="github_pat_abc")
    without = device("a-very-long-device-secret-2")
    device("a-very-long-device-secret-3", enabled=False, token="github_pat_off")

    response = internal.get(PATH, headers=AUTHORIZED)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    expected = {with_token: "github_pat_abc", without: None}
    assert response.get_json() == {
        "targets": [{"device_id": device_id, "github_token": expected[device_id]} for device_id in sorted(expected)]
    }


def test_none_wanted_is_an_empty_list(internal):
    assert internal.get(PATH, headers=AUTHORIZED).get_json() == {"targets": []}


def test_a_token_that_wont_decrypt_is_logged_without_it_and_its_device_left_out(app, internal, device):
    """As the provider had it, a token that won't decrypt (CREDENTIAL_ENCRYPTION_KEY changed) has its device not polled.

    Not polled without the token either: that would show the owner's panel as if they'd never given one.
    """
    other_key = Fernet(Fernet.generate_key())
    broken = device("a-very-long-device-secret-1", encrypted=other_key.encrypt(b"github_pat_secret").decode())
    fine = device("a-very-long-device-secret-2", token="github_pat_fine")

    with patch.object(app, "logger") as logger:
        response = internal.get(PATH, headers=AUTHORIZED)

    assert response.status_code == 200
    assert response.get_json() == {"targets": [{"device_id": fine, "github_token": "github_pat_fine"}]}
    assert logger.warning.call_count == 1
    assert broken in logger.warning.call_args.args
    logged = repr(logger.mock_calls)
    assert "github_pat" not in logged
    assert "gAAAA" not in logged  # nor the encrypted token


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", TOKEN])
def test_a_missing_or_wrong_token_is_401(internal, device, authorization):
    device("a-very-long-device-secret-1", token="github_pat_abc")
    headers = {} if authorization is None else {"Authorization": authorization}

    response = internal.get(PATH, headers=headers)

    assert response.status_code == 401
    assert b"github_pat" not in response.data
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("token", ["", None])
def test_with_no_internal_token_set_it_is_503(app, internal, device, token):
    device("a-very-long-device-secret-1", token="github_pat_abc")
    app.config["INTERNAL_API_TOKEN"] = token

    response = internal.get(PATH, headers=AUTHORIZED)

    assert response.status_code == 503
    assert b"github_pat" not in response.data
