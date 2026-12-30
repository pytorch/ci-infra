"""Unit tests for actions_cache_live_checks.py."""

import json
import subprocess
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from actions_cache_check import JobPodsObserver
from actions_cache_live_checks import (
    COLD_JOBS,
    DOWN_JOB,
    STEP_NAME,
    CacheDownObserver,
    ColdNodeObserver,
    SyncRun,
    evaluate_cold,
    evaluate_down,
    most_at_once,
    start_live_checks,
)
from actions_cache_sync_log import configured_entries

SHA = "a" * 40
ENTRY = "pytorch/pytorch:main"
ENTRIES = configured_entries(ENTRY)
PR_AT = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
SAVED = f"Save archive 'https://codeload.github.com/pytorch/test-infra/tar.gz/{SHA}' into /home/runner/x.tar.gz.\n"
HIT = f"Found action archive '/opt/actions-cache-view/pytorch_pytorch/{SHA}.tar.gz' in cache directory '/opt'\n"


def _sync(outcome="error: fetcher unreachable", start=0, end=5, node="n1"):
    return SyncRun(
        node=node,
        log=f"actions-cache-sync: INFO repo={ENTRY} sha={SHA} outcome={outcome} seconds=1.0\n",
        terminated={
            "exitCode": 0,
            "startedAt": f"2026-12-23T10:00:{start:02d}Z",
            "finishedAt": f"2026-12-23T10:00:{end:02d}Z",
        },
    )


class TestEvaluateDown:
    def test_pass(self):
        passed, reason = evaluate_down(_sync(), SAVED, ENTRIES)
        assert (passed, reason) == (True, "the init container gave up in 5s and the runner downloaded from codeload")

    @pytest.mark.parametrize(
        ("sync", "diag", "problem"),
        [
            (_sync("warm"), SAVED, f"{ENTRY}: warm"),
            (_sync(end=21), SAVED, "took 21s, more than 20s"),
            (_sync(), SAVED + HIT, "took an archive from the cache"),
            (_sync(), "", "did not download pytorch_test-infra from codeload"),
        ],
    )
    def test_failures(self, sync, diag, problem):
        passed, reason = evaluate_down(sync, diag, ENTRIES)
        assert passed is False
        assert problem in reason


class TestEvaluateCold:
    def test_pass_reports_the_overlap(self):
        syncs = {"r1": _sync("downloaded", 0, 9), "r2": _sync("warm", 2, 10), "r3": _sync("warm", 30, 31)}
        passed, reason = evaluate_cold(syncs, ENTRIES)
        assert passed is True
        assert reason == (
            "node n1: 3 syncs shared one download per archive (1 archive(s)); at most 2 syncs ran at once"
        )

    def test_split_nodes_fail(self):
        passed, reason = evaluate_cold({"r1": _sync("downloaded"), "r2": _sync("warm", node="n2")}, ENTRIES)
        assert (passed, reason) == (False, "the runners were on 2 nodes, expected 1: n1, n2")

    def test_warm_cache_fails(self):
        passed, reason = evaluate_cold({"r1": _sync("warm"), "r2": _sync("warm")}, ENTRIES)
        assert passed is False
        assert "the cache was not cold" in reason

    def test_most_at_once_without_overlap(self):
        assert most_at_once([_sync(start=0, end=1), _sync(start=5, end=6)]) == 1


# ── Observers ───────────────────────────────────────────────────────────


def _job(name, runner, status="in_progress", step="in_progress"):
    return {
        "name": name,
        "status": status,
        "conclusion": "failure" if status == "completed" else None,
        "runner_name": runner,
        "steps": [{"name": STEP_NAME, "status": step}],
    }


