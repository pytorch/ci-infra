#!/usr/bin/env python3
"""Runner pod init step: put GitHub Actions archives on the node, link verified ones into the view dir.

The runner extracts <view>/<repo_key>/<sha>.tar.gz when present and fails the job if that fails, so
only archives fully verified in this run are linked; on any problem the runner falls back to codeload."""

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

REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,255}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ARCHIVE_RE = re.compile(r"[0-9a-f]{40}\.tar\.gz")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]{1,2}")
URL_CHARS_RE = re.compile(r"[\x21-\x7e]{1,8192}")
FETCHER_URL_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[\x21-\x7e]*)?")
TIMEOUT_RE = re.compile(r"[1-9][0-9]{0,3}")

DEFAULT_WAIT_TIMEOUT = 110
INITIAL_ATTEMPTS = 3
INITIAL_WINDOW = 3.0
POLL_INTERVAL = 2.0
LOCK_RETRY = 0.2
CHUNK = 1024 * 1024
MAX_STATE_BYTES = 1024 * 1024
KEEP_NEWEST = 3
TMP_MAX_AGE = 600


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
    repos: tuple[str, ...]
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


def repo_key(repo: str) -> str:
    return repo.replace("/", "_")


def parse_repos(value: str) -> tuple[str, ...]:
    repos = []
    for item in value.split(","):
        repo, sep, branch = item.strip().partition(":")
        if not REPO_RE.fullmatch(repo) or (sep and not BRANCH_RE.fullmatch(branch)):
            raise ConfigError(f"invalid repo entry {item!r} in ACTIONS_CACHE_REPOS")
        repos.append(repo)
    return tuple(dict.fromkeys(repos))


def _abs_dir(env: dict[str, str], name: str, default: str) -> Path:
    path = Path(env.get(name) or default)
    if not path.is_absolute():
        raise ConfigError(f"{name} must be an absolute path")
    return path


def load_config(env: dict[str, str]) -> Config:
    fetcher_url = env.get("ACTIONS_CACHE_FETCHER_URL", "")
    if not FETCHER_URL_RE.fullmatch(fetcher_url) or not URL_CHARS_RE.fullmatch(fetcher_url):
        raise ConfigError("ACTIONS_CACHE_FETCHER_URL must be an http(s) URL")
    bucket = env.get("ACTIONS_CACHE_BUCKET", "")
    if not BUCKET_RE.fullmatch(bucket):
        raise ConfigError("ACTIONS_CACHE_BUCKET is not a DNS-safe bucket name")
    region = env.get("ACTIONS_CACHE_REGION", "")
    if not REGION_RE.fullmatch(region):
        raise ConfigError("ACTIONS_CACHE_REGION is not a valid AWS region")
    raw_timeout = env.get("ACTIONS_CACHE_WAIT_TIMEOUT") or str(DEFAULT_WAIT_TIMEOUT)
    if not TIMEOUT_RE.fullmatch(raw_timeout):
        raise ConfigError("ACTIONS_CACHE_WAIT_TIMEOUT must be an integer in 1..9999")
    return Config(
        fetcher_url=fetcher_url,
        repos=parse_repos(env.get("ACTIONS_CACHE_REPOS", "")),
        bucket=bucket,
        region=region,
        wait_timeout=int(raw_timeout),
        cache_dir=_abs_dir(env, "ACTIONS_CACHE_DIR", "/mnt/actions-cache"),
        view_dir=_abs_dir(env, "ACTIONS_CACHE_VIEW_DIR", "/opt/actions-cache-view"),
    )


def net_timeout(deadline: float) -> float:
    return min(15.0, max(1.0, deadline - _monotonic()))


def fetch_state(cfg: Config, refresh: bool, timeout: float) -> dict:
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
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, dict):
        raise ValueError("fetcher state has no repos object")
    return repos


def initial_state(cfg: Config, deadline: float) -> dict | None:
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


def parse_entry(cfg: Config, repo: str, raw: object) -> Entry | None:
    """Validate one untrusted state entry; None means it has no published archive of its newest sha yet."""
    if not isinstance(raw, dict) or raw.get("sha") is None or raw.get("published_sha") is None:
        return None
    sha = _str_field(raw, "sha", SHA_RE)
    if _str_field(raw, "published_sha", SHA_RE) != sha:
        return None
    key = repo_key(repo)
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


