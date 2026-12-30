"""fetcher: config and the per-repo state machine (observations, refresh, publish, verify).

The mirror, S3 and the clock are fakes; the loops and prune are in test_fetcher_loops.py, HTTP,
serve() and main() in test_fetcher_http.py.
"""

import hashlib
import logging
import subprocess
import threading
import time
from pathlib import Path

import fetcher
import pytest
from fetcher_specs import group_by_repo, parse_entries
from fetcher_storage import GitError

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
DIGEST = "d" * 64
MAIN = "pytorch/pytorch:main"
REPO = group_by_repo(parse_entries(MAIN))[0]
ENV = {
    "ACTIONS_CACHE_BUCKET": "pytorch-actions-cache-meta-prod-aws-ue1",
    "AWS_REGION": "us-east-1",
    "ACTIONS_CACHE_REPOS": "pytorch/pytorch:main,pytorch/test-infra:main",
}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeStore:
    bucket = "bkt"

    def __init__(self):
        self.objects = {}
        self.calls = []
        self.upload_digest = None
        self.list_error = None
        self.errors = {}

    def _raise_for(self, key):
        if key in self.errors:
            raise self.errors[key]

    def head(self, key):
        self.calls.append(("head", key))
        self._raise_for(key)
        obj = self.objects.get(key)
        return (obj["digest"], obj["size"]) if obj else None

    def upload(self, path, key, digest, sha):
        self.calls.append(("upload", key, digest, sha))
        assert Path(path).is_file()
        self.objects[key] = {"digest": self.upload_digest or digest, "size": Path(path).stat().st_size, "mtime": 0}

    def presign(self, key):
        return f"https://bkt.s3.us-east-1.amazonaws.com/{key}?X-Amz-Signature=x"

    def list(self, prefix):
        if self.list_error:
            raise self.list_error
        return [(k, o["mtime"]) for k, o in self.objects.items() if k.startswith(prefix)]

    def renew(self, key):
        self.calls.append(("renew", key))
        self._raise_for(key)

    def delete(self, key):
        self.calls.append(("delete", key))
        self._raise_for(key)
        del self.objects[key]


class FakeMirror:
    """`tips` overrides `fetch_sha` per branch; `errors` fails the fetch of a branch or pin."""

    def __init__(self, tmp_path, fetch_sha=SHA_A):
        self.tmp_path = tmp_path
        self.fetch_sha = fetch_sha
        self.tips = {}
        self.errors = {}
        self.calls = []

    def _fetch(self, what):
        self.calls.append(("fetch", what))
        if what in self.errors:
            raise self.errors[what]

    def fetch_branch(self, branch):
        self._fetch(branch)
        return self.tips.get(branch, self.fetch_sha)

    def fetch_pin(self, sha):
        self._fetch(sha)
        return sha

    def build_archive(self, sha):
        self.calls.append(("build", sha))
        path = self.tmp_path / f"{sha}.tmp"
        path.write_bytes(b"archive-bytes")
        return path

    def gc(self, keep_refs):
        self.calls.append(("gc", frozenset(keep_refs)))

    def remove(self):
        self.calls.append("remove")


def make_config(tmp_path, **kw):
    values = {
        "entries": parse_entries(MAIN),
        "bucket": "bkt",
        "region": "us-east-1",
        "poll_interval": 10,
        "retention_hours": 24,
        "data_dir": tmp_path,
        "port": 0,
    }
    return fetcher.Config(**{**values, **kw})


def ls_remote_runner(sha_holder, calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, f"{sha_holder[0]}\trefs/heads/main\n", "")

    return run


def tips_runner(tips, calls=None):
    """`git ls-remote` against a repo whose branches are the live dict `tips`."""

    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "".join(f"{s}\trefs/heads/{b}\n" for b, s in tips.items()), "")

    return run


def make_worker(tmp_path, store=None, mirror=None, runner=None, clock=None, entries=MAIN):
    return fetcher.RepoWorker(
        group_by_repo(parse_entries(entries))[0],
        make_config(tmp_path),
        store or FakeStore(),
        mirror or FakeMirror(tmp_path),
        runner or ls_remote_runner([SHA_A]),
        clock or Clock(),
    )


