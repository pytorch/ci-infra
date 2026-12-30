"""Verdict on the test-git-object-cache jobs, from what their checkouts say in the job log.

Each job checks one commit out three times: from GitHub (`direct`), with only the submodules from the
cache (`mixed`), and all from the cache (`normal`). The checkout action prints one telemetry line per
checkout, and git_object_cache_canary.py which submodules can come from the cache at all.
"""

import json
import logging
import re
import subprocess
from collections.abc import Callable, Iterable

from git_object_cache_canary import ELIGIBLE, INVENTORY_MARKER, LEFT, UNSUPPORTED
from run import run_cmd_with_retry

log = logging.getLogger("osdc-integration-test")

TELEMETRY_MARKER = "OSDC_GIT_CACHE_TELEMETRY_V1"
CONTROLS = ("direct", "mixed", "normal")
# By report row, the job and the root it checks out.
CANARY_JOBS = {
    "git_object_cache_pytorch": ("test-git-object-cache-pytorch", "pytorch/pytorch"),
    "git_object_cache_executorch": ("test-git-object-cache-executorch", "pytorch/executorch"),
}
# GitHub answers 404 for the log of a job that has just ended.
LOG_ATTEMPTS = 6
LOG_TIMEOUT_SECONDS = 120
_SHA_RE = re.compile(r"[0-9a-f]{40}")


class LogError(Exception):
    """A job log that cannot be read, or does not say what it has to."""


