"""Unit tests for git_object_cache_check.py."""

import copy
import json
import subprocess
from pathlib import Path

import git_object_cache_canary
import pytest
from git_object_cache_canary import INVENTORY_MARKER
from git_object_cache_check import (
    CONTROLS,
    TELEMETRY_MARKER,
    LogError,
    check_job,
    job_log,
    marked_lines,
    parse_log,
    route_problems,
)

ROOT = "pytorch/pytorch"
COMMIT = "a" * 40
JOB = "test-git-object-cache-pytorch"
RUNS = [{"jobs": [{"name": "other", "conclusion": "success", "databaseId": 1}]}]
STAMP = "2026-12-30T10:00:00.1234567Z "


def _totals(commands=0, requests=None):
    requests = commands * 2 if requests is None else requests
    return {
        "commands": commands,
        "failed": 0,
        "requests": requests,
        "headerBytes": requests * 1000,
        "bodyBytes": requests * 1_000_000,
        "statuses": {},
    }


def _checkout(control, root, dependency, fallbacks, hits):
    """One telemetry line of the checkout action. `root` and `dependency` are commands of (cache, direct)."""

    def path(commands):
        return {(True, False): "cache", (False, True): "direct", (True, True): "mixed"}[tuple(map(bool, commands))]

    return {
        "version": 1,
        "repository": ROOT,
        "commit": COMMIT,
        "control": control,
        "outcome": "success",
        "path": {"root": path(root), "dependency": path(dependency)},
        "git": {
            scope: {"cache": _totals(cache), "direct": _totals(direct)}
            for scope, (cache, direct) in (("root", root), ("dependency", dependency))
        },
        "lookups": {
            "hit": hits,
            "pending": 0,
            "busy": 0,
            "miss": 0,
            "failed": 0,
            "responseBytes": hits * 100,
            "askingMs": hits * 5,
            "waitingMs": 0,
        },
        "fallbacks": fallbacks,
        "staleMainAgeSeconds": None,
        "durationsMs": {"fetch": 1500, "checkout": 2500, "submodules": 30000},
        "totalMs": 34100,
    }


def _checkouts(unsupported=0, left=0):
    """What the three checkouts of a repository with 40 eligible submodules say when all went well."""
    excused = {"unsupported": unsupported} if unsupported else {}
    dependency = (40, unsupported + bool(left))
    control = {"control": 1}
    return {
        "direct": _checkout("direct", (0, 2), (0, 1), {"root": control, "dependency": control}, 0),
        "mixed": _checkout("mixed", (0, 2), dependency, {"root": control, "dependency": excused}, 41),
        "normal": _checkout("normal", (2, 0), dependency, {"root": {}, "dependency": excused}, 41),
    }


def _inventory(unsupported=0, left=0):
    return {
        "version": 1,
        "repository": ROOT,
        "commit": COMMIT,
        "eligible": 40,
        "unsupported": [f"u{i}" for i in range(unsupported)],
        "left": [f"l{i}" for i in range(left)],
    }


def _log(checkouts, inventory):
    """A job log, with the source of the canary script that a `run:` step shows."""
    source = Path(git_object_cache_canary.__file__).read_text().splitlines()
    lines = ["##[group]Run cat > canary.py", *(f"\x1b[36;1m{line}\x1b[0m" for line in source), *source, "##[endgroup]"]
    direct, *others = [f"{TELEMETRY_MARKER} {json.dumps(checkout)}" for checkout in checkouts]
    lines += [direct, f"{INVENTORY_MARKER} {json.dumps(inventory)}", *others, "Post job cleanup."]
    return "\ufeff" + "".join(f"{STAMP}{line}\n" for line in lines)


@pytest.mark.parametrize(("unsupported", "left"), [(0, 0), (2, 0), (0, 1), (2, 3)])
def test_healthy_routes_pass(unsupported, left):
    assert route_problems(_inventory(unsupported, left), _checkouts(unsupported, left), ROOT) == []


