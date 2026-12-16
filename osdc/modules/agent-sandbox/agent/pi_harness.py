"""Run pi as the task's agent, for a manifest whose sandbox.harness is pi.

pi (github.com/earendil-works/pi) runs with every source of configuration off but the ones
this harness names, from /workspace, so nothing in the checkout or the input files can
configure it. It reaches Bedrock through the sigv4 proxy: a models.json in a config
directory of its own points the amazon-bedrock provider at the proxy (and adds the Bedrock
models pi's catalog lacks, EXTRA_MODELS), and pi signs with placeholder keys the proxy
replaces, so the pod holds no AWS credential.

The tool allowlist is the last --tools among the manifest's and the caller's args (the
defaults without one), less every tool any --exclude-tools names; both take names or
patterns (*). The harness takes every tool flag out of the args and passes pi one final
--tools and one --exclude-tools with every exclusion, which pi applies after --tools, so a
caller cannot bring back a tool the manifest excluded, even with `--tools "*"`. They go
before the manifest's and caller's args, so nothing appended can hide them (pi reads
everything after `--` as the prompt, and a value flag takes the next word whatever it
is), and a bare `--` or a `+name`/`-name` entry (pi's edits to its own defaults, which
include bash) is refused. pi's raw event stream is kept in outputs/trace.jsonl, named to
sort after the files readers need, and outputs/execution.json has the run in
claude-code-action's execution-file shape (execution_messages, a Python port of pytorch's
pi-agent claude-execution.jq), so upload-claude-usage and other readers of Claude runs read
it unchanged. The task result carries the last reply, usage, and what went wrong.

`--result-schema <JSON, or a path under the home directory>` is the harness's own flag,
never passed to pi: with it, pi loads the vendored pi/submit-result.ts, whose
submit_result tool validates the model's answer against the schema and returns errors for
a retry. The accepted answer is the task's structured output, in
outputs/structured_output.json and the task result, as claude-code's --json-schema gives.
"""

from __future__ import annotations

import contextlib
import datetime
import fnmatch
import json
import os
import subprocess
import tempfile
import threading
import time

import harness_common
import jsonschema

PI_BIN = os.environ.get("PI_BIN", "/opt/pi/node_modules/.bin/pi")
# The pinned install's package.json (agent/pi/), for the version the execution file names.
PI_PACKAGE = "/opt/pi/package.json"
PI_PACKAGE_NAME = "@earendil-works/pi-coding-agent"
SUBMIT_RESULT_TS = os.environ.get("PI_SUBMIT_RESULT_TS", "/opt/pi/submit-result.ts")
# pi starts here: the checkout (repo/) and the inputs (inputs/) are below it, so the model
# can name them relatively, but neither is pi's working directory or an ancestor of it.
WORK_DIR = os.environ.get("SANDBOX_WORK_DIR", "/workspace")
OUTPUTS_DIR = os.environ.get("SANDBOX_OUTPUTS_DIR", "/workspace/outputs")
# Where the per-run config directory goes: outside /workspace and the home directory,
# which holds the trusted files.
CONFIG_PARENT = os.environ.get("PI_CONFIG_PARENT", "/tmp")
TRUSTED_ROOT = "/home/sandbox"
SIGV4_PROXY = os.environ.get("SIGV4_PROXY", "sigv4-proxy.ai-sandbox.svc.cluster.local:8080")
REGION = os.environ.get("AWS_REGION", "us-east-1")

# Sorts after execution.json and structured_output.json: the dispatcher collects outputs in
# name order up to the manifest's cap, and the raw stream is the largest and least needed.
EVENTS_FILE = "trace.jsonl"
EXECUTION_FILE = "execution.json"
STRUCTURED_OUTPUT_FILE = "structured_output.json"
SCHEMA_FLAG = "--result-schema"
APPEND_FLAG = "--append-system-prompt"
APPEND_FILE = "append-system-prompt.md"
DEFAULT_TOOLS = ("read", "grep", "find", "ls")
TOOL_FLAGS = frozenset({"--tools", "-t"})
EXCLUDE_FLAGS = frozenset({"--exclude-tools", "-xt"})
# Every source of extensions, skills, templates, themes, context files, MCP servers and
# sessions is off; pi loads only what the harness passes it.
# pi tools that reach MCP servers around the allowlist; never offered alongside a granted
# service. codemode and tool_search call MCP tools whatever the allowlist says, and the
# resource tools read a server's resources by URI, which no mcp__ exclusion matches.
MCP_INDIRECT_TOOLS = (
    "codemode",
    "tool_search",
    "list_mcp_resources",
    "list_mcp_resource_templates",
    "read_mcp_resource",
)
ISOLATION = (
    "--no-approve",
    "--no-extensions",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-context-files",
    "--no-mcp",
    "--no-session",
)
# pi refuses to call Bedrock without AWS keys set, whatever AWS_BEDROCK_SKIP_AUTH says. These
# sign nothing: the proxy re-signs every request with its own role.
PLACEHOLDER_KEY_ID = "AKIASANDBOXPLACEHOLDER"
PLACEHOLDER_SECRET = "sandbox-placeholder-the-proxy-signs"  # noqa: S105 - not a credential
LIST_MODELS_TIMEOUT_S = 60


