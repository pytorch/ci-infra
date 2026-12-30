"""Unit tests for git_object_cache_checks.py, and for the workflow it completes."""

import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import git_object_cache_checks
import pytest
import yaml
from actions_cache_check import KubectlError
from actions_cache_pod_checks import PodCheck, PodCheckError
from git_object_cache_check import CANARY_JOBS
from git_object_cache_checks import GitObjectCacheChecks, embed_scripts
from phases import generate_workflow

UPSTREAM = Path(__file__).resolve().parents[3]
CLUSTERS = yaml.safe_load((UPSTREAM / "clusters.yaml").read_text())["clusters"]
WITH = {"cluster": {"modules": ["git-object-cache", "arc-runners-opt"]}}
CHECKOUT = "pytorch/test-infra/.github/actions/checkout@main"
JOB = "test-git-object-cache"
RELEASE_STEP = "Verify the Git object cache is out of reach"


def _render(cluster_id):
    cluster = CLUSTERS[cluster_id]
    return generate_workflow(
        UPSTREAM,
        prefix="mt-",
        cluster_id=cluster_id,
        cluster_name=cluster_id,
        cluster_modules=cluster.get("modules", []),
        ecr_pull_resolved_tag="testtag",
        ecr_pull_sha="testsha",
        region=cluster.get("region", ""),
        actions_cache_release_branch="release/2.16",
    )


def _jobs(cluster_id):
    return yaml.safe_load(_render(cluster_id))["jobs"]


@pytest.mark.parametrize("cluster_id", CLUSTERS)
def test_only_clusters_with_the_cache_run_its_canaries(cluster_id):
    modules = set(CLUSTERS[cluster_id].get("modules", []))
    jobs = _jobs(cluster_id)
    enabled = "git-object-cache" in modules and bool({"arc-runners", "arc-runners-opt"} & modules)
    assert (JOB in jobs) is enabled
    assert "GIT_OBJECT_CACHE" not in _render(cluster_id)
    release = jobs.get("test-release-x86", {}).get("steps", [])
    assert [step["name"] for step in release].count(RELEASE_STEP) == (1 if enabled and release else 0)


@pytest.fixture(scope="module")
def staging():
    return _jobs("meta-staging-aws-ue1")


def test_the_canaries_are_the_jobs_the_check_reads(staging):
    job = staging[JOB]
    matrix = job["strategy"]["matrix"]["include"]
    names = [(job["name"].replace("${{ matrix.name }}", entry["name"]), entry["repository"]) for entry in matrix]
    assert names == list(CANARY_JOBS.values())
    assert job["strategy"]["fail-fast"] is False
    assert {entry["repository"]: entry["filter"] for entry in matrix} == {
        "pytorch/pytorch": "tree:0",
        "pytorch/executorch": "",
    }


def test_the_three_checkouts_differ_only_in_control_and_path(staging):
    checkouts = [step for step in staging[JOB]["steps"] if step.get("uses") == CHECKOUT]
    assert [step.get("env", {}).get("OSDC_GIT_CACHE_CONTROL") for step in checkouts] == ["direct", "mixed", None]
    paths = [step["with"].pop("path") for step in checkouts]
    assert checkouts[0]["with"] == checkouts[1]["with"] == checkouts[2]["with"]
    assert checkouts[0]["with"]["ref"] == "${{ steps.pin.outputs.sha }}"
    runs = [step["run"] for step in staging[JOB]["steps"] if "run" in step]
    assert runs[2].endswith(f"warm {paths[0]}")
    assert runs[3].endswith("compare " + " ".join(paths))


def _run_step(script, tmp_path, **env):
    return subprocess.run(
        ["bash", "-e", "-c", script],
        env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), **env},
        capture_output=True,
        text=True,
    )


