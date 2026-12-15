"""The providers run without the broker's database: no mount, no SQLAlchemy, no models.

Each is imported in a fresh interpreter, as `python -m broker.providers.<name>` starts it in its container: this test
process has loaded the database already (conftest), so a check here would prove nothing.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
PROVIDERS = sorted(
    f"broker.providers.{path.stem}"
    for path in (ROOT / "broker" / "providers").glob("*.py")
    if path.stem not in {"__init__", "loop", "internal_client"}
)
# What only the broker's own app needs: its database and models, and the SQLAlchemy and Alembic under them.
DATABASE_MODULES = ("broker.db", "broker.models", "flask_sqlalchemy", "flask_migrate", "sqlalchemy", "alembic")


def _loaded_by(module: str) -> set[str]:
    """Return the modules importing `module` loads, in a fresh interpreter."""
    script = f"import json, sys, {module}; json.dump(sorted(sys.modules), sys.stdout)"
    result = subprocess.run(  # noqa: S603 -- this interpreter, and a module name from the glob above
        [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return set(json.loads(result.stdout))


def test_every_provider_is_checked():
    assert PROVIDERS == ["broker.providers.bikes_map"]


@pytest.mark.parametrize("module", PROVIDERS)
def test_a_provider_loads_nothing_of_the_database(module):
    loaded = _loaded_by(module)

    assert module in loaded
    assert sorted(name for name in loaded if name.startswith(DATABASE_MODULES)) == []
