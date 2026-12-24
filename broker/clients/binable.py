"""Asks Binable (https://binable.app) whether it has bin collection days for an address.

The settings site checks a notice board's household address outside Norway with it before saving it
(services/household_address.py), as countdown's bins provider then asks it for the days. An address says where someone
lives: it is never logged, nor is a request's body, which has it, or Binable's error text, which quotes it.
"""

import logging
from http import HTTPStatus
from typing import Any

import requests
from flask import current_app

FETCH_URL = "https://binable.app/api/fetch"
# As long as countdown's bins provider gives it.
TIMEOUT = 10
# Binable's answers for an address it can't give days for: no provider for it (400), or one without its calendar (404).
NOT_FOUND = (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND)
# The members of an answer that aren't kinds of waste.
NOT_FRACTIONS = frozenset({"address", "provider", "empty", "typeMap", "collections", "error"})

logger = logging.getLogger(__name__)


class BinableUnavailableError(Exception):
    """Binable couldn't be asked, was asked too often (a 429), or answered with something that isn't a calendar."""


def _reason(error: Exception) -> str:
    """Say what went wrong without the error's own text."""
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"{type(error).__name__} {error.response.status_code}"
    return type(error).__name__


def _has_days(answer: dict[str, Any]) -> bool:
    """Whether any kind of waste in Binable's answer has a day: each is under `collections`, or at the top level."""
    nested = answer.get("collections")
    kinds = nested if isinstance(nested, dict) else {k: v for k, v in answer.items() if k not in NOT_FRACTIONS}
    return any(isinstance(kind, dict) and bool(kind.get("dates")) for kind in kinds.values())


def has_collection_days(*, street: str, house_number: str, postcode: str, city: str, country: str) -> bool:
    """Whether Binable has a calendar with a collection day for the address, in `country` ("GB", "NO" or "US").

    False for an address it has no provider for, no calendar for, or an empty one. Asked with BINABLE_API_KEY, or
    without one at Binable's anonymous limit, a handful of requests. Raises BinableUnavailableError if it couldn't be
    asked, or was asked too often.
    """
    key = current_app.config["BINABLE_API_KEY"]
    address = {"street": street, "houseNumber": house_number, "zip": postcode, "city": city, "country": country}
    try:
        response = requests.post(
            FETCH_URL,
            json=address,
            headers={"Authorization": f"ApiKey {key}"} if key else {},
            timeout=TIMEOUT,
        )
        if response.status_code in NOT_FOUND:
            return False
        response.raise_for_status()
        answer = response.json()
        if not isinstance(answer, dict):
            raise TypeError  # noqa: TRY301 -- the same answer as any other that isn't a calendar
        return _has_days(answer)
    except (requests.RequestException, ValueError, TypeError) as e:
        logger.warning("Couldn't ask Binable about an address: %s", _reason(e))  # not which, nor what Binable said
        raise BinableUnavailableError from e
