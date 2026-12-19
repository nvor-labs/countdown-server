"""Test pocket_id.groups_of: a user's Pocket ID groups, read from its admin API, cached, and kept when it fails."""

from unittest.mock import Mock, patch

import pytest
import requests

from broker.clients import pocket_id

USER_ID = "8c0b1f4e-6d1a-4a8e-9b3f-2f1c2d3e4f5a"
API_KEY = "pocket-id-api-key-secret"


def _user(*groups: str) -> Mock:
    """Pocket ID's answer to GET /api/admin/users/:id (dto.UserDto), in the groups named."""
    body = {
        "id": USER_ID,
        "username": "someone@example.com",
        "userGroups": [
            {"id": f"id-{name}", "name": name, "friendlyName": name.title(), "userCount": 1} for name in groups
        ],
    }
    return Mock(status_code=200, json=Mock(return_value=body))


@pytest.fixture
def configured(app):
    app.config.update(POCKET_ID_URL="https://id.example.com", POCKET_ID_API_KEY=API_KEY)
    with app.app_context():
        yield


@pytest.fixture
def clock(monkeypatch):
    """Return the clock groups_of reads, which a test moves on."""
    now = [1000.0]
    monkeypatch.setattr(pocket_id.time, "monotonic", lambda: now[0])
    return now


def test_the_groups_are_the_names_pocket_id_gives(configured):
    with patch("broker.clients.pocket_id.requests.get", return_value=_user("countdown", "podcasts")) as get:
        assert pocket_id.groups_of(USER_ID) == {"countdown", "podcasts"}

    assert get.call_args.args == (f"https://id.example.com/api/admin/users/{USER_ID}",)
    assert get.call_args.kwargs["headers"]["X-API-Key"] == API_KEY


def test_a_user_in_no_groups_has_none(configured):
    with patch("broker.clients.pocket_id.requests.get", return_value=_user()):
        assert pocket_id.groups_of(USER_ID) == frozenset()


def test_a_user_pocket_id_doesnt_have_is_in_no_groups(configured):
    with patch("broker.clients.pocket_id.requests.get", return_value=Mock(status_code=404)):
        assert pocket_id.groups_of(USER_ID) == frozenset()


@pytest.mark.parametrize("user_id", ["../user-groups", f"{USER_ID}/x", f"{USER_ID}?a=b", "", "user-1"])
def test_an_id_that_isnt_pocket_ids_is_in_no_groups_and_asks_no_one(configured, user_id):
    with patch("broker.clients.pocket_id.requests.get", return_value=_user("podcasts")) as get:
        assert pocket_id.groups_of(user_id) == frozenset()

    get.assert_not_called()


def test_the_answer_is_kept_for_ten_minutes(configured, clock):
    with patch("broker.clients.pocket_id.requests.get", return_value=_user("podcasts")) as get:
        pocket_id.groups_of(USER_ID)
        clock[0] += pocket_id.GROUPS_TTL_S - 1
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert get.call_count == 1

        get.return_value = _user()
        clock[0] += 1
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 2


def test_only_the_most_recently_asked_users_are_remembered(configured, monkeypatch):
    monkeypatch.setattr(pocket_id, "MAX_KNOWN_GROUPS", 2)
    first, second, third = (f"{n}e9a3c1d-2b4f-4c6e-8a1b-3d5f7a9c1e2b" for n in range(3))
    with patch("broker.clients.pocket_id.requests.get", return_value=_user("podcasts")) as get:
        for user_id in (first, second, first, third):
            pocket_id.groups_of(user_id)
        assert get.call_count == 3

        pocket_id.groups_of(first)
        assert get.call_count == 3
        pocket_id.groups_of(second)
        assert get.call_count == 4


def test_each_user_is_asked_for_on_their_own(configured):
    with patch("broker.clients.pocket_id.requests.get", side_effect=[_user("podcasts"), _user()]) as get:
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert pocket_id.groups_of("0e9a3c1d-2b4f-4c6e-8a1b-3d5f7a9c1e2b") == frozenset()

    assert get.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        {"side_effect": requests.ConnectionError(f"https://id.example.com?key={API_KEY}")},
        {"return_value": Mock(status_code=500)},
        {"return_value": Mock(status_code=200, json=Mock(side_effect=ValueError))},
        {"return_value": Mock(status_code=200, json=Mock(return_value={"id": USER_ID}))},
    ],
)
def test_a_failure_keeps_the_last_answer_and_asks_again_a_minute_on(configured, clock, caplog, failure):
    with patch("broker.clients.pocket_id.requests.get", return_value=_user("podcasts")) as get:
        pocket_id.groups_of(USER_ID)
        clock[0] += pocket_id.GROUPS_TTL_S
        get.configure_mock(**failure)

        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}
        assert get.call_count == 2

        clock[0] += pocket_id.GROUPS_RETRY_S
        get.side_effect, get.return_value = None, _user()
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 3

    assert "keeping the last known" in caplog.text
    assert API_KEY not in caplog.text


def test_a_failure_with_no_answer_yet_is_no_groups_until_pocket_id_answers(configured, clock):
    with patch("broker.clients.pocket_id.requests.get", side_effect=requests.Timeout) as get:
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert pocket_id.groups_of(USER_ID) == frozenset()
        assert get.call_count == 1

        clock[0] += pocket_id.GROUPS_RETRY_S
        get.side_effect, get.return_value = None, _user("podcasts")
        assert pocket_id.groups_of(USER_ID) == {"podcasts"}


def test_unconfigured_is_no_groups_and_asks_no_one(app):
    with app.app_context(), patch("broker.clients.pocket_id.requests.get") as get:
        assert pocket_id.groups_of(USER_ID) == frozenset()

    get.assert_not_called()