def archive_path(cfg: Config, key: str, sha: str) -> Path:
    path = cfg.cache_dir / key / f"{sha}.tar.gz"
    if not path.parent.resolve().is_relative_to(cfg.cache_dir.resolve()):
        raise ArchiveError(f"{path} resolves outside {cfg.cache_dir}")
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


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
            header = (resp.headers.get("x-amz-meta-archive-sha256") or "").strip().lower()
            if header != entry.sha256:
                raise ArchiveError("x-amz-meta-archive-sha256 header missing or different")
            digest = hashlib.sha256()
            received = 0
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                while received <= entry.size:
                    if _monotonic() >= deadline:
                        raise ArchiveError("deadline reached during download")
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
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
    final = archive_path(cfg, entry.repo_key, entry.sha)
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


def prune(cfg: Config, linked: dict[str, str], deadline: float) -> None:
    fd = acquire_lock(cfg, deadline)
    if fd is None:
        log.warning("cache lock not acquired before the deadline, skipping prune")
        return
    try:
        now = time.time()
        for key in map(repo_key, cfg.repos):
            repo_dir = cfg.cache_dir / key
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            archives = []
            for path in repo_dir.iterdir():
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                if ARCHIVE_RE.fullmatch(path.name):
                    archives.append((st.st_mtime, path))
                elif path.name.startswith(".tmp.") and now - st.st_mtime > TMP_MAX_AGE:
                    path.unlink(missing_ok=True)
            archives.sort(reverse=True)
            keep = {p.name for _, p in archives[:KEEP_NEWEST]}
            if key in linked:
                keep.add(f"{linked[key]}.tar.gz")
            for _, path in archives:
                if path.name not in keep:
                    path.unlink(missing_ok=True)
    finally:
        os.close(fd)


def sync_repo(cfg: Config, repo: str, raw: object, deadline: float, linked: dict[str, str]) -> tuple[str, str, bool]:
    sha = raw.get("sha") if isinstance(raw, dict) else None
    sha = sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) else "-"
    try:
        entry = parse_entry(cfg, repo, raw)
        if entry is None:
            return "not ready", sha, False
        outcome, final = ensure_archive(cfg, entry, deadline)
        link(cfg, entry, final)
        linked[entry.repo_key] = entry.sha
        return outcome, entry.sha, True
    except RetryLater as e:
        return f"not published yet ({e})", sha, False
    except ArchiveError as e:
        return f"error: {e}", sha, True
    except Exception as e:
        log.exception("%s: unexpected error", repo)
        return f"error: {type(e).__name__}: {e}", sha, True


def run(cfg: Config) -> dict[str, str]:
    start = _monotonic()
    deadline = start + cfg.wait_timeout
    results: dict[str, str] = {}

    def report(repo: str, sha: str, outcome: str) -> None:
        results[repo] = outcome
        log.info("repo=%s sha=%s outcome=%s seconds=%.1f", repo, sha, outcome, _monotonic() - start)

    state = initial_state(cfg, deadline)
    if state is None:
        for repo in cfg.repos:
            report(repo, "-", "error: fetcher unreachable")
        return results
    pending = dict.fromkeys(cfg.repos, ("not ready", "-"))
    linked: dict[str, str] = {}
    while pending and _monotonic() < deadline:
        for repo in list(pending):
            if _monotonic() >= deadline:
                break
            outcome, sha, done = sync_repo(cfg, repo, state.get(repo), deadline, linked)
            if done:
                del pending[repo]
                report(repo, sha, outcome)
            else:
                pending[repo] = (outcome, sha)
        remaining = deadline - _monotonic()
        if not pending or remaining <= 0:
            break
        _sleep(min(POLL_INTERVAL, remaining))
        try:
            state = fetch_state(cfg, False, net_timeout(deadline))
        except Exception as e:
            log.warning("fetcher poll failed: %s: %s", type(e).__name__, e, exc_info=True)
    for repo, (outcome, sha) in pending.items():
        report(repo, sha, outcome)
    if "downloaded" in results.values():
        prune(cfg, linked, deadline)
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
