#!/usr/bin/env python3
"""actions-cache fetcher: keeps an S3 copy of the archive of every configured commit.

ACTIONS_CACHE_REPOS names the commits: branch tips, the newest release branches' tips and
pinned SHAs (fetcher_specs.py). Per repo, a poll thread watches the branches with one
`git ls-remote` and a worker thread publishes what S3 lacks: a shallow fetch into a bare
mirror, `git archive | pigz`, validation, then an upload to `<repo_key>/<sha>.tar.gz` with
the archive's SHA-256 as metadata. Runner pods read the state over HTTP (fetcher_http.py)
and download through presigned URLs, so the archive SHA-256 they verify always comes from
the object in S3.
"""

from __future__ import annotations

import itertools
import logging
import signal
import subprocess
import sys
import threading
import time

import fetcher_http
from fetcher_http import Config, load_config
from fetcher_specs import RepoSpec, branch_id, group_by_repo, newest_releases, pin_id
from fetcher_storage import (
    ARCHIVE_TIMEOUT_S,
    GC_TIMEOUT_S,
    HEADS,
    LS_REMOTE_TIMEOUT_S,
    PIN_FETCH_TIMEOUT_S,
    PIN_REFS,
    GitError,
    Mirror,
    Store,
    TargetState,
    archive_key,
    file_sha256,
    ls_remote,
    make_s3_client,
    prune,
)

log = logging.getLogger("fetcher")

REFRESH_MIN_INTERVAL_S = 30.0
REFRESH_WAIT_S = LS_REMOTE_TIMEOUT_S + 5
VERIFY_INTERVAL_S = 60
GC_INTERVAL_S = 24 * 3600
PRUNE_INTERVAL_S = 900
GIT_FAILURES_BEFORE_RESET = 3
HEALTHY_POLL_AGE_S = 600
# The longest step of a repo without branches, plus 600 s for its S3 calls, checksums and local git commands.
HEALTHY_STEP_AGE_S = GC_TIMEOUT_S + PIN_FETCH_TIMEOUT_S + ARCHIVE_TIMEOUT_S + 600


