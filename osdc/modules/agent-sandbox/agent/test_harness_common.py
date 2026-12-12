"""Tests for harness_common: the result limits and process handling every harness shares."""

import json
import subprocess
import sys
import time

import harness_common


def test_a_short_report_is_kept_whole():
    assert harness_common.bounded_report("all good") == ("all good", False)


def test_a_long_report_is_cut_to_the_cap():
    report, cut = harness_common.bounded_report("x" * (harness_common.MAX_REPORT_BYTES + 1))
    assert cut
    assert report.endswith(harness_common.TRUNCATED)
    assert len(json.dumps(report)) <= harness_common.MAX_REPORT_BYTES


def test_the_report_cap_counts_the_json_escapes():
    # Each control character prints as a 6-byte \u escape.
    report, cut = harness_common.bounded_report("\x01" * harness_common.MAX_REPORT_BYTES)
    assert cut
    assert len(json.dumps(report)) <= harness_common.MAX_REPORT_BYTES


def _start(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


def test_a_process_that_finishes_in_time_is_not_stopped():
    proc = _start("pass")
    assert harness_common.wait_or_stop(proc, 30) is False
    assert proc.returncode == 0


def _gone(pid: int) -> bool:
    """The process no longer runs: it doesn't exist, or it's a zombie no one has reaped."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def test_a_process_past_its_limit_is_stopped_with_its_children():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    child = int(proc.stdout.readline())
    start = time.monotonic()
    assert harness_common.wait_or_stop(proc, 0.5) is True
    assert time.monotonic() - start < harness_common.KILL_GRACE_S
    assert proc.returncode == -15
    time.sleep(0.2)
    assert _gone(child)


def test_a_process_that_ignores_sigterm_is_killed(monkeypatch):
    monkeypatch.setattr(harness_common, "KILL_GRACE_S", 0.5)
    proc = _start(
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(60)\n"
    )
    time.sleep(0.3)
    start = time.monotonic()
    assert harness_common.wait_or_stop(proc, 0) is True
    assert time.monotonic() - start < 5
    assert proc.returncode == -9


def test_a_process_that_exits_as_it_is_stopped_is_not_an_error(monkeypatch):
    proc = _start("import time; time.sleep(60)")

    def gone(pid, sig):
        proc.kill()
        proc.wait()
        raise ProcessLookupError

    monkeypatch.setattr(harness_common.os, "killpg", gone)
    assert harness_common.wait_or_stop(proc, 0) is True