def _tool_names(flag: str, value: str) -> list[str]:
    """A comma list as pi reads it: trimmed, empty items dropped, each name once. ValueError
    for a `+name`/`-name` entry, which pi reads as an edit to its own default tools."""
    names: list[str] = []
    for name in (part.strip() for part in value.split(",")):
        if name.startswith(("+", "-")):
            raise ValueError(f"{flag} takes tool names, not {name!r}")
        if name and name not in names:
            names.append(name)
    return names


def _matches(tool: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(tool, p) for p in patterns)


def effective_tools(
    args: list[str], schema: bool, mcp_services: tuple[str, ...] = ()
) -> tuple[list[str], list[str], list[str]]:
    """(the tool allowlist, every exclusion, `args` without any tool flag). The last
    --tools/-t wins, the defaults without one; every tool an --exclude-tools/-xt names, from
    any of them, is excluded, and entries it matches are dropped from the allowlist;
    submit_result is added with a result schema. ValueError for a tool flag with no value."""
    tools: list[str] | None = None
    excluded: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--":
            raise ValueError("harness args may not contain '--': pi would read the rest as the prompt")
        name, eq, inline = args[i].partition("=")
        if name in TOOL_FLAGS or name in EXCLUDE_FLAGS:
            if eq:
                value = inline
            elif i + 1 < len(args):
                i += 1
                value = args[i]
            else:
                raise ValueError(f"{name} needs a value")
            if name in TOOL_FLAGS:
                tools = _tool_names(name, value)
            else:
                excluded.extend(t for t in _tool_names(name, value) if t not in excluded)
        else:
            rest.append(args[i])
        i += 1
    if mcp_services:
        # pi's docs/mcp.md: "codemode calls do not depend on the active tool set", and
        # the resource tools come with any server that offers resources (github's do).
        excluded.extend(t for t in MCP_INDIRECT_TOOLS if t not in excluded)
    allowed = [t for t in (list(DEFAULT_TOOLS) if tools is None else tools) if not _matches(t, excluded)]
    if schema:
        allowed.append("submit_result")
    # Each granted service's tools, by pattern, so the allowlist names them explicitly;
    # an exclusion like mcp__github__search_issues still removes one.
    allowed.extend(f"mcp__{s}__*" for s in mcp_services)
    return allowed, excluded, rest


def _trusted_file(path: str) -> str:
    """The text of a file under TRUSTED_ROOT, where the manifest's trusted files land.
    ValueError for any other path, one that climbs out, or a symlink that leads out."""
    root = os.path.realpath(TRUSTED_ROOT)
    if not os.path.isabs(path) or os.path.normpath(path) != path or not path.startswith(TRUSTED_ROOT + os.sep):
        raise ValueError(f"{SCHEMA_FLAG} must be JSON or a path under {TRUSTED_ROOT}, not {path!r}")
    if not os.path.realpath(path).startswith(root + os.sep):
        raise ValueError(f"{SCHEMA_FLAG} {path} leads outside {TRUSTED_ROOT}")
    try:
        with open(path) as f:
            return f.read()
    except OSError as exc:
        raise ValueError(f"{SCHEMA_FLAG} {path} cannot be read: {exc.strerror}") from None


