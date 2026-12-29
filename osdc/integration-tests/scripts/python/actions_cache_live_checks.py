"""Live checks on the test-only runner types of modules/arc-runners-cache-test: cache down, and a cold node."""

import json
from dataclasses import dataclass
from datetime import datetime

from actions_cache_check import JobPodsObserver, downloaded_from_codeload, read_diag_log, run_kubectl
from actions_cache_pod_checks import MAX_UNREACHABLE_SECONDS, container_seconds
from actions_cache_sync_log import EntrySpec, configured_entries, evaluate_single_download, evaluate_unreachable

MODULE = "arc-runners-cache-test"
STEP_NAME = "Keep the runner pod alive"
DOWN_JOB = "test-actions-cache-down"
COLD_JOBS = tuple(f"test-actions-cache-cold-{i}" for i in range(1, 5))
SYNC_CONTAINER = "actions-cache-sync"
DOWN_JOB_REPO_KEY = "pytorch_test-infra"
ANY_HIT = "Found action archive '"


@dataclass(frozen=True)
class SyncRun:
    """What the init container of one runner pod did."""

    node: str
    log: str
    terminated: dict


def most_at_once(runs: list[SyncRun]) -> int:
    spans = [tuple(datetime.fromisoformat(r.terminated[key]) for key in ("startedAt", "finishedAt")) for r in runs]
    return max(sum(start <= at <= end for start, end in spans) for at, _ in spans)


def evaluate_down(sync: SyncRun, diag_log: str, entries: tuple[EntrySpec, ...]) -> tuple[bool, str]:
    problems = []
    passed, reason = evaluate_unreachable(sync.log, entries)
    if not passed:
        problems.append(reason)
    seconds = container_seconds(sync.terminated)
    if seconds > MAX_UNREACHABLE_SECONDS:
        problems.append(f"the init container took {seconds:.0f}s, more than {MAX_UNREACHABLE_SECONDS}s")
    if ANY_HIT in diag_log:
        problems.append("the runner took an archive from the cache")
    if not downloaded_from_codeload(diag_log, DOWN_JOB_REPO_KEY):
        problems.append(f"the runner did not download {DOWN_JOB_REPO_KEY} from codeload")
    if problems:
        return False, "; ".join(problems)
    return True, f"the init container gave up in {seconds:.0f}s and the runner downloaded from codeload"


def evaluate_cold(syncs: dict[str, SyncRun], entries: tuple[EntrySpec, ...]) -> tuple[bool, str]:
    nodes = sorted({sync.node for sync in syncs.values()})
    if len(nodes) != 1:
        return False, f"the runners were on {len(nodes)} nodes, expected 1: {', '.join(nodes)}"
    passed, reason = evaluate_single_download({name: sync.log for name, sync in syncs.items()}, entries)
    return passed, f"node {nodes[0]}: {reason}; at most {most_at_once(list(syncs.values()))} syncs ran at once"


class _SyncObserver(JobPodsObserver):
    def __init__(self, *args, repos: str, **kwargs):
        super().__init__(*args, step_name=STEP_NAME, **kwargs)
        self._entries = configured_entries(repos)

    def _read_sync(self, runner_name: str) -> SyncRun:
        pod = json.loads(run_kubectl(["get", "pod", runner_name, "-o", "json"], self._run, self._sleep))
        statuses = {c["name"]: c["state"] for c in pod["status"]["initContainerStatuses"]}
        logs = run_kubectl(["logs", runner_name, "-c", SYNC_CONTAINER], self._run, self._sleep)
        return SyncRun(pod["spec"]["nodeName"], logs, statuses[SYNC_CONTAINER]["terminated"])


class CacheDownObserver(_SyncObserver):
    """The job of the runner type whose init container cannot reach the fetcher."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, job_names=(DOWN_JOB,), **kwargs)

    def capture(self, runner_name: str) -> tuple[SyncRun, str]:
        return self._read_sync(runner_name), read_diag_log(runner_name, self._run, self._sleep)

    def judge(self, captured: dict[str, tuple[SyncRun, str]]) -> tuple[bool, str]:
        ((runner_name, (sync, diag_log)),) = captured.items()
        passed, reason = evaluate_down(sync, diag_log, self._entries)
        return passed, f"runner {runner_name}: {reason}"


class ColdNodeObserver(_SyncObserver):
    """The jobs of the runner type whose pods share one node and a cache directory of their own."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, job_names=COLD_JOBS, **kwargs)

    def capture(self, runner_name: str) -> SyncRun:
        return self._read_sync(runner_name)

    def judge(self, captured: dict[str, SyncRun]) -> tuple[bool, str]:
        return evaluate_cold(captured, self._entries)


def start_live_checks(
    modules: set[str], branch: str, pr_created_at: datetime, canary_repo: str, repos: str
) -> dict[str, JobPodsObserver]:
    """Start both observers on clusters with the test-only runner types; the keys are their report rows."""
    if MODULE not in modules:
        return {}
    observers = {
        "actions_cache_job_down": CacheDownObserver(branch, pr_created_at, canary_repo, repos=repos),
        "actions_cache_job_cold": ColdNodeObserver(branch, pr_created_at, canary_repo, repos=repos),
    }
    for observer in observers.values():
        observer.start()
    return observers
