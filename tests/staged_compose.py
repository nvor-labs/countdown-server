"""docker-compose.yml as a deploy stages it (scripts/deploy-context.sh), for the tests that ask Docker Compose of it."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# The compose profile each setting turns on, as deploy-context.sh has them (tests/test_config_envs.py checks).
PROFILES = {"EDGE_OWNED": "edge", "DB_VIEWER": "db-viewer", "REDIS_VIEWER": "redis-viewer", "MQTT": "mqtt"}


def needs(*command: str) -> None:
    """Skip the test unless `docker <command>` works: there's no Docker, say, or none is running."""
    if shutil.which("docker") is None or _docker(*command).returncode != 0:
        pytest.skip(f"no `docker {' '.join(command)}` here")


def stage(directory: Path, target: str, *, secret: str, mqtt: bool = True, in_cluster: bool = False) -> None:
    """Put the compose file in `directory` with `target`'s settings, and an env file for each its deploy fetches.

    Every secret is `secret`, in single quotes, in which Compose takes each character for itself. Without `mqtt`, as
    `target` would be with the setting MQTT off, and so its passwords out of secrets-map.json. With `in_cluster`, as it
    would be with IN_CLUSTER on, whatever its own setting is.
    """
    settings = (ROOT / "config" / f"{target}.env").read_text()
    settings = re.sub(r"(?m)^IN_CLUSTER=.*$", f"IN_CLUSTER={str(in_cluster).lower()}", settings)
    if not mqtt:
        settings = settings.replace("\nMQTT=true\n", "\nMQTT=false\n")
    values = dict(line.split("=", 1) for line in settings.splitlines() if line and not line.startswith("#"))
    profiles = ",".join(profile for setting, profile in PROFILES.items() if values[setting] == "true")
    (directory / "settings.env").write_text(settings)
    files = ["docker-compose.yml", *(["docker-compose.cluster.yml"] if in_cluster else [])]
    for file in files:
        (directory / file).write_text((ROOT / file).read_text())
    compose_file = f"COMPOSE_FILE={':'.join(files)}\n" if in_cluster else ""
    (directory / ".env").write_text(f"{settings}\nCOMPOSE_PROFILES={profiles}\n{compose_file}")
    for env_file, variables in json.loads((ROOT / "secrets-map.json").read_text())[target].items():
        if mqtt or env_file not in {"mqtt.env", "mqtt-telegraf.env", "mqtt-devi.env"}:
            (directory / env_file).write_text("".join(f"{name}='{secret}'\n" for name in variables))


def compose(directory: Path, *arguments: str) -> str:
    """Run `docker compose` on what's staged in `directory`; return its output, and fail the test if it fails."""
    result = _docker("compose", *arguments, cwd=directory)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _docker(*arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- the tests' own arguments
        ["docker", *arguments],  # noqa: S607
        cwd=cwd,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )
