"""Test the Bikes tab's map (GET /api/devices/bikes/map, getBikesMap): a PMTiles archive, served in byte ranges.

A touchscreen reads it with the pmtiles JS library's FetchSource, from a page on another origin: every request has a
`Range: bytes=a-b` (the first `bytes=0-16383`), a 200 longer than the range asked is refused, a weak ETag is dropped,
and a 416's `Content-Range: bytes */<size>` is how it learns an archive's size. The map is whatever the bikes map
provider cut into BIKES_MAP_ROOT (here a folder of the test's own) for the device's rounded position.
"""

from pathlib import Path

import pytest
from countdown_api import fixtures

from broker.services import bike_share, bikes_map
from tests.routes.test_touchscreen_panels import PANELS, _stored
from tests.routes.test_touchscreens import _auth, _paired, _registered

URL = "/api/devices/bikes/map"
MIDTOWN = fixtures.load("device_bikes.json")["devices"][0]["bikes_config"]
POSITION = bike_share.member(MIDTOWN["position"]["latitude"], MIDTOWN["position"]["longitude"])
APP_ORIGIN = "http://127.0.0.1:7341"
# Past the 16 KiB a reader asks for first, so that range is a part of it.
ARCHIVE = bikes_map.MAGIC + bytes(range(256)) * 160


def _put_map(app, content: bytes = ARCHIVE, position: str = POSITION) -> Path:
    """Put a map in place for a position, as the provider's cut renames one into place; return its path."""
    root = Path(app.config["BIKES_MAP_ROOT"])
    root.mkdir(parents=True, exist_ok=True)
    staging = root / ".staging.pmtiles"
    staging.write_bytes(content)
    final = bikes_map.path(root, position)
    staging.replace(final)
    return final


@pytest.fixture
def device(app, client):
    """Return a paired touchscreen's id whose config in the store has bike share on at Midtown, with its map cut."""
    device_id = _paired(app, client)
    _stored(app, device_id, {**PANELS["config"], "bikes": MIDTOWN})
    _put_map(app)
    return device_id


def _get(client, range_header: str | None = None, **headers):
    if range_header is not None:
        headers["Range"] = range_header
    return client.get(URL, headers={**_auth(), **headers})


def test_the_first_range_a_reader_asks_for_is_answered_with_those_bytes(client, device):
    response = _get(client, "bytes=0-16383")

    assert response.status_code == 206
    assert response.data == ARCHIVE[:16384]
    assert response.headers["Content-Range"] == f"bytes 0-16383/{len(ARCHIVE)}"
    assert response.headers["Content-Length"] == "16384"
    assert response.headers["Accept-Ranges"] == "bytes"
    assert response.mimetype == "application/vnd.pmtiles"


def test_a_range_in_the_middle_is_those_bytes(client, device):
    response = _get(client, "bytes=20000-20999")

    assert response.status_code == 206
    assert response.data == ARCHIVE[20000:21000]
    assert response.headers["Content-Range"] == f"bytes 20000-20999/{len(ARCHIVE)}"


def test_a_range_past_the_end_of_a_small_archive_is_cut_short_not_refused(app, client, device):
    small = bikes_map.MAGIC + b"tiles"
    _put_map(app, small)

    response = _get(client, "bytes=0-16383")

    assert response.status_code == 206
    assert response.data == small
    assert response.headers["Content-Range"] == f"bytes 0-{len(small) - 1}/{len(small)}"


@pytest.mark.parametrize("range_header", [f"bytes={len(ARCHIVE)}-{len(ARCHIVE) + 99}", "bytes=0-9,20-29", "lines=0-9"])
def test_a_range_that_cant_be_answered_is_a_416_with_the_size(client, device, range_header):
    response = _get(client, range_header)

    assert response.status_code == 416
    assert response.headers["Content-Range"] == f"bytes */{len(ARCHIVE)}"
    # Never the archive: a reader takes a 416 as "this many bytes", nothing more.
    assert bikes_map.MAGIC not in response.data


def test_without_a_range_the_whole_archive_is_answered(client, device):
    response = _get(client)

    assert response.status_code == 200
    assert response.data == ARCHIVE
    assert response.headers["Content-Length"] == str(len(ARCHIVE))
    assert response.headers["Accept-Ranges"] == "bytes"
    assert "Content-Range" not in response.headers


