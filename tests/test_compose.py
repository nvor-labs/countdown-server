"""docker-compose.yml: what of countdown-server runs in Docker on a host, beside its cluster (nvor-labs/cluster)."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests import staged_compose

ROOT = Path(__file__).parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
# What the deploy writes into each secrets file, per target: the OpenBao values it fetches.
SECRETS_MAP = json.loads((ROOT / "secrets-map.json").read_text())
# The ways in to what the cluster runs, and the port of the host it takes each on.
WAYS_IN = {"victoria-logs": "15003", "victoria-metrics": "15004", "mosquitto": "15005"}
MQTT = {"mosquitto", "mosquitto-tailnet", "telegraf"}
ALWAYS = {"countdown-pocket-id", "socket-proxy", "victoria-logs", "victoria-metrics"}


def _env_files(service: dict) -> list[str]:
    """Return the names of a service's env_files, the optional ones (`required: false`) included."""
    files = service.get("env_file", [])
    return [f if isinstance(f, str) else f["path"] for f in ([files] if isinstance(files, str) else files)]


def _mounts_of(volume: str) -> set[str]:
    """Return the services that mount the named volume `volume`."""
    return {
        name
        for name, service in COMPOSE["services"].items()
        if any(mount.split(":")[0] == volume for mount in service.get("volumes", []))
    }


def _networks(service: dict) -> set[str]:
    return set(service.get("networks") or ["default"])


def _staged(tmp_path: Path, target: str = "dev", *, mqtt: bool = True) -> dict[str, dict]:
    """Return the services Compose runs on `target`, of the file as a deploy stages it."""
    staged_compose.needs("compose", "version")
    staged_compose.stage(tmp_path, target, secret="secret", mqtt=mqtt)
    return json.loads(staged_compose.compose(tmp_path, "config", "--format", "json"))["services"]


def test_nothing_the_cluster_has_runs_in_compose_too():
    """Two brokers with the database open could corrupt it: of what the cluster runs there are only ways in here."""
    assert set(COMPOSE["services"]) == ALWAYS | MQTT
    upstream = ("docker.io/alpine/socat:", "docker.io/library/alpine:", "docker.io/library/telegraf:")
    for name, service in COMPOSE["services"].items():
        assert service["image"].startswith((*upstream, "docker.io/tecnativa/docker-socket-proxy:")), name


@pytest.mark.parametrize("is_on", [True, False], ids=["mqtt", "no mqtt"])
@pytest.mark.parametrize("target", ["dev", "prod"])
def test_compose_takes_the_file_with_the_env_files_the_deploy_fetches(tmp_path, target, is_on):
    """An env file that isn't there fails the deploy: with MQTT off there's no password, and nothing that needs it."""
    services = _staged(tmp_path, target, mqtt=is_on)

    assert set(services) == (ALWAYS | MQTT if is_on else ALWAYS)


def test_a_deploy_fetches_only_the_secrets_a_service_here_reads():
    """The rest are the cluster's, which has them from OpenBao itself."""
    read = {env_file for service in COMPOSE["services"].values() for env_file in _env_files(service)}
    for target, files in SECRETS_MAP.items():
        assert set(files) == read, target


def test_only_telegraf_has_its_mqtt_password(tmp_path):
    """The ways in to Mosquitto have none: Mosquitto asks for one."""
    services = COMPOSE["services"]
    assert {name for name, service in services.items() if _env_files(service)} == {"telegraf"}
    assert _env_files(services["telegraf"]) == ["mqtt-telegraf.env"]
    for target, files in SECRETS_MAP.items():
        assert set(files["mqtt-telegraf.env"]) == {"MQTT_TELEGRAF_PASSWORD"}, target
    with_a_secret = {
        name for name, service in _staged(tmp_path).items() if "secret" in json.dumps(service.get("environment", {}))
    }
    assert with_a_secret == {"telegraf"}


