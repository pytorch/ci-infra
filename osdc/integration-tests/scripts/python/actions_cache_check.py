"""Live check of where the canary job's action archives came from.

Every action the cluster caches must be an actions-cache hit, and every other one a codeload
download. The runner logs both only in its _diag trace, inside the runner pod, and the
ephemeral pod is deleted as soon as its job ends. So while the integration-test
workflow runs, an observer thread waits for job JOB_NAME to reach STEP_NAME (a step
that keeps the pod alive), then reads the trace with kubectl exec.
"""

import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterable
from datetime import datetime
from pathlib import Path

from phases_validation import _fetch_latest_runs
from run import format_duration, gh_api, run_cmd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "modules" / "actions-cache" / "scripts" / "python"))
from fetcher_specs import (
    PIN,
    RELEASE_RE,
    RELEASES,
    SHA_RE,
    EntrySpec,
    default_repos,
    parse_entries,
    repo_key,
)

log = logging.getLogger("osdc-integration-test")

REQUIRED_MODULES = ("arc-runners", "actions-cache")
JOB_NAME = "test-actions-cache"
STEP_NAME = "Verify actions-cache job running"
RUNNER_NAMESPACE = "arc-runners"
RUNNER_CONTAINER = "runner"
VIEW_DIR = "/opt/actions-cache-view"
Item = tuple[str, str]
RELEASE_REPO = "pytorch/pytorch"
RELEASE_PLACEHOLDER = "{{ACTIONS_CACHE_RELEASE_BRANCH}}"
# The (repo, ref) of the canary job's actions, in the order of its steps. The cluster's actions_cache.repos says which must hit.
CANARY_ACTIONS: tuple[Item, ...] = (
    (RELEASE_REPO, "main"),
    (RELEASE_REPO, RELEASE_PLACEHOLDER),
    ("pytorch/test-infra", "main"),
    ("pytorch/ci-infra", "main"),
    ("actions/checkout", "11bd71901bbe5b1630ceea73d27597364c9af683"),
)
COPY_FAILURE = "Failed to copy action archive"
DIAG_LOG_COMMAND = "cat /home/runner/_diag/Worker_*.log"

JOBS_PAGE_SIZE = 100
OBSERVE_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 15
KUBECTL_ATTEMPTS = 3
KUBECTL_RETRY_DELAY_SECONDS = 10
KUBECTL_TIMEOUT_SECONDS = 60
JOIN_TIMEOUT_SECONDS = 300

_LOOKUP_RE = re.compile(r"Check if action archive '(?P<repo>[^'@]+)@(?P<sha>[^']+)' already exists")


# ── Pure logic ──────────────────────────────────────────────────────────


def hit_marker(repo_key: str) -> str:
    """The runner's trace line prefix for a cache hit on *repo_key* (ActionManager.cs)."""
    return f"Found action archive '{VIEW_DIR}/{repo_key}/"


def canary_items(release_branch: str) -> tuple[Item, ...]:
    """CANARY_ACTIONS with the release branch filled in."""
    return tuple((repo, ref.replace(RELEASE_PLACEHOLDER, release_branch)) for repo, ref in CANARY_ACTIONS)


def cached_items(items: Iterable[Item], repos: str | list[str] | None) -> tuple[Item, ...]:
    """The *items* the cluster caches, from actions_cache.repos (the module's default when unset)."""
    entries = parse_entries(repos or default_repos(), bare_branch="main")

    def covers(entry: EntrySpec, repo: str, ref: str) -> bool:
        if entry.repo != repo:
            return False
        if entry.kind == RELEASES:
            return RELEASE_RE.fullmatch(ref) is not None
        return ref == (entry.sha if entry.kind == PIN else entry.branch)

    return tuple(item for item in items if any(covers(entry, *item) for entry in entries))


def downloaded_from_codeload(text: str, repo_key: str) -> bool:
    """Whether the runner downloaded *repo_key*'s archive (ActionManager.cs traces the URL before each download)."""
    repo = re.escape(repo_key.replace("_", "/", 1))
    return re.search(rf"Save archive '[^']*/{repo}/", text, re.IGNORECASE) is not None


