"""Unit tests for actions_cache_checks.py."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import actions_cache_checks
import pytest
from actions_cache_check import KubectlError
from actions_cache_checks import ActionsCacheChecks, canary_release_branch, resolve_release_branch, sync_settings
from actions_cache_pod_checks import PodCheck, PodCheckError

PR_AT = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
UPSTREAM = Path(__file__).resolve().parents[3]
CFG = {
    "cluster": {"region": "us-east-2", "modules": ["arc", "actions-cache", "arc-runners"]},
    "defaults": {"actions_cache": {"repos": "pytorch/pytorch:main", "wait_timeout_seconds": 30}},
}


@pytest.fixture
def starts(monkeypatch):
    observer = MagicMock()
    observer.is_alive.return_value = False
    observer.result = {"status": "passed"}
    pod = MagicMock(spec=PodCheck)
    pod.is_alive.return_value = False
    pod.result = {"status": "failed"}
    mocks = MagicMock()
    mocks.start_observer.return_value = observer
    mocks.start_pod_checks.return_value = {"actions_cache_cold": pod}
    mocks.pod = pod
    mocks.start_live_checks.return_value = {}
    for name in ("start_observer", "start_live_checks", "start_pod_checks", "stop_pod_checks"):
        monkeypatch.setattr(actions_cache_checks, name, getattr(mocks, name))
    return mocks


def _start(cfg=CFG):
    checks = ActionsCacheChecks()
    checks.start(cfg, "c1", UPSTREAM, "branch", PR_AT, "org/canary", "release/2.16")
    return checks


def test_settings_match_the_generated_runner_pods():
    settings = sync_settings(CFG, "c1", UPSTREAM)
    assert settings.image.startswith("public.ecr.aws/docker/library/python:3.12-slim@sha256:")
    assert (settings.repos, settings.wait_timeout) == ("pytorch/pytorch:main", 30)
    assert (settings.bucket, settings.region) == ("pytorch-actions-cache-c1", "us-east-2")


def test_starts_collects_and_stops_every_check(starts):
    checks = _start()
    modules, *_, release_branch, repos = starts.start_observer.call_args.args
    assert release_branch == "release/2.16"
    assert {"arc-runners", "actions-cache"} <= modules
    assert repos == "pytorch/pytorch:main"
    settings, run_id = starts.start_pod_checks.call_args.args
    assert settings.bucket == "pytorch-actions-cache-c1"
    assert checks.results() == {"actions_cache": {"status": "passed"}, "actions_cache_cold": {"status": "failed"}}
    checks.stop()
    starts.stop_pod_checks.assert_called_once_with([starts.pod], run_id)


def test_nothing_runs_without_the_module(starts):
    checks = _start({**CFG, "cluster": {"modules": ["arc", "arc-runners"]}})
    starts.start_observer.assert_not_called()
    starts.start_pod_checks.assert_not_called()
    assert checks.results() == {}
    checks.stop()
    starts.stop_pod_checks.assert_not_called()


def test_pod_checks_run_even_when_the_canary_has_no_cached_repo(starts):
    starts.start_observer.return_value = None
    assert list(_start().results()) == ["actions_cache_cold"]


def test_live_checks_are_collected(starts):
    starts.start_live_checks.return_value = {"actions_cache_job_down": starts.start_observer.return_value}
    results = _start().results()
    assert results["actions_cache_job_down"] == {"status": "passed"}
    modules, *_, repos = starts.start_live_checks.call_args.args
    assert "arc-runners" in modules
    assert repos == "pytorch/pytorch:main"


def test_a_failed_start_is_a_failed_row(starts, caplog):
    starts.start_pod_checks.side_effect = PodCheckError("no image")
    checks = _start()
    assert checks.results()["actions_cache_start"] == {"status": "failed", "reason": "could not start: no image"}
    assert "Traceback" in caplog.text
    checks.stop()
    starts.stop_pod_checks.assert_not_called()


GLOB = "pytorch/pytorch:main,pytorch/pytorch:release/*"


def _entry(repo, branch, published="a" * 40):
    return {"repo": repo, "branch": branch, "published_sha": published}


def _state(*entries):
    return json.dumps({"entries": {str(i): entry for i, entry in enumerate(entries)}})


@pytest.fixture
def sources(monkeypatch):
    """The fetcher (run_kubectl) and GitHub (run_cmd_with_retry), neither of which answers unless a test says so."""
    mocks = MagicMock()
    mocks.run_kubectl.side_effect = AssertionError("fetcher asked")
    mocks.run_cmd_with_retry.side_effect = AssertionError("GitHub asked")
    for name in ("run_kubectl", "run_cmd_with_retry"):
        monkeypatch.setattr(actions_cache_checks, name, getattr(mocks, name))
    return mocks


def _fetcher_says(sources, text):
    sources.run_kubectl.side_effect = None
    sources.run_kubectl.return_value = text


def _github_says(sources, *branches, returncode=0, stderr=""):
    stdout = "".join(f"{'b' * 40}\trefs/heads/{branch}\n" for branch in branches)
    sources.run_cmd_with_retry.side_effect = None
    sources.run_cmd_with_retry.return_value = subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_named_release_branch_is_used_as_is(sources, dry_run):
    repos = f"{GLOB},pytorch/test-infra:release/2.17,pytorch/pytorch:release/2.15"
    assert resolve_release_branch(repos, dry_run) == "release/2.15"


def test_a_glob_takes_the_newest_branch_the_fetcher_published(sources):
    entries = [
        _entry("pytorch/pytorch", "main"),
        _entry("pytorch/pytorch", "release/2.9"),
        _entry("pytorch/pytorch", "release/2.16"),
        _entry("pytorch/pytorch", "release/2.17", published=None),
        _entry("pytorch/test-infra", "release/2.18"),
        _entry("actions/checkout", None),
    ]
    _fetcher_says(sources, _state(*entries))
    assert resolve_release_branch(GLOB) == "release/2.16"
    (args,), kwargs = sources.run_kubectl.call_args
    assert args[:4] == ["exec", "deploy/actions-cache-fetcher", "-c", "fetcher"]
    assert kwargs == {"namespace": "actions-cache"}
    compile(args[-1], "probe", "exec")


@pytest.mark.parametrize(
    ("state", "message"),
    [
        (_state(_entry("pytorch/pytorch", "main")), "has published no pytorch/pytorch release branch"),
        ('{"repos": {}}', "could not read the actions-cache fetcher"),
        ("not json", "could not read the actions-cache fetcher"),
    ],
)
def test_a_fetcher_without_a_release_branch_is_an_error(sources, state, message):
    _fetcher_says(sources, state)
    with pytest.raises(RuntimeError, match=message):
        resolve_release_branch(GLOB)


def test_an_unreachable_fetcher_is_an_error(sources):
    sources.run_kubectl.side_effect = KubectlError("no pod")
    with pytest.raises(RuntimeError, match="no pod"):
        resolve_release_branch(GLOB)


@pytest.mark.parametrize(
    ("repos", "dry_run"),
    [(GLOB, True), ("pytorch/pytorch:main", False), ("pytorch/test-infra:release/*", False)],
)
def test_github_is_asked_in_a_dry_run_and_without_a_release_entry(sources, repos, dry_run):
    _github_says(sources, "release/2.9", "release/2.16", "release/2.17-rc")
    assert resolve_release_branch(repos, dry_run) == "release/2.16"
    (args,), _ = sources.run_cmd_with_retry.call_args
    assert args[-2:] == ["https://github.com/pytorch/pytorch.git", "refs/heads/release/*"]


def test_github_failures_are_errors(sources):
    _github_says(sources, returncode=128, stderr="HTTP 429\n")
    with pytest.raises(RuntimeError, match="exited 128: HTTP 429"):
        resolve_release_branch(GLOB, dry_run=True)
    _github_says(sources, "main")
    with pytest.raises(RuntimeError, match="GitHub lists no pytorch/pytorch release branch"):
        resolve_release_branch(GLOB, dry_run=True)
    sources.run_cmd_with_retry.side_effect = subprocess.TimeoutExpired("git", 60)
    with pytest.raises(RuntimeError, match="timed out after 60s"):
        resolve_release_branch(GLOB, dry_run=True)


def test_the_canary_branch_is_only_resolved_where_the_job_runs(sources):
    cfg = {**CFG, "defaults": {"actions_cache": {"repos": "pytorch/pytorch:release/2.16"}}}
    assert canary_release_branch(cfg, False) == "release/2.16"
    for modules in (["arc-runners"], ["actions-cache"], []):
        assert canary_release_branch({**CFG, "cluster": {"modules": modules}}, False) == ""
