"""The bikes map provider (broker/providers/bikes_map.py) and its cuts (broker/services/bikes_map.py).

The provider reads the positions from the broker's internal API, through a fake client (FakeClient) or a real one
whose broker `responses` answers; it has no database. The `pmtiles` CLI and Protomaps are never reached. A cut is given
a fake CLI (`run`) that writes what it's told to, and the list of builds is answered by `responses`. The provider is
given a fake cut.
"""

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
import responses
from countdown_api import fixtures

from broker.db import db
from broker.models import Device, DeviceConfig
from broker.providers import bikes_map as provider_module
from broker.providers.bikes_map import POSITIONS_PATH, RECUT_S, RETRY_S, BikesMapProvider
from broker.providers.internal_client import InternalApiError, InternalClient
from broker.services import bike_share, bikes_map
from tests.fake_store import FakeStore

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC).timestamp()
MIDTOWN = fixtures.load("device_bikes.json")["devices"][0]["bikes_config"]
MIDTOWN_MEMBER = bike_share.member(MIDTOWN["position"]["latitude"], MIDTOWN["position"]["longitude"])
LONDON_MEMBER = bike_share.member(51.50072, -0.12463)
BUILD = "https://build.protomaps.com/20261211.pmtiles"
BUILDS = [
    {"key": "20261209.pmtiles", "version": "4.15.2"},
    {"key": "20261211.pmtiles", "version": "4.15.2"},
    {"key": "20261210.pmtiles", "version": "4.15.2"},
]
TOKEN = "internal-token"
BROKER_URL = "http://countdown-server:5001"


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class FakeCut:
    """bikes_map.cut as the provider calls it: writes a map in place, or raises what it's told to."""

    def __init__(self):
        self.cuts: list[tuple[str, str]] = []
        self.fail: bikes_map.CutError | None = None

    def __call__(self, root: Path, member: str, build: str) -> None:
        self.cuts.append((member, build))
        if self.fail is not None:
            raise self.fail
        root.mkdir(parents=True, exist_ok=True)
        bikes_map.path(root, member).write_bytes(bikes_map.MAGIC + build.encode())


class FakeClient:
    """InternalClient as the provider calls it: answers `positions` (or `body`, if set), or raises `error`."""

    def __init__(self, positions: list[str] | None = None):
        self.positions = positions or []
        self.body: object = None
        self.error: Exception | None = None
        self.paths: list[str] = []

    def get_json(self, path: str):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return self.body if self.body is not None else {"positions": list(self.positions)}


@pytest.fixture
def root(tmp_path):
    return tmp_path / "bikes-map"


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cut():
    return FakeCut()


class Builds:
    """bikes_map.latest_build as the provider calls it: always BUILD, counting the calls."""

    def __init__(self):
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return BUILD


@pytest.fixture
def builds():
    return Builds()


@pytest.fixture
def client():
    return FakeClient()


def _provider(root, clock, cut, builds, client, **kwargs) -> BikesMapProvider:
    return BikesMapProvider(
        FakeStore(decode_responses=True),
        root=root,
        clock=clock,
        latest_build=builds,
        cut=cut,
        client=client,
        **kwargs,
    )


@pytest.fixture
def provider(root, clock, cut, builds, client):
    return _provider(root, clock, cut, builds, client)


def _age(path: Path, seconds: float) -> None:
    """Make a map look cut `seconds` before NOW."""
    then = NOW - seconds
    os.utime(path, (then, then))


def _keep_a_map(root: Path, member: str) -> Path:
    """Put a map on disk for `member`, cut an hour ago."""
    root.mkdir(parents=True, exist_ok=True)
    kept = bikes_map.path(root, member)
    kept.write_bytes(bikes_map.MAGIC + b"the last cut")
    _age(kept, 60 * 60)
    return kept


# --- the provider: when to cut, and what to delete -------------------------------------------------------


