#!/usr/bin/env python3
"""Runner pod init step: link only fully verified Actions archives (the runner fails a job on one that does not extract)."""

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("actions-cache-sync")

try:
    from fetcher_specs import BRANCH, PIN, RELEASES, SHA_RE, EntrySpec, branch_id, newest_releases, parse_entries
except Exception:
    logging.exception("actions-cache-sync: cannot import fetcher_specs, the runner downloads actions from codeload")
    sys.exit(0)

SHA256_RE = re.compile(r"[0-9a-f]{64}")
ARCHIVE_RE = re.compile(r"[0-9a-f]{40}\.tar\.gz")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]{1,2}")
URL_CHARS_RE = re.compile(r"[\x21-\x7e]{1,8192}")
FETCHER_URL_RE = re.compile(r"(?=.{1,8192}\Z)https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[\x21-\x7e]*)?")
TIMEOUT_RE = re.compile(r"[1-9][0-9]{0,3}")
ABS_DIR_RE = re.compile(r"/(?s:.*)")

INITIAL_ATTEMPTS = 3
INITIAL_WINDOW = 3.0
POLL_INTERVAL = 2.0
BEST_EFFORT_SLICE = 10.0
LOCK_RETRY = 0.2
CHUNK = 1024 * 1024
MAX_STATE_BYTES = 1024 * 1024
KEEP_NEWEST = 3
TMP_MAX_AGE = 600
S3_REFUSALS_BEFORE_CODELOAD = 2


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


_urlopen = urllib.request.build_opener(_NoRedirect).open
_monotonic = time.monotonic
_sleep = time.sleep


class ConfigError(Exception): ...


class ArchiveError(Exception): ...


class RetryLater(Exception): ...


@dataclass(frozen=True)
class Config:
    fetcher_url: str
    entries: tuple[EntrySpec, ...]
    bucket: str
    region: str
    wait_timeout: int
    cache_dir: Path
    view_dir: Path


@dataclass(frozen=True)
class Entry:
    repo_key: str
    sha: str
    sha256: str
    size: int
    url: str


def load_config(env: dict[str, str]) -> Config:
    def setting(name: str, pattern: re.Pattern, want: str, default: str = "") -> str:
        value = env.get(name) or default
        if not pattern.fullmatch(value):
            raise ConfigError(f"{name} must be {want}")
        return value

    try:
        entries = parse_entries(env.get("ACTIONS_CACHE_REPOS", ""), bare_branch="main")
    except ValueError as e:
        raise ConfigError(f"ACTIONS_CACHE_REPOS: {e}") from e
    return Config(
        fetcher_url=setting("ACTIONS_CACHE_FETCHER_URL", FETCHER_URL_RE, "an http(s) URL"),
        entries=entries,
        bucket=setting("ACTIONS_CACHE_BUCKET", BUCKET_RE, "a DNS-safe bucket name"),
        region=setting("ACTIONS_CACHE_REGION", REGION_RE, "a valid AWS region"),
        wait_timeout=int(setting("ACTIONS_CACHE_WAIT_TIMEOUT", TIMEOUT_RE, "an integer in 1..9999", "110")),
        cache_dir=Path(setting("ACTIONS_CACHE_DIR", ABS_DIR_RE, "an absolute path", "/mnt/actions-cache")),
        view_dir=Path(setting("ACTIONS_CACHE_VIEW_DIR", ABS_DIR_RE, "an absolute path", "/opt/actions-cache-view")),
    )


def net_timeout(deadline: float) -> float:
    return min(15.0, max(1.0, deadline - _monotonic()))


