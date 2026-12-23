"""Unit tests for actions_cache_checks.py."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import actions_cache_checks
import pytest
from actions_cache_checks import ActionsCacheChecks, sync_settings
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
    checks.start(cfg, "c1", UPSTREAM, "branch", PR_AT, "org/canary")
    return checks


def test_settings_match_the_generated_runner_pods():
    settings = sync_settings(CFG, "c1", UPSTREAM)
    assert settings.image.startswith("public.ecr.aws/docker/library/python:3.12-slim@sha256:")
    assert (settings.repos, settings.wait_timeout) == ("pytorch/pytorch:main", 30)
    assert (settings.bucket, settings.region) == ("pytorch-actions-cache-c1", "us-east-2")


def test_starts_collects_and_stops_every_check(starts):
    checks = _start()
    modules, *_, repos = starts.start_observer.call_args.args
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
