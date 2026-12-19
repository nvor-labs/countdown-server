"""NRK podcast search for a touchscreen's settings page, which pins shows to its Podcasts tab with it.

The settings site's own, not a device's: NRK's public search (psapi radio/search), which needs no login, narrowed to
podcasts. It needs a signed-in person who may use Podcasts (accounts.may_use_podcasts), so the server doesn't search
NRK for anyone who asks; anyone else is told there's no such route.
"""

from typing import TYPE_CHECKING

from flask import Blueprint, current_app, jsonify
from pydantic import BaseModel, RootModel

from broker.api_docs import ErrorBody, Response, parsed_query, spec
from broker.auth import current_groups, require_user_id
from broker.clients import nrk
from broker.services import accounts, podcasts

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

bp = Blueprint("podcast_search", __name__)

# Shorter queries match too much to be worth searching.
MIN_QUERY_LENGTH = 2


class SearchQuery(BaseModel):
    """What the search takes: the text to search for; under MIN_QUERY_LENGTH characters it finds none."""

    q: str = ""


class PodcastResult(BaseModel):
    """A podcast NRK's search found: its series id, title and picture, if it has one."""

    id: str
    title: str
    image_url: str | None


class PodcastResults(RootModel[list[PodcastResult]]):
    """The podcasts found, the best first; none (502) when NRK's search failed."""


@bp.get("/podcasts/search")
@require_user_id
@spec.validate(query=SearchQuery, resp=Response(HTTP_200=PodcastResults, HTTP_404=ErrorBody, HTTP_502=PodcastResults))
def search_podcasts(user_id: str) -> ResponseReturnValue:
    """Return the NRK podcasts matching ?q=, best first, each {id, title, image_url}; 502 with none if NRK fails.

    404 for someone who may not use Podcasts.
    """
    if not accounts.may_use_podcasts(user_id, current_groups()):
        return jsonify(error="not found"), 404
    query = parsed_query(SearchQuery).q.strip()
    if len(query) < MIN_QUERY_LENGTH:
        return jsonify([])
    try:
        return jsonify(podcasts.search_results(nrk.search(query)))
    except nrk.NrkError as error:
        current_app.logger.warning("NRK's podcast search failed: %s", error)
        return jsonify([]), 502
