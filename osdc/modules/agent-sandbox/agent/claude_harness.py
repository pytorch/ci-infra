"""Run Claude Code as the task's agent, for a manifest whose sandbox.harness is claude-code.

The caller's arguments are passed through after the few the sandbox needs (the dispatcher
has already refused the flags that would override these). Claude Code reaches Bedrock
through the sigv4 proxy, like the built-in agent, so the pod holds no AWS credential. It
runs from the empty run directory with only user settings, so nothing in the checkout can
configure it.

The run is returned the way claude-code-base-action returns it: every message as a JSON
array in outputs/execution.json, and the final result's structured output, when there is
one, in outputs/structured_output.json. The task result carries the final text.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading

import harness_common

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
RUN_DIR = os.environ.get("SANDBOX_RUN_DIR", "/workspace/run")
OUTPUTS_DIR = os.environ.get("SANDBOX_OUTPUTS_DIR", "/workspace/outputs")
SIGV4_PROXY = os.environ.get("SIGV4_PROXY", "sigv4-proxy.ai-sandbox.svc.cluster.local:8080")
REGION = os.environ.get("AWS_REGION", "us-east-1")
# Where the harness writes its own files (the MCP config): never the run dir or the checkout.
CONFIG_PARENT = os.environ.get("CLAUDE_CONFIG_PARENT", "/tmp")

EXECUTION_FILE = "execution.json"
STRUCTURED_OUTPUT_FILE = "structured_output.json"


# Claude Code's MCP resource tools (tools reference: "Permission required: No"); never
# offered alongside a granted service, since they read its resources around --allowedTools.
MCP_RESOURCE_TOOLS = ("ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool")


def build_command(task: str | None, args: list[str], mcp_config: str | None = None) -> list[str]:
    """claude in print mode, streaming JSON, with user settings only, then the caller's args.
    The permission mode is manual unless the args pick another (the last one wins): on a
    newer model Claude Code would otherwise start in auto, where a model approves tool
    calls. Options end (`--`) before the task, so a task starting with `-` is the prompt,
    not a flag the dispatcher would have refused. With `task` None the prompt comes on
    stdin, as `claude -p` reads it without one (a task from a file can be larger than one
    command-line argument may be). With `mcp_config`, the harness's own MCP config and
    --strict-mcp-config go before the caller's args, so Claude reads no other server, and
    Claude Code's MCP resource tools are disallowed: they need no approval and read a
    server's resources by URI, around whatever --allowedTools names."""
    return [
        CLAUDE_BIN,
        "-p",
        "--setting-sources",
        "user",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "manual",
        *(("--mcp-config", mcp_config, "--strict-mcp-config") if mcp_config else ()),
        *(("--disallowedTools", ",".join(MCP_RESOURCE_TOOLS)) if mcp_config else ()),
        *args,
        *(("--", task) if task is not None else ()),
    ]