def _set(control, *keys, value):
    def change(checkouts):
        target = checkouts[control]
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return change


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (_set("direct", "path", "root", value="cache"), "direct: path.root is 'cache'"),
        (_set("direct", "path", "dependency", value="mixed"), "direct: path.dependency is 'mixed'"),
        (_set("direct", "git", "root", "cache", "commands", value=1), "direct: git.root.cache.commands is 1"),
        (_set("direct", "git", "dependency", "cache", "commands", value=1), "direct: git.dependency.cache.commands"),
        (_set("direct", "git", "root", "direct", "requests", value=0), "direct: git.root.direct.requests is 0"),
        (_set("direct", "lookups", "miss", value=1), "direct: lookups is {'miss': 1}"),
        (_set("mixed", "path", "root", value="mixed"), "mixed: path.root is 'mixed'"),
        (_set("mixed", "git", "root", "cache", "commands", value=1), "mixed: git.root.cache.commands is 1"),
        (_set("mixed", "git", "dependency", "cache", "requests", value=0), "mixed: git.dependency.cache.requests is 0"),
        (_set("mixed", "fallbacks", "dependency", value={"miss": 1}), "mixed: fallbacks.dependency is {'miss': 1}"),
        (_set("normal", "path", "root", value="direct"), "normal: path.root is 'direct'"),
        (_set("normal", "path", "root", value=None), "normal: path.root is None"),
        (_set("normal", "git", "root", "cache", "requests", value=None), "normal: git.root.cache.requests is None"),
        (_set("normal", "git", "root", "direct", "requests", value=3), "normal: git.root.direct.requests is 3"),
        (_set("normal", "fallbacks", "root", value={"stale_main": 1}), "normal: fallbacks.root is {'stale_main': 1}"),
        (_set("normal", "path", "dependency", value="mixed"), "normal: path.dependency is 'mixed'"),
        # An eligible submodule that the service does not list counts as unsupported.
        (_set("normal", "fallbacks", "dependency", value={"unsupported": 1}), "normal: fallbacks.dependency is"),
        # One that the action left to git counts as no fallback at all.
        (_set("normal", "git", "dependency", "direct", "commands", value=1), "normal: git.dependency.direct.commands"),
        (_set("normal", "commit", value="b" * 40), "normal: commit is"),
        (_set("mixed", "repository", value="pytorch/vision"), "mixed: repository is 'pytorch/vision'"),
        (_set("mixed", "outcome", value="failure"), "mixed: outcome is 'failure'"),
        (_set("direct", "version", value=2), "direct: version is 2"),
    ],
)
def test_each_wrong_route_is_a_problem(change, problem):
    checkouts = _checkouts()
    change(checkouts)
    problems = route_problems(_inventory(), checkouts, ROOT)
    assert [p for p in problems if p.startswith(problem)], problems


@pytest.mark.parametrize("counted", [1, 3])
def test_unsupported_submodules_are_reconciled_exactly(counted):
    problems = route_problems(_inventory(unsupported=2), _checkouts(unsupported=counted), ROOT)
    assert f"mixed: fallbacks.dependency is {{'unsupported': {counted}}}, not {{'unsupported': 2}}" in problems


def test_the_inventory_has_to_be_of_the_same_repository():
    assert route_problems({**_inventory(), "repository": "x/y"}, _checkouts(), ROOT) == [
        f"the inventory is of x/y at {COMMIT}"
    ]
    assert route_problems({**_inventory(), "commit": "main"}, _checkouts(), ROOT) == [
        f"the inventory is of {ROOT} at main"
    ]


# ── Log ─────────────────────────────────────────────────────────────────


def test_parse_log_does_not_take_script_source_for_a_result():
    inventory, checkouts = parse_log(_log(_checkouts().values(), _inventory()))
    assert inventory == _inventory()
    assert checkouts == _checkouts()


def test_a_marker_counts_only_right_after_the_timestamp():
    text = f'{STAMP}echo "{INVENTORY_MARKER} {{}}"\n{INVENTORY_MARKER} {{}}\n{STAMP}{INVENTORY_MARKER} {{"a": 1}}\n'
    assert marked_lines(text, INVENTORY_MARKER) == [{"a": 1}]


@pytest.mark.parametrize(
    ("checkouts", "problem"),
    [
        ([], "got 1 and none"),
        ([_checkouts()["direct"]], "got 1 and direct"),
        ([*_checkouts().values(), _checkouts()["normal"]], "got 1 and direct, mixed, normal, normal"),
        ([{**_checkouts()["direct"], "control": "other"}], "got 1 and other"),
    ],
)
def test_parse_log_wants_each_checkout_once(checkouts, problem):
    lines = [(INVENTORY_MARKER, _inventory()), *((TELEMETRY_MARKER, checkout) for checkout in checkouts)]
    text = "".join(f"{STAMP}{marker} {json.dumps(value)}\n" for marker, value in lines)
    with pytest.raises(LogError, match=problem):
        parse_log(text)