def test_the_positions_come_from_the_internal_api(provider, client):
    provider.run_cycle()

    assert client.paths == [POSITIONS_PATH]
    assert POSITIONS_PATH == "/internal/providers/bikes-map/positions"


def test_a_new_position_is_cut_from_the_newest_build(provider, client, root, cut):
    client.positions = [MIDTOWN_MEMBER]

    assert provider.run_cycle() == 1

    assert cut.cuts == [(MIDTOWN_MEMBER, BUILD)]
    assert bikes_map.path(root, MIDTOWN_MEMBER).read_bytes().startswith(bikes_map.MAGIC)


def test_a_map_already_cut_isnt_cut_again_until_a_month_on(provider, client, root, cut, clock):
    client.positions = [MIDTOWN_MEMBER]
    provider.run_cycle()
    _age(bikes_map.path(root, MIDTOWN_MEMBER), RECUT_S - 60)

    provider.run_cycle()
    assert len(cut.cuts) == 1

    clock.now += 120
    provider.run_cycle()
    assert len(cut.cuts) == 2


def test_nothing_due_asks_for_no_build(provider, builds):
    assert provider.run_cycle() == 0

    assert builds.calls == 0


def test_a_position_no_one_is_around_any_more_has_its_map_deleted(provider, client, root):
    client.positions = [MIDTOWN_MEMBER, LONDON_MEMBER]
    provider.run_cycle()
    assert len(bikes_map.maps(root)) == 2

    client.positions = [MIDTOWN_MEMBER]
    provider.run_cycle()

    assert set(bikes_map.maps(root)) == {bikes_map.file_name(MIDTOWN_MEMBER)}


def test_no_positions_at_all_deletes_every_map(provider, client, root):
    """The broker answered, and no touchscreen has bike share on: there's no map to keep."""
    _keep_a_map(root, MIDTOWN_MEMBER)
    client.positions = []

    provider.run_cycle()

    assert bikes_map.maps(root) == {}


def test_a_cut_left_half_done_is_deleted_once_its_too_old_to_be_under_way(provider, root):
    root.mkdir()
    under_way, dead = root / ".aaaa.pmtiles", root / ".bbbb.pmtiles"
    under_way.write_bytes(b"PM")
    dead.write_bytes(b"PM")
    _age(under_way, 10)
    _age(dead, bikes_map.CUT_TIMEOUT_S + 10)

    provider.run_cycle()

    assert under_way.exists()
    assert not dead.exists()


def test_a_failed_cut_waits_before_another_try_however_many_saves_nudge(provider, client, cut, clock, caplog):
    client.positions = [MIDTOWN_MEMBER]
    cut.fail = bikes_map.CutError("the CLI exited with 1")

    provider.run_cycle()
    provider.run_cycle()
    assert len(cut.cuts) == 1
    assert "the CLI exited with 1" in caplog.text

    cut.fail = None
    clock.now += RETRY_S
    assert provider.run_cycle() == 1


def test_no_build_to_cut_from_cuts_nothing_and_says_so(root, clock, cut, client, caplog):
    def no_build():
        msg = "the list of builds couldn't be read (ConnectionError)"
        raise bikes_map.BuildsUnavailableError(msg)

    provider = _provider(root, clock, cut, no_build, client)
    client.positions = [MIDTOWN_MEMBER]

    assert provider.run_cycle() == 0

    assert cut.cuts == []
    assert "no build" in caplog.text


def test_the_logs_never_say_where(provider, client, root, cut, caplog):
    caplog.set_level("DEBUG")
    client.positions = [MIDTOWN_MEMBER, LONDON_MEMBER]
    provider.run_cycle()
    cut.fail = bikes_map.CutError("the CLI exited with 1")
    _age(bikes_map.path(root, LONDON_MEMBER), RECUT_S + 1)
    client.positions = [LONDON_MEMBER]

    provider.run_cycle()

    assert caplog.records
    for secret in (MIDTOWN_MEMBER, LONDON_MEMBER, "40.75", "-73.98", "51.50", "-0.12"):
        assert secret not in caplog.text
    for member in (MIDTOWN_MEMBER, LONDON_MEMBER):
        assert bikes_map.file_name(member) not in caplog.text


