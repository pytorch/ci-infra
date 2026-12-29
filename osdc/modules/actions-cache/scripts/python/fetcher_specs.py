#!/usr/bin/env python3
"""The grammar of ``actions_cache.repos``: which commits of which repos the actions-cache holds.

An entry is one of:
  owner/repo:branch          the tip of one branch
  owner/repo:release/*[:N]   the tips of the newest N release/X.Y[.Z] branches (N defaults to 1)
  owner/repo@<40-hex sha>    one commit, never polled

Imported by the fetcher image, by sync.py in the runner pods' init container and by the deploy
and test tooling, so it uses the standard library alone.

Usage: fetcher_specs.py --default-repos <repos.yaml>
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

# Not parents[2]: the fetcher image has this file in /app, too shallow for that index.
DEFAULT_REPOS_FILE = Path(__file__).resolve().parent.parent.parent / "repos.yaml"

BRANCH = "branch"
RELEASES = "release_glob"
PIN = "pin"

RELEASE_GLOB = "release/*"
RELEASE_RE = re.compile(r"release/([0-9]{1,9})\.([0-9]{1,9})(?:\.([0-9]{1,9}))?")
SHA_RE = re.compile(r"[0-9a-f]{40}")
_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*")
_LIMIT_RE = re.compile(r"[1-9][0-9]{0,8}")
_WANT = "want owner/repo:branch, owner/repo:release/*[:N] or owner/repo@<40-hex sha>"


@dataclass(frozen=True)
class EntrySpec:
    """One entry. `branch` is set for BRANCH, `sha` for PIN and `limit` for RELEASES."""

    repo: str
    kind: str
    branch: str = ""
    sha: str = ""
    limit: int = 0

    @property
    def repo_key(self) -> str:
        return repo_key(self.repo)

    @property
    def id(self) -> str:
        if self.kind == PIN:
            return pin_id(self.repo, self.sha)
        if self.kind == RELEASES:
            return f"{self.repo}:{RELEASE_GLOB}" + (f":{self.limit}" if self.limit != 1 else "")
        return branch_id(self.repo, self.branch)

    @property
    def waited(self) -> bool:
        """Whether a starting runner pod waits for this entry's archive."""
        return self.kind == BRANCH


@dataclass(frozen=True)
class RepoSpec:
    """Every entry of one repo. `release_limit` is 0 without a release glob."""

    owner: str
    name: str
    branches: tuple[str, ...] = ()
    release_limit: int = 0
    pins: tuple[str, ...] = ()

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return repo_key(self.full)

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full}.git"

    @property
    def polled(self) -> bool:
        return bool(self.branches or self.release_limit)

    def top_dir(self, sha: str) -> str:
        return f"{self.owner}-{self.name}-{sha}"


def repo_key(repo: str) -> str:
    """The runner's directory name for a repo in its archive cache."""
    return repo.replace("/", "_")


def branch_id(repo: str, branch: str) -> str:
    return f"{repo}:{branch}"


def pin_id(repo: str, sha: str) -> str:
    return f"{repo}@{sha}"


def _valid_repo(repo: str) -> bool:
    owner, slash, name = repo.partition("/")
    return bool(
        slash
        and _OWNER_RE.fullmatch(owner)
        and _NAME_RE.fullmatch(name)
        and name not in {".", ".."}
        and not name.endswith(".git")
    )


def _valid_branch(branch: str) -> bool:
    return bool(
        len(branch) <= 200
        and _BRANCH_RE.fullmatch(branch)
        and ".." not in branch
        and not branch.endswith((".", ".lock"))
    )


def parse_entry(text: str, bare_branch: str | None = None) -> EntrySpec:
    """One entry. A bare owner/repo means its `bare_branch`, and is malformed when that is None."""
    text = text.strip()
    repo, at, sha = text.partition("@")
    if at:
        if _valid_repo(repo) and SHA_RE.fullmatch(sha):
            return EntrySpec(repo, PIN, sha=sha)
        raise ValueError(f"bad repo entry {text!r}: {_WANT}")
    repo, colon, branch = text.partition(":")
    if not colon and bare_branch is not None:
        branch = bare_branch
    if _valid_repo(repo):
        glob, limited, limit = branch.partition(":")
        if glob == RELEASE_GLOB and (not limited or _LIMIT_RE.fullmatch(limit)):
            return EntrySpec(repo, RELEASES, limit=int(limit) if limited else 1)
        if _valid_branch(branch):
            return EntrySpec(repo, BRANCH, branch=branch)
    raise ValueError(f"bad repo entry {text!r}: {_WANT}")


def join_entries(value: object) -> str:
    """The comma-separated form of an ``actions_cache.repos`` value, which may also be a YAML list."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ",".join(value)
    if isinstance(value, str):
        return value
    raise ValueError(f"repos must be a string or a list of strings, got {value!r}")


def parse_entries(value: object, bare_branch: str | None = None) -> tuple[EntrySpec, ...]:
    """Every entry of a string or list. Raises ValueError on a malformed or repeated one."""
    entries = tuple(parse_entry(item, bare_branch) for item in join_entries(value).split(","))
    spelling: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        # GitHub ignores case in repo names, but the cache's directories and S3 keys do not.
        if spelling.setdefault(entry.repo.lower(), entry.repo) != entry.repo:
            raise ValueError(f"repo {entry.repo} is also spelled {spelling[entry.repo.lower()]}")
        what = RELEASE_GLOB if entry.kind == RELEASES else entry.branch or entry.sha
        if (entry.repo, what) in seen:
            raise ValueError(f"repo entry {entry.id} is listed twice")
        seen.add((entry.repo, what))
    return entries


def group_by_repo(entries: Iterable[EntrySpec]) -> tuple[RepoSpec, ...]:
    """One RepoSpec per repo, in the order the repos first appear."""
    by_repo: dict[str, list[EntrySpec]] = {}
    for entry in entries:
        by_repo.setdefault(entry.repo, []).append(entry)
    return tuple(
        RepoSpec(
            *repo.split("/"),
            branches=tuple(e.branch for e in group if e.kind == BRANCH),
            release_limit=max(e.limit for e in group),
            pins=tuple(e.sha for e in group if e.kind == PIN),
        )
        for repo, group in by_repo.items()
    )


def newest_releases(branches: Iterable[str], limit: int) -> list[str]:
    """The `limit` newest release/X.Y[.Z] names in `branches`, newest first; other names are ignored."""
    versions = {b: tuple(int(n or 0) for n in m.groups()) for b in branches if (m := RELEASE_RE.fullmatch(b))}
    return sorted(versions, key=lambda b: (versions[b], b), reverse=True)[:limit]


def default_repos(path: Path = DEFAULT_REPOS_FILE) -> str:
    """The entries of repos.yaml, comma-separated. The file is a flat YAML list of plain strings."""
    entries = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        text = line.partition("#")[0].strip()
        if not text or text == "---":
            continue
        if not text.startswith("- "):
            raise ValueError(f"{path}:{number}: want '- <entry>', got {line!r}")
        entries.append(text[2:].strip())
    value = ",".join(entries)
    parse_entries(value)
    return value


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] != "--default-repos":
        print("usage: fetcher_specs.py --default-repos <repos.yaml>", file=sys.stderr)
        return 2
    try:
        print(default_repos(Path(argv[2])))
    except (OSError, ValueError) as exc:
        print(f"fetcher_specs.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
