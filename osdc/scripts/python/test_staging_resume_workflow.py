"""Offline tests for the staging runner resume/verify step of _osdc-deploy.yml.

Checks how the step is wired into the deploy workflows, and runs the staging smoke check it
calls (modules/arc-runners/tests/smoke/test_runner_limits.py) against fake kubectl payloads.
"""

import functools
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
OSDC = REPO / "osdc"
for _path in (
    OSDC / "tests" / "smoke",
    OSDC / "modules" / "arc-runners" / "tests" / "smoke",
    OSDC / "modules" / "arc-runners" / "scripts" / "python",
):
    sys.path.insert(0, str(_path))

import test_runner_limits as smoke  # noqa: E402
from runner_max_map import MAX_INT32, build_max_runners_map, load_clusters_yaml  # noqa: E402

DEPLOY = REPO / ".github/workflows/_osdc-deploy.yml"
STEP = "Resume and verify staging runners"
SELECTOR = "${{ contains(inputs.cluster, '-staging-') }}"
STAGING = ("meta-staging-aws-ue1", "meta-staging-aws-ue2")
SMOKE_FILE = "modules/arc-runners/tests/smoke/test_runner_limits.py"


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
    """A `kubectl get -o json` payload; None omits maxRunners, which ARC reads as unlimited."""
    return {
        "items": [
            {"metadata": {"name": name}, "spec": {} if value is None else {"maxRunners": value}}
            for name, value in limits.items()
        ]
    }


def run_check(monkeypatch, cluster: str, payload, root: Path = OSDC) -> list:
    calls = []

    def fake_kubectl(args, namespace=None):
        calls.append((args, namespace))
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(smoke, "run_kubectl", fake_kubectl)
    smoke.test_staging_runner_limits_match_config(cluster, root)
    return calls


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


# --- The staging smoke check ------------------------------------------------------------------


@pytest.mark.parametrize("cluster", STAGING)
def test_resumed_cluster_passes(monkeypatch, cluster):
    expected = expected_map(cluster)
    live = {name: (None if value == MAX_INT32 else value) for name, value in expected.items()}
    calls = run_check(monkeypatch, cluster, ars_list(live))
    assert calls == [(["get", "autoscalingrunnersets"], "arc-runners")]


def _bad_payloads(expected: dict[str, int]) -> dict[str, object]:
    names = sorted(expected)
    first = names[0]
    return {
        "still_drained": ars_list(dict.fromkeys(expected, 0)),
        "empty": ars_list({}),
        "missing_scale_set": ars_list({n: expected[n] for n in names[1:]}),
        "extra_scale_set": ars_list({**expected, "c-mt-unconfigured": 1}),
        "mismatched_limit": ars_list({**expected, first: 3}),
        "not_an_object": [],
        "no_items": {"kind": "List"},
        "null_items": {"items": None},
        "kubectl_error": subprocess.CalledProcessError(1, ["kubectl"], stderr="server unavailable"),
    }


@pytest.mark.parametrize("case", sorted(_bad_payloads({"a": 1, "b": 2})))
def test_bad_live_state_fails(monkeypatch, case):
    cluster = STAGING[0]
    payload = _bad_payloads(expected_map(cluster))[case]
    with pytest.raises((AssertionError, ValueError, subprocess.CalledProcessError)):
        run_check(monkeypatch, cluster, payload)


def test_region_excluded_zero_limits_must_stay_zero(monkeypatch, tmp_path):
    cluster = STAGING[0]
    root = configured_root(tmp_path, cluster, exclude="c7i.12xlarge")
    expected = expected_map(cluster, root)
    zeros = {name for name, value in expected.items() if value == 0}
    assert zeros
    run_check(monkeypatch, cluster, ars_list(expected), root)
    unlimited = {name: (None if name in zeros else value) for name, value in expected.items()}
    with pytest.raises(ValueError, match="Runner limits differ"):
        run_check(monkeypatch, cluster, ars_list(unlimited), root)


def test_paused_configuration_fails(monkeypatch, tmp_path):
    cluster = STAGING[0]
    root = configured_root(tmp_path, cluster, paused=True)
    zeros = dict.fromkeys(expected_map(cluster, root), 0)
    with pytest.raises(AssertionError, match="maxRunners=0 on every runner scale set"):
        run_check(monkeypatch, cluster, ars_list(zeros), root)


def test_empty_expected_map_fails(monkeypatch):
    monkeypatch.setattr(smoke, "build_max_runners_map", lambda *_: {})
    with pytest.raises(AssertionError, match="no AutoscalingRunnerSets configured"):
        run_check(monkeypatch, STAGING[0], ars_list({}))


@pytest.mark.parametrize("cluster", ["meta-prod-aws-ue2", "lf-dev-aws-ue1"])
def test_non_staging_clusters_skip(monkeypatch, cluster):
    with pytest.raises(pytest.skip.Exception):
        run_check(monkeypatch, cluster, ars_list({}))


@pytest.mark.parametrize("value", [True, -1, "3", None])
def test_invalid_configured_limits_fail(monkeypatch, value):
    monkeypatch.setattr(smoke, "build_max_runners_map", lambda *_: {"a": value, "b": 1})
    with pytest.raises(AssertionError, match="invalid configured limits"):
        run_check(monkeypatch, STAGING[0], ars_list({"a": 1, "b": 1}))


# --- The real step script, with fake just/kubectl/uv ------------------------------------------

