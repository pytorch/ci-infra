"""Live check of where the canary job's action archives came from.

Every repo the cluster caches must be an actions-cache hit, and every other one a codeload
download. The runner logs both only in its _diag trace, inside the runner pod, and the
ephemeral pod is deleted as soon as its job ends. So while the integration-test
workflow runs, an observer thread waits for job JOB_NAME to reach STEP_NAME (a step
that keeps the pod alive), then reads the trace with kubectl exec.
"""

import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime

from phases_validation import _fetch_latest_runs
from run import format_duration, gh_api, run_cmd

log = logging.getLogger("osdc-integration-test")

REQUIRED_MODULES = ("arc-runners", "actions-cache")
JOB_NAME = "test-actions-cache"
STEP_NAME = "Verify actions-cache job running"
RUNNER_NAMESPACE = "arc-runners"
RUNNER_CONTAINER = "runner"
VIEW_DIR = "/opt/actions-cache-view"
# The repos whose @main actions the canary job references: those in actions_cache.repos must hit, the others use codeload.
JOB_REPO_KEYS = ("pytorch_pytorch", "pytorch_test-infra")
COPY_FAILURE = "Failed to copy action archive"
DIAG_LOG_COMMAND = "cat /home/runner/_diag/Worker_*.log"

JOBS_PAGE_SIZE = 100
OBSERVE_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 15
KUBECTL_ATTEMPTS = 3
KUBECTL_RETRY_DELAY_SECONDS = 10
KUBECTL_TIMEOUT_SECONDS = 60
JOIN_TIMEOUT_SECONDS = 300

_LOOKUP_RE = re.compile(r"Check if action archive '([^']+)' already exists")


# ── Pure logic ──────────────────────────────────────────────────────────


def hit_marker(repo_key: str) -> str:
    """The runner's trace line prefix for a cache hit on *repo_key* (ActionManager.cs)."""
    return f"Found action archive '{VIEW_DIR}/{repo_key}/"


def expected_repo_keys(repos: str | None) -> tuple[str, ...]:
    """JOB_REPO_KEYS the cluster caches, from actions_cache.repos (owner/repo[:branch],...); all when unset."""
    if not repos:
        return JOB_REPO_KEYS
    entries = [item.strip().partition(":") for item in repos.split(",")]
    configured = {repo.replace("/", "_") for repo, sep, branch in entries if not sep or branch == "main"}
    return tuple(key for key in JOB_REPO_KEYS if key in configured)


def downloaded_from_codeload(text: str, repo_key: str) -> bool:
    """Whether the runner downloaded *repo_key*'s archive (ActionManager.cs traces the URL before each download)."""
    repo = re.escape(repo_key.replace("_", "/", 1))
    return re.search(rf"Save archive '[^']*/{repo}/", text, re.IGNORECASE) is not None


def evaluate_diag_log(
    text: str, repo_keys: Iterable[str] = JOB_REPO_KEYS, codeload_keys: Iterable[str] = ()
) -> tuple[bool, str]:
    """Pass only when *repo_keys* were cache hits, *codeload_keys* codeload downloads, and no copy failed."""
    repo_keys = tuple(repo_keys)
    codeload_keys = tuple(codeload_keys)
    missing = [key for key in repo_keys if hit_marker(key) not in text]
    not_downloaded = [key for key in codeload_keys if not downloaded_from_codeload(text, key)]
    unexpected_hits = [key for key in codeload_keys if hit_marker(key) in text]
    copy_failed = COPY_FAILURE in text
    if not (missing or not_downloaded or unexpected_hits or copy_failed):
        served = [f"served from the cache for {', '.join(repo_keys)}"] if repo_keys else []
        fallback = [f"downloaded from codeload for {', '.join(codeload_keys)}"] if codeload_keys else []
        return True, f"action archives {' and '.join(served + fallback)}"

    problems = []
    if not_downloaded:
        problems.append(f"no codeload download for {', '.join(not_downloaded)}")
    if unexpected_hits:
        problems.append(f"unexpected cache hit for {', '.join(unexpected_hits)}")
    if missing:
        problems.append(f"no cache hit for {', '.join(missing)}")
    if copy_failed:
        problems.append(f"runner logged '{COPY_FAILURE}' and fell back to codeload")
    looked_up = sorted(set(_LOOKUP_RE.findall(text)))
    if looked_up:
        problems.append(f"archives the runner looked up: {', '.join(looked_up)}")
    else:
        problems.append("the runner never looked in a cache dir (ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE unset or missing)")
    return False, "; ".join(problems)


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


