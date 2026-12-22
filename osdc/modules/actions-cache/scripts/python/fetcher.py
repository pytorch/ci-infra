#!/usr/bin/env python3
"""actions-cache fetcher: keeps an S3 copy of each configured repo's branch-tip archive.

Per repo, a poll thread watches the branch with `git ls-remote` and a worker thread
publishes the newest SHA: a shallow fetch into a bare mirror, `git archive | pigz`,
validation, then an upload to `<repo_key>/<sha>.tar.gz` with the archive's SHA-256 as
metadata. Runner pods read the state over HTTP (fetcher_http.py) and download through
presigned URLs, so the archive SHA-256 they verify always comes from the object in S3.
"""

from __future__ import annotations

import datetime
import itertools
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import fetcher_http
from fetcher_storage import (
    LS_REMOTE_TIMEOUT_S,
    GitError,
    Mirror,
    Repo,
    Store,
    file_sha256,
    ls_remote,
    make_s3_client,
    parse_repos,
)

log = logging.getLogger("fetcher")

BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]")
REFRESH_MIN_INTERVAL_S = 1.0
REFRESH_WAIT_S = LS_REMOTE_TIMEOUT_S + 5
VERIFY_INTERVAL_S = 60
GC_INTERVAL_S = 24 * 3600
PRUNE_INTERVAL_S = 900
KEEP_NEWEST = 3
GIT_FAILURES_BEFORE_RESET = 3
HEALTHY_POLL_AGE_S = 600


@dataclass(frozen=True)
class Config:
    repos: tuple[Repo, ...]
    bucket: str
    region: str
    poll_interval: int
    retention_hours: int
    data_dir: Path
    port: int


def _int_env(env, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "") or str(default)
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ValueError(f"{name}={raw!r}: want an integer from {low} to {high}")
    return int(raw)


def load_config(env=os.environ) -> Config:
    """The fetcher's config from its environment. Raises ValueError on anything missing or malformed."""
    bucket = env.get("ACTIONS_CACHE_BUCKET", "")
    if not BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"ACTIONS_CACHE_BUCKET={bucket!r} is not an S3 bucket name")
    region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or ""
    if not REGION_RE.fullmatch(region):
        raise ValueError(f"AWS_REGION={region!r} is not an AWS region")
    data_dir = env.get("DATA_DIR") or "/data"
    if not data_dir.startswith("/"):
        raise ValueError(f"DATA_DIR={data_dir!r} must be an absolute path")
    return Config(
        repos=tuple(parse_repos(env.get("ACTIONS_CACHE_REPOS", ""))),
        bucket=bucket,
        region=region,
        poll_interval=_int_env(env, "POLL_INTERVAL_SECONDS", 10, 1, 3600),
        retention_hours=_int_env(env, "RETENTION_HOURS", 24, 1, 24 * 365),
        data_dir=Path(data_dir),
        port=_int_env(env, "PORT", 8080, 1, 65535),
    )


