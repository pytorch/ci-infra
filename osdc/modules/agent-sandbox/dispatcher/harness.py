"""Arguments for the agent harness: the manifest's (`sandbox.harness_args`) and the
caller's (`harness_args` on /run).

The manifest's go first and the caller's after them, both as given. `check_args` checks
their shape, the caller's before the manifest is known; `check_denied` refuses the flags
the manifest's harness lists in DENIED_FLAGS, ones that are plainly wrong in the sandbox,
holds the flags in TRUSTED_PATH_FLAGS to paths under TRUSTED_ROOT, and for pi refuses an
argument that would attach a file; `check_overrides` refuses a caller's value for a flag the
manifest already sets, so the manifest's choice is never silently replaced.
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
            # Replaces Claude's default prompt with the caller's text, next to which a
            # manifest's --append-system-prompt would then sit. --system-prompt-file, from a
            # trusted path, stays for a manifest that needs its own.
            "--system-prompt",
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
# Per harness: flags that take one value, each set of spellings one flag. A caller may not
# pass one the manifest's args already set: the last value would win, so the caller's would
# silently replace the manifest's (Claude Code's --tools adds up instead, which would widen it). Flags that only add a restriction (pi's --exclude-tools,
# Claude Code's --disallowedTools) are not here: they add up, and a caller's only narrows.
SINGLE_VALUE_FLAGS = {
    "claude-code": (
        frozenset({"--tools"}),
        frozenset({"--append-system-prompt"}),
        frozenset({"--json-schema"}),
        frozenset({"--max-turns"}),
        frozenset({"--effort"}),
        frozenset({"--permission-mode"}),
    ),
    "pi": (
        frozenset({"--tools", "-t"}),
        frozenset({"--append-system-prompt"}),
        frozenset({"--result-schema"}),
        frozenset({"--thinking"}),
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


# Where a manifest's `trusted_checkout` puts the whole default branch, under TRUSTED_ROOT
# (agent/sandbox.py TRUSTED_CHECKOUT_DIR is the pod's copy). The flags that load a file as
# instructions, code or a schema may not read from it: it holds every file of the default
# branch, not the ones a manifest named.
CHECKOUT_DIR = "trusted"
TRUSTED_CHECKOUT = f"{TRUSTED_ROOT}/{CHECKOUT_DIR}"
CHECKOUT_PATH_FLAGS = {
    "claude-code": TRUSTED_PATH_FLAGS["claude-code"],
    "pi": TRUSTED_PATH_FLAGS["pi"] | {"--result-schema"},
}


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


def check_denied(harness: str, args: tuple[str, ...], checkout: bool = False) -> None:
    """ValueError naming the first argument `harness` refuses, in `--flag value` or
    `--flag=value` form. With `checkout` (the manifest's trusted_checkout), the flags in
    CHECKOUT_PATH_FLAGS may not name a path in TRUSTED_CHECKOUT."""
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
        if checkout and name in CHECKOUT_PATH_FLAGS.get(harness, ()):
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            if (os.path.normpath(value) + "/").startswith(TRUSTED_CHECKOUT + "/"):
                raise ValueError(f"{name} may not load from the trusted checkout, not {value!r}")
        if name in values:
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            if value in values[name]:
                raise ValueError(f"the {harness} harness does not take {name} {value}")


def check_overrides(harness: str, manifest_args: tuple[str, ...], caller_args: tuple[str, ...]) -> None:
    """ValueError when the caller's args set a flag in SINGLE_VALUE_FLAGS that the manifest's
    args already set, in any of its spellings, as `--flag value` or `--flag=value`."""
    manifest_flags = {arg.partition("=")[0] for arg in manifest_args}
    caller_flags = {arg.partition("=")[0] for arg in caller_args}
    for spellings in SINGLE_VALUE_FLAGS.get(harness, ()):
        if spellings & manifest_flags and spellings & caller_flags:
            name = max(spellings, key=len)
            raise ValueError(f"{name}: the manifest sets it, and a caller may not set it again")
