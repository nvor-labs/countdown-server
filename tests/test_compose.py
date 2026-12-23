import json
import os
import re
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

from broker.clients.mqtt import MAX_PAYLOAD_BYTES
from broker.internal_auth import INTERNAL_PORT
from tests import staged_compose

ROOT = Path(__file__).parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
# What the deploy writes into each secrets file, per target: the OpenBao values it fetches.
SECRETS_MAP = json.loads((ROOT / "secrets-map.json").read_text())
# What broker.create_app() cannot start without: config.load() reads each of these with os.environ[...].
REQUIRED = re.findall(r'os\.environ\["(\w+)"\]', (ROOT / "broker" / "config.py").read_text())


def _env_files(service: dict) -> list[str]:
    """Return the names of a service's env_files, the optional ones (`required: false`) included."""
    files = service.get("env_file", [])
    return [f if isinstance(f, str) else f["path"] for f in ([files] if isinstance(files, str) else files)]


def _env_file_names(service: dict) -> set[str]:
    """Return the variables a service's env_files provide.

    Those are the variables secrets-map.json has for each secrets file in every target that has it (what the deploy
    writes), and for settings.env config/dev.env's (every environment's has the same).
    """
    names: set[str] = set()
    for env_file in _env_files(service):
        if env_file == "settings.env":
            names |= set(re.findall(r"^([A-Z][A-Z0-9_]*)=", (ROOT / "config" / "dev.env").read_text(), re.MULTILINE))
            continue
        per_target = [set(files[env_file]) for files in SECRETS_MAP.values() if env_file in files]
        assert per_target, f"{env_file} is in no target of secrets-map.json"
        names |= set.intersection(*per_target)
    return names


def test_the_broker_has_the_variables_it_needs():
    """A missing one crash-loops it on a KeyError once deployed."""
    broker = COMPOSE["services"]["countdown-server"]
    assert REQUIRED
    assert sorted(set(REQUIRED) - set(broker.get("environment", {})) - _env_file_names(broker)) == []


def _mounts_of(volume: str) -> set[str]:
    """Return the services that mount the named volume `volume`."""
    return {
        name
        for name, service in COMPOSE["services"].items()
        if any(mount.split(":")[0] == volume for mount in service.get("volumes", []))
    }


def test_only_the_broker_mounts_the_database():
    """The broker is the database's only owner: the providers ask it over its internal API (broker/routes/internal).

    So SQLite can run in WAL mode, which a reader on a read-only mount can't read, and no provider holds a lock the
    broker's writes wait for. Nor does the db-viewer: it reads the broker's copy (below).
    """
    assert _mounts_of("broker_data") == {"countdown-server"}
    assert "broker_data:/app/data" in COMPOSE["services"]["countdown-server"]["volumes"]


def test_no_provider_has_the_brokers_secrets_or_settings():
    """Only Redis's password and the internal API's token: the credentials and their key stay in the broker."""
    providers = _all_providers()
    assert set(providers) == {"bikes-map-provider"}
    assert {name: s.get("env_file") for name, s in providers.items()} == {
        name: ["redis.env", "internal.env"] for name in providers
    }
    assert not _mounts_of("broker_data") & set(providers)


def test_every_provider_starts_once_the_broker_and_redis_are_healthy():
    """Its first cycle asks the broker's internal API and writes to Redis, so it waits for both."""
    for name, service in _all_providers().items():
        assert service["depends_on"] == {
            "countdown-server": {"condition": "service_healthy"},
            "redis": {"condition": "service_healthy"},
        }, name


def test_the_database_is_a_named_volume_not_a_path_on_the_runner():
    """A host path in a mount is read on the runner, which the deploy runs from, so the data would have to be there."""
    mounts = [v for s in COMPOSE["services"].values() for v in s.get("volumes", [])]
    assert not [v for v in mounts if v.startswith((".", "/opt"))]
    assert "broker_data" in COMPOSE["volumes"]


def test_the_broker_has_a_healthcheck_so_a_deploy_waits_for_it():
    assert COMPOSE["services"]["countdown-server"]["healthcheck"]["test"][0] == "CMD"


def test_every_healthcheck_probes_each_second_until_the_service_is_up():
    """So the deploy's `--wait` sees a service is healthy as soon as it is, not at its next interval."""
    healthchecks = {name: s["healthcheck"] for name, s in COMPOSE["services"].items() if "healthcheck" in s}
    assert healthchecks
    assert {name: h.get("start_interval") for name, h in healthchecks.items()} == dict.fromkeys(healthchecks, "1s")