def main_of(worker):
    return worker.targets[MAIN]


def see(worker, sha):
    worker.observe(main_of(worker), sha, worker.next_seq())


def snap(worker, id_=MAIN):
    return next(s for s in worker.snapshots() if s["id"] == id_)


def test_config_defaults():
    cfg = fetcher.load_config(ENV)
    assert [e.id for e in cfg.entries] == ["pytorch/pytorch:main", "pytorch/test-infra:main"]
    assert (cfg.bucket, cfg.region) == ("pytorch-actions-cache-meta-prod-aws-ue1", "us-east-1")
    assert (cfg.poll_interval, cfg.retention_hours, cfg.data_dir, cfg.port) == (30, 24, Path("/data"), 8080)


def test_config_overrides():
    env = {k: v for k, v in ENV.items() if k != "AWS_REGION"}
    env |= {"AWS_DEFAULT_REGION": "us-east-2", "POLL_INTERVAL_SECONDS": "5", "RETENTION_HOURS": "48"}
    env |= {"DATA_DIR": "/var/cache", "PORT": "9000"}
    cfg = fetcher.load_config(env)
    assert (cfg.region, cfg.poll_interval, cfg.retention_hours, cfg.data_dir, cfg.port) == (
        "us-east-2",
        5,
        48,
        Path("/var/cache"),
        9000,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ACTIONS_CACHE_BUCKET", ""),
        ("ACTIONS_CACHE_BUCKET", "Bad_Bucket"),
        ("ACTIONS_CACHE_BUCKET", "a..b"),
        ("AWS_REGION", ""),
        ("AWS_REGION", "us-east-1/../x"),
        ("ACTIONS_CACHE_REPOS", ""),
        ("ACTIONS_CACHE_REPOS", "pytorch/pytorch"),
        ("POLL_INTERVAL_SECONDS", "0"),
        ("POLL_INTERVAL_SECONDS", "ten"),
        ("RETENTION_HOURS", "-1"),
        ("PORT", "70000"),
        ("DATA_DIR", "relative/dir"),
    ],
)
def test_config_refuses(name, value):
    with pytest.raises(ValueError, match="repo" if name == "ACTIONS_CACHE_REPOS" else name):
        fetcher.load_config({**ENV, name: value})


def test_observations_only_move_forward(tmp_path):
    worker = make_worker(tmp_path)
    older, newer = worker.next_seq(), worker.next_seq()
    worker.observe(main_of(worker), SHA_B, newer)
    assert worker.wake.is_set()
    worker.wake.clear()
    worker.observe(main_of(worker), SHA_A, older)
    assert main_of(worker).sha == SHA_B
    assert not worker.wake.is_set()
    see(worker, SHA_B)
    assert not worker.wake.is_set()
    assert main_of(worker).updated_at is not None


def test_refresh_reuses_the_answer_for_the_minimum_interval(tmp_path):
    calls, holder, clock = [], [SHA_A], Clock()
    worker = make_worker(tmp_path, runner=ls_remote_runner(holder, calls), clock=clock)
    assert worker.needs_refresh() is True
    worker.refresh()
    assert main_of(worker).sha == SHA_A
    assert calls[0][:2] == ["git", "ls-remote"]
    holder[0] = SHA_B
    clock.t += fetcher.REFRESH_MIN_INTERVAL_S - 1
    assert worker.needs_refresh() is False
    worker.refresh()
    assert (len(calls), main_of(worker).sha) == (1, SHA_A)
    clock.t += 1
    assert worker.needs_refresh() is True
    worker.refresh()
    assert (len(calls), main_of(worker).sha) == (2, SHA_B)