FAKE_JUST = """#!/usr/bin/env bash
printf 'just %s OSDC_UNTAINT_NODES=%s\\n' "$*" "${OSDC_UNTAINT_NODES-unset}" >> "$FAKE_LOG"
exit "$FAKE_JUST_EXIT"
"""
FAKE_KUBECTL = """#!/usr/bin/env bash
printf 'kubectl %s\\n' "$*" >> "$FAKE_LOG"
if [ "$*" = "config current-context" ]; then echo "$FAKE_CONTEXT"; else cat "$FAKE_STATE"; fi
"""
FAKE_UV = """#!/usr/bin/env bash
[ "$1 $2" = "run pytest" ] || { echo "unexpected uv call: $*" >&2; exit 97; }
shift 2
exec "$FAKE_PYTHON" -m pytest -p no:cacheprovider "$@"
"""


@pytest.mark.parametrize(
    ("cluster", "state", "just_exit", "ok"),
    [
        (STAGING[0], "resumed", 0, True),
        (STAGING[1], "resumed", 0, True),
        (STAGING[0], "drained", 0, False),
        (STAGING[0], "resumed", 1, False),
    ],
)
def test_step_script_end_to_end(tmp_path, cluster, state, just_exit, ok):
    for name, body in (("just", FAKE_JUST), ("kubectl", FAKE_KUBECTL), ("uv", FAKE_UV)):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    expected = expected_map(cluster)
    live = expected if state == "resumed" else dict.fromkeys(expected, 0)
    (tmp_path / "state.json").write_text(json.dumps(ars_list(live)))
    (tmp_path / "step.sh").write_text(resume_step()["run"])
    log = tmp_path / "log"
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FAKE_LOG": str(log),
        "FAKE_STATE": str(tmp_path / "state.json"),
        "FAKE_PYTHON": sys.executable,
        "FAKE_JUST_EXIT": str(just_exit),
        "FAKE_CONTEXT": load_clusters_yaml(OSDC)["clusters"][cluster]["cluster_name"],
        **{k: (cluster if v == "${{ inputs.cluster }}" else v) for k, v in resume_step()["env"].items()},
    }
    result = subprocess.run(
        # GitHub runs a step without `shell:` as `bash -e {0}`.
        ["bash", "-e", str(tmp_path / "step.sh")],
        cwd=OSDC,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    calls = log.read_text().splitlines()
    assert calls[0] == f"just resume-runners {cluster} OSDC_UNTAINT_NODES=no"
    if just_exit:
        assert calls == calls[:1]
    else:
        assert "kubectl -n arc-runners get autoscalingrunnersets -o json" in calls


# --- Wiring -----------------------------------------------------------------------------------


def test_step_is_the_last_step_of_the_deploy_job_and_follows_deploy():
    steps = deploy_steps()
    assert steps[-1] is resume_step()
    deploy = steps[-2]
    assert deploy["name"] == "Deploy ${{ inputs.cluster }}"
    assert deploy["run"].startswith("just deploy ")
    for step in (deploy, resume_step()):
        assert "continue-on-error" not in step


def test_step_resumes_then_runs_the_smoke_check():
    step = resume_step()
    assert step["if"] == SELECTOR
    # No status function: GitHub's implicit success() skips the step after a failed deploy.
    assert not re.search(r"\b(always|failure|cancelled|success)\(", step["if"])
    assert 0 < step["timeout-minutes"] <= 30
    assert step["env"] == {"CLUSTER": "${{ inputs.cluster }}", "OSDC_UNTAINT_NODES": "no"}
    run = step["run"]
    assert "${{" not in run
    assert run.index('just resume-runners "$CLUSTER"') < run.index(
        f'uv run pytest {SMOKE_FILE} --cluster-id="$CLUSTER"'
    )
    assert (OSDC / SMOKE_FILE).is_file()


def test_selector_matches_staging_clusters_and_skips_the_rest():
    needle = re.fullmatch(r"\$\{\{ contains\(inputs\.cluster, '([^']+)'\) \}\}", resume_step()["if"])
    assert needle

    def selected(cluster: str) -> bool:
        return needle[1].lower() in cluster.lower()  # GitHub's contains() ignores case

    clusters = load_clusters_yaml(OSDC)["clusters"]
    assert {c for c in clusters if selected(c)} >= set(STAGING)
    skipped = [c for c in clusters if "-prod-" in c or "-dev-" in c]
    assert skipped
    assert not any(selected(c) for c in skipped)


@pytest.mark.parametrize(("limits", "allowed"), [([0, 0], False), ([], False), ([0, 2], True), ([None], True)])
def test_production_canaries_require_live_capacity(limits, allowed):
    steps = workflow(DEPLOY)["jobs"]["integration"]["steps"]
    guard, dispatch = steps[-2:]
    assert guard["if"] == "${{ contains(inputs.cluster, '-prod-') }}"
    assert "continue-on-error" not in guard
    assert "if" not in dispatch
    assert dispatch["run"].startswith("just integration-test ")
    result = subprocess.run(
        ["bash", "-euc", 'just() { :; }; kubectl() { echo "$SETS"; }\n' + guard["run"]],
        env={
            "CLUSTER": "test-prod-cluster",
            "SETS": json.dumps(ars_list(limits={str(i): n for i, n in enumerate(limits)})),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        assert "re-run failed jobs" in result.stdout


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
