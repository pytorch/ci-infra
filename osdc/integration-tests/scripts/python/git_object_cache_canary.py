"""The steps of the test-git-object-cache jobs, around their three checkouts of one commit of a root repository.

It needs only Python's standard library and git_object_cache_probe.py beside it, because the
integration-test workflow carries a copy of both.
"""

import json
import os
import re
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from git_object_cache_probe import CheckError, check_mount, lookup, open_replica

INVENTORY_MARKER = "OSDC_GIT_CACHE_CANARY_INVENTORY_V1"
GITHUB = "https://github.com/"
LS_REMOTE_RETRY_SECONDS = (15, 30, 60, 0)
# One more try of a discovery that just failed (Limits.max_backoff_s of the cache, 300 s), and the fetches after it.
WARM_SECONDS = 420
POLL_SECONDS = 5
SHOWN = 5

ELIGIBLE = "eligible"
UNSUPPORTED = "unsupported"
LEFT = "left"

# What the checkout action accepts as a repository of the cache (parseRepositoryUrl of its src/osdc-git-cache).
_REPOSITORY_URL = re.compile(
    r"https://github\.com/([a-z0-9][a-z0-9-]{0,38}/(?!\.{0,2}(?:\.git)?/?$)[a-z0-9._-]{1,100})/?", re.IGNORECASE
)
# Any of these in a repository's configuration would send later git commands to the cache.
_TRACES = ("git-object-cache", "osdc-git", "sslcainfo", "sslcapath", "insteadof")


@dataclass(frozen=True)
class Submodule:
    path: str
    pin: str
    # ELIGIBLE: can come from the cache. UNSUPPORTED: its URL cannot. LEFT: the action leaves it to `git submodule update`.
    kind: str
    name: str


def git(directory: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise CheckError(f"git {' '.join(args)} in {directory} exited {proc.returncode}: {proc.stderr.strip()[-500:]}")
    return proc.stdout


def repository_name(url: str) -> str | None:
    match = _REPOSITORY_URL.fullmatch(url)
    return match[1].lower().removesuffix(".git") if match else None


def _settings(directory: Path, source: str, variables: str) -> dict[str, str]:
    listed = git(directory, "config", "-z", source, "--get-regexp", rf"^submodule\..*\.({variables})$")
    return dict(entry.partition("\n")[::2] for entry in listed.split("\0")[:-1])


def submodules(directory: Path, prefix: str = "", is_left: bool = False) -> list[Submodule]:
    """Every submodule of a checkout, at any depth, by the gitlinks of its parents."""
    entries = [entry.partition("\t") for entry in git(directory, "ls-files", "-s", "-z").split("\0")[:-1]]
    links = [(path, fields.split()[1]) for fields, _, path in entries if fields.startswith("160000 ")]
    if not links:
        return []
    sections = {
        path: key.removesuffix(".path") for key, path in _settings(directory, "--file=.gitmodules", "path").items()
    }
    settings = _settings(directory, "--local", "url|update")
    found = []
    for path, pin in links:
        section = sections.get(path)
        name = repository_name(settings.get(f"{section}.url", ""))
        if is_left or settings.get(f"{section}.update", "checkout") != "checkout":
            kind = LEFT
        else:
            kind = ELIGIBLE if name else UNSUPPORTED
        found.append(Submodule(prefix + path, pin, kind, name or ""))
        if (directory / path / ".git").exists():
            found += submodules(directory / path, f"{prefix}{path}/", kind == LEFT)
        elif kind != LEFT:
            raise CheckError(f"the submodule {prefix}{path} is not checked out")
    return found


# ── Steps ───────────────────────────────────────────────────────────────


def pin(repository: str) -> None:
    """Checks the mounted configuration, and sets the step's output `sha` to the repository's main."""
    _root_id(check_mount(), repository)
    for delay in LS_REMOTE_RETRY_SECONDS:
        proc = subprocess.run(
            ["git", "ls-remote", "--exit-code", GITHUB + repository, "refs/heads/main"], capture_output=True, text=True
        )
        if proc.returncode == 0:
            break
        print(f"git ls-remote exited {proc.returncode}, trying again in {delay} s: {proc.stderr.strip()}", flush=True)
        time.sleep(delay)
    else:
        raise CheckError(f"GitHub did not tell the main of {repository}")
    sha = proc.stdout.split()[0]
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"sha={sha}\n")
    print(f"PASS: the configuration is mounted read-only; {repository} main is {sha}")


def _root_id(config: dict, repository: str) -> str:
    for root in config["roots"]:
        if repository.lower() in _names(root):
            return root["repoId"]
    raise CheckError(f"config.json lists no root {repository}")


def _names(entry: dict) -> list[str]:
    return [name.lower().removesuffix(".git") for name in (entry["name"], *entry["aliases"])]