class RepoWorker:
    def __init__(
        self, repo: RepoSpec, cfg: Config, store: Store, mirror: Mirror, runner=subprocess.run, clock=time.monotonic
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
        self.pins = {pin_id(repo.full, sha): TargetState(repo, sha=sha) for sha in repo.pins}
        # In the order they get published: explicit branches, release branches from the newest on, pins.
        self.targets = {branch_id(repo.full, b): TargetState(repo, b) for b in repo.branches} | self.pins
        # Whether `targets` holds the release branches, which only ls-remote can tell.
        self.reconciled = not repo.polled
        self.last_poll_attempt: float | None = None
        self.last_step: float | None = None
        self.git_failures = 0
        self.refresh_cond = threading.Condition()
        self.refreshing = False
        self.refresh_gen = 0
        self.last_ls_remote_done: float | None = None
        self.next_verify = clock() + VERIFY_INTERVAL_S
        self.next_gc = clock() + GC_INTERVAL_S
        self.threads: list[threading.Thread] = []

    def key(self, sha: str) -> str:
        return archive_key(self.repo, sha)

    def next_seq(self) -> int:
        with self.lock:
            return next(self._seq)

    def observe(self, target: TargetState, sha: str, seq: int) -> None:
        with self.lock:
            changed = target.observe(sha, seq)
        if changed:
            self.wake.set()

    def reconcile(self, tips: dict[str, str], seq: int) -> None:
        """Apply an ls-remote answer: follow the newest release branches, forget older ones, move every tip."""
        followed = dict.fromkeys([*self.repo.branches, *newest_releases(tips, self.repo.release_limit)])
        with self.lock:
            targets = {}
            for branch in followed:
                id_ = branch_id(self.repo.full, branch)
                targets[id_] = self.targets.get(id_) or TargetState(self.repo, branch)
            for id_ in self.targets.keys() - targets.keys() - self.pins.keys():
                log.info("%s is no longer among the newest release branches", id_)
            self.targets = targets | self.pins
            changed = [targets[branch_id(self.repo.full, b)].observe(tips[b], seq) for b in followed if b in tips]
            self.reconciled = True
        if any(changed):
            self.wake.set()

    def _ls_remote(self) -> None:
        seq = self.next_seq()
        try:
            self.reconcile(ls_remote(self.repo, self.runner), seq)
        except Exception:
            log.exception("%s: ls-remote failed", self.repo.full)
        finally:
            with self.refresh_cond:
                self.last_ls_remote_done = self.clock()

    def needs_refresh(self) -> bool:
        """False for pins alone, and while the last ls-remote finished under REFRESH_MIN_INTERVAL_S ago."""
        if not self.repo.polled:
            return False
        with self.refresh_cond:
            done = self.last_ls_remote_done
            return done is None or self.clock() - done >= REFRESH_MIN_INTERVAL_S

    def refresh(self) -> None:
        """Refresh the branch tips with ls-remote, sharing a call in flight; a no-op until needs_refresh()."""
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
                log.exception("%s: work step failed", self.repo.full)
                stop.wait(self.cfg.poll_interval)
                continue
            self.wake.wait(self.cfg.poll_interval)

    def step(self) -> bool:
        """The checks that are due, then at most one publish attempt. True when it should run again at once."""
        now = self.last_step = self.clock()
        if now >= self.next_verify:
            self.next_verify = now + VERIFY_INTERVAL_S
            if self.verify_all():
                return True
        if self.reconciled and now >= self.next_gc:
            self.next_gc = now + GC_INTERVAL_S
            self._mirror_op(self.mirror.gc, self.active_refs())
        return self.publish_next()

    def publish_next(self) -> bool:
        now = self.clock()
        with self.lock:
            # The longest-waiting retry comes first, so targets that keep failing slowly cannot starve the rest.
            target = min(
                (t for t in self.targets.values() if t.sha != t.published_sha and now >= t.next_retry_at),
                key=lambda t: t.next_retry_at,
                default=None,
            )
            sha = target.sha if target else None
        if target is None:
            return False
        try:
            return self.publish(target, sha)
        except Exception:
            log.exception("%s: publishing %s of %s failed", self.repo.full, sha, target.branch or "a pin")
            self._retry_later(target)
            return True

    def _retry_later(self, target: TargetState) -> None:
        with self.lock:
            target.next_retry_at = self.clock() + self.cfg.poll_interval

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

    def _fetch(self, target: TargetState, sha: str) -> str:
        """Bring the target's commit into the mirror and return its SHA, which for a branch may be newer than `sha`."""
        if target.branch is None:
            if self.repo.polled:
                # Uncounted: a pin GitHub does not have must not cost the branches their mirror again and again.
                return self.mirror.fetch_pin(sha)
            return self._mirror_op(self.mirror.fetch_pin, sha)
        seq = self.next_seq()
        fetched = self._mirror_op(self.mirror.fetch_branch, target.branch)
        self.observe(target, fetched, seq)
        return fetched

    def _fast_path(self, target: TargetState, sha: str) -> bool:
        head = self.store.head(self.key(sha))
        if head is None:
            return False
        log.info("%s: s3 already holds %s", self.repo.full, self.key(sha))
        self.mark_published(target, sha, *head)
        return True

    def publish(self, target: TargetState, sha: str) -> bool:
        """Publish the target's commit. False when it moved on from `sha`, which also sets `wake`."""
        if self._fast_path(target, sha):
            return True
        fetched = self._fetch(target, sha)
        with self.lock:
            newest = target.sha
        if newest != fetched:
            log.info("%s: fetched %s, but %s is already at %s", self.repo.full, fetched, target.branch, newest)
            if newest != sha:
                return False
            self._retry_later(target)
            return True
        if fetched != sha and self._fast_path(target, fetched):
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
        self.mark_published(target, fetched, *head)
        return fetched == sha

    def mark_published(self, target: TargetState, sha: str, digest: str, size: int) -> None:
        with self.lock:
            target.record(sha, digest, size)
            target.next_retry_at = 0.0

    def verify_all(self) -> bool:
        """Verify every published target. True when one must be published again."""
        with self.lock:
            published = [(t, t.published_sha) for t in self.targets.values() if t.published_sha]
        gone = False
        for target, sha in published:
            try:
                gone |= self.verify(target, sha)
            except Exception:
                log.exception("%s: verifying %s failed", self.repo.full, self.key(sha))
        return gone

    def verify(self, target: TargetState, published: str) -> bool:
        """Reconcile with the object in S3. True when it is gone and must be published again."""
        head = self.store.head(self.key(published))
        if head is not None:
            with self.lock:
                drifted = target.published_sha == published and (target.sha256, target.size_bytes) != head
                if drifted:
                    target.record(published, *head)
            if drifted:
                log.warning("%s: %s changed in s3, now sha256 %s (%d bytes)", self.repo.full, published, *head)
            return False
        log.warning("%s: %s is gone from s3, publishing again", self.repo.full, self.key(published))
        with self.lock:
            if target.published_sha == published:
                target.record(None, None, None)
        return True

    def active_keys(self) -> set[str]:
        with self.lock:
            return {self.key(sha) for t in self.targets.values() for sha in (t.sha, t.published_sha) if sha}

    def published_keys(self) -> set[str]:
        with self.lock:
            return {self.key(t.published_sha) for t in self.targets.values() if t.published_sha}

    def active_refs(self) -> set[str]:
        with self.lock:
            return {HEADS + t.branch if t.branch else PIN_REFS + t.sha for t in self.targets.values()}

    def snapshots(self) -> list[dict]:
        with self.lock:
            return [target.snapshot() for target in self.targets.values()]

    def healthy(self) -> bool:
        if self.repo.polled:
            last, limit = self.last_poll_attempt, HEALTHY_POLL_AGE_S
        else:
            last, limit = self.last_step, HEALTHY_STEP_AGE_S
        alive = bool(self.threads) and all(t.is_alive() for t in self.threads)
        return alive and last is not None and self.clock() - last < limit

    def start(self, stop: threading.Event) -> None:
        loops = {"work": self.work_loop} | ({"poll": self.poll_loop} if self.repo.polled else {})
        self.threads = [
            threading.Thread(target=loop, args=(stop,), name=f"{name}-{self.repo.key}", daemon=True)
            for name, loop in loops.items()
        ]
        for thread in self.threads:
            thread.start()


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
    repos = group_by_repo(cfg.entries)
    workers = [RepoWorker(r, cfg, store, Mirror(r, cfg.data_dir, runner, popen), runner) for r in repos]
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
        ", ".join(entry.id for entry in cfg.entries),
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
