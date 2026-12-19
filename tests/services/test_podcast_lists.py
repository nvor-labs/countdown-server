"""NRK's answers read into the contract's shapes (broker/services/podcasts.py), and the stored list a device reads."""

import json

import fakeredis
import pytest
from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_api.models import PodcastPlayback, PodcastProgress

from broker.services import panels, podcasts
from tests import fake_nrk

PODCASTS = fixtures.load("podcasts.json")
TOUCHSCREEN = fixtures.load("touchscreen.json")
STARTED = PodcastProgress(position_s=1027, finished=False)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("PT57M7S", 3427), ("PT58M59S", 3539), ("PT1H2S", 3602), ("PT5.5S", 5), ("P1DT1S", 86401), ("PT0S", 0), (30, 30)],
)
def test_reads_iso_8601_durations(value, seconds):
    assert podcasts.duration_s(value) == seconds


@pytest.mark.parametrize("value", ["P", "PT", "57:07", "", None, True])
def test_reads_nothing_else_as_a_duration(value):
    assert podcasts.duration_s(value) is None


@pytest.mark.parametrize(("seconds", "text"), [(1057, "PT17M37S"), (0, "PT0S"), (3600, "PT1H"), (3661, "PT1H1M1S")])
def test_writes_a_position_as_nrk_takes_it(seconds, text):
    assert podcasts.iso_duration(seconds) == text
    assert podcasts.duration_s(text) == seconds


@pytest.mark.parametrize(
    ("answer", "progress"),
    [
        ("finished", PodcastProgress(position_s=0, finished=True)),
        ({"progress": "finished"}, PodcastProgress(position_s=0, finished=True)),
        ({"finished": True, "position": "PT3M"}, PodcastProgress(position_s=0, finished=True)),
        ({"progress": "inProgress", "inProgress": {"time": "PT17M7S"}}, STARTED),
        ({"progress": {"time": "PT17M7S"}}, STARTED),
        ({"position": "PT17M7S"}, STARTED),
        ("PT17M7S", STARTED),
        ({"progress": "notStarted"}, None),
        (None, None),
    ],
)
def test_reads_nrks_progress(answer, progress):
    assert podcasts.progress_of(answer) == progress


def test_a_picture_is_the_one_about_600_wide():
    sizes = [{"url": f"https://gfx.nrk.no/x-{w}", "width": w} for w in (300, 600, 960)]

    assert podcasts.image_url(sizes) == "https://gfx.nrk.no/x-600"
    assert podcasts.image_url(sizes[:1]) == "https://gfx.nrk.no/x-300"
    assert podcasts.image_url([]) is None


def test_finds_the_search_results_podcasts():
    assert podcasts.search_results(fake_nrk.FakeNrk().search("abels")) == [
        {"id": "abels_taarn", "title": "Abels tårn", "image_url": "https://gfx.nrk.no/abels-600"}
    ]


def test_makes_the_contracts_playback_of_the_manifest_and_progress():
    played = podcasts.playback(fake_nrk.MANIFEST, fake_nrk.EPISODE_PROGRESS)

    assert played == PodcastPlayback.model_validate(PODCASTS["playback"])


def test_a_playback_without_nrks_cadence_reports_as_radio_nrk_no_does():
    played = podcasts.playback(fake_nrk.MANIFEST, None)

    assert played is not None
    assert played.progress is None
    assert (played.report.first_after_s, played.report.every_s) == (5, 30)


def test_an_episode_that_cant_be_played_has_no_playback():
    assert podcasts.playback({**fake_nrk.MANIFEST, "playability": "nonPlayable"}, None) is None
    assert podcasts.playback({**fake_nrk.MANIFEST, "playable": {"assets": [{"format": "DASH"}]}}, None) is None


def _store(values):
    store = fakeredis.FakeRedis(decode_responses=True)
    for key, value in values.items():
        store.set(key, value)
    return store


def _config(podcasts_section):
    return json.dumps({**TOUCHSCREEN["config"], "podcasts": podcasts_section})


def test_the_stored_list_is_answered_as_stored(app):
    device_id = TOUCHSCREEN["device_id"]
    store = _store(
        {
            store_keys.config(device_id): _config(TOUCHSCREEN["config"]["podcasts"]),
            store_keys.podcasts(device_id): json.dumps(PODCASTS["value"]),
        }
    )

    with app.app_context():
        assert podcasts.stored(store, device_id) == PODCASTS["value"]


@pytest.mark.parametrize("section", [{"enabled": False}, None])
def test_none_while_off_or_nothing_stored(app, section):
    device_id = TOUCHSCREEN["device_id"]
    values = {store_keys.config(device_id): _config(section)}
    if section is not None:
        values[store_keys.podcasts(device_id)] = json.dumps(PODCASTS["value"])

    with app.app_context():
        assert podcasts.stored(_store(values), device_id) == PODCASTS["empty"]


def test_an_unpaired_device_has_no_list(app):
    with app.app_context(), pytest.raises(panels.NotPairedError):
        podcasts.stored(_store({}), TOUCHSCREEN["device_id"])
