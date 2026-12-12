"""Arguments for the agent harness: the manifest's (`sandbox.harness_args`) and the
caller's (`harness_args` on /run).

The manifest's go first and the caller's after them, both as given. `check_args` checks
their shape, the caller's before the manifest is known; `check_denied` refuses the flags
the manifest's harness lists in DENIED_FLAGS, ones that are plainly wrong in the sandbox,
holds the flags in TRUSTED_PATH_FLAGS to paths under TRUSTED_ROOT, and for pi refuses an
argument that would attach a file.
The list guards against mistakes. What a task may not do, such as run shell commands, a
manifest denies itself in its own arguments. Why each flag is listed:
docs/harness-denied-flags.md. A new harness that takes arguments gets its own entry.
"""

import os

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
            # The harness sets it with its own --mcp-config for a manifest granting MCP services.
            "--strict-mcp-config",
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
    "pi": frozenset(
        {
            "--provider",
            "--model",
            "--models",
            "--api-key",
            "--mode",
            "--print",
            "-p",
            "--continue",
            "-c",
            "--resume",
            "-r",
            "--session",
            "--session-id",
            "--fork",
            "--session-dir",
            "--agent-dir",
            "--approve",
            "-a",
            "--prompt-template",
            "--theme",
            "--export",
            "--list-models",
            "--system-prompt",
        }
    ),
}
# Per harness: flags refused only with these values.
DENIED_VALUES = {
    "claude-code": {"--permission-mode": frozenset({"bypassPermissions", "auto"})},
}


# Per harness: flags that load a file, accepted only with a path under TRUSTED_ROOT, where
# the manifest's trusted files (from the default branch) land, never the checkout or the
# input files.
TRUSTED_ROOT = "/home/sandbox"
TRUSTED_PATH_FLAGS = {
    # Claude Code keeps text and files apart: --system-prompt and --append-system-prompt
    # are text, and these two read the file they name.
    "claude-code": frozenset({"--system-prompt-file", "--append-system-prompt-file"}),
    "pi": frozenset({"-e", "--extension", "--skill"}),
}
# Harnesses that read an argument starting with @ as a file to attach to the prompt, and
# everything after a bare `--` as the prompt (the harness's own flags included).
ATTACHING_HARNESSES = frozenset({"pi"})


def _trusted_path(path: str) -> bool:
    return path.startswith(TRUSTED_ROOT + "/") and os.path.normpath(path) == path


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
    path_flags = TRUSTED_PATH_FLAGS.get(harness, frozenset())
    for i, arg in enumerate(args):
        if harness in ATTACHING_HARNESSES and arg.startswith("@"):
            raise ValueError(f"the {harness} harness does not take {arg!r}: it would attach a file")
        if harness in ATTACHING_HARNESSES and arg == "--":
            raise ValueError(f"the {harness} harness does not take '--': it would read the rest as the prompt")
        name, eq, inline = arg.partition("=")
        if name in flags:
            raise ValueError(f"the {harness} harness does not take {name}")
        if name in path_flags:
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            if not _trusted_path(value):
                raise ValueError(f"{name} takes only a path under {TRUSTED_ROOT}, not {value!r}")
        if name in values:
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            if value in values[name]:
                raise ValueError(f"the {harness} harness does not take {name} {value}")