class ActionsCacheObserver(threading.Thread):
    """Waits for the canary job's keep-alive step, then checks its runner's _diag log.

    Never raises: every outcome ends in ``self.result``
    (``{"status": "passed"|"failed", "reason": str, "duration_s": float}``).
    """

    def __init__(
        self,
        branch: str,
        pr_created_at: datetime,
        canary_repo: str,
        *,
        repo_keys: Iterable[str] = JOB_REPO_KEYS,
        codeload_keys: Iterable[str] = (),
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
        self._repo_keys = tuple(repo_keys)
        self._codeload_keys = tuple(codeload_keys)
        self._timeout_s = timeout_s
        self._poll_s = poll_s
        self._fetch_runs = fetch_runs
        self._gh = gh
        self._run = run
        self._sleep = sleep
        self._clock = clock
        self.result: dict | None = None

    def run(self) -> None:
        start = self._clock()
        try:
            passed, reason = self._observe()
        except Exception as exc:
            log.exception("actions-cache check: observer failed")
            passed, reason = False, f"observer error: {type(exc).__name__}: {exc}"
        status = "passed" if passed else "failed"
        log.info("actions-cache check %s: %s", status, reason)
        self.result = {"status": status, "reason": reason, "duration_s": self._clock() - start}

    def _observe(self) -> tuple[bool, str]:
        runner_name, failure = self._wait_for_runner()
        if runner_name is None:
            return False, failure
        log.info("actions-cache check: reading the _diag log of runner pod %s", runner_name)
        text, failure = self._read_diag_log(runner_name)
        if text is None:
            return False, failure
        passed, reason = evaluate_diag_log(text, self._repo_keys, self._codeload_keys)
        return passed, f"runner {runner_name}: {reason}"

    def _wait_for_runner(self) -> tuple[str | None, str]:
        deadline = self._clock() + self._timeout_s
        note = "not polled yet"
        while self._clock() < deadline:
            runner_name, failure, note = self._poll()
            if runner_name:
                return runner_name, ""
            if failure:
                return None, failure
            log.debug("actions-cache check: %s", note)
            self._sleep(self._poll_s)
        return None, f"timed out after {format_duration(self._timeout_s)} waiting for step '{STEP_NAME}' ({note})"

    def _poll(self) -> tuple[str | None, str | None, str]:
        """One look at the runs: (runner name, terminal failure, progress note)."""
        runs = self._fetch_runs(self._branch, self._pr_created_at, canary_repo=self._repo)
        if not runs:
            return None, None, "no workflow run yet"
        for run in sorted(runs, key=lambda r: r.get("createdAt") or "", reverse=True):
            run_id = run["databaseId"]
            jobs = list_run_jobs(self._repo, run_id, gh=self._gh)
            if jobs is None:
                return None, None, f"could not list the jobs of run {run_id}"
            job = find_job(jobs)
            if job is None:
                continue
            if job.get("status") == "completed":
                failure = (
                    f"job {JOB_NAME} finished ({job.get('conclusion')}) before step '{STEP_NAME}' was seen running"
                )
                return None, failure, ""
            if step_status(job) == "in_progress" and job.get("runner_name"):
                return job["runner_name"], None, ""
            return None, None, f"job {JOB_NAME} is {job.get('status')}"
        return None, None, f"job {JOB_NAME} not in the run yet"

    def _read_diag_log(self, runner_name: str) -> tuple[str | None, str]:
        cmd = [
            "kubectl",
            "exec",
            "-n",
            RUNNER_NAMESPACE,
            runner_name,
            "-c",
            RUNNER_CONTAINER,
            "--",
            "sh",
            "-c",
            DIAG_LOG_COMMAND,
        ]
        error = ""
        for attempt in range(1, KUBECTL_ATTEMPTS + 1):
            try:
                proc = self._run(cmd, check=False, timeout=KUBECTL_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                log.warning("actions-cache check: kubectl exec timed out", exc_info=True)
                error = f"kubectl exec timed out after {exc.timeout}s"
            else:
                if proc.returncode == 0 and proc.stdout:
                    return proc.stdout, ""
                error = f"kubectl exec exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}"
            log.warning("actions-cache check: attempt %d/%d failed: %s", attempt, KUBECTL_ATTEMPTS, error)
            if attempt < KUBECTL_ATTEMPTS:
                self._sleep(KUBECTL_RETRY_DELAY_SECONDS)
        return None, f"could not read the _diag log of pod {runner_name}: {error}"


# ── Wiring for run.py ───────────────────────────────────────────────────


def start_observer(
    modules: set[str], branch: str, pr_created_at: datetime, canary_repo: str, repos: str | None = None
) -> ActionsCacheObserver | None:
    """Start the observer on clusters with every REQUIRED_MODULES entry; None elsewhere.

    *repos* is the cluster's actions_cache.repos: the job's repos it lists must hit, the others must use codeload.
    """
    if not all(m in modules for m in REQUIRED_MODULES):
        return None
    repo_keys = expected_repo_keys(repos)
    if not repo_keys:
        log.warning("actions-cache check: skipped, actions_cache.repos (%s) caches none of %s", repos, JOB_REPO_KEYS)
        return None
    codeload_keys = [key for key in JOB_REPO_KEYS if key not in repo_keys]
    observer = ActionsCacheObserver(
        branch, pr_created_at, canary_repo, repo_keys=repo_keys, codeload_keys=codeload_keys
    )
    observer.start()
    log.info("actions-cache check: observer started (waits for job %s)", JOB_NAME)
    return observer


def collect_result(observer: ActionsCacheObserver, timeout: float = JOIN_TIMEOUT_SECONDS) -> dict:
    observer.join(timeout)
    if observer.is_alive() or observer.result is None:
        return {"status": "failed", "reason": f"observer still running {format_duration(timeout)} after the workflows"}
    return observer.result
