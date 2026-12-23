"""fetcher's background loops: polling, the publish worker loop, health, and S3 pruning."""

import datetime
import logging
import threading

import fetcher
import pytest
from fetcher_storage import GitError
from test_fetcher import DIGEST, SHA_A, SHA_B, SHA_C, Clock, FakeMirror, FakeStore, ls_remote_runner, make_worker


def test_poll_loop_records_the_attempt(tmp_path):
    stop = threading.Event()
    runner = ls_remote_runner([SHA_A])

    def run_then_stop(cmd, **kw):
        stop.set()
        return runner(cmd, **kw)

    worker = make_worker(tmp_path, runner=run_then_stop)
    worker.poll_loop(stop)
    assert worker.sha == SHA_A
    assert worker.last_poll_attempt == 1000.0


def test_work_loop_logs_failures_and_stops(tmp_path, caplog):
    stop = threading.Event()
    mirror = FakeMirror(tmp_path)
    mirror.fetch_error = GitError("boom")
    worker = make_worker(tmp_path, mirror=mirror)
    worker.observe(SHA_A, worker.next_seq())
    real_fetch = mirror.fetch
    mirror.fetch = lambda: (stop.set(), real_fetch())[1]
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        worker.work_loop(stop)
    assert "publish step failed" in caplog.text
    assert "GitError: boom" in caplog.text


def test_work_loop_runs_again_after_progress_and_waits_when_idle(tmp_path):
    stop, worker = threading.Event(), make_worker(tmp_path)
    results = iter([True, False])

    def step():
        result = next(results)
        if not result:
            stop.set()
            worker.wake.set()
        return result

    worker.step = step
    worker.work_loop(stop)
    assert next(results, "done") == "done"


@pytest.mark.parametrize(("seen_during_fetch", "runs_again_at_once"), [(SHA_C, False), (SHA_B, True)])
def test_a_fetch_superseded_meanwhile_is_not_built(tmp_path, seen_during_fetch, runs_again_at_once):
    stop, mirror = threading.Event(), FakeMirror(tmp_path, fetch_sha=SHA_A)
    worker = make_worker(tmp_path, mirror=mirror)
    worker.observe(SHA_C, worker.next_seq())
    fetch, waits = mirror.fetch, []

    def fetch_while_ls_remote_answers():
        worker.observe(seen_during_fetch, worker.next_seq())
        return fetch()

    class Wake(threading.Event):
        def wait(self, timeout=None):
            waits.append((timeout, self.is_set()))
            stop.set()
            return self.is_set()

    mirror.fetch, worker.wake = fetch_while_ls_remote_answers, Wake()
    worker.work_loop(stop)
    assert mirror.calls == ["fetch"]
    assert (worker.sha, worker.published_sha) == (seen_during_fetch, None)
    assert waits == [(worker.cfg.poll_interval, runs_again_at_once)]


def test_health_needs_live_threads_and_a_recent_poll(tmp_path):
    clock = Clock()
    worker = make_worker(tmp_path, clock=clock)
    assert worker.healthy() is False
    stop = threading.Event()
    stop.set()
    worker.start(stop)
    for thread in worker.threads:
        thread.join(5)
    worker.last_poll_attempt = clock.t
    assert worker.healthy() is False
    alive = threading.Event()
    worker.threads = [threading.Thread(target=alive.wait, args=(5,))]
    worker.threads[0].start()
    try:
        assert worker.healthy() is True
        clock.t += fetcher.HEALTHY_POLL_AGE_S
        assert worker.healthy() is False
    finally:
        alive.set()
        worker.threads[0].join(5)


def ts(hours_ago, now=1_800_000_000):
    return datetime.datetime.fromtimestamp(now - hours_ago * 3600, datetime.UTC)


def test_prune_keeps_newest_three_and_active_keys(tmp_path):
    store = FakeStore()
    keys = {
        f"pytorch_pytorch/{c * 40}.tar.gz": age for c, age in zip("0123456", [1, 30, 40, 50, 60, 70, 80], strict=True)
    }
    for key, age in keys.items():
        store.objects[key] = {"digest": DIGEST, "size": 1, "mtime": ts(age)}
    store.objects["pytorch_pytorch-other/x.tar.gz"] = {"digest": DIGEST, "size": 1, "mtime": ts(99)}
    worker = make_worker(tmp_path, store=store)
    worker.sha, worker.published_sha = "6" * 40, "5" * 40
    fetcher.prune(store, [worker], 24, now=lambda: 1_800_000_000)
    deleted = sorted(c[1] for c in store.calls if c[0] == "delete")
    assert deleted == [f"pytorch_pytorch/{c * 40}.tar.gz" for c in "34"]


def test_prune_failure_is_logged(tmp_path, caplog):
    store = FakeStore()
    store.list_error = RuntimeError("AccessDenied")
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        fetcher.prune(store, [make_worker(tmp_path, store=store)], 24)
    assert "prune failed" in caplog.text


def test_prune_loop_runs_each_interval_until_stopped(tmp_path, monkeypatch):
    stop, runs = threading.Event(), []
    monkeypatch.setattr(fetcher, "PRUNE_INTERVAL_S", 0)
    monkeypatch.setattr(fetcher, "prune", lambda *a: (runs.append(a), stop.set()))
    fetcher.prune_loop("store", ["w"], 24, stop)
    assert runs == [("store", ["w"], 24)]