def job_log(repo: str, job_id: int, run: Callable = run_cmd_with_retry) -> str:
    try:
        proc = run(
            ["gh", "api", f"/repos/{repo}/actions/jobs/{job_id}/logs"],
            max_retries=LOG_ATTEMPTS,
            timeout=LOG_TIMEOUT_SECONDS,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise LogError(f"reading the log of job {job_id} timed out after {exc.timeout}s") from exc
    if proc.returncode != 0:
        raise LogError(f"could not read the log of job {job_id}: {(proc.stderr or '').strip()[:300]}")
    return proc.stdout


def marked_lines(text: str, marker: str) -> list[dict]:
    """The JSON objects printed after *marker*.

    The log also shows the source of each `run:` step, so the marker counts only right after a line's timestamp.
    """
    return [json.loads(found) for found in re.findall(rf"^\S*Z {marker} (\{{.*\}})\s*$", text, re.MULTILINE)]


def parse_log(text: str) -> tuple[dict, dict[str, dict]]:
    """The inventory, and the telemetry of the three checkouts by control."""
    try:
        inventories, checkouts = marked_lines(text, INVENTORY_MARKER), marked_lines(text, TELEMETRY_MARKER)
    except ValueError as exc:
        raise LogError(f"the job log holds a damaged line: {exc}") from exc
    found = [checkout.get("control") for checkout in checkouts]
    if len(inventories) != 1 or sorted(map(str, found)) != sorted(CONTROLS):
        raise LogError(
            f"want 1 submodule inventory and the telemetry of {', '.join(CONTROLS)}, "
            f"got {len(inventories)} and {', '.join(map(str, found)) or 'none'}"
        )
    return inventories[0], {checkout["control"]: checkout for checkout in checkouts}


# ── Pure logic ──────────────────────────────────────────────────────────


def _unlike(checks: Iterable[tuple[str, object, object]]) -> list[str]:
    return [f"{what} is {got!r}, not {want!r}" for what, got, want in checks if got != want]


def _no_requests(checkout: dict, scope: str, source: str) -> list[str]:
    """Problems with a source that has to serve something. A null, for not measured, is one too."""
    requests = checkout["git"][scope][source]["requests"]
    return [] if requests else [f"git.{scope}.{source}.requests is {requests!r}"]


def identity_problems(checkout: dict, repository: str, commit: str) -> list[str]:
    fields = {"version": 1, "outcome": "success", "repository": repository, "commit": commit}
    return _unlike((key, checkout.get(key), want) for key, want in fields.items())


def direct_problems(checkout: dict, scope: str) -> list[str]:
    """Problems with a scope that has to come from GitHub, because the job said so."""
    return [
        *_unlike(
            [
                (f"path.{scope}", checkout["path"][scope], "direct"),
                (f"git.{scope}.cache.commands", checkout["git"][scope]["cache"]["commands"], 0),
                (f"fallbacks.{scope}", list(checkout["fallbacks"][scope]), ["control"]),
            ]
        ),
        *_no_requests(checkout, scope, "direct"),
    ]


def cached_root_problems(checkout: dict) -> list[str]:
    return [
        *_unlike(
            [
                ("path.root", checkout["path"]["root"], "cache"),
                ("git.root.direct.requests", checkout["git"]["root"]["direct"]["requests"], 0),
                ("fallbacks.root", checkout["fallbacks"]["root"], {}),
            ]
        ),
        *_no_requests(checkout, "root", "cache"),
    ]


def cached_dependency_problems(checkout: dict, inventory: dict) -> list[str]:
    """Problems with submodules that have to come from the cache, all but those the inventory excuses.

    The action updates each unsupported submodule with one direct command, which it counts as a
    fallback. The ones it leaves to git take one more command for all of them, and no fallback. A
    submodule that it could have taken from the cache and left shows only as such a command.
    """
    unsupported, left = len(inventory[UNSUPPORTED]), len(inventory[LEFT])
    direct = checkout["git"]["dependency"]["direct"]
    checks = [
        (
            "fallbacks.dependency",
            checkout["fallbacks"]["dependency"],
            {"unsupported": unsupported} if unsupported else {},
        ),
        ("git.dependency.direct.commands", direct["commands"], unsupported + bool(left)),
    ]
    if not unsupported and not left:
        checks.append(("path.dependency", checkout["path"]["dependency"], "cache"))
        checks.append(("git.dependency.direct.requests", direct["requests"], 0))
    return [*_unlike(checks), *_no_requests(checkout, "dependency", "cache")]


def route_problems(inventory: dict, checkouts: dict[str, dict], repository: str) -> list[str]:
    """Everything that is not as the three checkouts of one commit have to be."""
    commit = str(inventory.get("commit"))
    if inventory.get("repository") != repository or not _SHA_RE.fullmatch(commit):
        return [f"the inventory is of {inventory.get('repository')} at {commit}"]
    direct, mixed, normal = (checkouts[control] for control in CONTROLS)
    lookups = {status: count for status, count in (direct["lookups"] or {}).items() if count}
    found = {
        "direct": [
            *direct_problems(direct, "root"),
            *direct_problems(direct, "dependency"),
            *_unlike([("lookups", lookups, {})]),
        ],
        "mixed": [*direct_problems(mixed, "root"), *cached_dependency_problems(mixed, inventory)],
        "normal": [*cached_root_problems(normal), *cached_dependency_problems(normal, inventory)],
    }
    return [
        f"{control}: {problem}"
        for control, problems in found.items()
        for problem in [*identity_problems(checkouts[control], repository, commit), *problems]
    ]


# ── Report ──────────────────────────────────────────────────────────────


def _seconds(ms: float | None) -> str:
    return "?" if ms is None else f"{ms / 1000:.1f}"


def _traffic(checkout: dict, scope: str) -> list[str]:
    """Where a scope came from, then the requests and megabytes of the cache and of GitHub."""
    cells = [str(checkout["path"][scope])]
    for source in ("cache", "direct"):
        totals = checkout["git"][scope][source]
        sizes = (totals["headerBytes"], totals["bodyBytes"])
        megabytes = "?" if None in sizes else f"{sum(sizes) / 1e6:.1f}"
        requests = "?" if totals["requests"] is None else totals["requests"]
        cells.append(f"{requests}/{megabytes}")
    return cells


def summary_table(inventory: dict, checkouts: dict[str, dict]) -> str:
    rows = [
        ["checkout", "total s", "fetch s", "files s", "submod s"]
        + [f"{scope} {what}" for scope in ("root", "submod") for what in ("from", "cache req/MB", "GitHub req/MB")]
        + ["hits", "waited s"]
    ]
    for control in CONTROLS:
        checkout = checkouts[control]
        durations, lookups = checkout["durationsMs"], checkout["lookups"] or {}
        rows.append(
            [control, _seconds(checkout["totalMs"])]
            + [_seconds(durations.get(phase)) for phase in ("fetch", "checkout", "submodules")]
            + [*_traffic(checkout, "root"), *_traffic(checkout, "dependency")]
            + [str(lookups.get("hit", "?")), _seconds(lookups.get("waitingMs"))]
        )
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]
    counts = ", ".join(f"{len(inventory[kind])} {kind}" for kind in (UNSUPPORTED, LEFT))
    title = f"{inventory['repository']}@{inventory['commit']}: {inventory[ELIGIBLE]} submodules can be cached, {counts}"
    return "\n".join([title, *lines])


def check_job(runs: Iterable[dict], repo: str, job_name: str, repository: str, read_log: Callable = job_log) -> dict:
    """The report row of one canary job, from the finished *runs* of phase 4."""
    job = next((job for run in runs for job in run.get("jobs") or [] if job.get("name") == job_name), None)
    if job is None:
        return {"status": "failed", "reason": f"no run has a job {job_name}"}
    if not job.get("conclusion"):
        return {"status": "failed", "reason": f"job {job_name} has not finished"}
    problems = [] if job.get("conclusion") == "success" else [f"job {job_name}: {job['conclusion']}"]
    table = []
    try:
        inventory, checkouts = parse_log(read_log(repo, job["databaseId"]))
        problems += route_problems(inventory, checkouts, repository)
        table = [summary_table(inventory, checkouts)]
    except LogError as exc:
        problems.append(str(exc))
    except (KeyError, TypeError, AttributeError) as exc:
        log.exception("git-object-cache check: unexpected telemetry in job %s", job_name)
        problems.append(f"the telemetry has another shape than version 1: {type(exc).__name__}: {exc}")
    lines = "\n".join([*problems, *table]).split("\n")
    return {"status": "failed" if problems else "passed", "reason": "\n    ".join(lines)}
