import json
import re
import runpy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
# What the deploy writes into each secrets file, per target: the OpenBao values it fetches.
SECRETS_MAP = json.loads((ROOT / "secrets-map.json").read_text())
# What broker.create_app() cannot start without: config.load() reads each of these with os.environ[...].
REQUIRED = re.findall(r'os\.environ\["(\w+)"\]', (ROOT / "broker" / "config.py").read_text())
# And what loop.read_only_app() can't (CREDENTIAL_ENCRYPTION_KEY).
REQUIRED_READ_ONLY = re.findall(r'os\.environ\["(\w+)"\]', (ROOT / "broker" / "providers" / "loop.py").read_text())


def _env_file_names(service: dict) -> set[str]:
    """Return the variables a service's env_files provide.

    Those are the variables secrets-map.json has for each secrets file in every target that has it (what the deploy
    writes), and for settings.env config/dev.env's (every environment's has the same).
    """
    names: set[str] = set()
    for env_file in service.get("env_file", []):
        if env_file == "settings.env":
            names |= set(re.findall(r"^([A-Z][A-Z0-9_]*)=", (ROOT / "config" / "dev.env").read_text(), re.MULTILINE))
            continue
        per_target = [set(files[env_file]) for files in SECRETS_MAP.values() if env_file in files]
        assert per_target, f"{env_file} is in no target of secrets-map.json"
        names |= set.intersection(*per_target)
    return names


def _providers(*markers: str) -> dict[str, dict]:
    """Return the services run with `python -m <module>` whose module's source has any of `markers`."""
    found = {}
    for name, service in COMPOSE["services"].items():
        command = service.get("command") or []
        module = command[2] if command[:2] == ["python", "-m"] else None
        if module is None:
            continue
        source = (ROOT / f"{module.replace('.', '/')}.py").read_text()
        if any(marker in source for marker in markers):
            found[name] = service
    return found


def _broker_apps() -> dict[str, dict]:
    """Return the providers that start the broker's own app (broker.create_app()), which migrates the database."""
    return _providers("from broker import create_app")


def _read_only_apps() -> dict[str, dict]:
    """Return the providers that read the database in loop.read_only_app().

    The ones run in loop.serve(), which uses it unless given broker.create_app (the music provider).
    """
    return {name: s for name, s in _providers("loop.serve").items() if name not in _broker_apps()}


def test_the_services_that_start_an_app_are_found():
    assert {"spotify-provider"} <= set(_broker_apps())
    assert {"glow-provider", "developer-provider", "parcel-provider"} <= set(_read_only_apps())
    assert not set(_broker_apps()) & set(_read_only_apps())


@pytest.mark.parametrize(("apps", "required"), [(_broker_apps, REQUIRED), (_read_only_apps, REQUIRED_READ_ONLY)])
def test_every_service_that_starts_an_app_has_the_variables_it_needs(apps, required):
    """A provider copied from another without its `environment:` crash-loops on a KeyError once deployed."""
    assert required
    missing = {
        name: sorted(set(required) - set(service.get("environment", {})) - _env_file_names(service))
        for name, service in apps().items()
    }
    assert {name: names for name, names in missing.items() if names} == {}


def test_the_providers_that_only_read_the_database_mount_it_read_only():
    """So nothing in them can write to it, whatever the code does."""
    apps = _read_only_apps()
    mounts = {name: [v for v in s.get("volumes", []) if v.startswith("broker_data:")] for name, s in apps.items()}
    assert mounts == {name: ["broker_data:/app/data:ro"] for name in apps}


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
    """Off unless deploy-context.sh turns its profile on (DB_VIEWER), and read-only twice: the mount and the flag."""
    viewer = COMPOSE["services"]["db-viewer"]
    assert viewer["profiles"] == ["db-viewer"]
    assert viewer["volumes"] == ["broker_data:/app/data:ro"]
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
    assert len(providers) == 6
    for name, service in {"countdown-server": COMPOSE["services"]["countdown-server"], **providers}.items():
        assert "INTERNAL_API_TOKEN" in _env_file_names(service), name


def test_every_provider_reaches_the_broker_by_its_name_on_a_shared_network():
    broker = COMPOSE["services"]["countdown-server"]
    assert broker["container_name"] == "countdown-server"
    assert "0.0.0.0:5000" in broker["command"]
    for name, service in _all_providers().items():
        assert service["environment"]["BROKER_INTERNAL_URL"] == "http://countdown-server:5000", name
        assert service["environment"]["REDIS_URL"] == "redis://redis:6379/0", name
        assert _networks(service) & _networks(broker), name