def test_refresh_failure_is_logged_and_keeps_state(tmp_path, caplog):
    def fail(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to access")

    worker = make_worker(tmp_path, runner=fail)
    main_of(worker).sha = SHA_A
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        worker.refresh()
    assert main_of(worker).sha == SHA_A
    assert worker.last_ls_remote_done is not None
    assert "ls-remote failed" in caplog.text
    assert "unable to access" in caplog.text


class CountingCondition(threading.Condition):
    def __init__(self):
        super().__init__()
        self.waiters = 0

    def wait_for(self, predicate, timeout=None):
        self.waiters += 1
        return super().wait_for(predicate, timeout)


def test_concurrent_refreshes_share_one_ls_remote(tmp_path):
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow(cmd, **kw):
        calls.append(cmd)
        entered.set()
        assert release.wait(5)
        return subprocess.CompletedProcess(cmd, 0, f"{SHA_B}\trefs/heads/main\n", "")

    worker = make_worker(tmp_path, runner=slow)
    worker.refresh_cond = CountingCondition()
    threads = [threading.Thread(target=worker.refresh) for _ in range(8)]
    threads[0].start()
    assert entered.wait(5)
    for thread in threads[1:]:
        thread.start()
    deadline = time.monotonic() + 5
    while worker.refresh_cond.waiters < 7 and time.monotonic() < deadline:
        time.sleep(0.001)
    release.set()
    for thread in threads:
        thread.join(5)
    assert len(calls) == 1
    assert main_of(worker).sha == SHA_B
    assert worker.wake.is_set()


def test_restart_fast_path_takes_the_object_in_s3(tmp_path):
    store = FakeStore()
    store.objects[f"pytorch_pytorch/{SHA_A}.tar.gz"] = {"digest": DIGEST, "size": 42, "mtime": 0}
    mirror = FakeMirror(tmp_path)
    worker = make_worker(tmp_path, store=store, mirror=mirror)
    see(worker, SHA_A)
    assert worker.step() is True
    assert mirror.calls == []
    state = snap(worker)
    assert state["ready"] is True
    assert (state["published_sha"], state["sha256"], state["size_bytes"]) == (SHA_A, DIGEST, 42)
    assert state["s3_key"] == f"pytorch_pytorch/{SHA_A}.tar.gz"
    assert worker.step() is False


def test_publish_builds_uploads_and_reads_back(tmp_path):
    store, mirror = FakeStore(), FakeMirror(tmp_path)
    store.upload_digest = "e" * 64
    worker = make_worker(tmp_path, store=store, mirror=mirror)
    see(worker, SHA_A)
    assert worker.step() is True
    key = f"pytorch_pytorch/{SHA_A}.tar.gz"
    assert mirror.calls == [("fetch", "main"), ("build", SHA_A)]
    upload = next(c for c in store.calls if c[0] == "upload")
    assert upload[1:] == (key, hashlib.sha256(b"archive-bytes").hexdigest(), SHA_A)
    assert (main_of(worker).published_sha, main_of(worker).sha256, main_of(worker).size_bytes) == (
        SHA_A,
        "e" * 64,
        len(b"archive-bytes"),
    )
    assert not (tmp_path / f"{SHA_A}.tmp").exists()


def test_publish_without_metadata_after_upload_fails_and_cleans_up(tmp_path, caplog):
    store, mirror = FakeStore(), FakeMirror(tmp_path)
    store.head = lambda key: None
    worker = make_worker(tmp_path, store=store, mirror=mirror)
    see(worker, SHA_A)
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        assert worker.step() is True
    assert "no archive-sha256" in caplog.text
    assert main_of(worker).published_sha is None
    assert not (tmp_path / f"{SHA_A}.tmp").exists()


def test_a_newer_fetched_tip_is_published_and_becomes_the_target(tmp_path):
    mirror = FakeMirror(tmp_path, fetch_sha=SHA_B)
    worker = make_worker(tmp_path, mirror=mirror)
    see(worker, SHA_A)
    assert worker.step() is False
    assert (main_of(worker).sha, main_of(worker).published_sha) == (SHA_B, SHA_B)
    assert snap(worker)["ready"] is True


def test_a_fetched_tip_already_in_s3_is_not_rebuilt(tmp_path):
    store, mirror = FakeStore(), FakeMirror(tmp_path, fetch_sha=SHA_B)
    store.objects[f"pytorch_pytorch/{SHA_B}.tar.gz"] = {"digest": DIGEST, "size": 7, "mtime": 0}
    worker = make_worker(tmp_path, store=store, mirror=mirror)
    see(worker, SHA_A)
    assert worker.step() is False
    assert mirror.calls == [("fetch", "main")]
    assert main_of(worker).published_sha == SHA_B


def test_a_newer_target_during_a_build_is_published_next(tmp_path):
    mirror = FakeMirror(tmp_path)
    worker = make_worker(tmp_path, mirror=mirror)
    see(worker, SHA_A)
    build = mirror.build_archive

    def build_while_main_moves(sha):
        see(worker, SHA_C)
        mirror.fetch_sha = SHA_C
        return build(sha)

    mirror.build_archive = build_while_main_moves
    assert worker.step() is True
    assert (main_of(worker).sha, main_of(worker).published_sha, snap(worker)["ready"]) == (SHA_C, SHA_A, False)
    mirror.build_archive = build
    assert worker.step() is True
    assert (main_of(worker).published_sha, snap(worker)["ready"]) == (SHA_C, True)


def test_three_git_failures_recreate_the_mirror(tmp_path):
    mirror, clock = FakeMirror(tmp_path), Clock()
    mirror.errors["main"] = GitError("fetch failed")
    worker = make_worker(tmp_path, mirror=mirror, clock=clock)
    see(worker, SHA_A)

    def attempt():
        clock.t += worker.cfg.poll_interval
        return worker.step()

    assert (attempt(), attempt()) == (True, True)
    assert "remove" not in mirror.calls
    attempt()
    assert mirror.calls.count("remove") == 1
    assert worker.git_failures == 0
    attempt()
    assert worker.git_failures == 1
    del mirror.errors["main"]
    attempt()
    assert (worker.git_failures, main_of(worker).published_sha) == (0, SHA_A)


def test_verify_follows_the_object_in_s3_and_republishes_a_missing_one(tmp_path, caplog):
    store, clock = FakeStore(), Clock()
    worker = make_worker(tmp_path, store=store, clock=clock)
    see(worker, SHA_A)
    assert worker.step() is True
    clock.t += fetcher.VERIFY_INTERVAL_S
    assert worker.step() is False
    store.objects[f"pytorch_pytorch/{SHA_B}.tar.gz"] = {"digest": "e" * 64, "size": 9, "mtime": 0}
    assert worker.verify(main_of(worker), SHA_B) is False
    assert (main_of(worker).published_sha, main_of(worker).sha256) == (
        SHA_A,
        store.objects[f"pytorch_pytorch/{SHA_A}.tar.gz"]["digest"],
    )
    store.objects[f"pytorch_pytorch/{SHA_A}.tar.gz"] = {"digest": "f" * 64, "size": 5, "mtime": 0}
    clock.t += fetcher.VERIFY_INTERVAL_S
    with caplog.at_level(logging.WARNING, logger="fetcher"):
        assert worker.step() is False
    assert (main_of(worker).published_sha, main_of(worker).sha256, main_of(worker).size_bytes) == (SHA_A, "f" * 64, 5)
    assert "changed in s3" in caplog.text
    store.objects.clear()
    clock.t += fetcher.VERIFY_INTERVAL_S
    assert worker.step() is True
    assert main_of(worker).published_sha is None
    assert snap(worker)["s3_key"] is None
    assert worker.step() is True
    assert f"pytorch_pytorch/{SHA_A}.tar.gz" in store.objects


def test_gc_runs_once_a_day(tmp_path):
    mirror, clock = FakeMirror(tmp_path), Clock()
    worker = make_worker(tmp_path, mirror=mirror, clock=clock)
    worker.refresh()
    assert worker.step() is True
    mirror.calls.clear()
    assert worker.step() is False
    clock.t += fetcher.GC_INTERVAL_S
    assert worker.step() is False
    assert worker.step() is False
    assert mirror.calls == [("gc", frozenset({"refs/heads/main"}))]
