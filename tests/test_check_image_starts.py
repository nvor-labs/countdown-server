"""scripts/check_image_starts.py, which CI's image job runs on the image it built: what it starts, and how.

Starting the containers needs Docker and the image, so CI's image job is what runs the script itself. These hold it to
the cluster's manifests, and scripts/cluster_manifests.py to refusing what it can't pass on to Docker.
"""

import json

import pytest

from broker.internal_auth import INTERNAL_PORT
from scripts import check_image_starts, cluster_manifests
from tests import cluster


@pytest.fixture
def services():
    cluster.needs_checkout()
    return check_image_starts.services(cluster_manifests.read_folder("countdown"))


def test_it_starts_every_service_on_the_image_and_knows_when_each_has_started(services):
    assert services.keys() == {"countdown-server", "bikes-map-provider"}
    without_probe = {name for name, (_, container) in services.items() if "readinessProbe" not in container}
    assert without_probe == check_image_starts.STARTED.keys()


def test_a_service_gets_its_manifests_arguments_environment_and_mounts(services, tmp_path):
    secrets = {"redis": {"REDIS_PASSWORD": "ci"}, "internal": {"INTERNAL_API_TOKEN": "ci"}}

    options, command = cluster_manifests.docker_run(*services["bikes-map-provider"], secrets, tmp_path)

    assert command == ["python", "-m", "broker.providers.bikes_map"]
    [volume] = [option for option in options if option.startswith("--volume=")]
    assert volume.endswith(":/srv/bikes-map")
    # No database and none of the broker's secrets: only Redis and the internal API.
    env = {option.removeprefix("--env=").split("=")[0] for option in options if option.startswith("--env=")}
    assert env == {"REDIS_PASSWORD", "REDIS_URL", "INTERNAL_API_TOKEN", "BROKER_INTERNAL_URL"}
    assert "--security-opt=no-new-privileges" in options


def test_every_host_an_environment_names_is_kept_to_this_machine():
    environment = {
        "MATRIX_URL": "https://matrix.example.org",
        "ORIGINS": "https://app.example.org http://127.0.0.1:7341",
        "REDIS_URL": "redis://redis:6379/0",
        "MQTT_HOST": "mosquitto",
        "MQTT": "true",
    }

    assert check_image_starts.hosts(environment) == {"matrix.example.org", "app.example.org", "redis", "mosquitto"}


POD = {
    "volumes": [{"name": "data", "hostPath": {"path": "/data"}}, {"name": "config", "configMap": {"name": "config"}}]
}


def test_docker_is_given_a_containers_command_settings_and_limits(tmp_path):
    pod = POD | {"securityContext": {"runAsUser": 1, "runAsGroup": 2}}
    container = {
        "name": "app",
        "command": ["sh", "-c", "run"],
        "args": ["more"],
        "envFrom": [{"secretRef": {"name": "app"}}],
        "env": [{"name": "BOTH", "value": "env"}],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]},
        },
        "resources": {"limits": {"memory": "96Mi"}},
        "volumeMounts": [{"name": "data", "mountPath": "/srv", "readOnly": True}],
    }

    options, command = cluster_manifests.docker_run(pod, container, {"app": {"BOTH": "secret"}}, tmp_path)

    assert options == [
        "--env=BOTH=env",
        "--user=1:2",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--cap-drop=ALL",
        "--cap-add=NET_BIND_SERVICE",
        f"--volume={tmp_path}/host/data:/srv:ro",
        "--memory=96m",
        "--entrypoint=sh",
    ]
    assert command == ["-c", "run", "more"]


def test_a_mount_of_a_folder_in_a_volume_gets_that_folder(tmp_path):
    container = {"name": "app", "volumeMounts": [{"name": "data", "mountPath": "/srv", "subPath": "app"}]}

    options, _ = cluster_manifests.docker_run(POD, container, {}, tmp_path)

    assert options == [f"--volume={tmp_path}/host/data/app:/srv"]
    assert (tmp_path / "host/data/app").is_dir()


def test_a_variable_from_a_secret_gets_its_value():
    variable = {"name": "KEY", "valueFrom": {"secretKeyRef": {"name": "app", "key": "key"}}}

    assert cluster_manifests.environment({"name": "app", "env": [variable]}, {"app": {"key": "secret"}}) == {
        "KEY": "secret"
    }


def test_a_secret_with_a_generated_value_names_no_keys():
    generated = {"kind": "ExternalSecret", "metadata": {"name": "app"}, "spec": {"dataFrom": [{}]}}

    assert cluster_manifests.secret_keys([generated]) == {"app": []}


@pytest.mark.parametrize(
    "unknown",
    [
        {"securityContext": {"privileged": True}},
        {"volumeMounts": [{"name": "config", "mountPath": "/etc/app"}]},
        {"volumeMounts": [{"name": "data", "mountPath": "/srv", "subPathExpr": "$(APP)"}]},
        {"envFrom": [{"secretRef": {"name": "other"}}]},
        {"env": [{"name": "HOST", "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}}]},
        {"env": [{"name": "KEY", "valueFrom": {"secretKeyRef": {"name": "other", "key": "key"}}}]},
    ],
)
def test_what_docker_cant_be_given_stops_the_check(unknown, tmp_path):
    with pytest.raises(cluster_manifests.ManifestError):
        cluster_manifests.docker_run(POD, {"name": "app"} | unknown, {}, tmp_path)


def test_error_and_fatal_log_lines_fail_it_but_warnings_and_plain_text_dont():
    lines = [
        json.dumps({"level": "warn", "_msg": "Couldn't publish subscriptions to Redis"}),
        json.dumps({"level": "error", "_msg": "Music: the cycle failed; trying again next tick"}),
        "Traceback (most recent call last):",
        json.dumps({"level": "fatal", "_msg": "Shutting down"}),
        json.dumps(["not", "a", "record"]),
    ]

    assert check_image_starts.failed_lines("\n".join(lines)) == [lines[1], lines[3]]


def test_it_asks_the_brokers_internal_port_for_the_internal_api_and_one_route_that_isnt():
    """Real gunicorn on the cluster's arguments: it answers /internal/* only there, whatever the Host header says."""
    expected = {
        f"http://127.0.0.1:{INTERNAL_PORT}/internal/providers/developer/targets": 200,
        f"http://127.0.0.1:{INTERNAL_PORT}/about": 404,
    }
    assert {url: status for url, (_, status) in check_image_starts.INTERNAL_LISTENER.items()} == expected
    assert check_image_starts.INTERNAL_LISTENER[f"http://127.0.0.1:{INTERNAL_PORT}/about"][0]["Host"].endswith(":5000")


def test_a_check_that_cant_run_fails_on_ci_and_is_skipped_elsewhere(monkeypatch, tmp_path):
    monkeypatch.setattr(cluster_manifests, "CLUSTER_DIR", tmp_path)

    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="no checkout of nvor-labs/cluster"):
        cluster.needs_checkout()

    monkeypatch.delenv("CI")
    with pytest.raises(pytest.skip.Exception, match="no checkout of nvor-labs/cluster"):
        cluster.needs_checkout()
