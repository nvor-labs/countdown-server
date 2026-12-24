"""The Binable client: its /api/fetch stood in for. The addresses are public landmarks', the answers hand-written."""

import logging
from unittest.mock import Mock, patch

import pytest
import requests

from broker import config
from broker.clients.binable import BinableUnavailableError, has_collection_days

# The Shard, in the London Borough of Southwark, and the Empire State Building.
SHARD = {
    "street": "London Bridge Street",
    "house_number": "32",
    "postcode": "SE1 9SG",
    "city": "London",
    "country": "GB",
}
EMPIRE_STATE = {"street": "5 AVE", "house_number": "350", "postcode": "10118", "city": "New York", "country": "US"}
REFUSE = {"dates": ["2026-12-28", "2027-01-04"], "next": "2026-12-28", "nextDays": "4", "last": None}
NO_DAYS = {"dates": [], "next": None, "nextDays": None, "last": None}


def _calendar(**kinds):
    """Return Binable's answer with a calendar: each kind of waste under `collections`, and again at the top level."""
    return {
        "empty": False,
        "provider": {"name": "London Borough of Southwark", "uri": "https://www.southwark.gov.uk/"},
        "typeMap": dict.fromkeys(kinds, "Restmüll"),
        "collections": kinds,
        **kinds,
    }


def _response(json_data, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = json_data
    response.raise_for_status = Mock(
        side_effect=requests.HTTPError(str(status_code), response=response) if status_code >= 400 else None
    )
    return response


def _binable(outcome):
    effect = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    return patch("broker.clients.binable.requests.post", **effect)


def test_binable_is_asked_for_the_address_in_its_country(app):
    with app.app_context(), _binable(_response(_calendar(residualWaste=REFUSE))) as post:
        assert has_collection_days(**SHARD) is True

    post.assert_called_once_with(
        "https://binable.app/api/fetch",
        json={
            "street": "London Bridge Street",
            "houseNumber": "32",
            "zip": "SE1 9SG",
            "city": "London",
            "country": "GB",
        },
        headers={},
        timeout=10,
    )


def test_it_is_asked_with_the_key_when_there_is_one(app, monkeypatch):
    monkeypatch.setenv("BINABLE_API_KEY", " not-a-real-key ")
    config.load(app)

    with app.app_context(), _binable(_response(_calendar(residualWaste=REFUSE))) as post:
        assert has_collection_days(**EMPIRE_STATE) is True

    assert post.call_args.kwargs["headers"] == {"Authorization": "ApiKey not-a-real-key"}
    assert post.call_args.kwargs["json"]["country"] == "US"


def test_a_calendar_with_each_kind_at_the_top_level_is_read_too(app):
    answer = {"empty": False, "provider": {"name": "NYC Department of Sanitation"}, "paper": NO_DAYS, "bio": REFUSE}
    with app.app_context(), _binable(_response(answer)):
        assert has_collection_days(**EMPIRE_STATE) is True


@pytest.mark.parametrize(
    "answer",
    [
        _response({"error": "Provider found, but no result for: 32 London Bridge Street"}, status_code=404),
        _response({"error": "32 London Bridge Street"}, status_code=400),
        _response(_calendar(residualWaste=NO_DAYS, paper=NO_DAYS)),
        _response(_calendar()),
        _response({"empty": True, "provider": {"name": "London Borough of Southwark"}}),
    ],
    ids=["no result", "no provider", "no days", "no kinds", "empty"],
)
def test_an_address_without_a_collection_day_has_none(app, answer):
    with app.app_context(), _binable(answer):
        assert has_collection_days(**SHARD) is False


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (_response({"error": "To many requests / Rate Limiter"}, status_code=429), "HTTPError 429"),
        (_response({"error": "32 London Bridge Street"}, status_code=503), "HTTPError 503"),
        (_response({"error": "32 London Bridge Street"}, status_code=401), "HTTPError 401"),
        (requests.ConnectionError("https://binable.app/api/fetch 32 London Bridge Street"), "ConnectionError"),
        (requests.Timeout("32 London Bridge Street"), "Timeout"),
        (_response(["32 London Bridge Street"]), "TypeError"),
    ],
    ids=["rate limited", "down", "refused", "unreachable", "slow", "not a calendar"],
)
def test_an_unanswered_question_is_unavailable_and_logs_no_address(app, outcome, reason, caplog):
    with (
        app.app_context(),
        caplog.at_level(logging.WARNING),
        _binable(outcome),
        pytest.raises(BinableUnavailableError),
    ):
        has_collection_days(**SHARD)

    assert f"Couldn't ask Binable about an address: {reason}" in caplog.text
    for part in ("London Bridge", "SE1 9SG", "Rate Limiter"):
        assert part not in caplog.text


def test_an_answer_that_isnt_json_is_unavailable(app):
    answer = _response(None)
    answer.json.side_effect = requests.JSONDecodeError("Expecting value", "<html>", 0)
    with app.app_context(), _binable(answer), pytest.raises(BinableUnavailableError):
        has_collection_days(**SHARD)
