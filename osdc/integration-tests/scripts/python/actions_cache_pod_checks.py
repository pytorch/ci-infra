"""Pod-level checks of the runner init container's sync.py: fetcher unreachable, and a shared cold cache.

Each check runs the deployed script (ConfigMap actions-cache-sync-script) in a short-lived pod on
the runner fleet, with the init container's image, security context and network path. The cache and
view directories are emptyDirs, so no check touches a node's real cache.
"""

import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "modules" / "arc-runners" / "scripts" / "python"))

from actions_cache_overrides import DEFAULT_FETCHER_URL  # noqa: E402
from actions_cache_sync_log import (  # noqa: E402
    EntrySpec,
    configured_entries,
    evaluate_single_download,
    evaluate_unreachable,
    parse_sync_log,
)
from run import format_duration, run_cmd  # noqa: E402

log = logging.getLogger("osdc-integration-test")

NAMESPACE = "arc-runners"
CHECK_LABEL = "osdc.io/integration-test"
CHECK_LABEL_VALUE = "actions-cache"
RUN_LABEL = "osdc.io/integration-test-run"
CONTAINER = "sync"
SCRIPT_CONFIGMAP = "actions-cache-sync-script"
# The fetcher's Service exposes only 8080, so nothing answers here.
UNREACHABLE_FETCHER_URL = DEFAULT_FETCHER_URL.replace(":8080/", ":9/")

COLD_SYNCS = 4
MAX_UNREACHABLE_SECONDS = 20
POD_DEADLINE_SECONDS = 10 * 60
STALE_POD_SECONDS = 30 * 60
POLL_SECONDS = 5
KUBECTL_TIMEOUT_SECONDS = 60
CLEANUP_JOIN_SECONDS = 90

PROBE_MARKER = "ACTIONS_CACHE_PROBE="
# Starts PROBE_SYNCS copies of sync.py at once on one cache dir, each with its own view dir, then
# prints their exit codes, logs and links on one line. A link's size is -1 when it is broken.
PROBE_SCRIPT = f"""\
import json, os, subprocess, sys
from pathlib import Path
views = [Path(os.environ["PROBE_VIEWS_DIR"], str(i)) for i in range(int(os.environ["PROBE_SYNCS"]))]
for view in views:
    view.mkdir(parents=True)
procs = [
    subprocess.Popen(
        [sys.executable, os.environ["PROBE_SYNC_SCRIPT"]],
        env={{**os.environ, "ACTIONS_CACHE_VIEW_DIR": str(view)}},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    for view in views
]
runs = []
for view, proc in zip(views, procs):
    out = proc.communicate()[0]
    found = [p for p in view.rglob("*") if p.is_symlink()]
    links = {{str(p.relative_to(view)): p.stat().st_size if p.exists() else -1 for p in found}}
    runs.append({{"exit": proc.returncode, "log": out, "links": links}})
print("{PROBE_MARKER}" + json.dumps(runs))
"""

_IMAGE_RE = re.compile(r"- name: actions-cache-sync\n\s+image: (\S+)")


class PodCheckError(Exception):
    """A pod check that could not reach a verdict."""


@dataclass(frozen=True)
class SyncSettings:
    """What the runner template gives the init container on this cluster."""

    image: str
    repos: str
    wait_timeout: int
    bucket: str
    region: str


def sync_image(upstream_dir: Path) -> str:
    template = (upstream_dir / "modules" / "arc-runners" / "templates" / "runner.yaml.tpl").read_text()
    match = _IMAGE_RE.search(template)
    if match is None:
        raise PodCheckError("runner.yaml.tpl has no image for the actions-cache-sync init container")
    return match.group(1)


def build_pod(settings: SyncSettings, name: str, run_id: str, fetcher_url: str, syncs: int) -> dict:
    # sync.py hashes and downloads whole archives: several at once need more than one runner init container gets.
    size = {"cpu": "750m", "memory": "256Mi"} if syncs == 1 else {"cpu": "1", "memory": "512Mi"}
    env = {
        "ACTIONS_CACHE_FETCHER_URL": fetcher_url,
        "ACTIONS_CACHE_REPOS": settings.repos,
        "ACTIONS_CACHE_BUCKET": settings.bucket,
        "ACTIONS_CACHE_REGION": settings.region,
        "ACTIONS_CACHE_WAIT_TIMEOUT": str(settings.wait_timeout),
        "ACTIONS_CACHE_DIR": "/probe/cache",
        "PROBE_VIEWS_DIR": "/probe/views",
        "PROBE_SYNC_SCRIPT": "/opt/actions-cache-script/sync.py",
        "PROBE_SYNCS": str(syncs),
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": NAMESPACE,
            "labels": {
                CHECK_LABEL: CHECK_LABEL_VALUE,
                RUN_LABEL: run_id,
                # The fetcher's NetworkPolicy admits only pods with this label, as ARC sets on runner pods.
                "actions-ephemeral-runner": "True",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": POD_DEADLINE_SECONDS,
            "automountServiceAccountToken": False,
            "priorityClassName": "arc-runner",
            "nodeSelector": {"workload-type": "github-runner", "node-fleet": "c7i-runner"},
            "tolerations": [
                {"key": "node-fleet", "operator": "Equal", "value": "c7i-runner", "effect": "NoSchedule"},
                {"key": "instance-type", "operator": "Exists", "effect": "NoSchedule"},
            ],
            "containers": [
                {
                    "name": CONTAINER,
                    "image": settings.image,
                    "command": ["python3", "-c", PROBE_SCRIPT],
                    "env": [{"name": key, "value": value} for key, value in env.items()],
                    "resources": {"limits": size, "requests": size},
                    "securityContext": {
                        "runAsUser": 0,
                        "runAsGroup": 0,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": "probe", "mountPath": "/probe"},
                        {"name": "script", "mountPath": "/opt/actions-cache-script", "readOnly": True},
                    ],
                }
            ],
            "volumes": [
                {"name": "probe", "emptyDir": {}},
                {"name": "script", "configMap": {"name": SCRIPT_CONFIGMAP}},
            ],
        },
    }


