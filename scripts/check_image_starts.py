"""Start the broker's image the way docker-compose.yml runs it, and fail if any of its services can't start.

    python3 scripts/check_image_starts.py <image>

The image job in .github/workflows/tests.yml runs this on the broker image it has just built. Every service in
docker-compose.yml on the broker's image gets a container with that service's command, environment, network and data
directory (read-only where compose mounts it so), and dummy values for the secrets in its env_files. The broker
(gunicorn, which reads gunicorn.conf.py and runs its hooks) has to answer GET /about and each provider has to log that
it has started; then each has to stop cleanly on SIGTERM, as `docker compose stop` stops it, having logged nothing at
error level. There's no Redis: what they write is lost and logged, as on a host whose Redis is down. Once the broker
is up, its internal port (5001, broker/internal_auth.py) has to answer the internal API, and 404 for anything else, even
to a Host header naming the main port: this is where real gunicorn shows the port check reads the socket's port.

Standard library only, as it runs on the CI runner's own Python: 3.12 on Ubuntu 24.04, which evaluates annotations as
it defines a function, so none here may name a TYPE_CHECKING import. The image's PyYAML reads docker-compose.yml.
"""

import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE_NAME = "ghcr.io/nvor-labs/countdown-server"

# How each service on the broker's image shows it has started: a URL that answers 200, or a line it logs once it's
# running (and handles SIGTERM). In start order: the broker first, as it creates and migrates the database, and the
# provider asks its internal API for what's in it. The check fails on a service compose has and this hasn't, so a new
# one gets a line here.
STARTED = {
    "countdown-server": "http://127.0.0.1:5000/about",
    "bikes-map-provider": "Starting the bikes map provider",
}

# Stand-ins for what the deploy fetches from OpenBao into each env_file: the secrets broker.create_app() can't start
# without, and the provider's Redis password and internal API token. Leaving out the optional ones keeps what they turn
# on off.
ENV_FILES = {
    "broker.env": {
        "FLASK_SECRET_KEY": "ci",
        "SPOTIFY_CLIENT_ID": "ci",
        "SPOTIFY_CLIENT_SECRET": "ci",
        "CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),  # a Fernet key
    },
    "redis.env": {"REDIS_PASSWORD": "ci"},
    # The token the providers call the broker's internal API with (broker/internal_auth.py).
    "internal.env": {"INTERNAL_API_TOKEN": "ci"},
    # What the broker publishes the tablets' states to Mosquitto with. It connects with the first one, so never here.
    "mqtt.env": {"MQTT_PASSWORD": "ci"},
}

# And the real settings, which aren't secret: dev's, as the other environments' have the same keys.
SETTINGS_ENV = ROOT / "config" / "dev.env"

# The broker's internal port, for the providers (on loopback, as this runs them on the host's network): the internal API
# answers there (with internal.env's stand-in token), and nothing else does, whatever the Host header says.
INTERNAL_LISTENER = {
    "http://127.0.0.1:5001/internal/providers/developer/targets": (
        {"Authorization": "Bearer ci"},
        HTTPStatus.OK,
    ),
    "http://127.0.0.1:5001/about": ({"Host": "127.0.0.1:5000"}, HTTPStatus.NOT_FOUND),
}

START_TIMEOUT_S = 60
STOP_TIMEOUT_S = 20
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# The JSON log lines' `level`s (broker/log_format.py) that fail the check.
FAILED_LEVELS = {"error", "fatal"}


class CheckFailedError(Exception):
    """A service didn't start, or didn't stop cleanly."""