def test_the_etag_is_strong_and_the_same_for_every_part_of_one_cut(client, device):
    whole = _get(client)
    part = _get(client, "bytes=0-16383")

    etag = whole.headers["ETag"]
    assert etag.startswith('"')
    assert not etag.startswith("W/")
    assert part.headers["ETag"] == etag


def test_a_new_cut_has_a_new_etag(app, client, device):
    before = _get(client, "bytes=0-16383").headers["ETag"]
    # Of the same size: the ETag still changes, as it's another file.
    _put_map(app, ARCHIVE[::-1])

    after = _get(client, "bytes=0-16383")

    assert after.headers["ETag"] != before
    assert after.data == ARCHIVE[::-1][:16384]


def test_a_reader_holding_the_etag_is_told_nothing_changed(client, device):
    etag = _get(client).headers["ETag"]

    response = _get(client, **{"If-None-Match": etag})

    assert response.status_code == 304
    assert response.data == b""


def test_a_map_is_only_for_the_device_that_asked(client, device):
    cache_control = _get(client, "bytes=0-16383").headers["Cache-Control"]

    assert "private" in cache_control
    assert "public" not in cache_control


def test_the_map_is_the_devices_own_positions(app, client, device):
    elsewhere = bike_share.member(51.5007, -0.1246)
    _put_map(app, bikes_map.MAGIC + b"london", elsewhere)

    response = _get(client)

    assert response.data == ARCHIVE


@pytest.mark.parametrize(
    "bikes",
    [{"enabled": False, "position": MIDTOWN["position"]}, {"enabled": True, "position": None}, None, "left out"],
    ids=["off", "no-position", "null", "left-out"],
)
def test_no_map_with_bike_share_off_or_no_position(app, client, device, bikes):
    config = {key: value for key, value in PANELS["config"].items() if key != "bikes"}
    if bikes != "left out":
        config["bikes"] = bikes
    _stored(app, device, config)

    response = _get(client, "bytes=0-16383")

    assert response.status_code == 404


def test_no_map_until_its_cut(app, client, device):
    bikes_map.path(Path(app.config["BIKES_MAP_ROOT"]), POSITION).unlink()

    response = _get(client, "bytes=0-16383")

    assert response.status_code == 404
    assert "cut" in response.get_json()["error"]


def test_a_device_not_paired_has_no_map(app, client):
    _registered(app, client)

    assert _get(client, "bytes=0-16383").status_code == 409


def test_redis_down_is_a_503_to_try_again(app, client, device):
    app.extensions["redis"].fail = True

    response = _get(client, "bytes=0-16383")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"


def test_the_map_needs_the_devices_secret(client, device):
    assert client.get(URL, headers={"Range": "bytes=0-16383"}).status_code == 401
    assert client.get(URL, headers={**_auth("not-the-secret-at-all"), "Range": "bytes=0-16383"}).status_code == 401


def test_the_position_is_never_logged(app, client, device, caplog):
    caplog.set_level("DEBUG")
    bikes_map.path(Path(app.config["BIKES_MAP_ROOT"]), POSITION).unlink()

    _get(client, "bytes=0-16383")

    assert POSITION not in caplog.text
    assert str(MIDTOWN["position"]["latitude"]) not in caplog.text


@pytest.fixture
def _app_origin(app):
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({APP_ORIGIN})


@pytest.mark.usefixtures("_app_origin")
def test_the_app_may_send_range_and_read_what_a_reader_needs(client, device):
    preflight = client.options(
        URL,
        headers={
            "Origin": APP_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,range",
        },
    )
    answers = [_get(client, "bytes=0-16383", Origin=APP_ORIGIN), _get(client, "bytes=999999-", Origin=APP_ORIGIN)]

    allowed = {name.strip().lower() for name in preflight.headers["Access-Control-Allow-Headers"].split(",")}
    assert {"authorization", "range"} <= allowed
    assert [answer.status_code for answer in answers] == [206, 416]
    for answer in answers:
        assert answer.headers["Access-Control-Allow-Origin"] == APP_ORIGIN
        exposed = {name.strip().lower() for name in answer.headers["Access-Control-Expose-Headers"].split(",")}
        assert {"etag", "content-range", "accept-ranges"} <= exposed
