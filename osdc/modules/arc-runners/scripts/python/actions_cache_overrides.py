"""Optional per-runner-def settings of the actions-cache init container (``runner.actions_cache``)."""

import re
from dataclasses import dataclass, fields

DEFAULT_FETCHER_URL = "http://actions-cache-fetcher.actions-cache.svc.cluster.local:8080/v1/state"
DEFAULT_CACHE_DIR = "/mnt/actions-cache"

_FETCHER_URL_RE = re.compile(r"http://[A-Za-z0-9.-]+:[0-9]{1,5}/[A-Za-z0-9./_-]*")
# The init container mounts this hostPath read-write as root, so a def can only name an actions-cache directory.
_CACHE_DIR_RE = re.compile(re.escape(DEFAULT_CACHE_DIR) + r"(-[a-z0-9]+)*")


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