def run_docker(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a docker command, whatever its exit status."""
    # The arguments come from this file and docker-compose.yml.
    return subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, check=False)  # noqa: S603, S607


def docker(*args: str, stdin: str | None = None) -> str:
    """Run a docker command and return its stdout; raise CheckFailedError if it fails."""
    result = run_docker(*args, stdin=stdin)
    if result.returncode != 0:
        msg = f"docker {shlex.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
        raise CheckFailedError(msg)
    return result.stdout


def compose_services(image: str) -> dict[str, dict]:
    """Return docker-compose.yml's services that run the broker's image, as the image's own PyYAML reads them."""
    to_json = "import json, sys, yaml; json.dump(yaml.safe_load(sys.stdin), sys.stdout)"
    compose_yaml = (ROOT / "docker-compose.yml").read_text()
    compose = json.loads(docker("run", "--rm", "--interactive", image, "python", "-c", to_json, stdin=compose_yaml))
    return {
        name: service
        for name, service in compose["services"].items()
        if service.get("image", "").split(":")[0] == IMAGE_NAME
    }


# The compose file's named volumes this can start a service with, each as a directory in the deploy directory (a bind
# on the host, like the real one).
VOLUME_DIRECTORIES = {
    "broker_data": "./data",
    "db_viewer_snapshot": "./db-viewer",
    "countdown_wizard": "./wizard",
    "countdown_bikes_map": "./bikes-map",
}


def run_options(name: str, service: dict, deploy_dir: Path) -> list[str]:
    """Return the `docker run` options that start `service` as compose does, with `deploy_dir` as compose's ./."""
    options = ["--detach", "--name", container(name)]
    # Compose puts the services on its networks, where Redis is `redis`. Here the host's network, so that the broker
    # answers on 127.0.0.1:5000, and `redis` is loopback, where nothing listens: as on a host whose Redis is down.
    options += ["--network", service.get("network_mode", "host"), "--add-host", "redis:127.0.0.1"]
    env_files = service.get("env_file", [])
    for entry in [env_files] if isinstance(env_files, str) else env_files:
        # An optional one (`required: false`) is a mapping.
        env_file = entry if isinstance(entry, str) else entry["path"]
        if env_file == "settings.env":
            options += [f"--env={key}={value}" for key, value in settings().items()]
            continue
        if env_file not in ENV_FILES:
            msg = f"{name}: no stand-ins for the secrets in its env_file {env_file}; add them to ENV_FILES"
            raise CheckFailedError(msg)
        options += [f"--env={key}={value}" for key, value in ENV_FILES[env_file].items()]
    environment = service.get("environment", {})
    pairs = environment.items() if isinstance(environment, dict) else (item.split("=", 1) for item in environment)
    options += [f"--env={key}={value}" for key, value in pairs]
    for volume in service.get("volumes", []):
        source, _, target = volume.partition(":")
        source = VOLUME_DIRECTORIES.get(source, source)
        if not source.startswith("./"):
            msg = f"{name}: can't mount {volume}, only ./... or one of {sorted(VOLUME_DIRECTORIES)}"
            raise CheckFailedError(msg)
        (deploy_dir / source).mkdir(parents=True, exist_ok=True)
        # For the image's user, whom a deploy gives the real one (deploy-context.sh).
        (deploy_dir / source).chmod(0o777)
        options += ["--volume", f"{deploy_dir / source}:{target}"]
    return options


def settings() -> dict[str, str]:
    """Return the settings a host's settings.env has, from config/dev.env."""
    lines = (line for line in SETTINGS_ENV.read_text().splitlines() if line and not line.startswith("#"))
    return dict(line.split("=", 1) for line in lines)


def command(service: dict) -> list[str]:
    """Return the service's command, as arguments."""
    value = service.get("command", [])
    return shlex.split(value) if isinstance(value, str) else list(value)


def container(name: str) -> str:
    """Name the container the check runs `name` in."""
    return f"check-{name}"


def logs(name: str) -> str:
    """Return everything the service's container has written, stdout and stderr together."""
    result = run_docker("logs", container(name))
    return result.stdout + result.stderr


def has_started(name: str, started: str) -> bool:
    """Return whether the service shows it has started: its URL answers 200, or it has logged its line."""
    if not started.startswith("http://"):
        return started in logs(name)
    try:
        # Straight to it, never through a proxy the environment names.
        with DIRECT.open(started, timeout=2) as response:
            return response.status == HTTPStatus.OK
    except OSError:  # refused while it starts, or an HTTP error
        return False


def wait_until_started(name: str, started: str) -> None:
    """Wait for the service to show it has started; raise if its container exits first, or it takes too long."""
    deadline = time.monotonic() + START_TIMEOUT_S
    while not has_started(name, started):
        if docker("inspect", "--format", "{{.State.Running}}", container(name)).strip() != "true":
            last_lines = [line for line in logs(name).splitlines() if line.strip()][-3:]
            msg = f"{name} exited before it started: {' | '.join(last_lines)}"
            raise CheckFailedError(msg)
        if time.monotonic() > deadline:
            msg = f"{name} didn't start within {START_TIMEOUT_S}s (waiting for {started})"
            raise CheckFailedError(msg)
        time.sleep(0.5)


def status_of(url: str, headers: dict[str, str]) -> int:
    """Return the HTTP status `url` answers with, given `headers`."""
    try:
        with DIRECT.open(urllib.request.Request(url, headers=headers), timeout=5) as response:  # noqa: S310
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def check_internal_listener() -> list[str]:
    """Return what's wrong with what the broker's internal port answers: nothing if it's only the internal API."""
    problems = []
    for url, (headers, expected) in INTERNAL_LISTENER.items():
        try:
            status = status_of(url, headers)
        except OSError as e:
            problems.append(f"countdown-server's internal port didn't answer {url}: {e}")
            continue
        if status != expected:
            problems.append(f"countdown-server's internal port answered {url} with {status}, not {int(expected)}")
    return problems


def failed_lines(output: str) -> list[str]:
    """Return the JSON log lines whose `level` is in FAILED_LEVELS."""
    failed = []
    for line in output.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("level") in FAILED_LEVELS:
            failed.append(line)
    return failed


def report(name: str) -> list[str]:
    """Print the service's logs, and return what's wrong with how it ran: nothing if it started and stopped cleanly."""
    try:
        state = json.loads(docker("inspect", "--format", "{{json .State}}", container(name)))
    except CheckFailedError:
        return []  # never made: the error that ended the check says why
    output = logs(name)
    print(f"::group::{name}'s logs\n{output}\n::endgroup::", flush=True)
    problems = []
    if state["Running"]:
        problems.append(f"{name} was still running when the check ended")
    elif state["ExitCode"] != 0:
        problems.append(f"{name} exited with {state['ExitCode']}, not 0")
    problems += [f"{name} logged: {line}" for line in failed_lines(output)]
    return problems


def check(image: str) -> list[str]:
    """Start every service on `image`, then stop them; return what went wrong (nothing if they all ran cleanly)."""
    services = compose_services(image)
    if services.keys() != STARTED.keys():
        missing, stale = sorted(services.keys() - STARTED.keys()), sorted(STARTED.keys() - services.keys())
        return [f"STARTED doesn't match docker-compose.yml's services on {IMAGE_NAME}: add {missing}, drop {stale}"]
    problems = []
    made = []
    # What the containers write there is their user's; a leftover file mustn't hide the result.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as deploy_dir:
        try:
            for name, started in STARTED.items():
                options = run_options(name, services[name], Path(deploy_dir))
                made.append(name)
                docker("run", *options, image, *command(services[name]))
                print(f"Started {name}, waiting for {started}", flush=True)
                wait_until_started(name, started)
                if name == "countdown-server":
                    problems += check_internal_listener()
        except CheckFailedError as e:
            problems.append(str(e))
        finally:
            # Whether or not they all started, so each one's exit status says how it stops.
            if made:
                print("Stopping them, as `docker compose stop` does", flush=True)
                run_docker("stop", "--time", str(STOP_TIMEOUT_S), *map(container, made))
            for name in made:
                problems += report(name)
                run_docker("rm", "--force", container(name))
    return problems


def main() -> None:
    """Check the image named on the command line."""
    if len(sys.argv) != 2:  # noqa: PLR2004
        sys.exit(f"usage: {sys.argv[0]} <image>")
    try:
        problems = check(sys.argv[1])
    except CheckFailedError as e:
        problems = [str(e)]
    for problem in problems:
        print(f"::error::{problem}", flush=True)
    if problems:
        sys.exit(1)
    print(f"Every service on the image started, and stopped cleanly: {', '.join(STARTED)}")


if __name__ == "__main__":
    main()
