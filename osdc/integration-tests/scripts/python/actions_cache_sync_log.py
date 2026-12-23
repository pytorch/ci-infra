"""Verdicts on what modules/actions-cache/scripts/python/sync.py logged in one or more runs."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

UNREACHABLE_OUTCOME = "error: fetcher unreachable"
DOWNLOADED = "downloaded"
WARM = "warm"

_OUTCOME_RE = re.compile(r"repo=(\S+) sha=(\S+) outcome=(.+) seconds=\d+\.\d+$", re.MULTILINE)


@dataclass(frozen=True)
class SyncOutcome:
    repo: str
    sha: str
    outcome: str


def configured_repos(repos: str) -> tuple[str, ...]:
    """The owner/repo names of an actions_cache.repos value (owner/repo[:branch],...), as sync.py reads it."""
    return tuple(dict.fromkeys(item.strip().partition(":")[0] for item in repos.split(",")))


def parse_sync_log(text: str) -> list[SyncOutcome]:
    return [SyncOutcome(*match) for match in _OUTCOME_RE.findall(text)]


def evaluate_unreachable(log_text: str, repos: Iterable[str]) -> tuple[bool, str]:
    """Pass when sync.py gave up on every repo because the fetcher did not answer."""
    outcomes = {o.repo: o.outcome for o in parse_sync_log(log_text)}
    wrong = [
        f"{repo}: {outcomes.get(repo, 'no outcome logged')}"
        for repo in repos
        if outcomes.get(repo) != UNREACHABLE_OUTCOME
    ]
    if wrong:
        return False, f"expected '{UNREACHABLE_OUTCOME}', got {'; '.join(wrong)}"
    return True, "sync.py reported the fetcher unreachable for every repo"


def evaluate_single_download(logs: Mapping[str, str], repos: Iterable[str]) -> tuple[bool, str]:
    """Pass when the syncs in *logs* (name -> log), sharing one cold cache, downloaded each archive once.

    Downloads are counted per (repo, sha), so a merge that lands between two syncs, which
    makes the later ones fetch a newer archive, does not fail the check.
    """
    repos = tuple(repos)
    problems = []
    downloads: Counter[tuple[str, str]] = Counter()
    warm: Counter[str] = Counter()
    seen: defaultdict[str, set[str]] = defaultdict(set)
    for name, text in logs.items():
        by_repo = {o.repo: o for o in parse_sync_log(text)}
        for repo in repos:
            entry = by_repo.get(repo)
            if entry is None or entry.outcome not in (DOWNLOADED, WARM):
                problems.append(f"{name}: {repo} {entry.outcome if entry else 'no outcome logged'}")
                continue
            seen[repo].add(entry.sha)
            if entry.outcome == DOWNLOADED:
                downloads[repo, entry.sha] += 1
            else:
                warm[repo] += 1
    if problems:
        return False, "; ".join(problems)

    for repo in repos:
        for sha in sorted(seen[repo]):
            count = downloads[repo, sha]
            if count == 0:
                problems.append(f"no sync downloaded {repo}@{sha}: the cache was not cold")
            elif count > 1:
                problems.append(f"{count} syncs downloaded {repo}@{sha}, expected 1")
        if not warm[repo]:
            problems.append(f"no sync found {repo} in the shared cache")
    if problems:
        return False, "; ".join(problems)
    return True, f"{len(logs)} syncs shared one download per archive ({len(downloads)} archive(s))"