def harness_env(base: dict[str, str], model: str) -> dict[str, str]:
    """The process environment: Bedrock through the proxy, sub-agents on the same model and
    in the foreground (a backgrounded one reports after a headless session ends), and no
    calls home."""
    env = dict(base)
    env.update(
        {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": f"http://{SIGV4_PROXY}",
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
            "AWS_REGION": REGION,
            "ANTHROPIC_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    return env


def _send_file(path: str, stream) -> None:
    """Write the file to the process's stdin and close it, so it sees the end of the prompt.
    A process that exits first (a broken pipe) has nothing left to read it."""
    try:
        with open(path, "rb") as f, stream:
            for chunk in iter(lambda: f.read(64 * 1024), b""):
                stream.write(chunk)
    except (BrokenPipeError, OSError):
        pass


def write_mcp_config(directory: str, services: tuple[str, ...], token: str) -> str:
    """An MCP config naming one http server per granted service, at the gateway, with the
    task's signed grant as its one header, and nothing else. Returns its path."""
    path = os.path.join(directory, "mcp.json")
    servers = {
        s: {"type": "http", "url": harness_common.mcp_url(s), "headers": harness_common.mcp_headers(token)}
        for s in services
    }
    with open(path, "w") as f:
        json.dump({"mcpServers": servers}, f)
    return path


def run(
    task: str,
    args: list[str],
    model: str,
    time_limit_s: float,
    task_path: str | None = None,
    mcp_services: tuple[str, ...] = (),
    mcp_token: str = "",
) -> dict:
    """Run Claude Code once and return the task-result fields. Never raises for a failed
    run: a non-zero exit, an error result or the deadline come back in errors.harness.
    With `task_path` the prompt is that file, sent on stdin. With `mcp_services`, Claude
    gets the gateway's URL for each, with the task's grant (`mcp_token`), from a config
    outside the checkout."""
    with tempfile.TemporaryDirectory(prefix="claude-mcp-", dir=CONFIG_PARENT) as config_dir:
        mcp_config = write_mcp_config(config_dir, mcp_services, mcp_token) if mcp_services else None
        return _run(task, args, model, time_limit_s, task_path, mcp_config)


def _run(
    task: str, args: list[str], model: str, time_limit_s: float, task_path: str | None, mcp_config: str | None
) -> dict:
    messages: list[dict] = []
    stderr_tail = bytearray()

    def read_stdout(stream):
        for line in stream:
            try:
                message = json.loads(line)
            except ValueError:
                continue  # a line cut short when the run was stopped
            if isinstance(message, dict):
                messages.append(message)

    def read_stderr(stream):
        for chunk in iter(lambda: stream.read(4096), b""):
            stderr_tail.extend(chunk)
            del stderr_tail[: -harness_common.MAX_STDERR_BYTES]

    # Its own process group, so stopping it at the deadline stops whatever it started too.
    proc = subprocess.Popen(
        build_command(None if task_path else task, args, mcp_config),
        cwd=RUN_DIR,
        env=harness_env(dict(os.environ), model),
        stdin=subprocess.PIPE if task_path else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    readers = [
        threading.Thread(target=read_stdout, args=(proc.stdout,), daemon=True),
        threading.Thread(target=read_stderr, args=(proc.stderr,), daemon=True),
    ]
    for reader in readers:
        reader.start()
    if task_path:
        threading.Thread(target=_send_file, args=(task_path, proc.stdin), daemon=True).start()
    timed_out = harness_common.wait_or_stop(proc, time_limit_s)
    for reader in readers:
        reader.join(timeout=harness_common.KILL_GRACE_S)

    os.makedirs(OUTPUTS_DIR, exist_ok=True)
    with open(os.path.join(OUTPUTS_DIR, EXECUTION_FILE), "w") as f:
        json.dump(messages, f)

    final = next((m for m in reversed(messages) if m.get("type") == "result"), None)
    result: dict = {
        "report": "",
        "harness": {"exit_code": proc.returncode},
        "errors": {},
    }
    if final is not None:
        text = final.get("result")
        report, cut = harness_common.bounded_report(text if isinstance(text, str) else "")
        result["report"] = report
        if cut:
            result["report_truncated"] = True
        for key in ("subtype", "num_turns", "duration_ms", "total_cost_usd"):
            if key in final:
                result["harness"][key] = final[key]
        structured = final.get("structured_output")
        if structured is not None:
            with open(os.path.join(OUTPUTS_DIR, STRUCTURED_OUTPUT_FILE), "w") as f:
                json.dump(structured, f)
            if harness_common.json_size(structured) <= harness_common.MAX_STRUCTURED_OUTPUT_BYTES:
                result["structured_output"] = structured
            else:
                result["structured_output_omitted"] = f"too large for the task result; see {STRUCTURED_OUTPUT_FILE}"

    stderr = stderr_tail.decode(errors="replace").strip()
    if timed_out:
        result["errors"]["harness"] = f"stopped at the deadline, after {time_limit_s:.0f}s"
    elif final is None:
        result["errors"]["harness"] = f"claude exit {proc.returncode} with no result: {stderr}"
    elif final.get("is_error") or final.get("subtype") != "success":
        result["errors"]["harness"] = f"claude ended with {final.get('subtype')} (exit {proc.returncode})"
    return result
