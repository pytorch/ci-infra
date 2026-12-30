"""The submodules of a commit, read from its tree and .gitmodules as data, and the walk over them.

What a repository's tree says is untrusted: nothing here is checked out, included or fetched, and
only https://github.com/<owner>/<repo> URLs are ever followed.
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from goc_config import ConfigError, normalize_name
from goc_git import GitError, run_git

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from goc_config import Limits

log = logging.getLogger("git-object-cache")

GITMODULES = ".gitmodules"
GITHUB_URL = "https://github.com/"
FILE_MODES = frozenset({"100644", "100755"})
GITLINK_MODE = "160000"
SKIPS_NAMED = 5


@dataclass(frozen=True)
class Submodule:
    """`name` is canonical, `display` is owner/repo as .gitmodules spells it, without `.git`."""

    path: str
    name: str
    display: str
    oid: str


def _records(output: bytes) -> list[str]:
    """Paths need not be UTF-8: a byte that is not comes as a surrogate escape, so that no two paths look alike."""
    return output.decode(errors="surrogateescape").split("\0")[:-1]


def _tree_entries(git_dir: Path, commit: str, flag: str, *paths: str) -> list[tuple[list[str], str]]:
    output = run_git(git_dir, "ls-tree", "-z", flag, commit, *paths)
    entries = (record.partition("\t") for record in _records(output))
    return [(fields.split(), path) for fields, _, path in entries]


def _urls(git_dir: Path, commit: str, limits: Limits) -> dict[str, str | None]:
    """The URL that .gitmodules gives each path, None for one it is ambiguous about. Raises ValueError
    when the file cannot be used."""
    entries = _tree_entries(git_dir, commit, "-l", GITMODULES)
    if not entries:
        return {}
    (mode, _, _, size), _ = entries[0]
    if mode not in FILE_MODES:
        raise ValueError(f"mode {mode}")
    if int(size) > limits.max_gitmodules_bytes:
        raise ValueError(f"{size} bytes")
    config = run_git(git_dir, "config", "--blob", f"{commit}:{GITMODULES}", "--no-includes", "--null", "--list")
    modules: dict[str, dict[str, set[str]]] = {}
    for record in _records(config):
        key, _, value = record.partition("\n")
        section, _, variable = key.rpartition(".")
        if section.startswith("submodule."):
            modules.setdefault(section, {}).setdefault(variable, set()).add(value)
    found: dict[str, str | None] = {}
    for module in modules.values():
        if not {"path", "url"} <= module.keys():
            continue
        paths, urls = module["path"], module["url"]
        url = next(iter(urls)) if len(paths) == len(urls) == 1 else None
        for path in paths:
            if found.setdefault(path, url) != url:
                found[path] = None
    return found


def _github_repo(url: str, parent: str) -> str:
    """owner/repo as `url` spells it, seen from the submodule's `parent`. Raises ConfigError on any other URL."""
    if url.startswith(("./", "../")):
        base = parent.split("/")
        while url.startswith(("./", "../")):
            step, _, url = url.partition("/")
            if step == "..":
                if not base:
                    raise ConfigError("a relative URL that leaves github.com")
                base.pop()
        path = "/".join([*base, url])
    elif url[: len(GITHUB_URL)].lower() == GITHUB_URL:
        path = url[len(GITHUB_URL) :]
    else:
        raise ConfigError("not an https://github.com URL")
    path = path.removesuffix("/")
    normalize_name(path)
    return path[:-4] if path.lower().endswith(".git") else path


def submodules(git_dir: Path, commit: str, parent: str, limits: Limits) -> list[Submodule]:
    """The submodules of `commit`, a commit of the repository `parent`. Unusable ones are logged and left out."""
    links = [(path, fields[2]) for fields, path in _tree_entries(git_dir, commit, "-r") if fields[0] == GITLINK_MODE]
    if not links:
        return []
    try:
        urls = _urls(git_dir, commit, limits)
    except (GitError, ValueError) as exc:
        log.warning("%s@%s: unusable %s: %s", parent, commit, GITMODULES, exc)
        return []
    found, skipped = [], []
    for path, oid in links:
        url = urls.get(path)
        if url is None:
            skipped.append(f"{path!r} ({'ambiguous' if path in urls else 'no'} URL)")
            continue
        try:
            display = _github_repo(url, parent)
        except ConfigError:
            # The URL stays out of the log: it can hold credentials.
            skipped.append(f"{path!r} (unsupported URL)")
        else:
            found.append(Submodule(path, normalize_name(display), display, oid))
    if skipped:
        named = ", ".join(skipped[:SKIPS_NAMED])
        log.warning("%s@%s: skipped %d of %d submodules: %s", parent, commit, len(skipped), len(links), named)
    return found


def walk(
    root_name: str,
    commit: str,
    git_dir: Path,
    ensure: Callable[[Submodule], Path | None],
    limits: Limits,
) -> list[Submodule]:
    """Every submodule that `commit` of `root_name` reaches, breadth first, each repository and oid once.

    `ensure` makes a submodule's commit local and returns a git dir that holds it. One it returns
    None for is unavailable: it is left out, and so is what only it reaches.
    """
    seen = {(root_name, commit)}
    pins: Counter[str] = Counter()
    admitted = []
    refused = 0
    queue = deque([(root_name, commit, git_dir, 1)])
    while queue:
        parent, oid, parent_dir, depth = queue.popleft()
        for sub in submodules(parent_dir, oid, parent, limits):
            if (sub.name, sub.oid) in seen:
                continue
            seen.add((sub.name, sub.oid))
            new_repo = sub.name not in pins
            if pins[sub.name] >= limits.max_pins_per_dep or (new_repo and len(pins) >= limits.max_deps_per_root):
                refused += 1
                continue
            pins[sub.name] += 1
            local = ensure(sub)
            if local is None:
                continue
            admitted.append(sub)
            if depth < limits.max_recursion_depth:
                queue.append((sub.display, sub.oid, local, depth + 1))
    if refused:
        log.warning("%s@%s: %d submodules past the limits left out", root_name, commit, refused)
    return admitted
