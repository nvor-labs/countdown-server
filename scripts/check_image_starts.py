"""Start the broker's image the way the cluster runs it, and fail if any of its services can't start.

    uv run python -m scripts.check_image_starts <image>

The image job in .github/workflows/tests.yml runs this on the image it has just built. Every Deployment on this image in
the cluster's countdown/ (scripts/cluster_manifests.py) gets a container with the arguments, environment, volumes and
security settings its manifest gives it, and stand-ins for its secrets. The broker (gunicorn, which reads
gunicorn.conf.py and runs its hooks) has to pass its readiness probe, and the bikes map provider to log that it has
started. Then each has to stop cleanly on SIGTERM within its pod's time, having logged nothing at error level.

Nothing outside is reached: every host their environment names is this machine, where only the broker listens. So
there's no Redis, and what they write to it is lost and logged, as on a cluster whose Redis is down.

Once the broker is up, its internal port (5001, broker/internal_auth.py) has to answer the internal API, and 404 for
anything else, even to a Host header naming the main port: this is where real gunicorn shows the port check reads the
socket's port.

They run on the host's network, on the ports the cluster uses (5000 and 5001), so this is for CI's runner, or another
Linux machine with those free.
"""

import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path

from scripts import cluster_manifests

IMAGE_NAME = "ghcr.io/nvor-labs/countdown-server"
BROKER = "countdown-server"

# What a service without a readiness probe logs once it's running (and handles SIGTERM). The check fails on a new one
# without either, so it gets a line here.
STARTED = {"bikes-map-provider": "Starting the bikes map provider"}

# Every secret's value: a throwaway key of the form CREDENTIAL_ENCRYPTION_KEY needs (Fernet's), which does for the rest.
STAND_IN = "Y2ktY2ktY2ktY2ktY2ktY2ktY2ktY2ktY2ktY2ktY2k="

# What the broker's internal port answers: the internal API, to who has the token, and nothing else, whatever the Host
# header says.
INTERNAL_LISTENER = {
    "http://127.0.0.1:5001/internal/providers/developer/targets": (
        {"Authorization": f"Bearer {STAND_IN}"},
        HTTPStatus.OK,
    ),
    "http://127.0.0.1:5001/about": ({"Host": "127.0.0.1:5000"}, HTTPStatus.NOT_FOUND),
}

START_TIMEOUT_S = 60
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# The JSON log lines' `level`s (broker/log_format.py) that fail the check.
FAILED_LEVELS = {"error", "fatal"}


class CheckFailedError(Exception):
    """A service didn't start, or didn't stop cleanly."""


def run_docker(*args: str) -> subprocess.CompletedProcess[str]:
    """Run a docker command, whatever its exit status."""
    # The arguments come from this file and the cluster's manifests.
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607


def docker(*args: str) -> str:
    """Run a docker command and return its stdout; raise CheckFailedError if it fails."""
    result = run_docker(*args)
    if result.returncode != 0:
        msg = f"docker {shlex.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
        raise CheckFailedError(msg)
    return result.stdout


def services(objects: list[dict]) -> dict[str, tuple[dict, dict]]:
    """Return the pod and the container of each workload that runs this repository's image, by the workload's name."""
    return {
        thing["metadata"]["name"]: (cluster_manifests.pod_of(thing), container)
        for thing in objects
        if "template" in thing.get("spec", {})
        for container in cluster_manifests.pod_of(thing)["containers"]
        if container["image"].split(":")[0] == IMAGE_NAME
    }


def hosts(environment: dict[str, str]) -> set[str]:
    """Return every host the environment names (but for addresses in numbers), in a URL or as a *_HOST."""
    named = {value for name, value in environment.items() if name.endswith("_HOST")}
    return named | {host for value in environment.values() for host in re.findall(r"\w+://([a-z][\w.-]*)", value)}


def container_name(name: str) -> str:
    """Name the container the check runs `name` in."""
    return f"check-{name}"


def logs(name: str) -> str:
    """Return everything the service's container has written, stdout and stderr together."""
    result = run_docker("logs", container_name(name))
    return result.stdout + result.stderr


