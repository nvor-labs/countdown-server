"""What the tests of the cluster's manifests (scripts/cluster_manifests.py) need, and what they do without it."""

import os
import shutil
import subprocess
from functools import cache

import pytest

from scripts import cluster_manifests


def _without(reason):
    """Skip the test, or fail it on CI: there everything is installed, and a skipped check would go unnoticed."""
    if os.environ.get("CI"):
        pytest.fail(reason)
    pytest.skip(reason)


def needs_checkout():
    if not (cluster_manifests.CLUSTER_DIR / "countdown").is_dir():
        _without(f"no checkout of nvor-labs/cluster at {cluster_manifests.CLUSTER_DIR} (CLUSTER_DIR names another)")


def needs_docker():
    if shutil.which("docker") is not None:
        info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S607
        if info.returncode == 0:
            return
    _without("no Docker running here")


@cache
def built(folder):
    """Return what Argo CD applies of a folder of the cluster's."""
    needs_checkout()
    if shutil.which("kubectl") is None:
        _without("no kubectl here, which builds the manifests")
    return cluster_manifests.build(folder)
