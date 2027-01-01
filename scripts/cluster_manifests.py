"""The cluster's manifests, for the checks of what this repository has to match there.

They are nvor-labs/cluster's own files, read from a checkout of it and never copied here. CI checks its main out into
`cluster/`; for a local run, clone it there or name another checkout in CLUSTER_DIR.

`docker_run` gives the `docker run` options and command that start one container of a pod as the cluster does. It raises
on what it can't pass on to Docker, so that a check never quietly runs something else than the cluster.
"""

import os
import subprocess
from pathlib import Path

import yaml

CLUSTER_DIR = Path(os.environ.get("CLUSTER_DIR") or Path(__file__).resolve().parent.parent / "cluster")

# How long Kubernetes gives a pod to stop when its manifest doesn't say.
STOP_TIMEOUT_S = 30


class ManifestError(Exception):
    """The manifests lack something, or have something these checks don't know."""


def read(*names: str) -> list[dict]:
    """Return every object in these files of the checkout."""
    return [thing for name in names for thing in yaml.safe_load_all((CLUSTER_DIR / name).read_text()) if thing]


def read_folder(folder: str) -> list[dict]:
    """Return every object in a folder's files, as written: without what its kustomization.yaml changes."""
    files = sorted(path for path in (CLUSTER_DIR / folder).glob("*.yaml") if path.name != "kustomization.yaml")
    if not files:
        msg = f"No manifests in {CLUSTER_DIR / folder}"
        raise ManifestError(msg)
    return read(*(str(path.relative_to(CLUSTER_DIR)) for path in files))


def build(folder: str) -> list[dict]:
    """Return what Kustomize makes of a folder, which is what Argo CD applies."""
    command = ["kubectl", "kustomize", str(CLUSTER_DIR / folder)]
    built = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 -- a fixed command
    if built.returncode != 0:
        msg = f"kubectl kustomize {folder} failed: {built.stderr.strip()}"
        raise ManifestError(msg)
    return [thing for thing in yaml.safe_load_all(built.stdout) if thing]


def find(objects: list[dict], kind: str, name: str) -> dict:
    """Return the object of this kind and name."""
    for thing in objects:
        if thing["kind"] == kind and thing["metadata"]["name"] == name:
            return thing
    msg = f"The manifests have no {kind} {name}"
    raise ManifestError(msg)


def pod_of(workload: dict) -> dict:
    """Return the spec of the pods a Deployment (or another workload) runs."""
    return workload["spec"]["template"]["spec"]


def secret_keys(objects: list[dict]) -> dict[str, list[str]]:
    """Return the keys of each Secret that External Secrets makes, by the Secret's name.

    One with a generated value (`dataFrom`) names no keys, so it has none here.
    """
    return {
        thing["metadata"]["name"]: [entry["secretKey"] for entry in thing["spec"].get("data", [])]
        for thing in objects
        if thing["kind"] == "ExternalSecret"
    }


def environment(container: dict, secrets: dict[str, dict[str, str]]) -> dict[str, str]:
    """Return the container's environment, with `secrets` the values of each Secret, by its name."""
    values: dict[str, str] = {}
    for source in container.get("envFrom", []):
        if source.keys() != {"secretRef"} or source["secretRef"]["name"] not in secrets:
            msg = f"{container['name']}: can't give it the environment from {source}"
            raise ManifestError(msg)
        values |= secrets[source["secretRef"]["name"]]
    # After envFrom, as `env` wins where both name a variable.
    for variable in container.get("env", []):
        match variable:
            case {"valueFrom": {"secretKeyRef": {"name": name, "key": key}}} if key in secrets.get(name, {}):
                values[variable["name"]] = secrets[name][key]
            case {"valueFrom": _}:
                msg = f"{container['name']}: can't give it {variable['name']}, which has no value here"
                raise ManifestError(msg)
            case _:
                values[variable["name"]] = variable.get("value", "")
    return values


def docker_run(pod: dict, container: dict, secrets: dict[str, dict[str, str]], folder: Path) -> tuple[list[str], list]:
    """Return the options for `docker run`, and the command that goes after the image.

    A volume is a folder in `folder`, the same one for every container given the same `folder` that mounts the same
    path of the host or the same claim. The caller chooses the container's name, image and network.
    """
    options = [f"--env={name}={value}" for name, value in environment(container, secrets).items()]
    options += _security(pod, container) + _mounts(pod, container, folder)
    if memory := container.get("resources", {}).get("limits", {}).get("memory"):
        # Kubernetes's Mi is Docker's m.
        options.append(f"--memory={memory.removesuffix('i').lower()}")
    # `command` takes the place of the image's entrypoint, and `args` of its command.
    entrypoint, *rest = container.get("command") or [None]
    if entrypoint:
        options.append(f"--entrypoint={entrypoint}")
    return options, [*rest, *container.get("args", [])]


def _security(pod: dict, container: dict) -> list[str]:
    settings = pod.get("securityContext", {}) | container.get("securityContext", {})
    options = []
    user, group = settings.pop("runAsUser", None), settings.pop("runAsGroup", None)
    if user is not None:
        options.append(f"--user={user}" if group is None else f"--user={user}:{group}")
    if settings.pop("allowPrivilegeEscalation", True) is False:
        options.append("--security-opt=no-new-privileges")
    if settings.pop("readOnlyRootFilesystem", False):
        options.append("--read-only")
    capabilities = settings.pop("capabilities", {})
    options += [f"--cap-drop={name}" for name in capabilities.get("drop", [])]
    options += [f"--cap-add={name}" for name in capabilities.get("add", [])]
    if settings:
        msg = f"{container['name']}: no `docker run` option here for its securityContext's {sorted(settings)}"
        raise ManifestError(msg)
    return options


def _mounts(pod: dict, container: dict, folder: Path) -> list[str]:
    volumes = {volume["name"]: volume for volume in pod.get("volumes", [])}
    options = []
    for mount in container.get("volumeMounts", []):
        if unknown := mount.keys() - {"name", "mountPath", "readOnly", "subPath"}:
            msg = f"{container['name']}: can't mount {mount['mountPath']} with {sorted(unknown)}"
            raise ManifestError(msg)
        source = folder / _source(volumes[mount["name"]]) / mount.get("subPath", "")
        source.mkdir(parents=True, exist_ok=True)
        # For whichever user the container runs as.
        source.chmod(0o777)
        options.append(f"--volume={source}:{mount['mountPath']}{':ro' if mount.get('readOnly') else ''}")
    return options


def _source(volume: dict) -> str:
    match volume:
        case {"hostPath": {"path": path}}:
            return f"host{path}"
        case {"persistentVolumeClaim": {"claimName": name}}:
            return f"claims/{name}"
        case {"emptyDir": _, "name": name}:
            return f"empty/{name}"
    msg = f"Can't stand in for the volume {volume}"
    raise ManifestError(msg)
