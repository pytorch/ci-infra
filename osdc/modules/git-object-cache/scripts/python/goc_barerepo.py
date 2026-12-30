"""One bare repository on disk: its skeleton, its packs, and whether its objects are complete."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING

from goc_git import GitError, run_git
from goc_refs import MAIN_REF
from goc_state import fsync_dir

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

# git finds a pack by its .idx: the .pack is there before it, and goes after it.
PACK_SUFFIXES = (".pack", ".idx")
REPO_CONFIG = """\
[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = true
[gc]
\tauto = 0
[maintenance]
\tauto = false
"""


class StorageError(RuntimeError):
    """Data that may not be published, or a repository that is not there to publish to."""


def pack_dir(git_dir: Path) -> Path:
    return git_dir / "objects" / "pack"


def alternates_file(git_dir: Path) -> Path:
    return git_dir / "objects" / "info" / "alternates"


def init_bare(git_dir: Path, head: str | None = None) -> None:
    pack_dir(git_dir).mkdir(parents=True)
    (git_dir / "objects" / "info").mkdir()
    (git_dir / "refs").mkdir()
    (git_dir / "config").write_text(REPO_CONFIG)
    (git_dir / "HEAD").write_text(f"ref: {head or MAIN_REF}\n")


def pack_names(git_dir: Path) -> set[str]:
    """The names of the packs that have both their files."""
    packs = pack_dir(git_dir)
    return {path.stem for path in packs.glob("pack-*.idx") if path.with_suffix(".pack").is_file()}


def pack_sizes(git_dir: Path, names: Iterable[str]) -> dict[str, int]:
    """The bytes each of these packs takes, its index included."""
    packs = pack_dir(git_dir)
    return {name: sum((packs / (name + suffix)).stat().st_size for suffix in PACK_SUFFIXES) for name in names}


def is_whole(git_dir: Path, name: str) -> bool:
    """Whether a pack is there and not cut short: it ends with its own checksum, which its .idx
    repeats before that of the index. Reads no more than that, so it misses damage further up."""
    try:
        pack, index = (_last_bytes(pack_dir(git_dir) / (name + suffix), 40) for suffix in PACK_SUFFIXES)
    except FileNotFoundError:
        return False
    return len(pack) == len(index) == 40 and pack[-20:] == index[:20]


def _last_bytes(path: Path, count: int) -> bytes:
    with path.open("rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - count))
        return f.read()


def link_packs(names: Iterable[str], source: Path, target: Path) -> None:
    for name in names:
        for suffix in PACK_SUFFIXES:
            # A pack's name is the hash of its content, so one already there is the same.
            with contextlib.suppress(FileExistsError):
                os.link(pack_dir(source) / (name + suffix), pack_dir(target) / (name + suffix))


def keep_packs(names: Iterable[str], git_dir: Path) -> None:
    """Delete everything in the pack directory but these packs."""
    kept = {name + suffix for name in names for suffix in PACK_SUFFIXES}
    # .idx sorts before .pack
    for path in sorted(pack_dir(git_dir).iterdir()):
        if path.name not in kept:
            path.unlink()


def sync_tree(root: Path) -> None:
    """Make every file and directory under `root` durable."""
    for directory, _, files in os.walk(root, topdown=False):
        for name in files:
            fd = os.open(os.path.join(directory, name), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fsync_dir(directory)


def inspect(git_dir: Path, oids: set[str]) -> dict[str, tuple[str, str]]:
    """The type of each object, and the oid it peels to. Raises StorageError when one is missing."""
    if not oids:
        return {}
    order = sorted(oids)
    asked = "".join(f"{oid}\n{oid}^{{}}\n" for oid in order)
    try:
        out = run_git(git_dir, "cat-file", "--batch-check=%(objecttype) %(objectname)", stdin=asked.encode())
    except GitError as exc:
        raise StorageError(f"cannot read the objects: {exc}") from exc
    answers = [line.split() for line in out.decode().splitlines()]
    found = {}
    for oid, (kind, itself), (_, target) in zip(order, answers[::2], answers[1::2], strict=True):
        if "missing" in (itself, target):
            raise StorageError(f"{oid}, or what it points to, is missing")
        found[oid] = (kind, target)
    return found


def verify(git_dir: Path, new: set[str], known: set[str], timeout: float) -> None:
    """Raise StorageError unless everything `new` reaches is there. What `known` reaches is taken
    for granted, which makes the cost that of the difference."""
    if not new:
        return
    # git before 2.42 takes no --not on stdin.
    revisions = [*sorted(new), *(f"^{oid}" for oid in sorted(known))]
    stdin = "".join(f"{line}\n" for line in revisions).encode()
    try:
        run_git(git_dir, "rev-list", "--objects", "--quiet", "--stdin", stdin=stdin, timeout=timeout)
    except GitError as exc:
        raise StorageError(f"incomplete history: {exc}") from exc