def result_schema(args: list[str]) -> tuple[str | None, list[str]]:
    """(the schema's text, or None without --result-schema; `args` without it). The last
    one wins. Its value is JSON, or a path under TRUSTED_ROOT; the root must be
    {"type": "object"}, as submit_result requires. ValueError naming the flag otherwise."""
    value: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(args):
        name, eq, inline = args[i].partition("=")
        if name != SCHEMA_FLAG:
            rest.append(args[i])
        elif eq:
            value = inline
        elif i + 1 < len(args):
            i += 1
            value = args[i]
        else:
            raise ValueError(f"{SCHEMA_FLAG} needs a value")
        i += 1
    if value is None:
        return None, rest
    text = value if value.lstrip().startswith(("{", "[")) or not value.strip() else _trusted_file(value)
    try:
        schema = json.loads(text)
    except ValueError:
        raise ValueError(f"{SCHEMA_FLAG} is not JSON") from None
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError(f'{SCHEMA_FLAG} must be a JSON Schema whose root is {{"type": "object"}}')
    return text, rest


def append_system_prompt(args: list[str], config_dir: str) -> list[str]:
    """`args` with every --append-system-prompt taken out and, when there was one, one
    pointing at a file in `config_dir` holding all their values in order, joined by a blank
    line, as pi joins repeated ones (the dispatcher lets them come from the manifest or the
    caller, never both). pi reads a file when the value names one, so writing the text to a file of the
    harness's own means a caller's value is always text, never a path pi opens. The flag goes
    first, ahead of the caller's args, so a caller's last flag cannot take it as its value.
    ValueError for the flag with no value."""
    values: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(args):
        name, eq, inline = args[i].partition("=")
        if name != APPEND_FLAG:
            rest.append(args[i])
        elif eq:
            values.append(inline)
        elif i + 1 < len(args):
            i += 1
            values.append(args[i])
        else:
            raise ValueError(f"{APPEND_FLAG} needs a value")
        i += 1
    if not values:
        return rest
    path = os.path.join(config_dir, APPEND_FILE)
    with open(path, "w") as f:
        f.write("\n\n".join(values))
    return [APPEND_FLAG, path, *rest]


def build_command(
    prompt_path: str,
    args: list[str],
    model: str,
    tools: list[str],
    extensions: tuple[str, ...] = (),
    excluded: list[str] = (),
    mcp: bool = False,
) -> list[str]:
    """pi in JSON mode with every source of configuration off but the harness's own
    `extensions`, on the manifest's model, the one --tools and, with exclusions, the one
    --exclude-tools, then the args (tool flags already taken out). Options end (`--`)
    before the prompt, which is attached from a file, so the task text is never an
    argument."""
    return [
        PI_BIN,
        "--mode",
        "json",
        # With a grant, MCP stays on for the harness's own mcp.json only (project trust is
        # never granted, so a checkout's .pi/mcp.json is not read). --no-extensions also
        # turns off pi's built-in MCP, so it is loaded back explicitly, alone.
        *(f for f in ISOLATION if not (mcp and f == "--no-mcp")),
        *(("-e", "builtin:mcp") if mcp else ()),
        *(arg for path in extensions for arg in ("-e", path)),
        "--provider",
        "amazon-bedrock",
        "--model",
        model,
        "--tools",
        ",".join(tools),
        *(("--exclude-tools", ",".join(excluded)) if excluded else ()),
        *args,
        "--",
        f"@{prompt_path}",
    ]


def harness_env(base: dict[str, str], config_dir: str) -> dict[str, str]:
    """The process environment: pi's config in `config_dir`, Bedrock through the proxy with
    placeholder keys, and no calls home. Any real AWS variable in `base` is dropped."""
    env = {k: v for k, v in base.items() if not k.startswith("AWS_")}
    env.update(
        {
            "PI_CODING_AGENT_DIR": config_dir,
            "AWS_BEDROCK_SKIP_AUTH": "1",
            "AWS_BEDROCK_FORCE_HTTP1": "1",
            "AWS_ACCESS_KEY_ID": PLACEHOLDER_KEY_ID,
            "AWS_SECRET_ACCESS_KEY": PLACEHOLDER_SECRET,
            "AWS_REGION": REGION,
            "PI_OFFLINE": "1",
            "PI_TELEMETRY": "0",
            "PI_SKIP_VERSION_CHECK": "1",
        }
    )
    return env


