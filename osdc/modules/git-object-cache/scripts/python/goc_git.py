"""Running git: a clean environment, bounded time, and errors that carry git's own message."""

from __future__ import annotations

import functools
import os
import signal
import subprocess
from pathlib import Path

DEFAULT_TIMEOUT_S = 120
STDERR_TAIL = 2000


class GitError(RuntimeError):
    """git failed, or outlived its timeout (returncode None)."""

    def __init__(self, args: tuple[str, ...], returncode: int | None, stderr: str):
        self.returncode = returncode
        self.stderr = stderr
        how = "timed out" if returncode is None else f"exited {returncode}"
        super().__init__(f"git {' '.join(args[:3])} {how}: {stderr[-STDERR_TAIL:].strip()}")


def git_env(**extra: str) -> dict[str, str]:
    """The environment of every git process: no system or user config, no prompts, no credentials."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        **extra,
    }


def config_env(settings: dict[str, str]) -> dict[str, str]:
    """GIT_CONFIG_* variables that set these keys. uploadpack.packObjectsHook works only this way."""
    env = {"GIT_CONFIG_COUNT": str(len(settings))}
    for i, (key, value) in enumerate(settings.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def kill_group(proc: subprocess.Popen, grace_s: float = 2.0) -> None:
    """End a process started with start_new_session, and every child it left behind."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(grace_s)
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


def run_git(
    git_dir: Path | None,
    *args: str,
    stdin: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    config: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> bytes:
    """git's stdout. Raises GitError when it fails or outlives `timeout`."""
    command = ["git", *(["--git-dir", str(git_dir)] if git_dir else [])]
    for key, value in (config or {}).items():
        command += ["-c", f"{key}={value}"]
    proc = subprocess.Popen(
        [*command, *args],
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=git_env(**(env or {})),
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        _, err = proc.communicate()
        raise GitError(args, None, err.decode(errors="replace")) from None
    except BaseException:
        kill_group(proc)
        raise
    if proc.returncode:
        raise GitError(args, proc.returncode, err.decode(errors="replace"))
    return out


@functools.lru_cache(maxsize=1)
def git_version() -> str:
    return run_git(None, "version").decode().strip()


@functools.lru_cache(maxsize=1)
def exec_path() -> Path:
    return Path(run_git(None, "--exec-path").decode().strip())