def started(name: str, container: dict) -> bool:
    """Return whether the service has started: its readiness probe passes, or it has logged its line."""
    if "readinessProbe" not in container:
        return STARTED[name] in logs(name)
    probe = container["readinessProbe"]["httpGet"]
    try:
        # Straight to it, never through a proxy the environment names.
        with DIRECT.open(f"http://127.0.0.1:{probe['port']}{probe['path']}", timeout=2) as response:
            return response.status == HTTPStatus.OK
    except OSError:  # refused while it starts, or an HTTP error
        return False


def wait_until_started(name: str, container: dict) -> None:
    """Wait for the service to start; raise if its container exits first, or it takes too long."""
    deadline = time.monotonic() + START_TIMEOUT_S
    while not started(name, container):
        if docker("inspect", "--format", "{{.State.Running}}", container_name(name)).strip() != "true":
            last_lines = [line for line in logs(name).splitlines() if line.strip()][-3:]
            msg = f"{name} exited before it started: {' | '.join(last_lines)}"
            raise CheckFailedError(msg)
        if time.monotonic() > deadline:
            msg = f"{name} didn't start within {START_TIMEOUT_S}s"
            raise CheckFailedError(msg)
        time.sleep(0.2)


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
            problems.append(f"{BROKER}'s internal port didn't answer {url}: {e}")
            continue
        if status != expected:
            problems.append(f"{BROKER}'s internal port answered {url} with {status}, not {int(expected)}")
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
        state = json.loads(docker("inspect", "--format", "{{json .State}}", container_name(name)))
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


def start(name: str, image: str, service: tuple[dict, dict], secrets: dict, folder: Path) -> None:
    """Start the service's container as its manifest says, with every host it knows of this machine."""
    options, command = cluster_manifests.docker_run(*service, secrets, folder)
    known = sorted(hosts(cluster_manifests.environment(service[1], secrets)))
    options += [f"--add-host={host}:127.0.0.1" for host in known]
    docker("run", "--detach", "--name", container_name(name), "--network=host", *options, image, *command)
    print(f"Started {name}", flush=True)


def check(image: str) -> list[str]:
    """Start every service on `image`, then stop them; return what went wrong (nothing if they all ran cleanly)."""
    objects = cluster_manifests.read_folder("countdown")
    found = services(objects)
    if BROKER not in found:
        return [f"The cluster's countdown/ has no {BROKER} on {IMAGE_NAME}"]
    if unknown := [name for name, (_, made) in found.items() if "readinessProbe" not in made and name not in STARTED]:
        return [f"Nothing says when {unknown} have started: they have no readiness probe and no line in STARTED"]
    secrets = {name: dict.fromkeys(keys, STAND_IN) for name, keys in cluster_manifests.secret_keys(objects).items()}
    problems = []
    # What the containers write there is their user's; a leftover file mustn't hide the result.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        try:
            # All at once, as the cluster starts them.
            for name, service in found.items():
                start(name, image, service, secrets, Path(folder))
            for name, (_, container) in found.items():
                wait_until_started(name, container)
            problems += check_internal_listener()
        except CheckFailedError as e:
            problems.append(str(e))
        finally:
            # Whether or not they all started, so each one's exit status says how it stops.
            for name, (pod, _) in found.items():
                timeout = pod.get("terminationGracePeriodSeconds", cluster_manifests.STOP_TIMEOUT_S)
                run_docker("stop", "--time", str(timeout), container_name(name))
                problems += report(name)
                run_docker("rm", "--force", container_name(name))
    return problems


def main() -> None:
    """Check the image named on the command line."""
    if len(sys.argv) != 2:  # noqa: PLR2004
        sys.exit("usage: python -m scripts.check_image_starts <image>")
    try:
        problems = check(sys.argv[1])
    except (CheckFailedError, cluster_manifests.ManifestError, OSError) as e:
        problems = [str(e)]
    for problem in problems:
        print(f"::error::{problem}", flush=True)
    if problems:
        sys.exit(1)
    print("Every service on the image started, and stopped cleanly")


if __name__ == "__main__":
    main()