def _astra_6_3(profile: str, region_label: str, price: float) -> dict:
    """GPT-6.3 Astra on one Bedrock inference profile: pi 1.8.0's gpt-6.2-astra Bedrock entry
    with 6.3's thinking levels (pi 1.10.0's openai gpt-6.3-astra: effort none and minimal
    are rejected, so off and minimal are hidden and pi clamps them up). `price` scales the
    Marketplace list price, which is 10% higher on a us. profile than a global. one."""
    return {
        "id": f"{profile}.openai.gpt-6.3-astra",
        "name": f"GPT-6.3 Astra ({region_label})",
        "api": "bedrock-converse-stream",
        "reasoning": True,
        "input": ["text", "image"],
        "cost": {
            "input": round(8 * price, 4),
            "output": round(40 * price, 4),
            "cacheRead": round(0.4 * price, 4),
            "cacheWrite": round(10 * price, 4),
            "tiers": [
                {
                    "inputTokensAbove": 272000,
                    "input": round(16 * price, 4),
                    "output": round(60 * price, 4),
                    "cacheRead": round(0.8 * price, 4),
                    "cacheWrite": round(20 * price, 4),
                }
            ],
        },
        "contextWindow": 1050000,
        "maxTokens": 128000,
        "compat": {"supportsStrictMode": True},
        "thinkingLevelMap": {"off": None, "minimal": None, "xhigh": "xhigh"},
        "inputLimits": {
            "images": {
                "maxPerMessage": 20,
                "resize": {"maxWidth": 2000, "maxHeight": 2000, "maxBytes": 4718592, "jpegQuality": 80},
            }
        },
    }


# Bedrock models the pinned pi's catalog lacks. A models entry adds to the provider's
# built-in models (an entry with the same id would replace one), so drop an entry once a pi
# upgrade lists it for amazon-bedrock: `pi --list-models <id>` in the task image.
EXTRA_MODELS = (_astra_6_3("us", "US", 1.1), _astra_6_3("global", "Global", 1.0))


def write_config(config_dir: str) -> None:
    """models.json: the amazon-bedrock provider at the proxy, with EXTRA_MODELS. pi keeps
    its built-in models beside them, and sends ConverseStream to the proxy over HTTP/1.1
    (AWS_BEDROCK_FORCE_HTTP1)."""
    provider = {"baseUrl": f"http://{SIGV4_PROXY}", "models": list(EXTRA_MODELS)}
    with open(os.path.join(config_dir, "models.json"), "w") as f:
        json.dump({"providers": {"amazon-bedrock": provider}}, f)


def write_mcp_config(config_dir: str, services: tuple[str, ...], token: str) -> None:
    """mcp.json in PI_CODING_AGENT_DIR: one http server per granted service at the gateway,
    with the task's signed grant as its one header. `direct` exposure keeps every MCP call a declared tool
    call, so the allowlist and exclusions apply to it; autoEnableCodemode off keeps pi
    from turning codemode on when a server connects."""
    servers = {
        s: {
            "type": "http",
            "url": harness_common.mcp_url(s),
            "headers": harness_common.mcp_headers(token),
            "exposure": "direct",
        }
        for s in services
    }
    with open(os.path.join(config_dir, "mcp.json"), "w") as f:
        json.dump({"autoEnableCodemode": False, "mcpServers": servers}, f)


def model_known(model: str, env: dict[str, str]) -> bool:
    """Whether pi lists `model` for amazon-bedrock. pi only warns on an unknown --model and
    runs another, so an unknown one must stop the task instead."""
    listed = subprocess.run(
        [PI_BIN, *ISOLATION, "--list-models", model],
        cwd=WORK_DIR,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=LIST_MODELS_TIMEOUT_S,
        check=False,
    )
    return any(line.split()[:2] == ["amazon-bedrock", model] for line in listed.stdout.splitlines())


def pi_version() -> str:
    """The pinned pi version, from the install's package.json; "unknown" without one."""
    try:
        with open(PI_PACKAGE) as f:
            return str(json.load(f)["dependencies"][PI_PACKAGE_NAME])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def _or(value, default):
    """jq's `value // default`: the default for null or false."""
    return default if value is None or value is False else value


def _list(value) -> list:
    """jq's `value[]?` over a list: its items, or none for anything else."""
    return value if isinstance(value, list) else []


