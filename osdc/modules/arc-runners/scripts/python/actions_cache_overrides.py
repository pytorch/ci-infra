"""Settings of the actions-cache init container: per cluster (``actions_cache``) and per def (``runner.actions_cache``)."""

import re
import sys
from dataclasses import dataclass, fields
from pathlib import Path

_actions_cache_python = str(Path(__file__).resolve().parents[3] / "actions-cache" / "scripts" / "python")
if _actions_cache_python not in sys.path:
    sys.path.insert(0, _actions_cache_python)

from fetcher_specs import default_repos, join_entries, parse_entries  # noqa: E402

DEFAULT_ACTIONS_CACHE_REPOS = default_repos()
DEFAULT_ACTIONS_CACHE_WAIT_TIMEOUT = 110
# The init container's hard kill comes this many seconds after sync.py's own
# deadline, so sync.py normally exits by itself and the kill only bounds a hang.
ACTIONS_CACHE_KILL_GRACE_SECONDS = 10

DEFAULT_FETCHER_URL = "http://actions-cache-fetcher.actions-cache.svc.cluster.local:8080/v1/state"
DEFAULT_CACHE_DIR = "/mnt/actions-cache"

_FETCHER_URL_RE = re.compile(r"http://[A-Za-z0-9.-]+:[0-9]{1,5}/[A-Za-z0-9./_-]*")
# The init container mounts this hostPath read-write as root, so a def can only name an actions-cache directory.
_CACHE_DIR_RE = re.compile(re.escape(DEFAULT_CACHE_DIR) + r"(-[a-z0-9]+)*")


def _cluster_setting(cluster_cfg: dict, defaults: dict, key: str) -> object:
    for block in (cluster_cfg.get("actions_cache"), defaults.get("actions_cache")):
        if isinstance(block, dict) and block.get(key) is not None:
            return block[key]
    return None


def actions_cache_settings(cluster_cfg: dict, defaults: dict) -> tuple[str, int]:
    """Return (comma-separated repos, wait_timeout_seconds) for the actions-cache init container.

    Raises ValueError when repos holds a malformed or repeated entry (fetcher_specs.py has
    the forms; a bare ``owner/repo`` means its main) or the wait timeout is not a positive integer.
    """
    repos = _cluster_setting(cluster_cfg, defaults, "repos") or DEFAULT_ACTIONS_CACHE_REPOS
    try:
        parse_entries(repos, bare_branch="main")
    except ValueError as exc:
        raise ValueError(f"actions_cache.repos: {exc}") from exc
    wait = _cluster_setting(cluster_cfg, defaults, "wait_timeout_seconds")
    if wait is None:
        wait = DEFAULT_ACTIONS_CACHE_WAIT_TIMEOUT
    if isinstance(wait, bool) or not isinstance(wait, int) or wait < 1:
        raise ValueError(f"actions_cache.wait_timeout_seconds must be a positive integer, got {wait!r}")
    return join_entries(repos), wait


@dataclass(frozen=True)
class ActionsCacheOverrides:
    """fetcher_url and cache_dir replace the template's; colocate puts all the def's runner pods on one node."""

    fetcher_url: str = DEFAULT_FETCHER_URL
    cache_dir: str = DEFAULT_CACHE_DIR
    colocate: bool = False


def parse_overrides(raw: object, def_file: object) -> ActionsCacheOverrides:
    """Validate a def's ``actions_cache`` map; None means no overrides. Raises ValueError naming *def_file*."""
    if raw is None:
        return ActionsCacheOverrides()
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid definition file {def_file}: actions_cache must be a mapping, got {raw!r}")
    unknown = sorted(map(str, raw.keys() - {f.name for f in fields(ActionsCacheOverrides)}))
    if unknown:
        raise ValueError(f"Invalid definition file {def_file}: unknown actions_cache keys {unknown}")
    overrides = ActionsCacheOverrides(**raw)
    for name, pattern in (("fetcher_url", _FETCHER_URL_RE), ("cache_dir", _CACHE_DIR_RE)):
        value = getattr(overrides, name)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError(
                f"Invalid definition file {def_file}: actions_cache.{name} must match {pattern.pattern}, got {value!r}"
            )
    if not isinstance(overrides.colocate, bool):
        raise ValueError(
            f"Invalid definition file {def_file}: actions_cache.colocate must be true or false, "
            f"got {overrides.colocate!r}"
        )
    return overrides