def archive_lookups(text: str) -> dict[str, list[tuple[str, str]]]:
    """Per lower-case repo, the (sha, trace) of each of its action downloads, oldest first.

    The runner looks in its archive cache once per download and downloads one action at a time,
    so the trace of a download runs until the next lookup (ActionManager.cs).
    """
    lookups: dict[str, list[tuple[str, str]]] = {}
    found = list(_LOOKUP_RE.finditer(text))
    ends = [match.start() for match in found[1:]] + [len(text)]
    for match, end in zip(found, ends, strict=False):
        lookups.setdefault(match["repo"].lower(), []).append((match["sha"], text[match.start() : end]))
    return lookups


def evaluate_diag_log(text: str, items: Iterable[Item], cached: Collection[Item]) -> tuple[bool, str]:
    """Pass only when each of *items* in *cached* was a cache hit, each other one a codeload download, and no copy failed.

    The trace gives a download's sha but not its ref. The runner downloads a job's actions in step
    order, and those nested in them afterwards, so the nth lookup of a repo is its nth item.
    """
    lookups = archive_lookups(text)
    looked_up = sorted({f"{repo}@{sha}" for repo, found in lookups.items() for sha, _ in found})
    hits, downloads = [], []
    problems: dict[str, list[str]] = {}
    for item in items:
        repo, ref = item
        name = f"{repo}@{ref}"
        found = lookups.get(repo.lower())
        if not found:
            problems.setdefault("no archive lookup for", []).append(name)
            continue
        sha, trace = found.pop(0)
        key = repo_key(repo)
        hit = f"{hit_marker(key)}{sha}.tar.gz'" in trace
        if SHA_RE.fullmatch(ref) and sha != ref:
            problems.setdefault("another commit looked up for", []).append(name)
        elif item in cached:
            hits.append(name)
            if not hit:
                problems.setdefault("no cache hit for", []).append(name)
        else:
            downloads.append(name)
            if hit:
                problems.setdefault("unexpected cache hit for", []).append(name)
            if not downloaded_from_codeload(trace, key):
                problems.setdefault("no codeload download for", []).append(name)
    reasons = [f"{problem} {', '.join(names)}" for problem, names in problems.items()]
    if COPY_FAILURE in text:
        reasons.append(f"runner logged '{COPY_FAILURE}' and fell back to codeload")
    if not reasons:
        served = [f"served from the cache for {', '.join(hits)}"] if hits else []
        fallback = [f"downloaded from codeload for {', '.join(downloads)}"] if downloads else []
        return True, f"action archives {' and '.join(served + fallback)}"
    if looked_up:
        reasons.append(f"archives the runner looked up: {', '.join(looked_up)}")
    else:
        reasons.append("the runner never looked in a cache dir (ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE unset or missing)")
    return False, "; ".join(reasons)


def find_job(jobs: Iterable[dict], name: str = JOB_NAME) -> dict | None:
    return next((job for job in jobs if job.get("name") == name), None)


def step_status(job: dict, step_name: str = STEP_NAME) -> str | None:
    for step in job.get("steps") or []:
        if step.get("name") == step_name:
            return step.get("status")
    return None