def _iso(ms) -> str:
    """jq's `. / 1000 | todate` (whole seconds, UTC); "" where jq would stop on a missing
    timestamp, so one odd event costs a field, not the file."""
    if isinstance(ms, bool) or not isinstance(ms, int | float):
        return ""
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assistant_block(block: dict) -> dict | None:
    kind = block.get("type")
    if kind == "text":
        return {"type": "text", "text": block.get("text")}
    if kind == "thinking":
        return {"type": "thinking", "thinking": _or(block.get("thinking"), "")}
    if kind == "toolCall":
        return {
            "type": "tool_use",
            "id": block.get("id"),
            "name": block.get("name"),
            "input": _or(block.get("arguments"), {}),
        }
    return None


def execution_messages(
    events: list[dict], version: str, model: str, duration_ms: int, error: str, structured: object
) -> list[dict]:
    """The run in claude-code-action's execution-file shape: a JSON array of the run's
    messages ending in a result, which upload-claude-usage, pytorch's auto-pr-triage and the
    run-record bucket read. A field-for-field port of pytorch's
    .github/actions/pi-agent/claude-execution.jq (agent/pi/SOURCE.md), checked against that
    filter's output in testdata/pi-execution.json. `structured` is the submitted result, or
    None."""
    session = next((e for e in events if e.get("type") == "session"), {})
    messages = [e["message"] for e in events if e.get("type") == "message_end" and isinstance(e.get("message"), dict)]
    assistant = [m for m in messages if m.get("role") == "assistant"]
    out: list[dict] = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": _or(session.get("id"), ""),
            "model": model,
            "claude_code_version": f"pi {version}",
            "tools": [
                t.get("name")
                for m in messages
                if m.get("role") == "system"
                for t in _list(m.get("toolsAdded"))
                if isinstance(t, dict)
            ],
        }
    ]
    for m in messages:
        if m.get("role") == "assistant":
            blocks = (_assistant_block(b) for b in _list(m.get("content")) if isinstance(b, dict))
            out.append(
                {
                    "type": "assistant",
                    "uuid": json.dumps(m.get("timestamp")),  # jq's tostring
                    "timestamp": _iso(m.get("timestamp")),
                    "message": {"content": [b for b in blocks if b is not None]},
                }
            )
        elif m.get("role") == "toolResult":
            texts = [
                {"type": "text", "text": b.get("text")}
                for b in _list(m.get("content"))
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            tool_result = {
                "type": "tool_result",
                "tool_use_id": m.get("toolCallId"),
                "is_error": _or(m.get("isError"), False),
                "content": texts,
            }
            out.append({"type": "user", "timestamp": _iso(m.get("timestamp")), "message": {"content": [tool_result]}})
    last = assistant[-1] if assistant else {}
    usages = [m.get("usage") if isinstance(m.get("usage"), dict) else {} for m in assistant]
    out.append(
        {
            "type": "result",
            "subtype": "error_during_execution" if error else "success",
            "result": error
            or "\n".join(
                b["text"] if isinstance(b.get("text"), str) else ""
                for b in _list(last.get("content"))
                if isinstance(b, dict) and b.get("type") == "text"
            ),
            "structured_output": structured,
            "duration_ms": duration_ms,
            "num_turns": len(assistant),
            "total_cost_usd": sum(
                _number((u.get("cost") if isinstance(u.get("cost"), dict) else {}).get("total")) for u in usages
            ),
            "usage": {
                "input_tokens": sum(_number(u.get("input")) for u in usages),
                "output_tokens": sum(_number(u.get("output")) for u in usages),
                "cache_read_input_tokens": sum(_number(u.get("cacheRead")) for u in usages),
                "cache_creation_input_tokens": sum(_number(u.get("cacheWrite")) for u in usages),
            },
            "modelUsage": {model: {}},
            "permission_denials": [],
        }
    )
    return out


def submitted(events: list[dict]):
    """The arguments of the last submit_result call pi ran, which it validated against the
    schema first, or None without one. From pi's own events, never from PI_RESULT_FILE:
    a model with a write tool could write that file itself, or overwrite it after a call."""
    args = {
        e.get("toolCallId"): e.get("args")
        for e in events
        if e.get("type") == "tool_execution_start" and e.get("toolName") == "submit_result"
    }
    accepted = [
        e.get("toolCallId")
        for e in events
        if e.get("type") == "tool_execution_end"
        and e.get("toolName") == "submit_result"
        and not e.get("isError")
        and e.get("toolCallId") in args
    ]
    return args[accepted[-1]] if accepted else None


def schema_error(answer, schema: dict) -> str:
    """Why `answer` does not match `schema`, or "". Checked here, outside the model's reach,
    whatever pi's own validation let through."""
    validator = jsonschema.validators.validator_for(schema)(schema)
    error = jsonschema.exceptions.best_match(validator.iter_errors(answer))
    if error is None:
        return ""
    where = "/".join(str(p) for p in error.absolute_path) or "the root"
    return f"{error.message} (at {where})"


def _text(message: dict) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str))


