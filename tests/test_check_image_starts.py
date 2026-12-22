"""scripts/check_image_starts.py, which CI's image job runs on the broker image: what it starts, and how.

Starting the containers needs Docker, so CI's image job is what runs the script itself; these pin that it follows
docker-compose.yml.
"""

import importlib.util
import json
from pathlib import Path

import yaml

from broker.internal_auth import INTERNAL_PORT

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())

_spec = importlib.util.spec_from_file_location("check_image_starts", ROOT / "scripts" / "check_image_starts.py")
assert _spec is not None
assert _spec.loader is not None
check_image_starts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_image_starts)


def _on_broker_image() -> dict[str, dict]:
    return {
        name: service
        for name, service in COMPOSE["services"].items()
        if service.get("image", "").startswith("ghcr.io/nvor-labs/countdown-server:")
    }


def test_it_knows_how_every_service_on_the_broker_image_shows_it_has_started():
    """Else the image job fails on the new service: each needs its line in STARTED."""
    assert set(check_image_starts.STARTED) == set(_on_broker_image())
    # First: it migrates the database, and the providers ask it for what's in it.
    assert next(iter(check_image_starts.STARTED)) == "countdown-server"


def test_a_service_is_started_with_compose_s_command_network_environment_and_mounts(tmp_path):
    service = _on_broker_image()["bikes-map-provider"]

    options = check_image_starts.run_options("bikes-map-provider", service, tmp_path)

    assert options[:3] == ["--detach", "--name", "check-bikes-map-provider"]
    assert options[options.index("--network") + 1] == "host"
    # No database and none of the broker's secrets: only Redis and the internal API (and the maps' volume, below).
    assert [options[i + 1] for i, option in enumerate(options) if option == "--volume"] == [
        f"{tmp_path / 'bikes-map'}:/srv/bikes-map"
    ]
    env = dict(option.removeprefix("--env=").split("=", 1) for option in options if option.startswith("--env="))
    assert env.keys() == {"REDIS_PASSWORD", "REDIS_URL", "INTERNAL_API_TOKEN", "BROKER_INTERNAL_URL"}
    assert check_image_starts.command(service) == ["python", "-m", "broker.providers.bikes_map"]


def test_a_service_s_volumes_are_mounted_as_compose_mounts_them(tmp_path):
    service = _on_broker_image()["bikes-map-provider"]

    options = check_image_starts.run_options("bikes-map-provider", service, tmp_path)

    assert options[options.index("--volume") + 1] == f"{tmp_path / 'bikes-map'}:/srv/bikes-map"


def test_the_broker_gets_its_compose_environment_too(tmp_path):
    options = check_image_starts.run_options("countdown-server", _on_broker_image()["countdown-server"], tmp_path)

    assert "--env=SPOTIFY_REDIRECT_URI=https://app.countdown.build/auth/spotify/callback" in options
    assert check_image_starts.command(_on_broker_image()["countdown-server"])[0] == "gunicorn"


def test_an_env_file_only_some_environments_have_is_given_too(tmp_path):
    """`required: false`: dev's settings, which the check starts the image with, turn on what it's for."""
    options = check_image_starts.run_options("countdown-server", _on_broker_image()["countdown-server"], tmp_path)

    assert "--env=MQTT=true" in options
    assert "--env=MQTT_PASSWORD=ci" in options


def test_the_stand_in_secrets_are_ones_the_real_env_files_have():
    secrets_map = json.loads((ROOT / "secrets-map.json").read_text())
    for env_file, values in check_image_starts.ENV_FILES.items():
        real = [set(files[env_file]) for files in secrets_map.values() if env_file in files]
        assert real, env_file
        assert set(values) <= set.intersection(*real), env_file


def test_error_and_fatal_log_lines_fail_it_but_warnings_and_plain_text_dont():
    lines = [
        json.dumps({"level": "warn", "_msg": "Couldn't publish subscriptions to Redis"}),
        json.dumps({"level": "error", "_msg": "Music: the cycle failed; trying again next tick"}),
        "Traceback (most recent call last):",
        json.dumps({"level": "fatal", "_msg": "Shutting down"}),
        json.dumps(["not", "a", "record"]),
    ]

    assert check_image_starts.failed_lines("\n".join(lines)) == [lines[1], lines[3]]


def test_it_asks_the_brokers_internal_port_for_the_internal_api_and_one_route_that_isnt():
    """Real gunicorn on compose's command: the internal port answers /internal/* only, whatever the Host header says."""
    expected = {
        f"http://127.0.0.1:{INTERNAL_PORT}/internal/providers/developer/targets": 200,
        f"http://127.0.0.1:{INTERNAL_PORT}/about": 404,
    }
    assert {url: status for url, (_, status) in check_image_starts.INTERNAL_LISTENER.items()} == expected
    assert check_image_starts.INTERNAL_LISTENER[f"http://127.0.0.1:{INTERNAL_PORT}/about"][0]["Host"].endswith(":5000")
