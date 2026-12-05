"""Offline tests for the staging runner resume/verify step of _osdc-deploy.yml.

The step's real `run` script is executed with fake `just`, `kubectl` and `uv` on PATH. The `uv`
fake runs `uv run python ...` with this interpreter, so the real runner_max_map.py and
drain_test_checks.py decide the outcome. No cluster, network or AWS access.
"""

import functools
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
OSDC = REPO / "osdc"
sys.path.insert(0, str(OSDC / "modules" / "arc-runners" / "scripts" / "python"))

from runner_max_map import MAX_INT32, build_max_runners_map, load_clusters_yaml  # noqa: E402

DEPLOY = REPO / ".github/workflows/_osdc-deploy.yml"
STEP = "Resume and verify staging runners"
SELECTOR = "${{ contains(inputs.cluster, '-staging-') }}"
STAGING = ("meta-staging-aws-ue1", "meta-staging-aws-ue2")
KUBECTL_GET = "--request-timeout=30s get autoscalingrunnersets -n arc-runners -o json"

FAKE_JUST = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG/just.args"
printf '%s\\n' "${OSDC_UNTAINT_NODES-unset}" >> "$FAKE_LOG/just.untaint"
if [ -n "${FAKE_RESUMED:-}" ]; then cp "$FAKE_RESUMED" "$FAKE_STATE"; fi
exit "${FAKE_JUST_EXIT:-0}"
"""
FAKE_KUBECTL = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG/kubectl.args"
if [ "${FAKE_KUBECTL_EXIT:-0}" != 0 ]; then
  echo "error: the server is currently unable to handle the request" >&2
  exit "$FAKE_KUBECTL_EXIT"
fi
cat "$FAKE_STATE"
"""
FAKE_UV = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_LOG/uv.args"
if [ "${1:-}" != run ] || [ "${2:-}" != python ]; then
  echo "unexpected uv call: $*" >&2
  exit 97
fi
shift 2
if [ -n "${FAKE_MAP:-}" ] && [ "${1:-}" = modules/arc-runners/scripts/python/runner_max_map.py ]; then
  cat "$FAKE_MAP"
  exit 0
