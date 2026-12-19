"""Stop search for the stop pickers, the settings site's and a device's own: London, Norway, New York, Los Angeles.

It spends the broker's TfL key, so it needs a signed-in person or a paired device's secret.
"""

from typing import TYPE_CHECKING

from countdown_api.models import StopSearchResult
from flask import Blueprint, current_app, jsonify
from pydantic import BaseModel, RootModel

from broker.api_docs import Response, parsed_query, spec
from broker.auth import require_paired_device_or_user
from broker.services import stops

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("stop_search", __name__)

# Shorter queries match too much to be worth searching.
MIN_QUERY_LENGTH = 2


class SearchQuery(BaseModel):
    """What searchStops takes: the text to search for; under MIN_QUERY_LENGTH characters it finds none."""

    q: str = ""


class StopResults(RootModel[list[StopSearchResult]]):
    """The stations and stops found; none (502) when no source answered."""


@bp.get("/api/stops/search")
@require_paired_device_or_user
@spec.validate(query=SearchQuery, resp=Response(HTTP_200=StopResults, HTTP_502=StopResults))
def search_stops() -> ResponseReturnValue:
    """Return the stations and stops matching ?q= (the contract's StopSearchResult each); 502 if no source answered."""
    query = parsed_query(SearchQuery).q.strip()
    if len(query) < MIN_QUERY_LENGTH:
        return jsonify([])

    try:
        return jsonify(stops.search(query))
    except Exception as error:  # noqa: BLE001 -- any failure is answered the same
        current_app.logger.warning("Stop search failed: %s", type(error).__name__)
        return jsonify([]), 502
