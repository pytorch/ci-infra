#!/usr/bin/env python3
"""Names, limits and configuration of the Git object cache.

`service` renders the cluster's service.json for deploy.sh from roots.yaml and the
git_object_cache settings of clusters.yaml. The server and the certificate rotator read that
file, and the public config.json clients mount is derived from it.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

API_VERSION = 1
NAMESPACE = "git-object-cache"
PROFILE_PIN = "pin"
PROFILE_MAIN = "pin-main"
PROFILE_TAGS = "pin-main-tags"
PROFILES = (PROFILE_PIN, PROFILE_MAIN, PROFILE_TAGS)
GENERATION_HEADER = "X-OSDC-Git-Generation"
UPLOAD_PACK_TYPE = "application/x-git-upload-pack-request"

# Repo ids and generation handles.
HANDLE_RE = re.compile(r"[A-Za-z0-9_-]+")
# Next to one directory per repo id under packs/. The dot keeps it from being one of them.
PACK_STAGING = ".staging"
OID_RE = re.compile(r"[0-9a-f]{40}")
OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
ORIGIN_RE = re.compile(r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?")
PVC_SIZE_RE = re.compile(r"[1-9][0-9]*Gi")
MAX_STALE_MAIN_S = 43200
MAX_REPLICAS = 5
SETTINGS_KEYS = frozenset({"roots", "replicas", "pvc_size", "max_stale_main_seconds", "limits", "resources"})
CPU_RE = re.compile(r"([1-9][0-9]*)(m?)")
MEMORY_RE = re.compile(r"([1-9][0-9]*)([KMGT]i|[kMGT])")
MEMORY_UNITS = {"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


class ConfigError(ValueError):
    """A name, setting or configuration document the service does not accept."""


def normalize_name(raw: str) -> str:
    """The canonical `owner/repo` of a repository name: lower case, without a final `.git`."""
    owner, slash, repo = raw.partition("/")
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not slash or not OWNER_RE.fullmatch(owner) or not REPO_RE.fullmatch(repo) or repo in {".", ".."}:
        raise ConfigError(f"{raw!r} is not an owner/repo name")
    return f"{owner}/{repo}".lower()


def dependency_repo_id(name: str) -> str:
    """The repo id every replica gives a discovered dependency, from its canonical name alone."""
    slug = re.sub(r"[^a-z0-9]+", "-", name).strip("-")[:40]
    return f"dep-{slug}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"


@dataclass(frozen=True)
class Root:
    repo_id: str
    name: str
    aliases: tuple[str, ...] = ()
    complete_tags: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.repo_id, str) or not HANDLE_RE.fullmatch(self.repo_id):
            raise ConfigError(f"root repo_id {self.repo_id!r}: want letters, digits, _ and -")
        if self.repo_id.startswith("dep-"):
            raise ConfigError(f"root repo_id {self.repo_id!r}: dep- is kept for discovered dependencies")
        if not isinstance(self.complete_tags, bool):
            raise ConfigError(f"root {self.repo_id}: complete_tags must be true or false")

    @property
    def canonical(self) -> str:
        return normalize_name(self.name)

    @property
    def names(self) -> tuple[str, ...]:
        """Every canonical name that means this root."""
        return (self.canonical, *(normalize_name(alias) for alias in self.aliases))


@dataclass(frozen=True)
class Limits:
    """Operational bounds. A cluster overrides them in git_object_cache.limits."""

    max_concurrent_fills: int = 8
    max_background_fills: int = 4
    max_pending_fills: int = 64
    fill_timeout_s: int = 900
    max_fetch_bytes: int = 8 * 1024**3
    min_refresh_interval_s: int = 30
    fresh_window_s: int = 60
    complete_tags_ttl_s: int = 3600
    negative_ttl_not_found_s: int = 60
    negative_ttl_transient_s: int = 15
    max_backoff_s: int = 300
    retry_after_ms: int = 750
    withdrawal_hold_s: int = 300
    visibility_poll_interval_s: float = 1.0
    generation_ttl_s: int = 3600
    max_pins_per_root: int = 2000
    max_pins_per_dep: int = 128
    max_deps_per_root: int = 256
    max_recursion_depth: int = 6
    max_gitmodules_bytes: int = 1024**2
    dependency_retention_s: int = 14 * 86400
    dependency_check_interval_s: int = 900
    max_packs_per_repo: int = 32
    gc_interval_s: int = 60
    max_client_connections: int = 1024
    max_concurrent_git: int = 64
    git_transfer_timeout_s: int = 600
    max_upload_pack_request_bytes: int = 16 * 1024**2
    max_concurrent_pack_builds: int = 4
    pack_cache_max_ratio: float = 0.35
    min_free_ratio: float = 0.20
    min_free_bytes: int = 8 * 1024**3

    @classmethod
    def from_mapping(cls, raw: dict) -> Limits:
        fields = {f.name: f.type for f in dataclasses.fields(cls)}
        for key, value in raw.items():
            if key not in fields:
                raise ConfigError(f"unknown limit {key!r}")
            whole = fields[key] == "int"
            if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)) or value <= 0:
                raise ConfigError(f"limit {key}: want a positive {'integer' if whole else 'number'}, got {value!r}")
            if key.endswith("_ratio") and value >= 1:
                raise ConfigError(f"limit {key}: want a ratio under 1, got {value!r}")
        return cls(**raw)


@dataclass(frozen=True)
class ServiceConfig:
    roots: tuple[Root, ...]
    replicas: tuple[str, ...]
    max_stale_main_s: int = MAX_STALE_MAIN_S
    limits: Limits = field(default_factory=Limits)

    def __post_init__(self) -> None:
        stale = self.max_stale_main_s
        if isinstance(stale, bool) or not isinstance(stale, int) or not 0 <= stale <= MAX_STALE_MAIN_S:
            raise ConfigError(f"max_stale_main_seconds: want an integer from 0 to {MAX_STALE_MAIN_S}, got {stale!r}")
        if not self.replicas or len(set(self.replicas)) != len(self.replicas):
            raise ConfigError("replicas: want at least one origin, each listed once")
        for origin in self.replicas:
            if not isinstance(origin, str) or not ORIGIN_RE.fullmatch(origin):
                raise ConfigError(f"replica {origin!r}: want an https origin without a path")
        if not self.roots:
            raise ConfigError("roots: want at least one")
        ids = [root.repo_id for root in self.roots]
        names = [name for root in self.roots for name in root.names]
        for what, values in (("repo_id", ids), ("name or alias", names)):
            repeated = sorted({value for value in values if values.count(value) > 1})
            if repeated:
                raise ConfigError(f"roots: {what} listed twice: {', '.join(repeated)}")

    def root_by_id(self, repo_id: str) -> Root | None:
        return next((root for root in self.roots if root.repo_id == repo_id), None)

    def root_by_name(self, canonical: str) -> Root | None:
        return next((root for root in self.roots if canonical in root.names), None)

    def public_config(self) -> dict:
        """The Shared v1 config.json that client pods mount."""
        return {
            "version": API_VERSION,
            "replicas": list(self.replicas),
            "roots": [{"repoId": r.repo_id, "name": r.name, "aliases": list(r.aliases)} for r in self.roots],
            "maxStaleMainSeconds": self.max_stale_main_s,
        }

    def to_json(self) -> str:
        doc = self.public_config()
        for entry, root in zip(doc["roots"], self.roots, strict=True):
            entry["completeTags"] = root.complete_tags
        doc["limits"] = dataclasses.asdict(self.limits)
        return json.dumps(doc, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> ServiceConfig:
        try:
            doc = json.loads(text)
            if doc["version"] != API_VERSION:
                raise ConfigError(f"service config version {doc['version']!r}: want {API_VERSION}")
            return cls(
                roots=tuple(Root(r["repoId"], r["name"], tuple(r["aliases"]), r["completeTags"]) for r in doc["roots"]),
                replicas=tuple(doc["replicas"]),
                max_stale_main_s=doc["maxStaleMainSeconds"],
                limits=Limits.from_mapping(doc["limits"]),
            )
        except ConfigError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"malformed service config: {type(exc).__name__}: {exc}") from exc


def replica_name(index: int) -> str:
    """The Service name of the replica with this StatefulSet ordinal: git-a, git-b, ..."""
    return f"git-{chr(ord('a') + index)}"


def replica_origins(count: int) -> tuple[str, ...]:
    return tuple(f"https://{replica_name(i)}.{NAMESPACE}.svc" for i in range(count))


def cpu_millis(quantity: str) -> int:
    match = CPU_RE.fullmatch(quantity)
    if not match:
        raise ConfigError(f"cpu {quantity!r}: want whole CPUs or millicores, such as 2 or 500m")
    return int(match[1]) * (1 if match[2] else 1000)


def memory_bytes(quantity: str) -> int:
    match = MEMORY_RE.fullmatch(quantity)
    if not match:
        raise ConfigError(f"memory {quantity!r}: want a whole number with a unit, such as 4Gi or 512Mi")
    return int(match[1]) * MEMORY_UNITS[match[2]]


@dataclass(frozen=True)
class Resources:
    """What a server container requests and is limited to, as Kubernetes quantities."""

    cpu_request: str = "2"
    memory_request: str = "4Gi"
    cpu_limit: str = "8"
    memory_limit: str = "12Gi"

    def __post_init__(self) -> None:
        for what, amount, request, limit in (
            ("cpu", cpu_millis, self.cpu_request, self.cpu_limit),
            ("memory", memory_bytes, self.memory_request, self.memory_limit),
        ):
            if amount(request) > amount(limit):
                raise ConfigError(f"resources: the {what} request {request} is over the limit {limit}")

    @classmethod
    def from_layers(cls, *layers: object) -> Resources:
        """From mappings shaped like a container's `resources`. A later one wins, value by value."""
        found = {}
        for layer in layers:
            if not isinstance(layer, dict) or not all(isinstance(part, dict) for part in layer.values()):
                raise ConfigError(f"resources: want requests and limits, each a mapping, got {layer!r}")
            unknown = set(layer) - {"requests", "limits"}
            unknown |= {f"{kind}.{name}" for kind, part in layer.items() for name in set(part) - {"cpu", "memory"}}
            if unknown:
                raise ConfigError(f"resources: unknown keys {', '.join(sorted(unknown))}")
            for kind, part in layer.items():
                found |= {f"{name}_{kind.removesuffix('s')}": str(quantity) for name, quantity in part.items()}
        return cls(**found)