def test_parse_log_refuses_a_damaged_line():
    with pytest.raises(LogError, match="damaged line"):
        parse_log(f"{STAMP}{TELEMETRY_MARKER} {{cut}}\n")


def test_job_log_retries_then_reports_the_error():
    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 1, "", "HTTP 404: Not Found")

    with pytest.raises(LogError, match="log of job 7: HTTP 404"):
        job_log("org/canary", 7, run)
    assert seen["cmd"] == ["gh", "api", "/repos/org/canary/actions/jobs/7/logs"]
    assert seen["max_retries"] > 1

    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 120)

    with pytest.raises(LogError, match="timed out after 120s"):
        job_log("org/canary", 7, hang)


def test_job_log_reads_bytes_that_are_no_text(tmp_path, monkeypatch):
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\nprintf 'a\\377b'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    assert job_log("org/canary", 7) == "a\ufffdb"


# ── Row ─────────────────────────────────────────────────────────────────


def _check(checkouts=None, conclusion="success", log=None):
    asked = []

    def read_log(repo, job_id):
        asked.append((repo, job_id))
        if isinstance(log, Exception):
            raise log
        return _log((checkouts or _checkouts()).values(), _inventory())

    runs = [*RUNS, {"jobs": [{"name": JOB, "conclusion": conclusion, "databaseId": 7}]}]
    return check_job(runs, "org/canary", JOB, ROOT, read_log), asked


def test_a_healthy_job_passes_with_its_numbers():
    row, asked = _check()
    assert row["status"] == "passed"
    assert asked == [("org/canary", 7)]
    title, header, *rows = [line.split() for line in row["reason"].split("\n")]
    assert title[:3] == [f"{ROOT}@{COMMIT}:", "40", "submodules"]
    assert header[0] == "checkout"
    assert [cells[0] for cells in rows] == list(CONTROLS)
    assert rows[0] == [
        "direct",
        "34.1",
        "1.5",
        "2.5",
        "30.0",
        "direct",
        "0/0.0",
        "4/4.0",
        "direct",
        "0/0.0",
        "2/2.0",
        "0",
        "0.0",
    ]
    assert rows[2][5:8] == ["cache", "4/4.0", "0/0.0"]


def test_a_wrong_route_fails_and_still_shows_the_numbers():
    checkouts = _checkouts()
    checkouts["normal"]["fallbacks"]["root"] = {"miss": 1}
    row, _ = _check(checkouts)
    assert row["status"] == "failed"
    assert row["reason"].startswith("normal: fallbacks.root is {'miss': 1}, not {}\n    ")
    assert "34.1" in row["reason"]


def test_unmeasured_traffic_fails_and_shows_as_unknown():
    checkouts = _checkouts()
    checkouts["direct"]["git"]["root"]["direct"].update(requests=None, headerBytes=None, bodyBytes=None)
    checkouts["direct"]["path"]["root"] = None
    row, _ = _check(checkouts)
    assert row["status"] == "failed"
    assert "?/?" in row["reason"]


def test_a_failed_job_fails_even_with_healthy_telemetry():
    row, _ = _check(conclusion="failure")
    assert row["status"] == "failed"
    assert row["reason"].startswith(f"job {JOB}: failure")


def test_an_unreadable_log_fails():
    row, _ = _check(log=LogError("could not read the log of job 7"))
    assert row == {"status": "failed", "reason": "could not read the log of job 7"}


def test_telemetry_of_another_shape_fails():
    checkouts = copy.deepcopy(_checkouts())
    del checkouts["mixed"]["git"]
    row, _ = _check(checkouts)
    assert row["status"] == "failed"
    assert "another shape than version 1: KeyError: 'git'" in row["reason"]


@pytest.mark.parametrize("conclusion", ["", None])
def test_an_unfinished_job_fails_without_asking_for_its_log(conclusion):
    row, asked = _check(conclusion=conclusion)
    assert (row, asked) == ({"status": "failed", "reason": f"job {JOB} has not finished"}, [])


def test_a_missing_job_fails():
    assert check_job(RUNS, "org/canary", JOB, ROOT) == {"status": "failed", "reason": f"no run has a job {JOB}"}