def test_the_broker_stops_by_itself_before_docker_would_kill_it():
    """Gunicorn's graceful_timeout ends a deploy's stop before stop_grace_period runs out and Docker sends SIGKILL."""
    graceful_timeout = runpy.run_path(str(ROOT / "gunicorn.conf.py"))["graceful_timeout"]
    stop_grace_period = COMPOSE["services"]["countdown-server"]["stop_grace_period"]
    assert graceful_timeout < int(stop_grace_period.removesuffix("s"))


def test_the_database_viewer_runs_only_in_its_profile_and_cannot_write():
    """Off unless deploy-context.sh turns its profile on (DB_VIEWER), and read-only twice: the mount and the flag.

    It reads the copy the broker makes for it (services/db_viewer.py), in a volume of its own, at the path the image's
    command opens (/app/data/broker.db): a WAL database can't be read on a read-only mount, and the live one is the
    broker's alone. It starts once the broker is healthy, which has made the first copy by then.
    """
    viewer = COMPOSE["services"]["db-viewer"]
    assert viewer["profiles"] == ["db-viewer"]
    assert viewer["volumes"] == ["db_viewer_snapshot:/app/data:ro"]
    assert "db_viewer_snapshot:/app/db-viewer" in COMPOSE["services"]["countdown-server"]["volumes"]
    assert _mounts_of("db_viewer_snapshot") == {"countdown-server", "db-viewer"}
    assert COMPOSE["volumes"]["db_viewer_snapshot"]["name"] == "db_viewer_snapshot"
    assert viewer["depends_on"] == {"countdown-server": {"condition": "service_healthy"}}
    assert "/app/data/broker.db" in (ROOT / "sqlite-web" / "Dockerfile").read_text()
    assert viewer["labels"]["caddy.import"] == "countdown_auth"
    assert viewer["labels"]["tinyauth.apps.db.oauth.groups"] == "admins"
    assert "--read-only" in (ROOT / "sqlite-web" / "Dockerfile").read_text()


def test_the_redis_viewer_runs_only_in_its_profile_behind_the_admins_login():
    """Off unless deploy-context.sh turns its profile on (REDIS_VIEWER), and only its one preconfigured connection."""
    viewer = COMPOSE["services"]["redis-viewer"]
    assert viewer["profiles"] == ["redis-viewer"]
    assert viewer["labels"]["caddy.import"] == "countdown_auth"
    assert viewer["labels"]["tinyauth.apps.redis.oauth.groups"] == "admins"
    assert viewer["environment"]["RI_REDIS_HOST"] == "redis"
    assert viewer["environment"]["RI_DATABASE_MANAGEMENT"] == "false"
    assert "REDIS_PASSWORD" in _env_file_names({"env_file": [viewer["env_file"]]})


def test_only_mosquitto_and_each_users_client_have_the_mqtt_passwords():
    """Each user's in an env file of its own: the broker has no need of Telegraf's or Devi's."""
    services = COMPOSE["services"].items()
    assert {name for name, service in services if "mqtt.env" in _env_files(service)} == {
        "countdown-server",
        "mosquitto",
    }
    assert {name for name, service in services if "mqtt-telegraf.env" in _env_files(service)} == {
        "mosquitto",
        "telegraf",
    }
    assert {name for name, service in services if "mqtt-devi.env" in _env_files(service)} == {"mosquitto"}
    assert _env_file_names({"env_file": ["mqtt.env"]}) == {"MQTT_PASSWORD"}
    assert _env_file_names({"env_file": ["mqtt-telegraf.env"]}) == {"MQTT_TELEGRAF_PASSWORD"}
    assert _env_file_names({"env_file": ["mqtt-devi.env"]}) == {"MQTT_DEVI_PASSWORD"}


def test_the_broker_publishes_to_mosquitto_by_its_name():
    broker, mosquitto = COMPOSE["services"]["countdown-server"], COMPOSE["services"]["mosquitto"]
    assert broker["environment"]["MQTT_HOST"] == mosquitto["container_name"] == "mosquitto"
    assert "default" in _networks(broker) & _networks(mosquitto)