def _utcnow() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class RepoWorker:
    def __init__(
        self, repo: Repo, cfg: Config, store: Store, mirror: Mirror, runner=subprocess.run, clock=time.monotonic
    ):
        self.repo = repo
        self.cfg = cfg
        self.store = store
        self.mirror = mirror
        self.runner = runner
        self.clock = clock
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self._seq = itertools.count(1)
        self.applied_seq = 0
        self.sha: str | None = None
        self.published_sha: str | None = None
        self.sha256: str | None = None
        self.size_bytes: int | None = None
        self.updated_at: str | None = None
        self.last_poll_attempt: float | None = None
        self.git_failures = 0
        self.refresh_cond = threading.Condition()
        self.refreshing = False
        self.refresh_gen = 0
        self.last_ls_remote_done: float | None = None
        self.next_verify = clock() + VERIFY_INTERVAL_S
        self.next_gc = clock() + GC_INTERVAL_S
        self.threads: list[threading.Thread] = []

    def key(self, sha: str) -> str:
        return f"{self.repo.key}/{sha}.tar.gz"

    def next_seq(self) -> int:
        with self.lock:
            return next(self._seq)

    def observe(self, sha: str, seq: int) -> None:
        """Apply a branch-tip observation that started at `seq`, unless a later-started one is already applied."""
        with self.lock:
            if seq <= self.applied_seq:
                return
            self.applied_seq = seq
            changed = sha != self.sha
            if changed:
                self.sha = sha
                self.updated_at = _utcnow()
        if changed:
            log.info("%s: %s is now %s", self.repo.full, self.repo.branch, sha)
            self.wake.set()

    def _ls_remote(self) -> None:
        seq = self.next_seq()
        try:
            self.observe(ls_remote(self.repo, self.runner), seq)
        except Exception:
            log.exception("%s: ls-remote failed", self.repo.full)
        finally:
            with self.refresh_cond:
                self.last_ls_remote_done = self.clock()

    def needs_refresh(self) -> bool:
        """False while the last ls-remote finished under REFRESH_MIN_INTERVAL_S ago."""
        with self.refresh_cond:
            done = self.last_ls_remote_done
            return done is None or self.clock() - done >= REFRESH_MIN_INTERVAL_S

    def refresh(self) -> None:
        """Refresh `sha` with ls-remote, sharing a call in flight and skipping one that finished under 1 s ago."""
        with self.refresh_cond:
            if not self.needs_refresh():
                return
            if self.refreshing:
                gen = self.refresh_gen
                self.refresh_cond.wait_for(lambda: self.refresh_gen != gen, timeout=REFRESH_WAIT_S)
                return
            self.refreshing = True
        try:
            self._ls_remote()
        finally:
            with self.refresh_cond:
                self.refreshing = False
                self.refresh_gen += 1
                self.refresh_cond.notify_all()

    def poll_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.refresh()
            self.last_poll_attempt = self.clock()
            stop.wait(self.cfg.poll_interval)

    def work_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.wake.clear()
            try:
                if self.step():
                    continue
            except Exception:
                log.exception("%s: publish step failed", self.repo.full)
                stop.wait(self.cfg.poll_interval)
                continue
            self.wake.wait(self.cfg.poll_interval)

    def step(self) -> bool:
        """One unit of work. True when it changed something and should run again at once."""
        with self.lock:
            target, published = self.sha, self.published_sha
        if target is not None and target != published:
            return self.publish(target)
        now = self.clock()
        if published is not None and now >= self.next_verify:
            self.next_verify = now + VERIFY_INTERVAL_S
            return self.verify(published)
        if now >= self.next_gc:
            self.next_gc = now + GC_INTERVAL_S
            self._mirror_op(self.mirror.gc)
        return False

    def _mirror_op(self, fn, *args):
        try:
            result = fn(*args)
        except GitError:
            self.git_failures += 1
            if self.git_failures >= GIT_FAILURES_BEFORE_RESET:
                log.warning("%s: %d git failures in a row, re-creating the mirror", self.repo.full, self.git_failures)
                self.git_failures = 0
                self.mirror.remove()
            raise
        self.git_failures = 0
        return result

    def _fast_path(self, sha: str) -> bool:
        head = self.store.head(self.key(sha))
        if head is None:
            return False
        log.info("%s: s3 already holds %s", self.repo.full, self.key(sha))
        self.mark_published(sha, *head)
        return True

    def publish(self, target: str) -> bool:
        """Publish the branch tip; True when what got published is `target`."""
        if self._fast_path(target):
            return True
        seq = self.next_seq()
        fetched = self._mirror_op(self.mirror.fetch)
        self.observe(fetched, seq)
        with self.lock:
            newest = self.sha
        if newest != fetched:
            log.info("%s: fetched %s, but %s is already at %s", self.repo.full, fetched, self.repo.branch, newest)
            return False
        if fetched != target and self._fast_path(fetched):
            return False
        key = self.key(fetched)
        tmp = self._mirror_op(self.mirror.build_archive, fetched)
        try:
            digest = file_sha256(tmp)
            self.store.upload(tmp, key, digest, fetched)
            head = self.store.head(key)
        finally:
            tmp.unlink(missing_ok=True)
        if head is None:
            raise RuntimeError(f"s3://{self.store.bucket}/{key} has no archive-sha256 after upload")
        log.info("%s: uploaded %s (%d bytes, sha256 %s, built %s)", self.repo.full, key, head[1], head[0], digest)
        self.mark_published(fetched, *head)
        return fetched == target

    def mark_published(self, sha: str, digest: str, size: int) -> None:
        with self.lock:
            self.published_sha, self.sha256, self.size_bytes = sha, digest, size
            self.updated_at = _utcnow()
        self.next_verify = self.clock() + VERIFY_INTERVAL_S

    def verify(self, published: str) -> bool:
        """Reconcile with the object in S3. True when it is gone and must be published again."""
        head = self.store.head(self.key(published))
        if head is not None:
            with self.lock:
                drifted = self.published_sha == published and (self.sha256, self.size_bytes) != head
                if drifted:
                    self.sha256, self.size_bytes = head
                    self.updated_at = _utcnow()
            if drifted:
                log.warning("%s: %s changed in s3, now sha256 %s (%d bytes)", self.repo.full, published, *head)
            return False
        log.warning("%s: %s is gone from s3, publishing again", self.repo.full, self.key(published))
        with self.lock:
            if self.published_sha == published:
                self.published_sha = self.sha256 = self.size_bytes = None
                self.updated_at = _utcnow()
        return True

    def active_keys(self) -> set[str]:
        with self.lock:
            return {self.key(sha) for sha in (self.sha, self.published_sha) if sha}

    def snapshot(self) -> dict:
        with self.lock:
            published = self.published_sha
            return {
                "repo": self.repo.full,
                "repo_key": self.repo.key,
                "branch": self.repo.branch,
                "sha": self.sha,
                "published_sha": published,
                "ready": self.sha is not None and published == self.sha,
                "sha256": self.sha256,
                "size_bytes": self.size_bytes,
                "s3_key": self.key(published) if published else None,
                "url": None,
                "updated_at": self.updated_at,
            }

    def healthy(self) -> bool:
        last = self.last_poll_attempt
        alive = bool(self.threads) and all(t.is_alive() for t in self.threads)
        return alive and last is not None and self.clock() - last < HEALTHY_POLL_AGE_S

    def start(self, stop: threading.Event) -> None:
        self.threads = [
            threading.Thread(target=self.poll_loop, args=(stop,), name=f"poll-{self.repo.key}", daemon=True),
            threading.Thread(target=self.work_loop, args=(stop,), name=f"work-{self.repo.key}", daemon=True),
        ]
        for thread in self.threads:
            thread.start()


