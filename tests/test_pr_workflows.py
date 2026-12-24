import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = ROOT / ".github/workflows"
# BaseLoader only loads strings, preserving GitHub's "on" key instead of a YAML 1.1 boolean.
WORKFLOWS = {
    name: yaml.load((WORKFLOW_DIR / name).read_text(), Loader=yaml.BaseLoader)  # noqa: S506
    for name in ("all-checks.yml", "create_global_pr_status.yml")
}
GATE = WORKFLOWS["all-checks.yml"]
CREATE = WORKFLOWS["create_global_pr_status.yml"]


def test_the_gate_runs_after_other_workflows_and_may_approve_and_complete_the_status_check():
    assert GATE["on"].keys() == {"workflow_run"}
    assert GATE["on"]["workflow_run"]["types"] == ["completed"]
    # What the shared workflow declares, which a caller has to grant: checks to complete the status check,
    # pull requests to approve.
    assert GATE["permissions"] == {
        "actions": "read",
        "checks": "write",
        "contents": "read",
        "pull-requests": "write",
    }
    assert GATE["jobs"]["all-checks"]["with"] == {"approve": "true"}


def test_the_status_check_is_opened_on_pull_requests():
    assert CREATE["on"].keys() == {"pull_request"}
    assert CREATE["permissions"] == {"checks": "write"}


def test_the_shared_workflows_are_pinned_to_a_commit_not_a_branch():
    for caller, job in ((GATE, "all-checks"), (CREATE, "create-global-pr-status")):
        assert re.fullmatch(
            r"nvorkinn/\.github/\.github/workflows/[\w-]+\.yml@[0-9a-f]{40}", caller["jobs"][job]["uses"]
        )


def test_every_workflow_that_runs_on_pull_requests_triggers_the_gate():
    listed = set(GATE["on"]["workflow_run"]["workflows"])
    on_pull_requests = set()
    for path in WORKFLOW_DIR.glob("*.yml"):
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)  # noqa: S506
        if "pull_request" in workflow["on"]:
            on_pull_requests.add(workflow["name"])
    # The gate can't wait for itself.
    assert on_pull_requests - {"All checks"} <= listed
    assert "Create Global PR Status" in listed


# tests.yml's `changes` job: on a pull request, which of its other jobs have something to check.
TESTS = yaml.load((WORKFLOW_DIR / "tests.yml").read_text(), Loader=yaml.BaseLoader)  # noqa: S506
FILTERED_JOBS = ("e2e", "ty", "image")


def path_filters(step_id):
    """Return the paths of each filter in the `changes` job's step `step_id`, by the filter's name."""
    step = next(step for step in TESTS["jobs"]["changes"]["steps"] if step.get("id") == step_id)
    return yaml.safe_load(step["with"]["filters"])


def test_the_filtered_jobs_wait_for_the_changes_job_and_the_tests_dont():
    for job in FILTERED_JOBS:
        assert TESTS["jobs"][job]["needs"] == "changes"
    assert "needs" not in TESTS["jobs"]["test"]
    assert "if" not in TESTS["jobs"]["test"]


def test_a_change_to_the_workflow_itself_runs_every_filtered_job():
    for step_id in ("jobs", "images"):
        for name, paths in path_filters(step_id).items():
            assert ".github/workflows/tests.yml" in paths, name


def test_an_image_is_in_the_filters_the_list_for_main_and_the_config_check_or_in_none():
    """An image in only one of the three would be skipped, or built with nothing to check.

    The image job's matrix is the filters that matched (outside pull requests, the list), and its config check has
    each image's arguments.
    """
    filtered = set(path_filters("images"))
    outside_pull_requests = re.search(r"'(\[.*?\])'", TESTS["jobs"]["changes"]["outputs"]["images"])
    assert outside_pull_requests
    check = next(step for step in TESTS["jobs"]["image"]["steps"] if step.get("name") == "Check config")
    checked = set(re.findall(r"^\s*([\w-]+)\)", check["run"], flags=re.MULTILINE))
    assert filtered == set(json.loads(outside_pull_requests[1])) == checked


def test_every_image_is_built_when_its_build_context_or_the_scans_exceptions_change():
    for image, paths in path_filters("images").items():
        assert ("Dockerfile" if image == "broker" else f"{image}/**") in paths, image
        assert ".trivyignore" in paths, image
        assert f".trivyignore.d/{image}" in paths, image


def test_every_image_specific_exception_file_is_for_an_image():
    """The scan reads .trivyignore.d/<image> where there is one. With none, as now, there is no folder either."""
    images = set(path_filters("images"))
    folder = ROOT / ".trivyignore.d"
    exceptions = {path.name for path in folder.iterdir()} if folder.is_dir() else set()
    assert exceptions <= images


def test_the_arm64_scans_are_of_images_the_image_job_builds_and_only_outside_pull_requests():
    arm64 = TESTS["jobs"]["changes"]["outputs"]["arm64"]
    entries = re.search(r"'(\[.*?\])'", arm64)
    assert entries
    assert "github.event_name != 'pull_request'" in arm64
    assert arm64.rstrip().endswith("|| '[]' }}")
    for entry in json.loads(entries[1]):
        assert entry["arch"] == "arm64"
        assert entry["image"] in path_filters("images")


def test_the_broker_image_is_built_when_anything_its_dockerfile_copies_changes():
    copied = set()
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        instruction, *arguments = line.split() or [""]
        if instruction == "COPY" and not arguments[0].startswith("--from"):
            copied.update(arguments[:-1])
    assert copied
    paths = path_filters("images")["broker"]
    directories = [path.removesuffix("**") for path in paths if path.endswith("/**")]
    for source in copied:
        assert source in paths or any(source.startswith(directory) for directory in directories), source
