"""Collect a finished task's output files from its pod.

The agent writes whatever it wants to return (a transcript, structured output, any other
file) under /workspace/outputs. After the run, while the pod is still up, the dispatcher
lists that directory and reads each file back through sandboxd's file API
(sandboxd_files.py), under the manifest's sandbox.output_files cap, and hands them to the
/run response. Nothing is kept after that: /status reports names, sizes and digests only.

Everything here is task-controlled, so names are held to plain relative paths before they
reach a response header or a caller's disk, and the total is capped as it is read.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

import sandboxd
import sandboxd_files

# Relative to sandboxd's root: /workspace/outputs.
OUTPUT_DIR = "outputs"
# Files per task, whatever their size: each is one request to the pod.
MAX_FILES = 128
# A name is up to 8 components of letters, digits, `.`, `_`, `-`, none starting with a
# dot. That keeps it safe to put in a Content-Disposition header and to join under a
# directory on the caller's side.
_COMPONENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
NAME_RE = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT}){{0,7}}")


@dataclass(frozen=True)
class OutputFile:
    name: str  # relative to /workspace/outputs
    data: bytes
    sha256: str


def describe(files) -> list[dict]:
    """Names, sizes and digests: what a response carries about files, without their bytes."""
    return [{"name": f.name, "bytes": len(f.data), "sha256": f.sha256} for f in files]


def collect(pod_ip: str, max_total_bytes: int, deadline: float) -> tuple[list[OutputFile], str]:
    """(files, error) from the pod's outputs directory. `error` is empty when everything
    there was collected; otherwise it says what was left behind and why. Files are taken
    in name order, so a cap or a failure keeps the same leading ones every time. Starts no
    request once `deadline` (monotonic) has passed; one already under way can run its own
    timeout (sandboxd_files.TIMEOUT_S), which the claim's expiry a minute past the deadline
    covers, and past that it fails and is reported like any other failed read.
    """
    if time.monotonic() > deadline:
        return [], "ran out of time before collecting outputs"
    try:
        entries = sandboxd_files.list_files(pod_ip, OUTPUT_DIR)
    except sandboxd.SandboxdError as exc:
        return [], f"could not list outputs: {exc}"
    if entries is None:
        return [], ""
    regular = sorted((e for e in entries if not e.is_dir), key=lambda e: e.name)
    skipped = [e.name for e in regular if not NAME_RE.fullmatch(e.name)]
    wanted = [e for e in regular if NAME_RE.fullmatch(e.name)]
    problems = []
    if skipped:
        problems.append(f"{len(skipped)} file(s) with names that are not plain paths were skipped")
    if len(wanted) > MAX_FILES:
        problems.append(f"only the first {MAX_FILES} of {len(wanted)} files were collected")
        wanted = wanted[:MAX_FILES]
    files: list[OutputFile] = []
    room = max_total_bytes
    for entry in wanted:
        if time.monotonic() > deadline:
            problems.append(f"ran out of time after {len(files)} file(s)")
            break
        if entry.size > room:
            problems.append(
                f"outputs total more than {max_total_bytes} bytes; {entry.name} and later files were not collected"
            )
            break
        try:
            data = sandboxd_files.read_file(pod_ip, f"{OUTPUT_DIR}/{entry.name}", room)
        except sandboxd_files.TooLarge:
            problems.append(
                f"outputs total more than {max_total_bytes} bytes; {entry.name} and later files were not collected"
            )
            break
        except sandboxd.SandboxdError as exc:
            problems.append(f"{entry.name} and later files were not collected: {exc}")
            break
        room -= len(data)
        files.append(OutputFile(entry.name, data, hashlib.sha256(data).hexdigest()))
    return files, "; ".join(problems)