fi
exec "$FAKE_PYTHON" "$@"
"""


@functools.cache
def workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def deploy_steps() -> list[dict]:
    return workflow(DEPLOY)["jobs"]["deploy"]["steps"]


def resume_step() -> dict:
    matches = [step for step in deploy_steps() if step.get("name") == STEP]
    assert len(matches) == 1
    return matches[0]


def expected_map(cluster: str, root: Path = OSDC) -> dict[str, int]:
    return build_max_runners_map(root, load_clusters_yaml(root), cluster)


def ars_list(limits: dict[str, int | None]) -> dict:
    """A `kubectl get -o json` list; None omits maxRunners, as ARC does for unlimited."""
    return {
        "kind": "List",
        "items": [
            {"metadata": {"name": name}, "spec": {} if value is None else {"maxRunners": value}}
            for name, value in limits.items()
        ],
    }


class Harness:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "log"
        self.tmpdir = tmp_path / "tmpdir"
        for d in (self.bin, self.log, self.tmpdir):
            d.mkdir()
        for name, body in (("just", FAKE_JUST), ("kubectl", FAKE_KUBECTL), ("uv", FAKE_UV)):
            fake = self.bin / name
            fake.write_text(body)
            fake.chmod(0o755)
        self.state = tmp_path / "state.json"
        self.script = tmp_path / "step.sh"
        self.script.write_text(resume_step()["run"])

    def write(self, name: str, content) -> Path:
        path = self.tmp / name
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return path

    def run(
        self,
        cluster: str,
        state=None,
        resumed=None,
        root: Path | None = None,
        fake_map=None,
        just_exit: int = 0,
        kubectl_exit: int = 0,
    ) -> subprocess.CompletedProcess:
        step_env = resume_step()["env"]
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmpdir),
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.state),
            "FAKE_PYTHON": sys.executable,
            "FAKE_JUST_EXIT": str(just_exit),
            "FAKE_KUBECTL_EXIT": str(kubectl_exit),
            **{k: (cluster if v == "${{ inputs.cluster }}" else v) for k, v in step_env.items()},
        }
        self.state.write_text(state if isinstance(state, str) else json.dumps(state or {}))
        if resumed is not None:
            env["FAKE_RESUMED"] = str(self.write("resumed.json", resumed))
        if root is not None:
            env["OSDC_ROOT"] = str(root)
        if fake_map is not None:
            env["FAKE_MAP"] = str(self.write("map.json", fake_map))
        bash = shutil.which("bash")
        assert bash
        result = subprocess.run(
            [bash, "--noprofile", "--norc", "-eo", "pipefail", str(self.script)],
            cwd=OSDC,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert list(self.tmpdir.iterdir()) == [], "the step must remove its temp directory"
        return result

    def calls(self, tool: str) -> list[str]:
        path = self.log / f"{tool}.args"
        return path.read_text().splitlines() if path.exists() else []

    def untaint(self) -> list[str]:
        path = self.log / "just.untaint"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def configured_root(tmp_path: Path, cluster: str, *, paused: bool = False, exclude: str | None = None) -> Path:
    """A copy of the OSDC config with the cluster paused or one instance type excluded from its region."""
    root = tmp_path / "root"
    (root / "modules").mkdir(parents=True)
    clusters = load_clusters_yaml(OSDC)
    if paused:
        clusters["clusters"][cluster]["pause_runners"] = True
    (root / "clusters.yaml").write_text(yaml.safe_dump(clusters))
    for module in (OSDC / "modules").iterdir():
        if module.name != "nodepools":
            (root / "modules" / module.name).symlink_to(module)
    defs = root / "modules" / "nodepools" / "defs"
    defs.mkdir(parents=True)
    if exclude:
        region = clusters["clusters"][cluster]["region"]
        fleet = {"fleet": {"name": "excluded", "exclude_regions": [region], "instances": [{"type": exclude}]}}
        (defs / "excluded.yaml").write_text(yaml.safe_dump(fleet))
    return root


# --- Executing the real step ------------------------------------------------------------------


@pytest.mark.parametrize("cluster", STAGING)
def test_drained_cluster_is_resumed_then_verified(harness, cluster):
    expected = expected_map(cluster)
    assert expected
    assert any(expected.values())
    result = harness.run(cluster, state=ars_list(dict.fromkeys(expected, 0)), resumed=ars_list(expected))
    assert result.returncode == 0, result.stderr
    assert harness.calls("just") == [f"resume-runners {cluster}"]
    assert harness.untaint() == ["no"]
    assert harness.calls("kubectl") == [KUBECTL_GET]
    assert f"Verified configured maxRunners on all {len(expected)} AutoscalingRunnerSets." in result.stdout


@pytest.mark.parametrize("cluster", STAGING)
def test_already_resumed_cluster_passes_with_omitted_max_runners(harness, cluster):
    expected = expected_map(cluster)
    assert MAX_INT32 in expected.values()
    live = {name: (None if value == MAX_INT32 else value) for name, value in expected.items()}
    result = harness.run(cluster, state=ars_list(live))
    assert result.returncode == 0, result.stderr
    assert harness.calls("just") == [f"resume-runners {cluster}"]


def test_resume_failure_fails_before_reading_the_cluster(harness):
    cluster = STAGING[0]
    result = harness.run(cluster, state=ars_list(expected_map(cluster)), just_exit=1)
    assert result.returncode != 0
    assert harness.calls("kubectl") == []


def test_kubernetes_api_failure_fails_the_step(harness):
    cluster = STAGING[0]
    result = harness.run(cluster, state=ars_list(expected_map(cluster)), kubectl_exit=1)
    assert result.returncode != 0
    assert "unable to handle the request" in result.stderr


def _bad_states(expected: dict[str, int]) -> dict[str, object]:
    names = sorted(expected)
    first = names[0]
    return {
        "still_drained": ars_list(dict.fromkeys(expected, 0)),
        "malformed_json": '{"items": [',
        "not_an_object": json.dumps([]),
        "no_items": {"kind": "List"},
        "items_not_a_list": {"items": {}},
        "empty": ars_list({}),
        "missing_scale_set": ars_list({n: expected[n] for n in names[1:]}),
        "extra_scale_set": ars_list({**expected, "c-mt-unconfigured": 1}),
        "mismatched_limit": ars_list({**expected, first: 3}),
        "negative_limit": ars_list({**expected, first: -1}),
        "string_limit": ars_list({**expected, first: str(expected[first])}),
        "duplicate_name": {"items": ars_list(expected)["items"] + ars_list({first: expected[first]})["items"]},
        "missing_metadata": {"items": [{"spec": {"maxRunners": 1}}]},
    }


@pytest.mark.parametrize("case", sorted(_bad_states({"a": 1, "b": 2})))
def test_bad_live_state_fails_the_step(harness, case):
    cluster = STAGING[0]
    state = _bad_states(expected_map(cluster))[case]
    result = harness.run(cluster, state=ars_list({}), resumed=state)
    assert result.returncode != 0, result.stdout
    assert "Verified configured maxRunners" not in result.stdout
    assert harness.calls("kubectl") == [KUBECTL_GET]


def test_configured_zero_exclusions_must_stay_zero(harness, tmp_path):
    cluster = STAGING[0]
    root = configured_root(tmp_path, cluster, exclude="c7i.12xlarge")
    expected = expected_map(cluster, root)
    zeros = {name for name, value in expected.items() if value == 0}
    assert zeros
    assert any(expected.values())

    result = harness.run(cluster, state=ars_list(dict.fromkeys(expected, 0)), resumed=ars_list(expected), root=root)
    assert result.returncode == 0, result.stderr

    unlimited = {name: (None if name in zeros else value) for name, value in expected.items()}
    result = harness.run(cluster, state=ars_list(unlimited), root=root)
    assert result.returncode != 0
    assert "Runner limits differ" in result.stderr


def test_paused_configuration_fails_before_resume(harness, tmp_path):
    cluster = STAGING[0]
    root = configured_root(tmp_path, cluster, paused=True)
    result = harness.run(cluster, state=ars_list(dict.fromkeys(expected_map(cluster, root), 0)), root=root)
    assert result.returncode != 0
    assert f"maxRunners=0 on every runner scale set of {cluster}" in result.stderr
    assert harness.calls("just") == []
    assert harness.calls("kubectl") == []


@pytest.mark.parametrize(
    "fake_map",
    ["not json", "[]", "{}", '{"a": true}', '{"a": -1}', '{"a": 1.5}', '{"a": "3"}', '{"": 3}', '{"a": null}'],
)
def test_invalid_expected_map_fails_before_resume(harness, fake_map):
    result = harness.run(STAGING[0], state=ars_list({"a": 1}), fake_map=fake_map)
    assert result.returncode != 0
    assert harness.calls("just") == []


@pytest.mark.parametrize("cluster", ["$(touch pwned)", 'meta-staging-aws-ue1"; touch pwned; "', "`touch pwned`"])
def test_cluster_value_is_data_not_code(harness, cluster):
    result = harness.run(cluster, state=ars_list({"a": 1}))
    assert result.returncode != 0
    assert "Unknown cluster" in result.stderr
    assert not (OSDC / "pwned").exists()
    assert harness.calls("just") == []
    assert harness.calls("uv")[0] == f"run python modules/arc-runners/scripts/python/runner_max_map.py {cluster}"


# --- Wiring -----------------------------------------------------------------------------------


def test_step_is_the_last_step_of_the_deploy_job_and_follows_deploy():
    steps = deploy_steps()
    assert steps[-1] is resume_step()
    deploy = steps[-2]
    assert deploy["name"] == "Deploy ${{ inputs.cluster }}"
    assert deploy["run"].startswith("just deploy ")
    for step in (deploy, resume_step()):
        assert "continue-on-error" not in step


def test_step_is_selected_by_cluster_identity_only_and_gated_on_success():
    step = resume_step()
    assert step["if"] == SELECTOR
    # No status function: GitHub's implicit success() skips the step after a failed deploy.
    assert not re.search(r"\b(always|failure|cancelled|success)\(", step["if"])
    assert 0 < step["timeout-minutes"] <= 30
    assert "${{" not in step["run"]
    assert step["env"] == {"CLUSTER": "${{ inputs.cluster }}", "OSDC_UNTAINT_NODES": "no"}


def test_selector_matches_staging_clusters_and_skips_the_rest():
    needle = re.fullmatch(r"\$\{\{ contains\(inputs\.cluster, '([^']+)'\) \}\}", resume_step()["if"])
    assert needle

    def selected(cluster: str) -> bool:
        return needle[1].lower() in cluster.lower()  # GitHub's contains() ignores case

    clusters = load_clusters_yaml(OSDC)["clusters"]
    assert set(STAGING) <= set(clusters)
    assert {c for c in clusters if selected(c)} >= set(STAGING)
    skipped = [c for c in clusters if "-prod-" in c or "-dev-" in c]
    assert skipped
    assert not any(selected(c) for c in skipped)


def test_step_runs_inside_the_cluster_lock_before_dependent_tests():
    jobs = workflow(DEPLOY)["jobs"]
    assert jobs["deploy"]["concurrency"] == {"group": "osdc-tofu-${{ inputs.cluster }}", "cancel-in-progress": False}
    assert jobs["smoke"]["needs"] == "deploy"
    assert jobs["integration"]["needs"] == "deploy"
    pre_merge = workflow(REPO / ".github/workflows/osdc-pre-merge.yml")["jobs"]
    assert pre_merge["deploy-fast"]["uses"] == "./.github/workflows/_osdc-deploy.yml"
    assert "-staging-" in pre_merge["deploy-fast"]["with"]["cluster"]
    assert "deploy-fast" in pre_merge["slow-tests"]["needs"]
    assert "needs.deploy-fast.result == 'success'" in pre_merge["slow-tests"]["if"]


def test_osdc_test_workflow_runs_on_deploy_workflow_changes():
    triggers = workflow(REPO / ".github/workflows/osdc-test.yml")[True]  # PyYAML reads `on:` as True
    for event in ("push", "pull_request"):
        assert ".github/workflows/_osdc-deploy.yml" in triggers[event]["paths"]
