#!/usr/bin/env python3
"""Print the content tag of the actions-cache fetcher image.

The tag is the first 12 hex digits of a SHA-256 over every file that goes into the
image (docker/Dockerfile and scripts/python/fetcher*.py, never test files), each fed
as its relative path and its bytes, in Python sort order of the relative paths. The
same sources always give the same tag on any machine, so deploy.sh builds only when
the image content changed.

Usage: image_tag.py <module_dir>
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

TAG_LENGTH = 12
DOCKERFILE = "docker/Dockerfile"
SOURCE_DIR = "scripts/python"
SOURCE_GLOB = "fetcher*.py"


class ImageTagError(Exception):
    """The module directory does not hold the image's sources."""


def image_files(module_dir: Path) -> list[str]:
    """Relative paths of the image's input files, sorted."""
    if not (module_dir / DOCKERFILE).is_file():
        raise ImageTagError(f"missing {module_dir / DOCKERFILE}")
    sources = [
        f"{SOURCE_DIR}/{p.name}"
        for p in (module_dir / SOURCE_DIR).glob(SOURCE_GLOB)
        if p.is_file() and not p.name.startswith("test_")
    ]
    if not sources:
        raise ImageTagError(f"no {SOURCE_GLOB} under {module_dir / SOURCE_DIR}")
    return sorted([DOCKERFILE, *sources])


def image_tag(module_dir: Path) -> str:
    """Deterministic content tag of the image built from module_dir."""
    digest = hashlib.sha256()
    for rel in image_files(module_dir):
        data = (module_dir / rel).read_bytes()
        # Length-prefixed fields, so no two different file sets hash the same stream.
        name = rel.encode()
        digest.update(f"{len(name)}:".encode() + name)
        digest.update(f"{len(data)}:".encode() + data)
    return digest.hexdigest()[:TAG_LENGTH]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: image_tag.py <module_dir>", file=sys.stderr)
        return 2
    try:
        print(image_tag(Path(argv[1])))
    except (ImageTagError, OSError) as exc:
        print(f"image_tag.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