class Kubectl:
    """Serves get, logs and exec for the runner pods in *syncs*."""

    def __init__(self, syncs, diag=""):
        self.syncs = syncs
        self.diag = diag
        self.calls = []

    def __call__(self, cmd, **_kwargs):
        verb, *args = cmd[3:]
        self.calls.append(verb)
        sync = self.syncs[args[1] if verb == "get" else args[0]]
        out = {
            "get": json.dumps(
                {
                    "spec": {"nodeName": sync.node},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "wait-for-hooks", "state": {"terminated": {}}},
                            {"name": "actions-cache-sync", "state": {"terminated": sync.terminated}},
                        ]
                    },
                }
            ),
            "logs": sync.log,
            "exec": self.diag,
        }[verb]
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def _observe(cls, polls, kubectl):
    """Run an observer over *polls*, the job list each poll sees."""
    now = [0.0]
    pages = iter(polls)
    observer = cls(
        "branch",
        PR_AT,
        "org/canary",
        repos=ENTRY,
        timeout_s=120,
        fetch_runs=MagicMock(return_value=[{"databaseId": 7, "createdAt": "t"}]),
        gh=lambda _endpoint: {"total_count": 1, "jobs": next(pages, polls[-1])},
        run=kubectl,
        sleep=lambda s: now.__setitem__(0, now[0] + s),
        clock=lambda: now[0],
    )
    observer.run()
    return observer.result


def test_cache_down_end_to_end():
    kubectl = Kubectl({"r1": _sync()}, SAVED)
    result = _observe(CacheDownObserver, [[_job(DOWN_JOB, "r1")]], kubectl)
    assert result["status"] == "passed"
    assert result["reason"].startswith("runner r1: ")
    assert kubectl.calls == ["get", "logs", "exec"]


def test_cold_node_reads_each_runner_once_as_it_shows_up():
    syncs = {f"r{i}": _sync("warm" if i > 1 else "downloaded") for i in range(1, 5)}
    ready = [_job(name, f"r{i}") for i, name in enumerate(COLD_JOBS, 1)]
    waiting = [_job(name, None, "queued") for name in COLD_JOBS]
    finished = [_job(name, f"r{i}", "completed") for i, name in enumerate(COLD_JOBS, 1)]
    kubectl = Kubectl(syncs)
    result = _observe(ColdNodeObserver, [waiting, ready[:2] + waiting[2:], finished[:2] + ready[2:]], kubectl)
    assert result["status"] == "passed", result
    assert "4 syncs shared one download" in result["reason"]
    assert kubectl.calls == ["get", "logs"] * 4


def test_cold_node_times_out_naming_the_missing_jobs():
    jobs = [_job(COLD_JOBS[0], "r1"), _job(COLD_JOBS[1], None, "queued")]
    result = _observe(ColdNodeObserver, [jobs], Kubectl({"r1": _sync("downloaded")}))
    assert result["status"] == "failed"
    assert f"job {COLD_JOBS[1]} is queued; job {COLD_JOBS[2]} not in the run yet" in result["reason"]
    assert COLD_JOBS[0] not in result["reason"]


def test_a_job_that_ends_before_it_was_read_fails():
    result = _observe(CacheDownObserver, [[_job(DOWN_JOB, "r1", "completed")]], Kubectl({}))
    assert result["status"] == "failed"
    assert f"job {DOWN_JOB} finished (failure)" in result["reason"]


# ── Wiring ──────────────────────────────────────────────────────────────


def test_started_only_with_the_test_runner_types(monkeypatch):
    started = []
    monkeypatch.setattr(JobPodsObserver, "start", lambda self: started.append(self))
    args = ("branch", PR_AT, "org/canary", ENTRY)
    assert start_live_checks({"arc-runners", "actions-cache"}, *args) == {}
    observers = start_live_checks({"arc-runners", "actions-cache", "arc-runners-cache-test"}, *args)
    assert list(observers) == ["actions_cache_job_down", "actions_cache_job_cold"]
    assert started == list(observers.values())
    assert observers["actions_cache_job_down"]._entries == ENTRIES