@pytest.mark.parametrize("is_on", [True, False], ids=["mqtt", "no mqtt"])
@pytest.mark.parametrize("target", ["dev", "prod"])
def test_compose_takes_the_file_with_the_env_files_the_deploy_fetches(tmp_path, target, is_on):
    """An env file that isn't there fails the deploy, unless it's optional: with MQTT off there's no password for it."""
    staged_compose.needs("compose", "version")
    staged_compose.stage(tmp_path, target, secret="secret", mqtt=is_on)

    config = staged_compose.compose(tmp_path, "config", "--format", "json")

    services = json.loads(config)["services"]
    ours = {"mosquitto", "mosquitto-tailnet", "telegraf"}
    assert ours & set(services) == (ours if is_on else set())
    environment = services["countdown-server"]["environment"]
    assert environment["MQTT"] == ("true" if is_on else "false")
    assert ("MQTT_PASSWORD" in environment) == is_on
    assert "MQTT_TELEGRAF_PASSWORD" not in environment
    assert "MQTT_DEVI_PASSWORD" not in environment


WAYS_IN = ("countdown-server", "db-viewer", "redis-viewer", "victoria-logs", "victoria-metrics")
# The login's, with the port each is called on.
LOGIN = {"countdown-tinyauth": "3000", "countdown-pocket-id": "1411"}


def _in_cluster(tmp_path: Path) -> dict[str, dict]:
    """Return what Compose runs on dev, where the cluster has the rest."""
    staged_compose.needs("compose", "version")
    staged_compose.stage(tmp_path, "dev", secret="secret", in_cluster=True)
    return json.loads(staged_compose.compose(tmp_path, "config", "--format", "json"))["services"]


def test_nothing_the_cluster_has_runs_in_compose_too(tmp_path):
    """Two brokers with the database open could corrupt it: in the cluster's place there are only ways in to it."""
    services = _in_cluster(tmp_path)

    assert not {"bikes-map-provider", "fluent-bit-otlp", "redis"} & set(services)
    for name in WAYS_IN:
        service = services[name]
        assert service["image"].startswith("docker.io/alpine/socat:"), name
        assert not {"volumes", "tmpfs", "environment", "depends_on"} & set(service), name
        # Caddy and Tinyauth find what they did before: the same labels, and the port the labels send requests to.
        assert set(service["labels"]) == set(COMPOSE["services"][name]["labels"]), name
        assert "edge" in service["networks"], name
        port = re.search(r"TCP4-LISTEN:(\d+)", service["command"][0])
        assert port, name
        assert f"{{{{upstreams {port[1]}}}}}" in json.dumps(COMPOSE["services"][name]["labels"]), name


def test_each_way_in_goes_to_a_port_of_its_own(tmp_path):
    services = _in_cluster(tmp_path)

    commands = [json.dumps(services[name]) for name in (*WAYS_IN, "mosquitto", *LOGIN)]
    ports = [set(re.findall(r"TCP4:172\.17\.0\.1:(\d+)", command)) for command in commands]
    assert ports == [{"15000"}, {"15001"}, {"15002"}, {"15003"}, {"15004"}, {"15005"}, {"15006"}, {"15007"}]


def test_the_way_in_to_mosquitto_takes_telegraf_and_the_tailnet(tmp_path):
    """It has none of Mosquitto's passwords or messages, only the socket mosquitto-tailnet connects to."""
    service = _in_cluster(tmp_path)["mosquitto"]

    assert service["image"].startswith("docker.io/alpine/socat:")
    assert "environment" not in service
    assert [volume["source"] for volume in service["volumes"]] == ["mosquitto_socket"]
    script = service["entrypoint"][-1]
    assert "TCP4-LISTEN:1883," in script
    assert "UNIX-LISTEN:/run/mosquitto/mosquitto.sock," in script


def test_the_login_has_only_ways_in_and_pocket_ids_volume_stays_in_use(tmp_path):
    """Docker's `volume prune` removes a volume no container has, and this one has every passkey."""
    services = _in_cluster(tmp_path)

    for name, port in LOGIN.items():
        service = services[name]
        assert service["image"].startswith("docker.io/alpine/socat:"), name
        assert not {"environment", "depends_on"} & set(service), name
        assert set(service["labels"]) == set(COMPOSE["services"][name]["labels"]), name
        assert "edge" in service["networks"], name
        assert service["command"][0].startswith(f"TCP4-LISTEN:{port},"), name
    assert "volumes" not in services["countdown-tinyauth"]
    volumes = services["countdown-pocket-id"]["volumes"]
    assert [(volume["source"], volume["read_only"]) for volume in volumes] == [("pocket_id_data", True)]


