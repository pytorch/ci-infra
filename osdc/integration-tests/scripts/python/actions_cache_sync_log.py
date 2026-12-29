"""Verdicts on what modules/actions-cache/scripts/python/sync.py logged in one or more runs."""

import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "modules" / "actions-cache" / "scripts" / "python"))

from fetcher_specs import (
    RELEASES,
    SHA_RE,
    EntrySpec,
    branch_id,
    newest_releases,
    parse_entries,
    parse_entry,
)

UNREACHABLE_OUTCOME = "error: fetcher unreachable"
DOWNLOADED = "downloaded"
WARM = "warm"

_OUTCOME_RE = re.compile(r"repo=(\S+) sha=(\S+) outcome=(.+) seconds=\d+\.\d+$", re.MULTILINE)


@dataclass(frozen=True)
class SyncOutcome:
    """One logged entry: a configured one, or a release branch that a release glob resolved to."""

    entry: str
    sha: str
    outcome: str

    @property
    def archive(self) -> str | None:
        """The path of the entry's link in the view directory; None when sync.py knew no commit."""
        if not SHA_RE.fullmatch(self.sha):
            return None
        return f"{parse_entry(self.entry).repo_key}/{self.sha}.tar.gz"


def configured_entries(repos: str) -> tuple[EntrySpec, ...]:
    """The entries of an actions_cache.repos value, as sync.py reads it."""
    return parse_entries(repos, bare_branch="main")


def parse_sync_log(text: str) -> list[SyncOutcome]:
    return [SyncOutcome(*match) for match in _OUTCOME_RE.findall(text)]


def evaluate_unreachable(log_text: str, entries: Iterable[EntrySpec]) -> tuple[bool, str]:
    """Pass when sync.py gave up on every entry because the fetcher did not answer."""
    outcomes = {o.entry: o.outcome for o in parse_sync_log(log_text)}
    wrong = [
        f"{entry.id}: {outcomes.get(entry.id, 'no outcome logged')}"
        for entry in entries
        if outcomes.get(entry.id) != UNREACHABLE_OUTCOME
    ]
    if wrong:
        return False, f"expected '{UNREACHABLE_OUTCOME}', got {'; '.join(wrong)}"
    return True, "sync.py reported the fetcher unreachable for every entry"


def _logged_ids(entry: EntrySpec, logged: Iterable[str]) -> list[str]:
    """The ids *entry* must be logged under: its own, or those of the release branches its glob selects.

    The log does not say which entry asked for a branch, so a release branch that is also listed
    by itself counts for the glob when it is among the newest.
    """
    if entry.kind != RELEASES or entry.id in logged:
        return [entry.id]
    prefix = branch_id(entry.repo, "")
    branches = [name.removeprefix(prefix) for name in logged if name.startswith(prefix)]
    return [branch_id(entry.repo, b) for b in newest_releases(branches, entry.limit)] or [entry.id]


def evaluate_single_download(logs: Mapping[str, str], entries: Iterable[EntrySpec]) -> tuple[bool, str]:
    """Pass when the syncs in *logs* (name -> log), sharing one cold cache, downloaded each archive once.

    Every sync must have linked every entry. Downloads and reuse are counted per (repo, sha),
    because two branches can share a commit, and a merge or a release cut that lands between two
    syncs makes the later ones fetch another archive.
    """
    entries = tuple(entries)
    problems = []
    downloads: Counter[tuple[str, str]] = Counter()
    reused: set[tuple[str, str]] = set()
    archives: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for name, text in logs.items():
        logged = {o.entry: o for o in parse_sync_log(text)}
        unexpected = set(logged)
        outcomes: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
        for entry in entries:
            for entry_id in _logged_ids(entry, logged):
                unexpected.discard(entry_id)
                found = logged.get(entry_id)
                if found is None or found.outcome not in (DOWNLOADED, WARM):
                    problems.append(f"{name}: {entry_id} {found.outcome if found else 'no outcome logged'}")
                    continue
                archives[entry.id].add((entry.repo, found.sha))
                outcomes[entry.repo, found.sha].add(found.outcome)
        problems.extend(f"{name}: logged {entry_id}, which no entry selects" for entry_id in sorted(unexpected))
        for archive, seen in outcomes.items():
            if DOWNLOADED in seen:
                downloads[archive] += 1
            else:
                reused.add(archive)
    if problems:
        return False, "; ".join(problems)

    for repo, sha in sorted(set().union(*archives.values())):
        count = downloads[repo, sha]
        if count == 0:
            problems.append(f"no sync downloaded {repo}@{sha}: the cache was not cold")
        elif count > 1:
            problems.append(f"{count} syncs downloaded {repo}@{sha}, expected 1")
    problems.extend(
        f"no sync found {entry.id} in the shared cache" for entry in entries if not archives[entry.id] & reused
    )
    if problems:
        return False, "; ".join(problems)
    return True, f"{len(logs)} syncs shared one download per archive ({len(downloads)} archive(s))"