def test_a_release_that_would_start_a_broker_here_is_refused(tmp_path):
    """One from before the broker's services left the compose file: the cluster's has the database open."""
    release, project = tmp_path / "release", tmp_path / "project"
    (release / "config").mkdir(parents=True)
    project.mkdir()
    (release / "docker-compose.yml").write_text("services:\n  countdown-server:\n    image: example\n")
    (release / "config" / "dev.env").write_text((ROOT / "config" / "dev.env").read_text())

    result = subprocess.run(  # noqa: S603 -- the repository's own script
        [str(ROOT / "scripts" / "deploy-context.sh"), "dev", "v1.0.0", str(tmp_path / "secrets")],
        env={
            **os.environ,
            "RELEASE_DIR": str(release),
            "PROJECT_DIR": str(project),
            # Nothing is there: the script must stop before it asks Docker for anything.
            "DOCKER_HOST": f"unix://{tmp_path}/no-docker.sock",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert result.returncode == 1
    assert "v1.0.0 would start another here" in result.stderr
    assert not (project / ".env").exists()


def test_every_healthcheck_probes_each_second_until_the_service_is_up():
    """So the deploy's `--wait` sees a service is healthy as soon as it is, not at its next interval."""
    healthchecks = {
        name: service["healthcheck"]
        for name, service in COMPOSE["services"].items()
        if not service.get("healthcheck", {"disable": True}).get("disable")
    }
    assert set(healthchecks) == {*WAYS_IN, "mosquitto-tailnet", "socket-proxy"}
    assert {name: h.get("start_interval") for name, h in healthchecks.items()} == dict.fromkeys(healthchecks, "1s")


def test_each_way_in_goes_to_a_port_of_its_own_and_keeps_nothing(tmp_path):
    services = _staged(tmp_path)

    for name, port in WAYS_IN.items():
        service = services[name]
        assert service["image"].startswith("docker.io/alpine/socat:"), name
        assert set(re.findall(r"TCP4:172\.17\.0\.1:(\d+)", json.dumps(service))) == {port}, name
        assert not {"tmpfs", "environment", "depends_on", "labels"} & set(service), name
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        # But the socket, for Mosquitto's.
        assert ("volumes" in service) == (name == "mosquitto"), name


def test_the_way_in_to_mosquitto_takes_telegraf_and_the_tailnet(tmp_path):
    """It has none of Mosquitto's passwords or messages, only the socket mosquitto-tailnet connects to."""
    service = _staged(tmp_path)["mosquitto"]

    assert [volume["source"] for volume in service["volumes"]] == ["mosquitto_socket"]
    script = service["entrypoint"][-1]
    assert "TCP4-LISTEN:1883," in script
    assert "UNIX-LISTEN:/run/mosquitto/mosquitto.sock," in script
    assert _mounts_of("mosquitto_socket") == {"mosquitto", "mosquitto-tailnet"}


def test_pocket_ids_volume_stays_in_use(tmp_path):
    """Docker's `volume prune` removes a volume no container has, and this one has every passkey."""
    service = _staged(tmp_path)["countdown-pocket-id"]

    assert service["entrypoint"] == ["sleep", "infinity"]
    assert not {"environment", "labels", "ports"} & set(service)
    volumes = service["volumes"]
    assert [(volume["source"], volume["read_only"]) for volume in volumes] == [("pocket_id_data", True)]
    assert COMPOSE["volumes"]["pocket_id_data"] == {"name": "pocket_id_data"}


def test_what_runs_in_compose_is_published_to_the_host_alone(tmp_path):
    """On loopback, for what is on the host's network: nothing here is on a public address."""
    published = {
        name: [(port["host_ip"], port["published"]) for port in service["ports"]]
        for name, service in _staged(tmp_path).items()
        if "ports" in service
    }

    assert published == {"victoria-logs": [("127.0.0.1", "9428")], "victoria-metrics": [("127.0.0.1", "8428")]}


def test_no_host_path_is_mounted_but_the_docker_socket():
    """A host path in a mount is read on the host, not on the runner the deploy runs from: only the socket is there."""
    mounts = {
        (name, mount)
        for name, service in COMPOSE["services"].items()
        for mount in service.get("volumes", [])
        if mount.startswith((".", "/"))
    }
    assert mounts == {("socket-proxy", "/var/run/docker.sock:/var/run/docker.sock:ro")}


def test_what_is_for_devi_runs_only_in_its_profile_and_nothing_else_waits_for_it():
    """Off unless deploy-context.sh turns its profile on (MQTT), and the rest starts whatever becomes of it."""
    services = COMPOSE["services"]
    assert {name for name, service in services.items() if service.get("profiles") == ["mqtt"]} == MQTT
    assert {name for name, service in services.items() if "profiles" not in service} == ALWAYS
    for name, service in services.items():
        assert name in MQTT or not MQTT & set(service.get("depends_on", [])), name
    assert _networks(services["mosquitto"]) == {"default"}


def test_telegraf_reads_docker_through_the_socket_proxy_and_publishes_to_mosquitto_as_its_user():
    telegraf = COMPOSE["services"]["telegraf"]
    config = COMPOSE["services"]["telegraf"]["entrypoint"][-1]
    assert not any("docker.sock" in mount for mount in telegraf.get("volumes", []))
    assert _networks(telegraf) == {"default", "socket"}
    assert 'endpoint = "tcp://socket-proxy:2375"' in config
    assert 'servers = ["tcp://mosquitto:1883"]' in config
    assert 'username = "telegraf"' in config
    # `$$` so Compose leaves it, and a quoted heredoc so the shell does: Telegraf fills it from its environment.
    assert 'password = "$${MQTT_TELEGRAF_PASSWORD}"' in config
    assert "<<'EOF'" in config


def test_no_read_only_service_takes_a_compose_config():
    """Compose copies a config into the container, which a read-only one refuses: the deploy fails on it."""
    for name, service in COMPOSE["services"].items():
        assert not (service.get("read_only") and service.get("configs")), name


def test_telegraf_tags_nothing_but_compose_labels():
    """It reads every container on the host, and another project's labels or environment can hold its secrets."""
    config = COMPOSE["services"]["telegraf"]["entrypoint"][-1]
    assert 'docker_label_include = ["com.docker.compose.project", "com.docker.compose.service"]' in config
    assert "tag_env = []" in config


def test_the_way_in_from_the_tailnet_has_no_secrets_and_publishes_nothing():
    listener = COMPOSE["services"]["mosquitto-tailnet"]
    assert not {"env_file", "environment", "ports", "labels"} & set(listener)
    assert listener["network_mode"] == "host"
    assert listener["cap_drop"] == ["ALL"]
    assert listener["read_only"] is True
    assert _mounts_of("mosquitto_socket") == {"mosquitto", "mosquitto-tailnet"}


def _tailnet_listener(tmp_path: Path, ip: str) -> str:
    """Run mosquitto-tailnet's script with stand-ins: `ip` is a shell script, and socat prints what it's asked for."""
    # Its sleep, so that waiting takes no time.
    for name, script in {"ip": ip, "socat": 'echo "socat $*"', "sleep": 'echo "sleep $*"'}.items():
        command = tmp_path / name
        command.write_text(f"#!/bin/sh\n{script}\n")
        command.chmod(0o755)
    shell, flag, script = COMPOSE["services"]["mosquitto-tailnet"]["entrypoint"]
    return subprocess.run(  # noqa: S603 -- the compose file's own command
        [shell, flag, script.replace("$$", "$")],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "STATE": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout


# What busybox's `ip -4 -o addr show dev tailscale0` says, and that there's no such interface.
ON_THE_TAILNET = "echo '7: tailscale0    inet 192.0.2.7/32 scope global tailscale0        valid_lft forever'"
NOT_YET = "echo no such device >&2"


def test_the_listener_binds_the_hosts_tailscale_address_and_no_other(tmp_path):
    listened = [line for line in _tailnet_listener(tmp_path, ON_THE_TAILNET).splitlines() if line[:6] == "socat "]

    assert len(listened) == 1
    *_, listen, connect = listened[0].split()
    assert listen.split(",")[:2] == ["TCP4-LISTEN:1883", "bind=192.0.2.7"]
    assert connect.startswith("UNIX-CONNECT:/run/mosquitto/")


@pytest.mark.parametrize("before", [NOT_YET, "true"], ids=["no interface", "no address"])
def test_the_listener_waits_for_tailscale_to_be_up(tmp_path, before):
    """At boot, say, Docker can start before tailscaled: it binds nothing until the address is there."""
    ip = f'if [ ! -e "$STATE/up" ]; then touch "$STATE/up"; {before}; else {ON_THE_TAILNET}; fi'

    lines = _tailnet_listener(tmp_path, ip).splitlines()

    assert [line.split()[0] for line in lines if line.split()[0] in {"sleep", "socat"}] == ["sleep", "socat"]


@pytest.mark.parametrize(
    ("listening", "is_healthy"),
    [
        ("192.0.2.7:1883", True),
        # Not up yet, and others' ports: the same one elsewhere, and one that only starts the same.
        ("", False),
        ("127.0.0.1:1883", False),
        ("192.0.2.7:18830", False),
    ],
)
def test_the_way_in_from_the_tailnet_is_healthy_once_it_listens(tmp_path, listening, is_healthy):
    """Whether or not the cluster's Mosquitto answers, as the other ways in are: a deploy doesn't depend on it.

    It connects to nothing, so it asks the same whatever is behind the port.
    """
    kind, script = _staged(tmp_path)["mosquitto-tailnet"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    netstat = f'[ "$*" = "-ltn" ] && echo "tcp        0      0 {listening}          0.0.0.0:*               LISTEN"'
    for name, stand_in in {"ip": ON_THE_TAILNET, "netstat": netstat, "socat": "exit 1", "nc": "exit 1"}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{stand_in}\n")
        (tmp_path / name).chmod(0o755)

    result = subprocess.run(  # noqa: S603 -- the compose file's own command
        ["/bin/sh", "-c", script.replace("$$", "$")],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        check=False,
        timeout=20,
    )

    assert (result.returncode == 0) == is_healthy