def test_what_is_left_in_compose_is_published_to_the_host_alone(tmp_path):
    published = {
        name: [(port["host_ip"], port["published"]) for port in service["ports"]]
        for name, service in _in_cluster(tmp_path).items()
        if "ports" in service
    }

    assert published == {"victoria-logs": [("127.0.0.1", "9428")], "victoria-metrics": [("127.0.0.1", "8428")]}


def test_mosquitto_runs_only_in_its_profile_and_nothing_waits_for_it():
    """Off unless deploy-context.sh turns its profile on (MQTT), and the rest starts whatever becomes of it."""
    services = COMPOSE["services"]
    ours = {"mosquitto", "mosquitto-tailnet", "telegraf"}
    assert {name for name, service in services.items() if service.get("profiles") == ["mqtt"]} == ours
    for name, service in services.items():
        assert name in ours or not ours & set(service.get("depends_on", [])), name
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


def test_mosquittos_messages_are_in_a_volume():
    assert "mosquitto_data:/mosquitto/data" in COMPOSE["services"]["mosquitto"]["volumes"]
    assert _mounts_of("mosquitto_data") == {"mosquitto"}


def test_mosquitto_takes_every_message_the_broker_sends():
    """The broker drops what is over its own limit; Mosquitto would cut it off for what is over this one."""
    [limit] = re.findall(r"max_packet_size (\d+)", COMPOSE["services"]["mosquitto"]["entrypoint"][-1])
    # The topic and the rest of the packet are well under a kilobyte.
    assert int(limit) >= MAX_PAYLOAD_BYTES + 1024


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
def test_on_dev_the_way_in_from_the_tailnet_is_healthy_once_it_listens(tmp_path, listening, is_healthy):
    """Whether or not the cluster's Mosquitto answers, as the other ways in are: a deploy doesn't depend on it.

    It connects to nothing, so it asks the same whatever is behind the port.
    """
    kind, script = _in_cluster(tmp_path)["mosquitto-tailnet"]["healthcheck"]["test"]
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


def test_caddy_has_every_variable_the_labels_read_from_its_environment():
    """Caddy fills a `{env.NAME}` placeholder in the labels from its own environment, and an unset one is empty.

    An empty ingest token makes the bearer match `Authorization "Bearer "`, so the ingest routes would refuse every
    sender.
    """
    labels = [str(value) for service in COMPOSE["services"].values() for value in service.get("labels", {}).values()]
    placeholders = {name for value in labels for name in re.findall(r"\{env\.(\w+)\}", value)}
    caddy = COMPOSE["services"]["caddy"]
    assert placeholders
    assert placeholders - set(caddy.get("environment", {})) - _env_file_names(caddy) == set()


def _all_providers() -> dict[str, dict]:
    """Return every provider: the services run with `python -m broker.providers.<name>`."""
    return {
        name: service
        for name, service in COMPOSE["services"].items()
        if (service.get("command") or [])[:2] == ["python", "-m"]
        and service["command"][2].startswith("broker.providers.")
    }


def _networks(service: dict) -> set[str]:
    return set(service.get("networks") or ["default"])


def test_the_broker_and_every_provider_have_the_internal_api_token():
    """The broker checks it on /internal/*, and the providers send it (broker/providers/internal_client.py)."""
    providers = _all_providers()
    assert providers
    for name, service in {"countdown-server": COMPOSE["services"]["countdown-server"], **providers}.items():
        assert "INTERNAL_API_TOKEN" in _env_file_names(service), name


def test_every_provider_reaches_the_broker_by_its_name_on_a_shared_network():
    broker = COMPOSE["services"]["countdown-server"]
    assert broker["container_name"] == "countdown-server"
    assert "0.0.0.0:5000" in broker["command"]
    for name, service in _all_providers().items():
        assert service["environment"]["BROKER_INTERNAL_URL"] == f"http://countdown-server:{INTERNAL_PORT}", name
        assert service["environment"]["REDIS_URL"] == "redis://redis:6379/0", name
        assert _networks(service) & _networks(broker), name


