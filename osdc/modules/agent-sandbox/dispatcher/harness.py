"""The caller's arguments for the agent harness (`harness_args` on /run).

They go to Claude Code as given, with a fixed deny-list of flags that are plainly wrong in
the sandbox: ones that turn permissions off, load settings, plugins or MCP servers from
outside the request, or override what the sandbox sets (model, output format). The list
guards against mistakes; the task pod, not this list, is the security boundary.
Why each flag is on the list: docs/harness-denied-flags.md.
"""

MAX_ARGS = 64
MAX_ARGS_BYTES = 16 * 1024

DENIED_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--settings",
        "--setting-sources",
        "--mcp-config",
        "--plugin-dir",
        "--plugin-url",
        "--remote-control",
        "--model",
        "--fallback-model",
        "-p",
        "--print",
        "--output-format",
        "--input-format",
    }
)


def check_args(value: object) -> tuple[str, ...]:
    """The arguments as a tuple, or ValueError saying what is wrong with them."""
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ValueError("'harness_args' must be a list of strings")
    if len(value) > MAX_ARGS:
        raise ValueError(f"'harness_args' has more than {MAX_ARGS} entries")
    try:
        size = sum(len(a.encode()) for a in value)
    except UnicodeEncodeError:
        raise ValueError("'harness_args' must be valid Unicode text") from None
    if size > MAX_ARGS_BYTES:
        raise ValueError(f"'harness_args' is longer than {MAX_ARGS_BYTES} bytes")
    if any("\x00" in a for a in value):
        raise ValueError("'harness_args' may not contain a NUL byte (no process argument can)")
    for i, arg in enumerate(value):
        name, eq, inline = arg.partition("=")
        if name in DENIED_FLAGS:
            raise ValueError(f"'harness_args' may not pass {name}")
        if name == "--permission-mode":
            mode = inline if eq else (value[i + 1] if i + 1 < len(value) else "")
            if mode == "bypassPermissions":
                raise ValueError("'harness_args' may not pass --permission-mode bypassPermissions")
    return tuple(value)