def test_it_starts_with_the_default_root_and_hourly(monkeypatch):
    monkeypatch.delenv("BIKES_MAP_ROOT", raising=False)

    provider = BikesMapProvider(FakeStore())

    assert provider.root == Path(provider_module.DEFAULT_ROOT)
    assert provider.interval_s() == 60 * 60


# --- the provider when the broker can't say which positions there are ------------------------------------
# A broker restarting behind a deploy must never be read as "no positions": that would delete every map.


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: GET answered 502", status=502),
        InternalApiError("Internal API: GET answered 500", status=500),
        InternalApiError("Internal API: GET answered 401", status=401, error="unauthorized"),
        InternalApiError("Internal API: GET failed (ReadTimeout)"),
        InternalApiError("Internal API: GET couldn't connect (ConnectionError)"),
    ],
    ids=["502", "500", "401", "timeout", "unreachable"],
)
def test_an_internal_api_error_keeps_every_map_and_cuts_nothing(provider, client, root, cut, builds, error, caplog):
    kept = _keep_a_map(root, MIDTOWN_MEMBER)
    client.error = error

    assert provider.run_cycle() == 0

    assert kept.exists()
    assert cut.cuts == []
    assert builds.calls == 0
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert str(error) in caplog.text


@pytest.mark.parametrize(
    "body",
    [{}, {"positions": None}, {"positions": MIDTOWN_MEMBER}, {"positions": [MIDTOWN_MEMBER, 40.75]}],
    ids=["no-positions", "null", "a-string", "not-all-strings"],
)
def test_an_answer_that_isnt_a_list_of_positions_keeps_every_map(provider, client, root, cut, body, caplog):
    kept = _keep_a_map(root, LONDON_MEMBER)
    client.body = body

    assert provider.run_cycle() == 0

    assert kept.exists()
    assert cut.cuts == []
    assert "40.75" not in caplog.text


def _real_client(token: str = TOKEN) -> InternalClient:
    return InternalClient(BROKER_URL, token, sleep=lambda _seconds: None)


@responses.activate
@pytest.mark.parametrize(
    ("answer", "tries"),
    [
        ({"status": 502}, 3),
        ({"status": 503}, 3),
        ({"body": requests.ConnectionError()}, 3),
        ({"body": requests.ReadTimeout()}, 1),
    ],
    ids=["502", "503", "unreachable", "timeout"],
)
def test_a_broker_restarting_keeps_every_map(root, clock, cut, builds, answer, tries, caplog):
    """Through the real client, which tries a GET again on a gateway error or no connection before giving up."""
    responses.get(BROKER_URL + POSITIONS_PATH, **answer)
    provider = _provider(root, clock, cut, builds, _real_client())
    kept = _keep_a_map(root, MIDTOWN_MEMBER)

    assert provider.run_cycle() == 0

    assert len(responses.calls) == tries
    assert kept.exists()
    assert cut.cuts == []
    assert TOKEN not in caplog.text
    assert "countdown-server" not in caplog.text
    assert POSITIONS_PATH not in caplog.text


def test_no_internal_token_keeps_every_map(root, clock, cut, builds, caplog):
    provider = _provider(root, clock, cut, builds, _real_client(token=""))
    kept = _keep_a_map(root, MIDTOWN_MEMBER)

    assert provider.run_cycle() == 0

    assert kept.exists()
    assert "INTERNAL_API_TOKEN" in caplog.text


# --- the provider against the broker's own route ---------------------------------------------------------


