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
JOB_REPO_KEYS = ("pytorch_pytorch", "pytorch_test-infra", "pytorch_ci-infra")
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
    """JOB_REPO_KEYS the cluster caches, from actions_cache.repos (owner/repo[:branch],...)."""
    if not repos:
        # Importing run puts generate_runners' directory on sys.path.
        from generate_runners import DEFAULT_ACTIONS_CACHE_REPOS

        repos = DEFAULT_ACTIONS_CACHE_REPOS
    entries = [item.strip().partition(":") for item in repos.split(",")]
    configured = {repo.replace("/", "_") for repo, sep, branch in entries if not sep or branch == "main"}
    return tuple(key for key in JOB_REPO_KEYS if key in configured)


def downloaded_from_codeload(text: str, repo_key: str) -> bool:
    """Whether the runner downloaded *repo_key*'s archive (ActionManager.cs traces the URL before each download)."""
    repo = re.escape(repo_key.replace("_", "/", 1))
    return re.search(rf"Save archive '[^']*/{repo}/", text, re.IGNORECASE) is not None


def evaluate_diag_log(text: str, repo_keys: Iterable[str], codeload_keys: Iterable[str] = ()) -> tuple[bool, str]:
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


class KubectlError(Exception):
    """kubectl kept failing."""


def run_kubectl(args: list[str], run: Callable = run_cmd, sleep: Callable[[float], None] = time.sleep) -> str:
    """The output of a kubectl command in RUNNER_NAMESPACE, retried; no output counts as a failure."""
    error = ""
    for attempt in range(1, KUBECTL_ATTEMPTS + 1):
        try:
            proc = run(["kubectl", "-n", RUNNER_NAMESPACE, *args], check=False, timeout=KUBECTL_TIMEOUT_SECONDS)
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
        repo_keys: Iterable[str],
        codeload_keys: Iterable[str] = (),
        **kwargs,
    ):
        super().__init__(branch, pr_created_at, canary_repo, job_names=(JOB_NAME,), step_name=STEP_NAME, **kwargs)
        self._repo_keys = tuple(repo_keys)
        self._codeload_keys = tuple(codeload_keys)

    def capture(self, runner_name: str) -> str:
        return read_diag_log(runner_name, self._run, self._sleep)

    def judge(self, captured: dict[str, str]) -> tuple[bool, str]:
        ((runner_name, text),) = captured.items()
        passed, reason = evaluate_diag_log(text, self._repo_keys, self._codeload_keys)
        return passed, f"runner {runner_name}: {reason}"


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


def collect_result(observer: threading.Thread, timeout: float = JOIN_TIMEOUT_SECONDS) -> dict:
    observer.join(timeout)
    if observer.is_alive() or observer.result is None:
        return {"status": "failed", "reason": f"observer still running {format_duration(timeout)} after the workflows"}
    return observer.result
