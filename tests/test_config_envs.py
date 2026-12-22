import json
import re
from pathlib import Path

from tests import staged_compose

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "config"


def _settings(path: Path) -> dict[str, str]:
    lines = (line for line in path.read_text().splitlines() if line and not line.startswith("#"))
    return dict(line.split("=", 1) for line in lines)


def test_every_environment_sets_the_same_things():
    """Else a release to the environment that lacks one starts with a setting empty."""
    environments = {path.stem: _settings(path) for path in CONFIG.glob("*.env")}

    assert {"dev", "prod"} <= environments.keys()
    assert len({frozenset(settings) for settings in environments.values()}) == 1
    assert all(value for settings in environments.values() for value in settings.values())


def test_each_environment_has_secrets_to_match():
    """The deploy fetches secrets-map.json's <target> and stages config/<target>.env, so a target needs both."""
    secrets_map = json.loads((ROOT / "secrets-map.json").read_text())
    assert secrets_map.keys() <= {path.stem for path in CONFIG.glob("*.env")}


def test_every_name_the_compose_labels_and_settings_use_is_a_setting_or_secret():
    """A name in neither would be empty in production, and a site with no address won't load."""
    compose = (ROOT / "docker-compose.yml").read_text()
    # `$${...}` is Compose's escape, left for the container to fill (Telegraf's config), not a name of its own.
    names = set(re.findall(r"(?<!\$)\$\{([A-Z_]+)[:}?-]", compose))
    known = set(_settings(CONFIG / "dev.env")) | {
        "COMPOSE_PROFILES",
        "EDGE_NETWORK_EXTERNAL",
        "EDGE_TRUSTED_PROXIES",
        "COUNTDOWN_SERVER_VERSION",
        "CADDY_VERSION",
        "FLUENT_BIT_VERSION",
        "VICTORIA_METRICS_VERSION",
        "SQLITE_WEB_VERSION",
    }

    assert names <= known


def test_cloudflare_only_reads_settings_the_environments_have():
    """infra/cloudflare reads the hostnames from config/<environment>.env; a name they lack fails its plan."""
    used = {
        name
        for path in (ROOT / "infra" / "cloudflare").glob("*.tf")
        for name in re.findall(r"local\.settings\.([A-Z][A-Z0-9_]*)", path.read_text())
    }

    assert used
    assert used <= set(_settings(CONFIG / "prod.env"))
    assert used <= set(_settings(CONFIG / "dev.env"))


def test_only_prod_owns_the_edge():
    assert _settings(CONFIG / "prod.env")["EDGE_OWNED"] == "true"
    assert _settings(CONFIG / "dev.env")["EDGE_OWNED"] == "false"


def test_each_environment_serves_only_names_in_its_own_domain():
    """A Countdown name in a shared zone overrode its wildcard and took the homelab's login (id. and tauth.)."""
    domains = {"dev": "countdown.build", "prod": "countdown.run"}
    for environment, domain in domains.items():
        settings = _settings(CONFIG / f"{environment}.env")
        for key in (
            "APEX_HOST",
            "APP_HOST",
            "API_HOST",
            "LEGACY_HOST",
            "TAUTH_HOST",
            "ID_HOST",
            "LOGS_HOST",
            "METRICS_HOST",
            "DB_VIEWER_HOST",
            "REDIS_VIEWER_HOST",
        ):
            host = settings[key]
            assert host == domain or host.endswith(f".{domain}"), (environment, key, host)


def test_only_dev_runs_on_the_cluster():
    assert _settings(CONFIG / "prod.env")["IN_CLUSTER"] == "false"
    assert _settings(CONFIG / "dev.env")["IN_CLUSTER"] == "true"


def test_only_dev_runs_the_database_viewer():
    """It shows the live database to its group; production's is never served."""
    assert _settings(CONFIG / "prod.env")["DB_VIEWER"] == "false"
    assert _settings(CONFIG / "dev.env")["DB_VIEWER"] == "true"


def test_only_dev_runs_the_redis_viewer():
    """It can change the store; production's is never served."""
    assert _settings(CONFIG / "prod.env")["REDIS_VIEWER"] == "false"
    assert _settings(CONFIG / "dev.env")["REDIS_VIEWER"] == "true"


def test_both_environments_publish_the_tablets_states():
    """Devi shows both's: the tablets on the stable channel report to production."""
    assert _settings(CONFIG / "prod.env")["MQTT"] == "true"
    assert _settings(CONFIG / "dev.env")["MQTT"] == "true"


def test_the_mqtt_passwords_are_fetched_where_mqtt_is_on_and_nowhere_else():
    """The deploy fails on a secret in the map that OpenBao hasn't got: as it must where MQTT is on, and only there.

    Devi's has a path of its own, as Devi's own deploy reads it there.
    """
    secrets_map = json.loads((ROOT / "secrets-map.json").read_text())
    for target, files in secrets_map.items():
        fetched = {name: files[name] for name in ("mqtt.env", "mqtt-telegraf.env", "mqtt-devi.env") if name in files}
        is_on = _settings(CONFIG / f"{target}.env")["MQTT"] == "true"
        assert fetched == (
            {
                "mqtt.env": {"MQTT_PASSWORD": f"countdown/{target}/mqtt#password"},
                "mqtt-telegraf.env": {"MQTT_TELEGRAF_PASSWORD": f"countdown/{target}/mqtt-telegraf#password"},
                "mqtt-devi.env": {"MQTT_DEVI_PASSWORD": f"countdown/{target}/mqtt-devi#password"},
            }
            if is_on
            else {}
        ), target


def test_every_compose_profile_is_turned_on_by_a_setting():
    """deploy-context.sh fills COMPOSE_PROFILES in from the settings: a profile it doesn't know never runs."""
    compose = (ROOT / "docker-compose.yml").read_text()
    script = (ROOT / "scripts" / "deploy-context.sh").read_text()
    settings = dict(re.findall(r"^(\w+)=\"\$\(sed -n 's/\^([A-Z_]+)=//p' settings\.env\)\"$", script, re.MULTILINE))
    turned_on = re.findall(r'if \[ "\$(\w+)" = true \]; then profiles="(?:[^"]*\})?([a-z-]+)"; fi', script)

    assert {settings[variable]: profile for variable, profile in turned_on} == staged_compose.PROFILES
    assert set(staged_compose.PROFILES.values()) == set(re.findall(r"^    profiles: \[(.+)\]$", compose, re.MULTILINE))
    assert set(staged_compose.PROFILES) <= set(_settings(CONFIG / "dev.env"))