class BrokerClient:
    """InternalClient.get_json answered by the broker app's test client, so the route and the provider meet."""

    def __init__(self, app):
        self._client = app.test_client()

    def get_json(self, path: str):
        response = self._client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200
        return response.get_json()


def test_the_provider_cuts_what_the_broker_says(app, root, clock, cut, builds):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    with app.app_context():
        device = Device(
            device_id="aaaaaaaaaaaa",
            type="touchscreen",
            created_at=datetime.now(UTC),
            paired_at=datetime.now(UTC),
            owner="user-1",
            display_secret_hash="hash-of-aaaaaaaaaaaa",
        )
        device.config = DeviceConfig(postcode="", bikes=MIDTOWN)
        db.session.add(device)
        db.session.commit()
    provider = _provider(root, clock, cut, builds, BrokerClient(app))

    assert provider.run_cycle() == 1

    assert cut.cuts == [(MIDTOWN_MEMBER, BUILD)]


# --- the cut itself, with the CLI faked ---------------------------------------------------------------


class FakeCli:
    """subprocess.run as cut() calls it: records the command and writes `writes` to the output, or fails."""

    def __init__(self, writes: bytes = bikes_map.MAGIC + b"tiles", error: Exception | None = None):
        self.writes = writes
        self.error = error
        self.commands: list[list[str]] = []
        self.kwargs: dict = {}

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        self.kwargs = kwargs
        Path(command[3]).write_bytes(self.writes)
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(command, 0)


def test_a_cut_runs_the_cli_on_the_area_round_the_position_from_zoom_12(root):
    cli = FakeCli()

    bikes_map.cut(root, MIDTOWN_MEMBER, BUILD, run=cli)

    [command] = cli.commands
    assert command[:3] == ["pmtiles", "extract", BUILD]
    assert f"--bbox={','.join(str(edge) for edge in bikes_map.bbox(MIDTOWN_MEMBER))}" in command
    assert "--minzoom=12" in command
    # It would say nothing of why it failed.
    assert "--quiet" not in command
    # Up to the build's own maximum: the CLI's default.
    assert not [arg for arg in command if arg.startswith("--maxzoom")]
    assert cli.kwargs["check"] is True
    assert cli.kwargs["timeout"] == bikes_map.CUT_TIMEOUT_S
    assert bikes_map.path(root, MIDTOWN_MEMBER).read_bytes() == bikes_map.MAGIC + b"tiles"


def test_a_cut_is_written_beside_its_place_and_renamed_into_it(root):
    cli = FakeCli()

    bikes_map.cut(root, MIDTOWN_MEMBER, BUILD, run=cli)

    written = Path(cli.commands[0][3])
    assert written.parent == root
    assert written.name.startswith(".")
    assert not written.exists()
    assert [path.name for path in root.iterdir()] == [bikes_map.file_name(MIDTOWN_MEMBER)]


@pytest.mark.parametrize(
    ("cli", "reason"),
    [
        (
            FakeCli(error=subprocess.CalledProcessError(1, ["pmtiles", "--bbox=-73.9,40.7"], stderr=b"40.7580")),
            "exited",
        ),
        (FakeCli(error=subprocess.TimeoutExpired(["pmtiles", "--bbox=-73.9,40.7"], 600)), "longer than"),
        (FakeCli(writes=b"<html>not an archive</html>"), "PMTiles"),
    ],
    ids=["exits", "times-out", "not-pmtiles"],
)
def test_a_failed_cut_keeps_the_map_there_was_and_never_says_where(root, cli, reason):
    root.mkdir()
    kept = bikes_map.path(root, MIDTOWN_MEMBER)
    kept.write_bytes(b"the last cut")

    with pytest.raises(bikes_map.CutError) as raised:
        bikes_map.cut(root, MIDTOWN_MEMBER, BUILD, run=cli)

    assert reason in str(raised.value)
    assert "40.7" not in str(raised.value)
    # Nor does the error it came from, which names the command and its output: it's left out of a traceback.
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None or raised.value.__suppress_context__
    assert kept.read_bytes() == b"the last cut"
    assert [path.name for path in root.iterdir()] == [kept.name]