def _published_ports(service: dict) -> list[tuple[str, str, str]]:
    """Return a service's published ports as (host address, host port, container port), the address "" for all."""
    published = []
    for mapping in service.get("ports", []):
        parts = str(mapping).split("/")[0].split(":")
        address = parts[0] if len(parts) == 3 else ""
        published.append((address, parts[-2] if len(parts) > 1 else parts[-1], parts[-1]))
    return published


def test_the_broker_listens_on_its_main_port_and_on_the_internal_one():
    """Gunicorn's second listener, which answers only /internal/* (internal_auth.OnlyInternalOnItsPort)."""
    command = COMPOSE["services"]["countdown-server"]["command"]
    binds = [command[i + 1] for i, argument in enumerate(command) if argument == "--bind"]
    assert binds == ["0.0.0.0:5000", f"0.0.0.0:{INTERNAL_PORT}"]


def test_only_caddy_and_the_victorias_publish_ports():
    """Caddy's are the site's, and the Victorias' are on loopback for the Fluent Bit on the host's network.

    The broker's, Redis's and fluent-bit-otlp's are reached by name, over the networks their callers share with them.
    """
    published = {
        name: {(address, container_port) for address, _, container_port in _published_ports(service)}
        for name, service in COMPOSE["services"].items()
        if service.get("ports")
    }
    assert published == {
        "caddy": {("", "80"), ("", "443")},
        "victoria-logs": {("127.0.0.1", "9428")},
        "victoria-metrics": {("127.0.0.1", "8428")},
    }


def test_the_brokers_healthcheck_asks_its_main_port():
    assert "http://127.0.0.1:5000/" in COMPOSE["services"]["countdown-server"]["healthcheck"]["test"][-1]


def test_countdowns_containers_reach_redis_the_broker_and_fluent_bit_by_name():
    """They join countdown_internal, which this project creates under a fixed name, and nothing else of it is there."""
    network = COMPOSE["networks"]["countdown_internal"]
    assert network == {"name": "countdown_internal"}
    shared = {name for name, service in COMPOSE["services"].items() if "countdown_internal" in _networks(service)}
    assert shared == {"redis", "countdown-server", "fluent-bit-otlp"}
    for name in shared:
        assert COMPOSE["services"][name]["container_name"] == name
        # Also on the project's own network, where the rest of it, and VictoriaMetrics, are.
        assert "default" in _networks(COMPOSE["services"][name]), name


def test_the_render_pools_metrics_go_to_victoriametrics_by_name():
    """fluent-bit-otlp's config is in the image it shares with fluent-bit, and takes OTLP off loopback."""
    service = COMPOSE["services"]["fluent-bit-otlp"]
    assert service["image"] == COMPOSE["services"]["fluent-bit"]["image"]
    assert service["command"] == ["--config=/fluent-bit/etc/otlp.yaml"]
    assert "otlp.yaml" in (ROOT / "fluent-bit" / "Dockerfile").read_text()
    pipeline = yaml.safe_load((ROOT / "fluent-bit" / "otlp.yaml").read_text())["pipeline"]
    assert [(i["name"], i["listen"], i["port"]) for i in pipeline["inputs"]] == [("opentelemetry", "0.0.0.0", 4318)]  # noqa: S104
    assert [(o["host"], o["port"]) for o in pipeline["outputs"]] == [("victoria-metrics", 8428)]


def test_fluent_bits_place_in_each_log_keeps_its_volume():
    """The name Docker Compose gave it after the project, now fixed: another would start every log over."""
    assert COMPOSE["volumes"]["fluent-bit-state"] == {"name": "countdown-server_fluent-bit-state"}


def test_a_deploy_hands_the_brokers_volumes_to_the_images_user():
    """The image isn't root's, so everything the broker and its provider write has to be its user's."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    user = re.search(r"^USER (\d+:\d+)$", dockerfile, re.MULTILINE)
    assert user
    script = (ROOT / "scripts" / "deploy-context.sh").read_text()
    assert f"\nBROKER_USER={user[1]}\n" in script
    mounts = [
        mount.split(":")
        for name in ("countdown-server", "bikes-map-provider")
        for mount in COMPOSE["services"][name]["volumes"]
    ]
    made = re.search(r"install -d -o broker -g broker (.+)", dockerfile)
    assert made
    assert {f"/app/{path}" if path[0] != "/" else path for path in made[1].split()} == {path for _, path, *_ in mounts}
    for volume, *_ in mounts:
        assert volume in script.split("broker_volumes=", 1)[1], volume
