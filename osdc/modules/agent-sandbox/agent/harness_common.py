"""What every agent harness shares: the limits on what a run puts in the task result, and
stopping a run at its deadline.

A harness module (claude_harness.py and the like) runs one agent CLI and returns the
task-result fields. The limits here keep that result the same shape whichever CLI ran.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess

# The final text and the structured output in the task result, each measured as the JSON
# task.py prints (escapes included). The full run is in execution.json; this keeps the
# result line well under sandboxd's 1 MiB stdout cap.
MAX_REPORT_BYTES = 256 * 1024
MAX_STRUCTURED_OUTPUT_BYTES = 256 * 1024
TRUNCATED = "\n[cut: the report is longer than the task result allows; the full text is in execution.json]"
MAX_STDERR_BYTES = 8 * 1024
KILL_GRACE_S = 10


def json_size(value) -> int:
    """The bytes `value` takes in the JSON task.py prints."""
    return len(json.dumps(value))


def bounded_report(text: str) -> tuple[str, bool]:
    """`text` cut to MAX_REPORT_BYTES as the task result prints it, and whether it was cut."""
    if json_size(text) <= MAX_REPORT_BYTES:
        return text, False
    # Cut by bisection on the printed size: an escape can be up to 12 bytes per character.
    budget = MAX_REPORT_BYTES - json_size(TRUNCATED)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if json_size(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + TRUNCATED, True


def wait_or_stop(proc: subprocess.Popen, time_limit_s: float) -> bool:
    """Wait for `proc`, started in its own session, up to `time_limit_s`; past it, stop its
    whole process group (SIGTERM, then SIGKILL after KILL_GRACE_S). True when it was
    stopped."""
    try:
        proc.wait(timeout=max(0.0, time_limit_s))
        return False
    except subprocess.TimeoutExpired:
        pass
    for sig, grace in ((signal.SIGTERM, KILL_GRACE_S), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=grace)
            break
        except subprocess.TimeoutExpired:
            continue
    return True


# The MCP gateway (mcp-gateway/gateway.py), the only MCP server a harness is given: one
# entry per granted service, a URL and nothing else. The gateway holds the credentials.
MCP_GATEWAY_URL = os.environ.get("MCP_GATEWAY_URL", "http://mcp-gateway.ai-sandbox.svc.cluster.local:8080")


def mcp_url(service: str) -> str:
    """Where a task reaches a granted MCP service, through the gateway."""
    return f"{MCP_GATEWAY_URL}/{service}/mcp"