RESOURCE_OUTPUTS = {f.name.replace("_", "-"): f.name for f in dataclasses.fields(Resources)}


@dataclass(frozen=True)
class DeploySettings:
    """One cluster's git_object_cache settings: the service's own, and what only deploy.sh needs."""

    service: ServiceConfig
    replicas: int
    pvc_size: str
    resources: Resources


def _roots_from(raw: object) -> tuple[Root, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"roots: want a list, got {raw!r}")
    roots = []
    for item in raw:
        if not isinstance(item, dict) or not {"repo_id", "name"} <= set(item):
            raise ConfigError(f"root {item!r}: want a mapping with repo_id and name")
        unknown = set(item) - {"repo_id", "name", "aliases", "complete_tags"}
        if unknown:
            raise ConfigError(f"root {item['repo_id']}: unknown keys {', '.join(sorted(unknown))}")
        aliases = item.get("aliases") or []
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in [item["name"], *aliases]):
            raise ConfigError(f"root {item['repo_id']}: name must be a string and aliases a list of strings")
        roots.append(Root(item["repo_id"], item["name"], tuple(aliases), item.get("complete_tags", False)))
    return tuple(roots)


def cluster_settings(clusters: dict, cluster: str, default_roots: dict) -> DeploySettings:
    """The cluster's git_object_cache settings over the defaults, checked."""
    if cluster not in (clusters.get("clusters") or {}):
        raise ConfigError(f"unknown cluster {cluster!r}")
    merged = dict((clusters.get("defaults") or {}).get("git_object_cache") or {})
    own = (clusters["clusters"][cluster] or {}).get("git_object_cache") or {}
    limits = {**(merged.get("limits") or {}), **(own.get("limits") or {})}
    resources = Resources.from_layers(merged.get("resources") or {}, own.get("resources") or {})
    merged.update(own)
    unknown = set(merged) - SETTINGS_KEYS
    if unknown:
        raise ConfigError(f"git_object_cache: unknown keys {', '.join(sorted(unknown))}")
    replicas = merged.get("replicas", 2)
    if isinstance(replicas, bool) or not isinstance(replicas, int) or not 1 <= replicas <= MAX_REPLICAS:
        raise ConfigError(f"git_object_cache.replicas: want an integer from 1 to {MAX_REPLICAS}, got {replicas!r}")
    pvc_size = merged.get("pvc_size", "50Gi")
    if not isinstance(pvc_size, str) or not PVC_SIZE_RE.fullmatch(pvc_size):
        raise ConfigError(f"git_object_cache.pvc_size: want a size such as 50Gi, got {pvc_size!r}")
    service = ServiceConfig(
        roots=_roots_from(merged["roots"] if "roots" in merged else default_roots.get("roots")),
        replicas=replica_origins(replicas),
        max_stale_main_s=merged.get("max_stale_main_seconds", MAX_STALE_MAIN_S),
        limits=Limits.from_mapping(limits),
    )
    return DeploySettings(service, replicas, pvc_size, resources)


def main(argv: list[str]) -> int:
    # Only the deploy machine renders the config; the service image has no PyYAML.
    import yaml

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=("service", "replicas", "pvc-size", *RESOURCE_OUTPUTS))
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--clusters-yaml", type=Path, required=True)
    parser.add_argument("--roots", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        settings = cluster_settings(
            yaml.safe_load(args.clusters_yaml.read_text()), args.cluster, yaml.safe_load(args.roots.read_text()) or {}
        )
    except (ConfigError, OSError, yaml.YAMLError) as exc:
        print(f"goc_config.py: {exc}", file=sys.stderr)
        return 1
    outputs = {"service": settings.service.to_json(), "replicas": settings.replicas, "pvc-size": settings.pvc_size}
    outputs |= {what: getattr(settings.resources, name) for what, name in RESOURCE_OUTPUTS.items()}
    print(str(outputs[args.what]).rstrip("\n"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
