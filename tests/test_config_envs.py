import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "config"


def _settings(path: Path) -> dict[str, str]:
    lines = (line for line in path.read_text().splitlines() if line and not line.startswith("#"))
    return dict(line.split("=", 1) for line in lines)


def test_every_environment_sets_the_same_things():
    """Else infra/cloudflare, or a test, finds one missing in the environment that lacks it."""
    environments = {path.stem: _settings(path) for path in CONFIG.glob("*.env")}

    assert {"dev", "prod"} <= environments.keys()
    assert len({frozenset(settings) for settings in environments.values()}) == 1
    assert all(value for settings in environments.values() for value in settings.values())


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


def test_only_dev_runs_the_database_viewer():
    """It shows the live database to its group; production's is never served."""
    assert _settings(CONFIG / "prod.env")["DB_VIEWER"] == "false"
    assert _settings(CONFIG / "dev.env")["DB_VIEWER"] == "true"


def test_only_dev_runs_the_redis_viewer():
    """It can change the store; production's is never served."""
    assert _settings(CONFIG / "prod.env")["REDIS_VIEWER"] == "false"
    assert _settings(CONFIG / "dev.env")["REDIS_VIEWER"] == "true"