def list_run_jobs(repo: str, run_id: int, gh: Callable = gh_api) -> list[dict] | None:
    """All jobs of a workflow run, following pagination; None when the API call fails."""
    jobs: list[dict] = []
    page = 1
    while True:
        data = gh(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page={JOBS_PAGE_SIZE}&page={page}")
        if not isinstance(data, dict):
            return None
        batch = data.get("jobs") or []
        jobs.extend(batch)
        if len(batch) < JOBS_PAGE_SIZE or len(jobs) >= data.get("total_count", len(jobs)):
            return jobs
        page += 1


# ── Observer ────────────────────────────────────────────────────────────


class KubectlError(Exception):
    """kubectl kept failing."""


def run_kubectl(
    args: list[str],
    run: Callable = run_cmd,
    sleep: Callable[[float], None] = time.sleep,
    namespace: str = RUNNER_NAMESPACE,
) -> str:
    """The output of a kubectl command in *namespace*, retried; no output counts as a failure."""
    error = ""
    for attempt in range(1, KUBECTL_ATTEMPTS + 1):
        try:
            proc = run(["kubectl", "-n", namespace, *args], check=False, timeout=KUBECTL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            log.warning("actions-cache check: kubectl %s timed out", args[0], exc_info=True)
            error = f"kubectl {args[0]} timed out after {exc.timeout}s"
        else:
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
            error = f"kubectl {args[0]} exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}"
        log.warning("actions-cache check: attempt %d/%d failed: %s", attempt, KUBECTL_ATTEMPTS, error)
        if attempt < KUBECTL_ATTEMPTS:
            sleep(KUBECTL_RETRY_DELAY_SECONDS)
    raise KubectlError(error)


def read_diag_log(runner_name: str, run: Callable = run_cmd, sleep: Callable[[float], None] = time.sleep) -> str:
    try:
        return run_kubectl(
            ["exec", runner_name, "-c", RUNNER_CONTAINER, "--", "sh", "-c", DIAG_LOG_COMMAND], run, sleep
        )
    except KubectlError as exc:
        raise KubectlError(f"could not read the _diag log of pod {runner_name}: {exc}") from exc


class JobPodsObserver(threading.Thread):
    """Reads the runner pod of each job in *job_names* while the job's *step_name* keeps it alive, then judges them.

    Subclasses say what to read (``capture``) and what must hold (``judge``). Never raises:
    every outcome ends in ``self.result``
    (``{"status": "passed"|"failed", "reason": str, "duration_s": float}``).
    """

    def __init__(
        self,
        branch: str,
        pr_created_at: datetime,
        canary_repo: str,
        *,
        job_names: Iterable[str],
        step_name: str,
        timeout_s: float = OBSERVE_TIMEOUT_SECONDS,
        poll_s: float = POLL_SECONDS,
        fetch_runs: Callable = _fetch_latest_runs,
        gh: Callable = gh_api,
        run: Callable = run_cmd,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(name="actions-cache-observer", daemon=True)
        self._branch = branch
        self._pr_created_at = pr_created_at
        self._repo = canary_repo
        self._job_names = tuple(job_names)
        self._step_name = step_name
        self._timeout_s = timeout_s
        self._poll_s = poll_s
        self._fetch_runs = fetch_runs
        self._gh = gh
        self._run = run
        self._sleep = sleep
        self._clock = clock
        self.result: dict | None = None

    def capture(self, runner_name: str) -> object:
        raise NotImplementedError

    def judge(self, captured: dict[str, object]) -> tuple[bool, str]:
        """The verdict on what ``capture`` returned for each runner, by runner name."""
        raise NotImplementedError

    def run(self) -> None:
        start = self._clock()
        try:
            passed, reason = self._observe()
        except KubectlError as exc:
            passed, reason = False, str(exc)
        except Exception as exc:
            log.exception("actions-cache check: observer failed")
            passed, reason = False, f"observer error: {type(exc).__name__}: {exc}"
        status = "passed" if passed else "failed"
        log.info("actions-cache check of %s %s: %s", ", ".join(self._job_names), status, reason)
        self.result = {"status": status, "reason": reason, "duration_s": self._clock() - start}

    def _observe(self) -> tuple[bool, str]:
        captured: dict[str, tuple[str, object]] = {}
        deadline = self._clock() + self._timeout_s
        note = "not polled yet"
        while self._clock() < deadline:
            failure, note = self._poll(captured)
            if failure:
                return False, failure
            if len(captured) == len(self._job_names):
                return self.judge(dict(captured.values()))
            log.debug("actions-cache check: %s", note)
            self._sleep(self._poll_s)
        return (
            False,
            f"timed out after {format_duration(self._timeout_s)} waiting for step '{self._step_name}' ({note})",
        )

    def _poll(self, captured: dict[str, tuple[str, object]]) -> tuple[str | None, str]:
        """One look at the runs, adding (runner name, capture) per job to *captured*: (terminal failure, progress note)."""
        runs = self._fetch_runs(self._branch, self._pr_created_at, canary_repo=self._repo)
        if not runs:
            return None, "no workflow run yet"
        for run in sorted(runs, key=lambda r: r.get("createdAt") or "", reverse=True):
            run_id = run["databaseId"]
            jobs = list_run_jobs(self._repo, run_id, gh=self._gh)
            if jobs is None:
                return None, f"could not list the jobs of run {run_id}"
            if any(find_job(jobs, name) for name in self._job_names):
                return self._capture_ready(jobs, captured)
        return None, f"job {', '.join(self._job_names)} not in the run yet"

    def _capture_ready(self, jobs: list[dict], captured: dict[str, tuple[str, object]]) -> tuple[str | None, str]:
        notes = []
        for name in self._job_names:
            if name in captured:
                continue
            job = find_job(jobs, name)
            if job is None:
                notes.append(f"job {name} not in the run yet")
            elif job.get("status") == "completed":
                return (
                    f"job {name} finished ({job.get('conclusion')}) before step '{self._step_name}' was seen running",
                    "",
                )
            elif step_status(job, self._step_name) == "in_progress" and job.get("runner_name"):
                runner_name = job["runner_name"]
                log.info("actions-cache check: reading runner pod %s of job %s", runner_name, name)
                captured[name] = (runner_name, self.capture(runner_name))
            else:
                notes.append(f"job {name} is {job.get('status')}")
        return None, "; ".join(notes)


class ActionsCacheObserver(JobPodsObserver):
    """Checks where the canary job's runner took its action archives from."""

    def __init__(
        self,
        branch: str,
        pr_created_at: datetime,
        canary_repo: str,
        *,
        items: Iterable[Item],
        cached: Collection[Item],
        **kwargs,
    ):
        super().__init__(branch, pr_created_at, canary_repo, job_names=(JOB_NAME,), step_name=STEP_NAME, **kwargs)
        self._items = tuple(items)
        self._cached = cached

    def capture(self, runner_name: str) -> str:
        return read_diag_log(runner_name, self._run, self._sleep)

    def judge(self, captured: dict[str, str]) -> tuple[bool, str]:
        ((runner_name, text),) = captured.items()
        passed, reason = evaluate_diag_log(text, self._items, self._cached)
        return passed, f"runner {runner_name}: {reason}"


# ── Wiring for run.py ───────────────────────────────────────────────────


def start_observer(
    modules: set[str],
    branch: str,
    pr_created_at: datetime,
    canary_repo: str,
    release_branch: str,
    repos: str | list[str] | None = None,
) -> ActionsCacheObserver | None:
    """Start the observer on clusters with every REQUIRED_MODULES entry; None elsewhere.

    *repos* is the cluster's actions_cache.repos: the job's actions it covers must hit, the others must use codeload.
    """
    if not all(m in modules for m in REQUIRED_MODULES):
        return None
    items = canary_items(release_branch)
    cached = cached_items(items, repos)
    if not cached:
        log.warning("actions-cache check: skipped, actions_cache.repos (%s) caches none of %s", repos, items)
        return None
    observer = ActionsCacheObserver(branch, pr_created_at, canary_repo, items=items, cached=cached)
    observer.start()
    log.info("actions-cache check: observer started (waits for job %s)", JOB_NAME)
    return observer


def collect_result(observer: threading.Thread, timeout: float = JOIN_TIMEOUT_SECONDS) -> dict:
    observer.join(timeout)
    if observer.is_alive() or observer.result is None:
        return {"status": "failed", "reason": f"observer still running {format_duration(timeout)} after the workflows"}
    return observer.result
