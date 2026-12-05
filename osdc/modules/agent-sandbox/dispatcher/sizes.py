"""The sandbox sizes this cluster runs: the sandbox-sizes ConfigMap that
scripts/generate_sizes.py writes from defs/, one entry per size with the warm pool its
claims draw from.

Read once at startup, beside the capability manifests (http_api.manifests()): a missing or
malformed file, or a manifest naming a size that is not here, stops the dispatcher instead
of failing every task of that size with a missing pool.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

SIZES_FILE = Path(os.environ.get("SIZES_FILE", "/etc/agent-sandbox/sizes/sizes.json"))


class SizesError(ValueError):
    """The sizes file is missing or malformed."""


@dataclass(frozen=True)
class Size:
    name: str
    # The SandboxWarmPool (and SandboxTemplate) a claim for this size names.
    pool: str
    vcpu: int
    memory: str
    gpu: int


def load(path: Path | None = None) -> dict[str, Size]:
    """Every size in `path` (default SIZES_FILE), keyed by name. Raises SizesError."""
    path = path or SIZES_FILE
    try:
        document = json.loads(path.read_text())
    except OSError as exc:
        raise SizesError(f"cannot read {path}: {exc}") from None
    except ValueError as exc:
        raise SizesError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(document, dict):
        raise SizesError(f"{path}: expected a mapping of size name to size")
    if not document:
        raise SizesError(f"{path}: no sandbox sizes")
    loaded = {}
    for name, entry in document.items():
        try:
            size = Size(name=name, pool=entry["pool"], vcpu=entry["vcpu"], memory=entry["memory"], gpu=entry["gpu"])
        except (KeyError, TypeError) as exc:
            raise SizesError(f"{path}: size {name!r} is malformed: {exc!r}") from None
        if size.pool != f"sandbox-{name}":
            raise SizesError(f"{path}: size {name!r} must draw from pool sandbox-{name}, not {size.pool!r}")
        loaded[name] = size
    return loaded