def test_a_maps_name_is_the_positions_hash_never_the_position():
    name = bikes_map.file_name(MIDTOWN_MEMBER)

    assert name.endswith(".pmtiles")
    assert "40.75" not in name
    assert name == bikes_map.file_name(bike_share.member(40.758031, -73.985469))
    assert name != bikes_map.file_name(LONDON_MEMBER)


@pytest.mark.parametrize("member", ["40.7580,east", "40.7580", "40.7580,-73.9855,1", "nan,-73.9855", ""])
def test_what_isnt_a_position_is_a_cut_error_that_never_says_where(member):
    with pytest.raises(bikes_map.CutError) as raised:
        bikes_map.bbox(member)

    assert "40.7" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None or raised.value.__suppress_context__


def test_the_area_reaches_about_1500_m_each_way():
    west, south, east, north = bikes_map.bbox("51.5007,-0.1246")

    assert north - 51.5007 == pytest.approx(1500 / 111_320, rel=1e-3)
    assert 51.5007 - south == pytest.approx(1500 / 111_320, rel=1e-3)
    # A degree of longitude is shorter by the cosine of the latitude, so the area is as wide as it is tall.
    assert east - (-0.1246) == pytest.approx((1500 / 111_320) / 0.6224, rel=1e-3)
    assert west < -0.1246 < east


def test_the_area_stays_within_the_map_near_the_poles_and_the_antimeridian():
    west, south, east, north = bikes_map.bbox("89.0000,179.9990")

    assert north <= bikes_map.MAX_LATITUDE
    assert east <= 180.0
    assert -180.0 <= west < 179.999
    assert south < north


# --- the newest build -------------------------------------------------------------------------------------


@responses.activate
def test_the_newest_daily_build_of_schema_4_is_the_one_cut_from():
    builds = [
        *BUILDS,
        {"key": "20261212.pmtiles", "version": "5.0.0"},
        {"key": "planet-latest.pmtiles", "version": "4.15.2"},
        {"key": "20261212-extra.pmtiles", "version": "4.15.2"},
        "not a build",
    ]
    responses.get(bikes_map.BUILDS_URL, json=builds)

    assert bikes_map.latest_build() == BUILD


@responses.activate
@pytest.mark.parametrize(
    "answer",
    [
        {"status": 503},
        {"body": "not json"},
        {"json": {"builds": BUILDS}},
        {"json": [{"key": "20261211.pmtiles", "version": "3.7.1"}]},
        {"body": requests.ConnectionError("down")},
    ],
    ids=["503", "not-json", "not-a-list", "no-schema-4", "unreachable"],
)
def test_no_newest_build_is_an_error_to_try_again_on(answer):
    responses.get(bikes_map.BUILDS_URL, **answer)

    with pytest.raises(bikes_map.BuildsUnavailableError):
        bikes_map.latest_build()


# --- the CLI ----------------------------------------------------------------------------------------------


def test_the_cli_version_is_its_first_line():
    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, stdout="pmtiles 1.31.2, commit a3e4951\n")

    assert bikes_map.cli_version(run=run) == "pmtiles 1.31.2, commit a3e4951"


def test_a_cli_that_cant_be_run_is_an_error_in_the_log(root, caplog):
    def missing():
        msg = "the pmtiles CLI can't be run (FileNotFoundError)"
        raise bikes_map.CutError(msg)

    provider = BikesMapProvider(FakeStore(), root=root, cli_version=missing)

    assert provider.check_cli() is False
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert "FileNotFoundError" in caplog.text


def test_a_missing_cli_is_a_cut_error():
    def run(_command, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "pmtiles")

    with pytest.raises(bikes_map.CutError, match="FileNotFoundError"):
        bikes_map.cli_version(run=run)