def prune(store: Store, workers: list[RepoWorker], retention_hours: int, now=time.time) -> None:
    """Delete archives older than the retention, keeping each repo's newest few and its active ones."""
    cutoff = now() - retention_hours * 3600
    for worker in workers:
        try:
            objects = sorted(store.list(f"{worker.repo.key}/"), key=lambda obj: obj[1], reverse=True)
            keep = {key for key, _ in objects[:KEEP_NEWEST]} | worker.active_keys()
            for key, modified in objects:
                if key not in keep and modified.timestamp() < cutoff:
                    store.delete(key)
                    log.info("pruned s3://%s/%s", store.bucket, key)
        except Exception:
            log.exception("%s: prune failed", worker.repo.full)


def prune_loop(store: Store, workers: list[RepoWorker], retention_hours: int, stop: threading.Event) -> None:
    while not stop.wait(PRUNE_INTERVAL_S):
        prune(store, workers, retention_hours)


def serve(cfg: Config, store: Store, stop: threading.Event, host="::", runner=subprocess.run, popen=subprocess.Popen):
    """Run until `stop` is set. Returns the server once it has shut down."""
    tmp_dir = cfg.data_dir / "tmp"
    for sub in (cfg.data_dir / "mirrors", tmp_dir):
        sub.mkdir(parents=True, exist_ok=True)
    for stale in tmp_dir.glob("*.tmp"):
        stale.unlink(missing_ok=True)
    workers = [RepoWorker(r, cfg, store, Mirror(r, cfg.data_dir, runner, popen), runner) for r in cfg.repos]
    server = fetcher_http.StateServer((host, cfg.port), workers, store, cfg.bucket, cfg.region)
    for worker in workers:
        worker.start(stop)
    threads = [
        threading.Thread(
            target=prune_loop, args=(store, workers, cfg.retention_hours, stop), name="prune", daemon=True
        ),
        threading.Thread(target=server.serve_forever, name="http", daemon=True),
    ]
    for thread in threads:
        thread.start()
    log.info(
        "listening on [%s]:%d, bucket %s (%s), repos %s",
        host,
        server.server_address[1],
        cfg.bucket,
        cfg.region,
        ", ".join(f"{r.full}:{r.branch}" for r in cfg.repos),
    )
    stop.wait()
    log.info("stopping")
    server.shutdown()
    server.server_close()
    for worker in workers:
        worker.wake.set()
    for thread in [*threads, *(t for w in workers for t in w.threads)]:
        thread.join(timeout=5)
    return server


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s"
    )
    try:
        cfg = load_config()
    except ValueError as exc:
        log.error("bad config: %s", exc)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    serve(cfg, Store(make_s3_client(cfg.region), cfg.bucket), stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