def warm(repository: str, checkout: str) -> None:
    """Prints which submodules the cache has to serve, then waits until every replica serves them and the root."""
    config = check_mount()
    commit = git(Path(checkout), "rev-parse", "HEAD").strip()
    found = submodules(Path(checkout))
    paths = {kind: [s.path for s in found if s.kind == kind] for kind in (UNSUPPORTED, LEFT)}
    eligible = sum(s.kind == ELIGIBLE for s in found)
    inventory = {"version": 1, "repository": repository, "commit": commit, ELIGIBLE: eligible, **paths}
    print(f"{INVENTORY_MARKER} {json.dumps(inventory)}", flush=True)

    pins = {(s.name, s.pin) for s in found if s.kind == ELIGIBLE}
    missing = {origin: set(pins) for origin in config["replicas"]}
    started = time.monotonic()
    while waiting := [
        f"{origin}: {note}"
        for origin, left in missing.items()
        for note in _not_served(origin, config, repository, commit, left)
    ]:
        seconds = time.monotonic() - started
        if seconds >= WARM_SECONDS:
            listed = "\n".join(waiting)
            raise CheckError(f"the cache does not serve everything after {seconds:.0f} s:\n{listed}")
        print(f"{seconds:.0f} s: waiting for {len(waiting)}, such as {'; '.join(waiting[:SHOWN])}", flush=True)
        time.sleep(POLL_SECONDS)
    seconds = time.monotonic() - started
    print(f"PASS: {len(missing)} replicas serve {commit} and {len(pins)} submodule commits after {seconds:.0f} s")


def _not_served(origin: str, config: dict, repository: str, commit: str, missing: set[tuple[str, str]]) -> list[str]:
    """What a replica does not serve yet. Takes the submodule commits that it does out of `missing`."""
    notes = []
    try:
        with closing(open_replica(origin)) as replica:
            root = lookup(replica, _root_id(config, repository), commit, "pin-main")
            refresh = (root["main"] or {}).get("refresh")
            if (root["status"], refresh) != ("hit", "fresh"):
                notes.append(f"{repository} {commit} is a {root['status']}, its main is {refresh}")
            entries = [*config["roots"], *root["dependencies"]]
            repo_ids = {name: entry["repoId"] for entry in entries for name in _names(entry)}
            for name, oid in sorted(missing):
                if name not in repo_ids:
                    notes.append(f"{name} {oid} is of a repository it does not know")
                    continue
                status = lookup(replica, repo_ids[name], oid, "pin")["status"]
                if status == "hit":
                    missing.discard((name, oid))
                else:
                    notes.append(f"{name} {oid} is a {status}")
    except CheckError as exc:
        notes.append(f"{exc}, with {len(missing)} submodule commits not seen there")
    return notes


def compare(repository: str, reference: str, *others: str) -> None:
    """Every checkout holds the same as the reference, and nothing of the cache in its configuration."""
    expected = _state(repository, Path(reference))
    for other in others:
        state = _state(repository, Path(other))
        for what, lines in expected.items():
            differences = sorted(set(lines) ^ set(state[what]))
            if differences:
                listed = "\n".join(differences[:SHOWN])
                raise CheckError(f"{other} and {reference} differ in {len(differences)} {what}:\n{listed}")
    counts = ", ".join(f"{len(lines)} {what}" for what, lines in expected.items())
    print(f"PASS: {', '.join([reference, *others])} are identical ({counts}), and keep nothing of the cache")


def _state(repository: str, checkout: Path) -> dict[str, list[str]]:
    return {
        "commits": [git(checkout, "rev-parse", "HEAD").strip()],
        "files": git(checkout, "ls-tree", "-r", "HEAD").splitlines(),
        "submodules": _submodule_status(checkout),
        "origins": _origins(repository, checkout),
    }


def _submodule_status(checkout: Path) -> list[str]:
    """`git submodule status` without the description that git may add in parentheses."""
    expected = {s.path: s for s in submodules(checkout)}
    state = {}
    for line in git(checkout, "submodule", "status", "--recursive").splitlines():
        prefix, oid, rest = line[0], line[1:41], line[42:]
        path = rest if rest in expected else rest.rpartition(" (")[0]
        state[path] = (prefix, oid)
    for path, submodule in expected.items():
        if submodule.kind != LEFT and state.get(path) != (" ", submodule.pin):
            raise CheckError(f"{checkout}/{path} is not at its pin {submodule.pin}: {state.get(path)}")
    return [f"{prefix}{oid} {path}" for path, (prefix, oid) in state.items()]


def _origins(repository: str, checkout: Path) -> list[str]:
    """The URL that each repository of the checkout fetches from. Raises CheckError on a trace of the cache."""
    origins = []
    root = checkout / ".git"
    for directory in sorted(head.parent for head in root.rglob("HEAD") if (head.parent / "config").is_file()):
        for config in filter(Path.is_file, directory.glob("config*")):
            text = config.read_text(errors="replace").lower()
            if traces := [trace for trace in _TRACES if trace in text]:
                raise CheckError(f"{config} holds {', '.join(traces)}")
        url = git(checkout, "config", f"--file={(directory / 'config').resolve()}", "remote.origin.url").strip()
        if directory == root and repository_name(url) != repository.lower():
            raise CheckError(f"the origin of {checkout} is {url}")
        origins.append(f"{directory.relative_to(root)} {url}")
    return origins


if __name__ == "__main__":
    {"pin": pin, "warm": warm, "compare": compare}[sys.argv[1]](os.environ["REPOSITORY"], *sys.argv[2:])