# ── Pure logic ──────────────────────────────────────────────────────────


def parse_probe(logs: str) -> list[dict]:
    for line in reversed(logs.splitlines()):
        if line.startswith(PROBE_MARKER):
            return json.loads(line.removeprefix(PROBE_MARKER))
    raise PodCheckError(f"the pod printed no probe result; its log ends with: {logs.strip()[-300:]!r}")


def container_seconds(terminated: dict) -> float:
    start, end = (datetime.fromisoformat(terminated[key]) for key in ("startedAt", "finishedAt"))
    return (end - start).total_seconds()


def _exit_problems(runs: list[dict]) -> list[str]:
    return [f"sync {i} exited {run['exit']}" for i, run in enumerate(runs) if run["exit"] != 0]


def evaluate_unreachable_probe(runs: list[dict], entries: tuple[EntrySpec, ...], seconds: float) -> tuple[bool, str]:
    problems = _exit_problems(runs)
    for run in runs:
        passed, reason = evaluate_unreachable(run["log"], entries)
        if not passed:
            problems.append(reason)
        if run["links"]:
            problems.append(f"linked {', '.join(sorted(run['links']))} without a fetcher")
    if seconds > MAX_UNREACHABLE_SECONDS:
        problems.append(f"took {seconds:.0f}s, more than {MAX_UNREACHABLE_SECONDS}s")
    if problems:
        return False, "; ".join(problems)
    return True, f"sync.py gave up on an unreachable fetcher in {seconds:.0f}s and linked nothing"


def evaluate_cold_probe(runs: list[dict], entries: tuple[EntrySpec, ...]) -> tuple[bool, str]:
    problems = _exit_problems(runs)
    for i, run in enumerate(runs):
        for outcome in parse_sync_log(run["log"]):
            if outcome.archive and run["links"].get(outcome.archive, 0) <= 0:
                problems.append(f"sync {i} has no readable archive linked for {outcome.entry}")
    passed, reason = evaluate_single_download({f"sync {i}": run["log"] for i, run in enumerate(runs)}, entries)
    if not passed:
        problems.append(reason)
    return (False, "; ".join(problems)) if problems else (True, reason)


# ── kubectl ─────────────────────────────────────────────────────────────