def test_the_job_writes_the_scripts_and_can_run_them(staging, tmp_path):
    write, pin = staging[JOB]["steps"][:2]
    assert _run_step(write["run"], tmp_path).returncode == 0
    for file in ("git_object_cache_probe.py", "git_object_cache_canary.py"):
        assert (tmp_path / file).read_text() == Path(__file__).with_name(file).read_text()
    python = pin["run"].replace("python3", sys.executable, 1)
    proc = _run_step(python, tmp_path, REPOSITORY="pytorch/pytorch")
    assert proc.returncode != 0
    assert "/etc/osdc-git-cache/v1 holds no valid configuration" in proc.stderr


def test_the_release_step_runs_right_after_the_cpu_count_check(staging):
    names = [step["name"] for step in staging["test-release-x86"]["steps"]]
    assert names[:2] == ["Verify CPU count", RELEASE_STEP]
    run = staging["test-release-x86"]["steps"][1]["run"]
    assert run.rstrip().endswith('git_object_cache_probe.py" denied')
    assert RELEASE_STEP not in [step["name"] for step in staging["test-release-arm64"]["steps"]]


def test_embedded_scripts_hold_nothing_the_runner_or_the_generator_would_fill_in():
    scripts = embed_scripts("  {{GIT_OBJECT_CACHE_PROBE}}\n    {{GIT_OBJECT_CACHE_CANARY}}\n")
    assert "{{" not in scripts
    assert "END_OF_SCRIPT" not in scripts
    assert re.match(r'  """What one pod', scripts)
    assert '\n    """The steps of' in scripts


def test_embedding_leaves_other_text_alone():
    text = "a: {{PREFIX}}\n# {{GIT_OBJECT_CACHE_PROBE}} in a sentence\n"
    assert embed_scripts(text) == text


# ── The checks of a run ─────────────────────────────────────────────────


@pytest.fixture
def mocks(monkeypatch):
    pod = MagicMock(spec=PodCheck)
    pod.is_alive.return_value = False
    pod.result = {"status": "passed"}
    made = MagicMock()
    made.start_probe_checks.return_value = {"git_object_cache_allowed": pod}
    made.check_job.side_effect = lambda runs, repo, job, repository: {"status": "passed", "reason": f"{repo} {job}"}
    for name in ("start_probe_checks", "stop_pod_checks", "check_job"):
        monkeypatch.setattr(git_object_cache_checks, name, getattr(made, name))
    made.pod = pod
    return made


def test_a_run_collects_pods_and_jobs_and_stops_the_pods(mocks):
    checks = GitObjectCacheChecks()
    checks.start(WITH, UPSTREAM)
    image, run_id = mocks.start_probe_checks.call_args.args
    assert "python" in image
    rows = checks.results([{"jobs": []}], "org/canary")
    assert set(rows) == {*CANARY_JOBS, "git_object_cache_allowed"}
    assert rows["git_object_cache_executorch"]["reason"] == "org/canary test-git-object-cache-executorch"
    checks.stop()
    mocks.stop_pod_checks.assert_called_once_with([mocks.pod], run_id)


@pytest.mark.parametrize("modules", [["arc-runners"], ["git-object-cache"], []])
def test_other_clusters_have_no_check(mocks, modules):
    checks = GitObjectCacheChecks()
    checks.start({"cluster": {"modules": modules}}, UPSTREAM)
    assert checks.results([], "org/canary") == {}
    checks.stop()
    assert mocks.mock_calls == []


@pytest.mark.parametrize("error", [PodCheckError("no cache pod"), KubectlError("forbidden"), OSError("no kubectl")])
def test_pods_that_cannot_start_fail_the_run_but_not_the_other_checks(mocks, error):
    mocks.start_probe_checks.side_effect = error
    checks = GitObjectCacheChecks()
    checks.start(WITH, UPSTREAM)
    rows = checks.results([], "org/canary")
    assert set(rows) == {*CANARY_JOBS, "git_object_cache_start"}
    assert rows["git_object_cache_start"]["status"] == "failed"
    assert str(error) in rows["git_object_cache_start"]["reason"]
    checks.stop()
    mocks.stop_pod_checks.assert_not_called()


def test_nothing_happens_before_the_start(mocks):
    checks = GitObjectCacheChecks()
    assert checks.results([], "org/canary") == {}
    checks.stop()
    assert mocks.mock_calls == []