def fetch_state(cfg: Config, refresh: bool, timeout: float) -> dict[str, object]:
    """The fetcher's untrusted entries by id. A fetcher that serves none has one branch per repo in `repos`."""
    url = cfg.fetcher_url
    if refresh:
        url += ("&" if "?" in url else "?") + "refresh=1"
    with _urlopen(url, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError(f"fetcher answered HTTP {resp.status}")
        body = resp.read(MAX_STATE_BYTES + 1)
    if len(body) > MAX_STATE_BYTES:
        raise ValueError("fetcher state is too large")
    data = json.loads(body)
    items = data.get("entries", data.get("repos")) if isinstance(data, dict) else None
    if not isinstance(items, dict):
        raise ValueError("fetcher state has no entries and no repos object")
    if "entries" in data:
        return items
    return {branch_id(repo, str(raw.get("branch"))): raw for repo, raw in items.items() if isinstance(raw, dict)}


def initial_state(cfg: Config, deadline: float) -> dict[str, object] | None:
    window_end = min(deadline, _monotonic() + INITIAL_WINDOW)
    for attempt in range(1, INITIAL_ATTEMPTS + 1):
        # Only the first attempt refreshes: when a slow ls-remote makes it time out, the last
        # published state still gives hits for every SHA it already holds.
        try:
            return fetch_state(cfg, attempt == 1, min(15.0, max(1.0, window_end - _monotonic())))
        except Exception as e:
            log.warning("fetcher attempt %d failed: %s: %s", attempt, type(e).__name__, e, exc_info=True)
        if attempt == INITIAL_ATTEMPTS or _monotonic() >= deadline:
            break
        _sleep(min(0.5, max(0.0, window_end - _monotonic())))
    return None


def _str_field(raw: dict, name: str, pattern: re.Pattern) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ArchiveError(f"invalid {name} from fetcher")
    return value


def parse_entry(cfg: Config, spec: EntrySpec, raw: object) -> Entry | None:
    """Validate one untrusted state entry; None means it has no published archive of its newest sha yet."""
    if not isinstance(raw, dict) or raw.get("sha") is None or raw.get("published_sha") is None:
        return None
    sha = _str_field(raw, "sha", SHA_RE)
    published = _str_field(raw, "published_sha", SHA_RE)
    if spec.kind == PIN and not sha == published == spec.sha:
        raise ArchiveError("commit from fetcher is not the pinned one")
    if published != sha:
        return None
    key = spec.repo_key
    if raw.get("repo_key") != key:
        raise ArchiveError("repo_key from fetcher does not match the configured repo")
    sha256 = _str_field(raw, "sha256", SHA256_RE)
    size = raw.get("size_bytes")
    if type(size) is not int or size <= 0:
        raise ArchiveError("invalid size_bytes from fetcher")
    url = raw.get("url")
    expected = f"https://{cfg.bucket}.s3.{cfg.region}.amazonaws.com/{key}/{sha}.tar.gz"
    if not isinstance(url, str) or not URL_CHARS_RE.fullmatch(url) or url.partition("?")[0] != expected:
        raise ArchiveError("archive url from fetcher is not the expected S3 object")
    return Entry(key, sha, sha256, size, url)


def file_sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def is_valid_archive(path: Path, entry: Entry) -> bool:
    try:
        st = path.lstat()
        return stat.S_ISREG(st.st_mode) and st.st_size == entry.size and file_sha256(path) == entry.sha256
    except FileNotFoundError:
        return False


def acquire_lock(cfg: Config, deadline: float) -> int | None:
    cfg.cache_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(cfg.cache_dir / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                os.close(fd)
                return None
            _sleep(min(LOCK_RETRY, remaining))


def download(entry: Entry, final: Path, deadline: float) -> None:
    tmp = final.parent / f".tmp.{entry.sha}.{os.getpid()}"
    try:
        try:
            resp = _urlopen(entry.url, timeout=net_timeout(deadline))
        except urllib.error.HTTPError as e:
            e.close()
            raise (RetryLater if e.code in (403, 404) else ArchiveError)(f"HTTP {e.code}") from e
        with resp:
            if resp.status != 200:
                raise (RetryLater if resp.status in (403, 404) else ArchiveError)(f"HTTP {resp.status}")
            if (resp.headers.get("x-amz-meta-archive-sha256") or "").strip().lower() != entry.sha256:
                raise ArchiveError("x-amz-meta-archive-sha256 header missing or different")
            digest = hashlib.sha256()
            received = 0
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                while received <= entry.size and (chunk := resp.read(CHUNK)):
                    if _monotonic() >= deadline:
                        raise ArchiveError("deadline reached during download")
                    received += len(chunk)
                    digest.update(chunk)
                    out.write(chunk)
        if received != entry.size:
            raise ArchiveError(f"size mismatch: got {received} bytes, expected {entry.size}")
        if digest.hexdigest() != entry.sha256:
            raise ArchiveError("sha256 mismatch")
        os.chmod(tmp, 0o644)
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def ensure_archive(cfg: Config, entry: Entry, deadline: float) -> tuple[str, Path]:
    (cfg.cache_dir / entry.repo_key).mkdir(mode=0o755, parents=True, exist_ok=True)
    final = cfg.cache_dir / entry.repo_key / f"{entry.sha}.tar.gz"
    if not final.parent.resolve().is_relative_to(cfg.cache_dir.resolve()):
        raise ArchiveError(f"{final} resolves outside {cfg.cache_dir}")
    if is_valid_archive(final, entry):
        return "warm", final
    fd = acquire_lock(cfg, deadline)
    if fd is None:
        raise ArchiveError("cache lock not acquired before the deadline")
    try:
        if is_valid_archive(final, entry):
            return "warm", final
        final.unlink(missing_ok=True)
        download(entry, final, deadline)
        return "downloaded", final
    finally:
        os.close(fd)


def link(cfg: Config, entry: Entry, final: Path) -> None:
    view = cfg.view_dir / entry.repo_key
    view.mkdir(mode=0o755, parents=True, exist_ok=True)
    tmp = view / f".tmp.{entry.sha}.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    os.symlink(final, tmp)
    os.replace(tmp, view / f"{entry.sha}.tar.gz")


def selected(spec: EntrySpec, state: dict[str, object]) -> list[EntrySpec]:
    """The entry itself, or the release branches of the state that its glob selects."""
    if spec.kind != RELEASES:
        return [spec]
    names = [i.partition(":")[2] for i in state if i.startswith(f"{spec.repo}:")]
    return [EntrySpec(spec.repo, BRANCH, branch=name) for name in newest_releases(names, spec.limit)]


def prune(cfg: Config, linked: dict[str, set[str]], state: dict[str, object], deadline: float) -> None:
    fd = acquire_lock(cfg, deadline)
    if fd is None:
        log.warning("cache lock not acquired before the deadline, skipping prune")
        return
    try:
        now = time.time()
        shas = {i: raw["sha"] for i, raw in state.items() if isinstance(raw, dict) and isinstance(raw.get("sha"), str)}
        for key in {spec.repo_key for spec in cfg.entries}:
            repo_dir = cfg.cache_dir / key
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            files = [(st.st_mtime, path) for path in repo_dir.iterdir() if stat.S_ISREG((st := path.lstat()).st_mode)]
            for mtime, path in files:
                if path.name.startswith(".tmp.") and now - mtime > TMP_MAX_AGE:
                    path.unlink(missing_ok=True)
            specs = [spec for spec in cfg.entries if spec.repo_key == key]
            # A fetcher that has not reached GitHub yet names no commit for a branch whose archive may be here.
            if any(spec.kind != PIN and not any(s.id in shas for s in selected(spec, shas)) for spec in specs):
                continue
            archives = sorted((file for file in files if ARCHIVE_RE.fullmatch(file[1].name)), reverse=True)
            raws = [raw for raw in state.values() if isinstance(raw, dict) and raw.get("repo_key") == key]
            named = [raw.get(name) for raw in raws for name in ("sha", "published_sha")] + [spec.sha for spec in specs]
            keep = {f"{sha}.tar.gz" for sha in (*linked.get(key, ()), *named) if isinstance(sha, str)}
            for _, path in archives[KEEP_NEWEST:]:
                if path.name not in keep:
                    path.unlink(missing_ok=True)
    finally:
        os.close(fd)


def sync_entry(cfg: Config, spec: EntrySpec, raw: object, deadline: float, linked: dict) -> tuple[str, str, bool]:
    sha = raw.get("sha") if isinstance(raw, dict) else None
    sha = sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) else "-"
    try:
        entry = parse_entry(cfg, spec, raw)
        if entry is None:
            return "not ready", sha, False
        shas = linked.setdefault(entry.repo_key, set())
        # A second entry of the same commit with another digest would delete the archive just linked.
        if entry.sha in shas:
            return "warm", entry.sha, True
        outcome, final = ensure_archive(cfg, entry, deadline)
        link(cfg, entry, final)
        shas.add(entry.sha)
        return outcome, entry.sha, True
    except RetryLater as e:
        return f"not published yet ({e})", sha, False
    except ArchiveError as e:
        return f"error: {e}", sha, True
    except Exception as e:
        log.exception("%s: unexpected error", spec.id)
        return f"error: {type(e).__name__}: {e}", sha, True


def run(cfg: Config) -> dict[str, str]:
    start = _monotonic()
    deadline = start + cfg.wait_timeout
    results: dict[str, str] = {}

    def report(entry_id: str, sha: str, outcome: str) -> None:
        results[entry_id] = outcome
        log.info("repo=%s sha=%s outcome=%s seconds=%.1f", entry_id, sha, outcome, _monotonic() - start)

    state = initial_state(cfg, deadline)
    if state is None:
        for spec in cfg.entries:
            report(spec.id, "-", "error: fetcher unreachable")
        return results
    waited = {spec: ("not ready", "-", 0) for spec in cfg.entries if spec.waited}
    best_effort = [spec for spec in cfg.entries if not spec.waited]
    linked: dict[str, set[str]] = {}
    while _monotonic() < deadline:
        for spec in list(waited):
            if _monotonic() >= deadline:
                break
            outcome, sha, done = sync_entry(cfg, spec, state.get(spec.id), deadline, linked)
            refusals = waited[spec][2] + outcome.startswith("not published yet")
            waited[spec] = (outcome, sha, refusals)
            if done or refusals >= S3_REFUSALS_BEFORE_CODELOAD:
                del waited[spec]
                report(spec.id, sha, outcome)
        pass_end = min(deadline, _monotonic() + POLL_INTERVAL)
        while best_effort and _monotonic() < (pass_end if waited else deadline):
            spec = best_effort.pop(0)
            if spec.kind == RELEASES:
                releases = selected(spec, state)
                best_effort[:0] = [release for release in releases if release not in cfg.entries]
                if not releases:
                    report(spec.id, "-", "not ready")
                continue
            step_deadline = min(deadline, _monotonic() + BEST_EFFORT_SLICE) if waited else deadline
            outcome, sha, _ = sync_entry(cfg, spec, state.get(spec.id), step_deadline, linked)
            report(spec.id, sha, outcome)
        if not waited or _monotonic() >= deadline:
            break
        _sleep(max(0.0, pass_end - _monotonic()))
        try:
            state = fetch_state(cfg, False, net_timeout(deadline))
        except Exception as e:
            log.warning("fetcher poll failed: %s: %s", type(e).__name__, e, exc_info=True)
    for spec, (outcome, sha, _) in waited.items():
        report(spec.id, sha, outcome)
    for spec in best_effort:
        report(spec.id, "-", "not ready")
    if "downloaded" in results.values():
        prune(cfg, linked, state, deadline)
    return results


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="actions-cache-sync: %(levelname)s %(message)s")
    try:
        run(load_config(dict(os.environ)))
    except ConfigError as e:
        log.error("bad configuration, the runner downloads actions from codeload: %s", e)
    except Exception:
        log.exception("unexpected error, the runner downloads actions from codeload")
    return 0


if __name__ == "__main__":
    sys.exit(main())
