"""The settings site's NRK podcast search (/podcasts/search): only for those who may use Podcasts."""

import pytest

from broker.clients import nrk


@pytest.fixture
def searched(app, monkeypatch):
    """Stand in for NRK's search; return the queries it was asked."""
    app.config["PODCASTS_GROUP"] = "podcasts"
    queries = []

    def search(query):
        queries.append(query)
        return {}

    monkeypatch.setattr(nrk, "search", search)
    return queries


def test_a_member_of_the_podcasts_group_searches(client, searched):
    response = client.get("/podcasts/search?q=abels", headers={"Remote-Groups": "countdown, podcasts"})

    assert response.status_code == 200
    assert searched == ["abels"]


@pytest.mark.parametrize("groups", ["", "countdown"])
def test_anyone_else_is_told_there_is_no_search(client, searched, groups):
    response = client.get("/podcasts/search?q=abels", headers={"Remote-Groups": groups})

    assert response.status_code == 404
    assert searched == []


def test_with_no_podcasts_group_set_everyone_searches(app, client, searched):
    app.config["PODCASTS_GROUP"] = ""

    assert client.get("/podcasts/search?q=abels").status_code == 200
    assert searched == ["abels"]
