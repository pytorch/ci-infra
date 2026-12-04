"""Arguments for the agent harness: the manifest's (`sandbox.harness_args`) and the
caller's (`harness_args` on /run).

The manifest's go first and the caller's after them, both as given. `check_args` checks
their shape, the caller's before the manifest is known; `check_denied` refuses the flags
the manifest's harness lists in DENIED_FLAGS, ones that are plainly wrong in the sandbox.
The list guards against mistakes. What a task may not do, such as run shell commands, a
manifest denies itself in its own arguments. Why each flag is listed:
docs/harness-denied-flags.md. A new harness that takes arguments gets its own entry.
"""

MAX_ARGS = 64
MAX_ARGS_BYTES = 16 * 1024

# Per harness: flags refused whatever their value.
DENIED_FLAGS = {
    "claude-code": frozenset(
        {
            "--dangerously-skip-permissions",
            "--allow-dangerously-skip-permissions",
            "--settings",
            "--setting-sources",
            "--mcp-config",
            "--plugin-dir",
            "--plugin-url",
            "--remote-control",
            "--agents",
            "--agent",
            "--model",
            "--fallback-model",
            "-p",
            "--print",
            "--output-format",
            "--input-format",
        }
    ),
}
# Per harness: flags refused only with these values.
DENIED_VALUES = {
    "claude-code": {"--permission-mode": frozenset({"bypassPermissions", "auto"})},
}


def check_args(value: object, where: str = "'harness_args'") -> tuple[str, ...]:
    """The arguments as a tuple, or ValueError saying what is wrong with them."""
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ValueError(f"{where} must be a list of strings")
    if len(value) > MAX_ARGS:
        raise ValueError(f"{where} has more than {MAX_ARGS} entries")
    try:
        size = sum(len(a.encode()) for a in value)
    except UnicodeEncodeError:
        raise ValueError(f"{where} must be valid Unicode text") from None
    if size > MAX_ARGS_BYTES:
        raise ValueError(f"{where} is longer than {MAX_ARGS_BYTES} bytes")
    if any("\x00" in a for a in value):
        raise ValueError(f"{where} may not contain a NUL byte (no process argument can)")
    return tuple(value)


def check_denied(harness: str, args: tuple[str, ...]) -> None:
    """ValueError naming the first argument `harness` refuses, in `--flag value` or
    `--flag=value` form."""
    flags = DENIED_FLAGS.get(harness, frozenset())
    values = DENIED_VALUES.get(harness, {})
    for i, arg in enumerate(args):
        name, eq, inline = arg.partition("=")
        if name in flags:
            raise ValueError(f"the {harness} harness does not take {name}")
        if name in values:
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            if value in values[name]:
                raise ValueError(f"the {harness} harness does not take {name} {value}")