class PodCheck(threading.Thread):
    """Runs one probe pod to its end and judges it; never raises, every outcome ends in ``self.result``."""

    def __init__(
        self,
        settings: SyncSettings,
        name: str,
        run_id: str,
        *,
        fetcher_url: str,
        syncs: int,
        evaluate: Callable[[list[dict], tuple[EntrySpec, ...], float], tuple[bool, str]],
        run: Callable = run_cmd,
        wait: Callable[[float], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(name=name, daemon=True)
        self._entries = configured_entries(settings.repos)
        self._pod_name = f"{name}-{run_id}"
        self._manifest = build_pod(settings, self._pod_name, run_id, fetcher_url, syncs)
        self._evaluate = evaluate
        self._run = run
        self._cancelled = threading.Event()
        self._wait = wait or self._cancelled.wait
        self._clock = clock
        self.result: dict | None = None

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        start = self._clock()
        try:
            passed, reason = self._check()
        except PodCheckError as exc:
            passed, reason = False, str(exc)
        except Exception as exc:
            log.exception("%s: check failed", self.name)
            passed, reason = False, f"check error: {type(exc).__name__}: {exc}"
        status = "passed" if passed else "failed"
        log.info("%s %s: %s", self.name, status, reason)
        self.result = {"status": status, "reason": reason, "duration_s": self._clock() - start}

    def _check(self) -> tuple[bool, str]:
        try:
            self._kubectl(["apply", "-f", "-"], input=json.dumps(self._manifest))
            terminated = self._wait_until_terminated()
            logs = self._kubectl(["logs", self._pod_name, "-c", CONTAINER])
            if terminated.get("exitCode") != 0:
                raise PodCheckError(
                    f"probe exited {terminated.get('exitCode')} ({terminated.get('reason')}): {logs.strip()[-300:]}"
                )
            return self._evaluate(parse_probe(logs), self._entries, container_seconds(terminated))
        finally:
            delete_pods(self._run, self._pod_name)

    def _wait_until_terminated(self) -> dict:
        deadline = self._clock() + POD_DEADLINE_SECONDS
        note = "not seen yet"
        while self._clock() < deadline:
            try:
                pod = json.loads(self._kubectl(["get", "pod", self._pod_name, "-o", "json"]))
            except PodCheckError as exc:
                if "NotFound" in str(exc):
                    raise
                log.warning("%s: %s", self.name, exc)
                note = str(exc)
            else:
                status = pod.get("status") or {}
                state = next((c.get("state") or {} for c in status.get("containerStatuses") or []), {})
                if "terminated" in state:
                    return state["terminated"]
                if status.get("phase") == "Failed":
                    raise PodCheckError(f"pod failed: {status.get('reason')} {status.get('message')}")
                note = _pending_note(status, state)
            if self._wait(POLL_SECONDS):
                raise PodCheckError("cancelled before the pod finished")
        raise PodCheckError(f"pod did not finish within {format_duration(POD_DEADLINE_SECONDS)} ({note})")

    def _kubectl(self, args: list[str], **kwargs) -> str:
        try:
            proc = self._run(
                ["kubectl", "-n", NAMESPACE, *args], check=False, timeout=KUBECTL_TIMEOUT_SECONDS, **kwargs
            )
        except subprocess.TimeoutExpired as exc:
            raise PodCheckError(f"kubectl {args[0]} timed out after {exc.timeout}s") from exc
        if proc.returncode != 0:
            raise PodCheckError(f"kubectl {args[0]} exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}")
        return proc.stdout


def _pending_note(status: dict, state: dict) -> str:
    waiting = state.get("waiting") or {}
    if waiting:
        return f"container waiting: {waiting.get('reason')} {waiting.get('message') or ''}".strip()
    for condition in status.get("conditions") or []:
        if condition.get("type") == "PodScheduled" and condition.get("status") == "False":
            return f"not scheduled: {condition.get('message')}"
    return f"phase {status.get('phase')}"


def delete_pods(run: Callable, *target: str) -> None:
    """Delete check pods by name or selector; a failure is only logged, since the next run's sweep retries it."""
    cmd = ["kubectl", "-n", NAMESPACE, "delete", "pod", *target, "--ignore-not-found", "--wait=false"]
    try:
        proc = run(cmd, check=False, timeout=KUBECTL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        log.warning("actions-cache pod checks: deleting pods timed out", exc_info=True)
        return
    if proc.returncode != 0:
        log.warning("actions-cache pod checks: could not delete pods: %s", (proc.stderr or "").strip()[:300])


def stale_pods(pods: list[dict], now: datetime) -> list[str]:
    """Names of check pods older than any run keeps one, so a concurrent run's pods are left alone."""
    created = {pod["metadata"]["name"]: pod["metadata"]["creationTimestamp"] for pod in pods}
    return [
        name for name, at in created.items() if (now - datetime.fromisoformat(at)).total_seconds() > STALE_POD_SECONDS
    ]


def sweep_stale_pods(run: Callable = run_cmd) -> None:
    selector = f"{CHECK_LABEL}={CHECK_LABEL_VALUE}"
    cmd = ["kubectl", "-n", NAMESPACE, "get", "pods", "-l", selector, "-o", "json"]
    try:
        proc = run(cmd, check=False, timeout=KUBECTL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        log.warning("actions-cache pod checks: listing old pods timed out", exc_info=True)
        return
    if proc.returncode != 0:
        log.warning("actions-cache pod checks: could not list old pods: %s", (proc.stderr or "").strip()[:300])
        return
    names = stale_pods(json.loads(proc.stdout).get("items") or [], datetime.now(tz=UTC))
    if names:
        delete_pods(run, *names)


# ── Wiring ──────────────────────────────────────────────────────────────


def start_pod_checks(settings: SyncSettings, run_id: str, run: Callable = run_cmd) -> dict[str, PodCheck]:
    """Start both checks; the keys are their report rows."""
    sweep_stale_pods(run)
    checks = {
        "actions_cache_unreachable": PodCheck(
            settings,
            "actions-cache-check-unreachable",
            run_id,
            fetcher_url=UNREACHABLE_FETCHER_URL,
            syncs=1,
            evaluate=evaluate_unreachable_probe,
            run=run,
        ),
        "actions_cache_cold": PodCheck(
            settings,
            "actions-cache-check-cold",
            run_id,
            fetcher_url=DEFAULT_FETCHER_URL,
            syncs=COLD_SYNCS,
            evaluate=lambda runs, entries, _seconds: evaluate_cold_probe(runs, entries),
            run=run,
        ),
    }
    for check in checks.values():
        check.start()
    return checks


def stop_pod_checks(checks: list[PodCheck], run_id: str, run: Callable = run_cmd) -> None:
    """End checks that are still running and delete every pod of this run."""
    running = [check for check in checks if check.is_alive()]
    for check in running:
        check.cancel()
    for check in running:
        check.join(CLEANUP_JOIN_SECONDS)
    delete_pods(run, "-l", f"{RUN_LABEL}={run_id}")
