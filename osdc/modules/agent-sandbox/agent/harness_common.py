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
import urllib.error
import urllib.request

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


# The MCP gateway (mcp-gateway/gateway.py): where a task reaches the MCP services its
# manifest grants, presenting the grant the dispatcher signed for it (SANDBOX_MCP_TOKEN).
MCP_GATEWAY_URL = os.environ.get("MCP_GATEWAY_URL", "http://mcp-gateway.ai-sandbox.svc.cluster.local:8080")
MCP_CHECK_TIMEOUT_S = 30


class McpUnavailable(Exception):
    """A granted MCP service cannot be used; the message is the gateway's reason."""


def check_mcp(services: tuple[str, ...], token: str) -> None:
    """Ask the gateway whether each granted service can be used with the task's grant,
    before any model runs. McpUnavailable with the reason when one cannot."""
    if not token:
        raise McpUnavailable("no MCP grant (SANDBOX_MCP_TOKEN) for the granted services")
    # In-cluster: never through a proxy, whatever the environment says.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for service in services:
        # An http URL this module builds, never one the task supplies.
        request = urllib.request.Request(  # noqa: S310
            f"{MCP_GATEWAY_URL}/{service}/check", headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with opener.open(request, timeout=MCP_CHECK_TIMEOUT_S):
                pass
        except urllib.error.HTTPError as exc:
            try:
                reason = json.loads(exc.read() or b"{}").get("error") or ""
            except (ValueError, AttributeError):
                reason = ""
            reason = reason or f"the MCP gateway answered {exc.code}"
            raise McpUnavailable(reason if reason.startswith(f"{service}: ") else f"{service}: {reason}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise McpUnavailable(f"{service}: the MCP gateway is unreachable ({getattr(exc, 'reason', exc)})") from None


def mcp_url(service: str) -> str:
    """Where a task reaches a granted MCP service, through the gateway."""
    return f"{MCP_GATEWAY_URL}/{service}/mcp"


def mcp_headers(token: str) -> dict[str, str]:
    """The one header a harness's MCP config sends the gateway: the task's signed grant."""
    return {"Authorization": f"Bearer {token}"}