def _number(value) -> float:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else 0


def summarize(events: list[dict]) -> dict:
    """What the run said, from pi's events: the replies, the tools offered and used."""
    replies = [
        e["message"]
        for e in events
        if e.get("type") == "message_end"
        and isinstance(e.get("message"), dict)
        and e["message"].get("role") == "assistant"
    ]
    declared: set[str] = set()
    for e in events:
        message = e.get("message")
        if e.get("type") == "message_end" and isinstance(message, dict) and message.get("role") == "system":
            declared.update(t["name"] for t in message.get("toolsAdded") or [] if isinstance(t, dict) and "name" in t)
    used = {
        e["toolName"]
        for e in events
        if e.get("type") == "tool_execution_end" and not e.get("isError") and isinstance(e.get("toolName"), str)
    }
    usages = [r.get("usage") if isinstance(r.get("usage"), dict) else {} for r in replies]
    return {
        "replies": replies,
        "tools": declared | used,
        "turns": len(replies),
        "input_tokens": sum(_number(u.get("input")) for u in usages),
        "output_tokens": sum(_number(u.get("output")) for u in usages),
        "cost_usd": sum(_number((u.get("cost") or {}).get("total")) for u in usages if isinstance(u.get("cost"), dict)),
    }


def run(
    task: str,
    args: list[str],
    model: str,
    time_limit_s: float,
    task_path: str | None = None,
    mcp_services: tuple[str, ...] = (),
    mcp_token: str = "",
) -> dict:
    """Run pi once and return the task-result fields. Never raises for a failed run: bad
    args, an unknown model, a non-zero exit, a failed model call, a tool outside the
    allowlist or the deadline come back in errors.harness. OSError when pi cannot start.
    With `task_path` the prompt is that file, attached as it is. With `mcp_services`, pi
    gets the gateway's URL for each, with the task's grant (`mcp_token`), and their tools
    in its allowlist."""
    result: dict = {"report": "", "harness": {}, "errors": {}}
    try:
        schema, rest = result_schema(args)
        tools, excluded, rest = effective_tools(rest, schema=schema is not None, mcp_services=mcp_services)
    except ValueError as exc:
        result["errors"]["harness"] = str(exc)
        return result

    with tempfile.TemporaryDirectory(prefix="pi-", dir=CONFIG_PARENT) as config_dir:
        write_config(config_dir)
        try:
            rest = append_system_prompt(rest, config_dir)
        except ValueError as exc:
            result["errors"]["harness"] = str(exc)
            return result
        env = harness_env(dict(os.environ), config_dir)
        try:
            known = model_known(model, env)
        except subprocess.TimeoutExpired:
            result["errors"]["harness"] = f"pi --list-models took longer than {LIST_MODELS_TIMEOUT_S}s"
            return result
        if not known:
            result["errors"]["harness"] = f"pi does not know the model amazon-bedrock/{model}"
            return result
        if mcp_services:
            write_mcp_config(config_dir, mcp_services, mcp_token)
        # A task from an input file is attached from there; otherwise from a file of the
        # harness's own, so the text is never an argument.
        prompt_path = task_path or os.path.join(config_dir, "task.md")
        if task_path is None:
            with open(prompt_path, "w") as f:
                f.write(task)
        extensions: tuple[str, ...] = ()
        # submit-result.ts still writes its answer here, but the harness never reads it back:
        # the answer comes from pi's events (submitted()), which the model cannot write.
        result_path = os.path.join(config_dir, "result.json")
        if schema is not None:
            schema_path = os.path.join(config_dir, "result-schema.json")
            with open(schema_path, "w") as f:
                f.write(schema)
            env.update({"PI_RESULT_SCHEMA_FILE": schema_path, "PI_RESULT_FILE": result_path})
            extensions = (SUBMIT_RESULT_TS,)

        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        # Only this run's answer may be there afterwards: an earlier one is not this run's.
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(OUTPUTS_DIR, STRUCTURED_OUTPUT_FILE))
        events: list[dict] = []
        stderr_tail = bytearray()

        def read_stdout(stream, sink):
            for line in stream:
                sink.write(line)
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # a line cut short when the run was stopped, or not an event
                if isinstance(event, dict) and event.get("type") in (
                    "session",
                    "message_end",
                    "tool_execution_start",
                    "tool_execution_end",
                ):
                    events.append(event)

        def read_stderr(stream):
            for chunk in iter(lambda: stream.read(4096), b""):
                stderr_tail.extend(chunk)
                del stderr_tail[: -harness_common.MAX_STDERR_BYTES]

        started = time.monotonic()
        with open(os.path.join(OUTPUTS_DIR, EVENTS_FILE), "wb") as sink:
            # Its own process group, so stopping it at the deadline stops whatever it started
            # too. stdin closed: pi reads an open stdin as more prompt and waits on it.
            proc = subprocess.Popen(
                build_command(prompt_path, rest, model, tools, extensions, excluded, mcp=bool(mcp_services)),
                cwd=WORK_DIR,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            readers = [
                threading.Thread(target=read_stdout, args=(proc.stdout, sink), daemon=True),
                threading.Thread(target=read_stderr, args=(proc.stderr,), daemon=True),
            ]
            for reader in readers:
                reader.start()
            timed_out = harness_common.wait_or_stop(proc, time_limit_s)
            for reader in readers:
                reader.join(timeout=harness_common.KILL_GRACE_S)
        duration_ms = int((time.monotonic() - started) * 1000)

    summary = summarize(events)
    result["harness"] = {
        "exit_code": proc.returncode,
        "turns": summary["turns"],
        "input_tokens": summary["input_tokens"],
        "output_tokens": summary["output_tokens"],
        "cost_usd": summary["cost_usd"],
    }
    last = summary["replies"][-1] if summary["replies"] else None
    if last is not None:
        report, cut = harness_common.bounded_report(_text(last))
        result["report"] = report
        if cut:
            result["report_truncated"] = True

    outside = sorted(t for t in summary["tools"] if not _matches(t, tools) or _matches(t, excluded))
    stderr = stderr_tail.decode(errors="replace").strip()
    if timed_out:
        error = f"stopped at the deadline, after {time_limit_s:.0f}s"
    elif proc.returncode:
        error = f"pi exited {proc.returncode}: {stderr}"
    elif last is None:
        error = "pi exited 0 without a reply"
    elif last.get("stopReason") in ("error", "aborted"):
        # pi exits 0 when the provider call fails (auth, throttling, model access).
        error = f"model call failed ({last['stopReason']}): {last.get('errorMessage') or 'no message'}"
    elif last.get("stopReason") == "length":
        # pi's JSON mode exits 0 here too; its text mode treats it as a failure ("Response was
        # truncated", exit 1). The partial text stays in the report.
        error = "the reply hit the model's output token limit"
    elif outside:
        error = f"tools outside the allowlist were declared or used: {' '.join(outside)}"
    else:
        error = ""
    answer = submitted(events) if schema is not None else None
    if not error and schema is not None:
        if answer is None:
            error = "the model finished without calling submit_result"
        elif mismatch := schema_error(answer, json.loads(schema)):
            error = f"the submitted result does not match the schema: {mismatch}"
    # A failed run returns no structured output: an answer from a run that did not
    # finish cleanly is not one to act on.
    submitted_answer = None if error else answer
    # Written with the run's outcome, so its result event says whether it succeeded.
    with open(os.path.join(OUTPUTS_DIR, EXECUTION_FILE), "w") as f:
        json.dump(execution_messages(events, pi_version(), model, duration_ms, error, submitted_answer), f)
    if submitted_answer is not None:
        with open(os.path.join(OUTPUTS_DIR, STRUCTURED_OUTPUT_FILE), "w") as f:
            json.dump(submitted_answer, f)
        if len(json.dumps(submitted_answer)) <= harness_common.MAX_STRUCTURED_OUTPUT_BYTES:
            result["structured_output"] = submitted_answer
        else:
            result["structured_output_omitted"] = f"too large for the task result; see {STRUCTURED_OUTPUT_FILE}"
    if error:
        result["errors"]["harness"] = error
    return result
