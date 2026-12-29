"""fetcher's loops: polling, the worker loop over several targets, health, and S3 renewal and pruning."""

import datetime
import logging
import subprocess
import threading

import fetcher
import pytest
from fetcher_storage import GitError
from test_fetcher import (
    DIGEST,
    MAIN,
    SHA_A,
    SHA_B,
    SHA_C,
    Clock,
    FakeMirror,
    FakeStore,
    ls_remote_runner,
    main_of,
    make_worker,
    see,
    snap,
    tips_runner,
)

PIN = "e" * 40
PIN_2 = "f" * 40
PIN_ID = f"pytorch/pytorch@{PIN}"
RELEASES = "pytorch/pytorch:release/*"
R216, R217 = "pytorch/pytorch:release/2.16", "pytorch/pytorch:release/2.17"


def test_poll_loop_records_the_attempt(tmp_path):
    stop = threading.Event()
    runner = ls_remote_runner([SHA_A])

    def run_then_stop(cmd, **kw):
        stop.set()
        return runner(cmd, **kw)

    worker = make_worker(tmp_path, runner=run_then_stop)
    worker.poll_loop(stop)
    assert main_of(worker).sha == SHA_A
    assert worker.last_poll_attempt == 1000.0


def test_work_loop_logs_failures_and_stops(tmp_path, caplog):
    stop = threading.Event()
    mirror = FakeMirror(tmp_path)
    mirror.errors["main"] = GitError("boom")
    worker = make_worker(tmp_path, mirror=mirror)
    see(worker, SHA_A)
    real_fetch = mirror.fetch_branch
    mirror.fetch_branch = lambda branch: (stop.set(), real_fetch(branch))[1]
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        worker.work_loop(stop)
    assert f"publishing {SHA_A} of main failed" in caplog.text
    assert "GitError: boom" in caplog.text


def test_work_loop_survives_a_failing_gc(tmp_path, caplog):
    stop, clock, mirror = threading.Event(), Clock(), FakeMirror(tmp_path)
    worker = make_worker(tmp_path, mirror=mirror, clock=clock)
    worker.reconciled = True
    clock.t += fetcher.GC_INTERVAL_S

    def gc(keep_refs):
        stop.set()
        raise GitError("gc failed")

    mirror.gc = gc
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        worker.work_loop(stop)
    assert "work step failed" in caplog.text
    assert "GitError: gc failed" in caplog.text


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
    see(worker, SHA_C)
    fetch, waits = mirror.fetch_branch, []

    def fetch_while_ls_remote_answers(branch):
        see(worker, seen_during_fetch)
        return fetch(branch)

    class Wake(threading.Event):
        def wait(self, timeout=None):
            waits.append((timeout, self.is_set()))
            stop.set()
            return self.is_set()

    mirror.fetch_branch, worker.wake = fetch_while_ls_remote_answers, Wake()
    worker.work_loop(stop)
    assert mirror.calls == [("fetch", "main")]
    assert (main_of(worker).sha, main_of(worker).published_sha) == (seen_during_fetch, None)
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


def test_health_of_pins_alone_follows_the_worker_steps(tmp_path):
    clock = Clock()
    worker = make_worker(tmp_path, clock=clock, entries=PIN_ID)
    alive = threading.Event()
    worker.threads = [threading.Thread(target=alive.wait, args=(5,))]
    worker.threads[0].start()
    try:
        assert worker.healthy() is False
        worker.step()
        clock.t += fetcher.HEALTHY_STEP_AGE_S - 1
        assert worker.healthy() is True
        clock.t += 1
        assert worker.healthy() is False
        worker.step()
        assert worker.healthy() is True
    finally:
        alive.set()
        worker.threads[0].join(5)


def test_the_step_health_limit_outlasts_the_longest_step():
    assert fetcher.HEALTHY_STEP_AGE_S > fetcher.GC_TIMEOUT_S + fetcher.PIN_FETCH_TIMEOUT_S + fetcher.ARCHIVE_TIMEOUT_S


@pytest.mark.parametrize(
    ("entries", "names"), [(MAIN, ["work", "poll"]), (RELEASES, ["work", "poll"]), (PIN_ID, ["work"])]
)
def test_only_repos_with_branches_get_a_poll_thread(tmp_path, entries, names):
    stop = threading.Event()
    stop.set()
    worker = make_worker(tmp_path, entries=entries)
    worker.start(stop)
    for thread in worker.threads:
        thread.join(5)
    assert [t.name for t in worker.threads] == [f"{name}-pytorch_pytorch" for name in names]


def drain(worker):
    """Step until the worker has nothing left to do at once."""
    for _ in range(50):
        if not worker.step() and not worker.wake.is_set():
            return
        worker.wake.clear()
    pytest.fail("the worker never goes idle")


def test_pins_alone_are_published_without_ls_remote(tmp_path):
    calls, mirror = [], FakeMirror(tmp_path)
    worker = make_worker(
        tmp_path, mirror=mirror, runner=tips_runner({}, calls), entries=f"{PIN_ID},pytorch/pytorch@{PIN_2}"
    )
    assert (worker.reconciled, worker.needs_refresh()) == (True, False)
    worker.refresh()
    drain(worker)
    assert calls == []
    assert mirror.calls == [("fetch", PIN), ("build", PIN), ("fetch", PIN_2), ("build", PIN_2)]
    state = snap(worker, PIN_ID)
    assert (state["kind"], state["branch"], state["sha"], state["ready"]) == ("pin", None, PIN, True)
    assert state["s3_key"] == f"pytorch_pytorch/{PIN}.tar.gz"


def test_a_pin_in_s3_costs_no_git(tmp_path):
    store, mirror = FakeStore(), FakeMirror(tmp_path)
    store.objects[f"pytorch_pytorch/{PIN}.tar.gz"] = {"digest": DIGEST, "size": 1, "mtime": 0}
    worker = make_worker(tmp_path, store=store, mirror=mirror, entries=PIN_ID)
    drain(worker)
    assert mirror.calls == []
    assert snap(worker, PIN_ID)["ready"] is True


def test_targets_are_published_branches_first_then_releases_then_pins(tmp_path):
    tips = {"release/2.9": SHA_A, "release/2.16": SHA_B, "main": SHA_C, "release/2.7-torchcodec": SHA_A}
    mirror = FakeMirror(tmp_path)
    mirror.tips = tips
    worker = make_worker(tmp_path, mirror=mirror, runner=tips_runner(tips), entries=f"{PIN_ID},{RELEASES}:2,{MAIN}")
    assert worker.reconciled is False
    worker.refresh()
    assert worker.reconciled is True
    assert list(worker.targets) == [MAIN, R216, "pytorch/pytorch:release/2.9", PIN_ID]
    drain(worker)
    assert [c[1] for c in mirror.calls if c[0] == "fetch"] == ["main", "release/2.16", "release/2.9", PIN]
    assert all(s["ready"] for s in worker.snapshots())


def test_a_newly_cut_release_replaces_the_oldest_one(tmp_path):
    tips, clock = {"main": SHA_A, "release/2.16": SHA_B}, Clock()
    worker = make_worker(tmp_path, runner=tips_runner(tips), clock=clock, entries=f"{MAIN},{RELEASES}")
    worker.refresh()
    worker.mark_published(worker.targets[R216], SHA_B, DIGEST, 1)
    tips["release/2.17"] = SHA_C
    clock.t += fetcher.REFRESH_MIN_INTERVAL_S
    worker.refresh()
    assert list(worker.targets) == [MAIN, R217]
    assert worker.active_keys() == {f"pytorch_pytorch/{sha}.tar.gz" for sha in (SHA_A, SHA_C)}
    assert worker.active_refs() == {"refs/heads/main", "refs/heads/release/2.17"}


def test_an_explicit_release_is_one_target_and_outlives_the_glob(tmp_path):
    tips, clock = {"release/2.16": SHA_B}, Clock()
    worker = make_worker(tmp_path, runner=tips_runner(tips), clock=clock, entries=f"{R216},{RELEASES}")
    worker.refresh()
    assert list(worker.targets) == [R216]
    tips["release/2.17"] = SHA_C
    clock.t += fetcher.REFRESH_MIN_INTERVAL_S
    worker.refresh()
    assert list(worker.targets) == [R216, R217]


def test_a_failed_ls_remote_keeps_the_last_targets(tmp_path):
    clock, answers = Clock(), [0, 128]

    def run(cmd, **kw):
        out = f"{SHA_A}\trefs/heads/main\n{SHA_B}\trefs/heads/release/2.16\n"
        return subprocess.CompletedProcess(cmd, answers.pop(0), out, "")

    worker = make_worker(tmp_path, runner=run, clock=clock, entries=f"{MAIN},{RELEASES}")
    worker.refresh()
    before = dict(worker.targets)
    clock.t += fetcher.REFRESH_MIN_INTERVAL_S
    worker.refresh()
    assert answers == []
    assert worker.targets == before
    assert worker.reconciled is True


def test_a_missing_explicit_branch_keeps_its_last_tip(tmp_path):
    tips, clock = {"main": SHA_A, "release/2.16": SHA_B}, Clock()
    worker = make_worker(tmp_path, runner=tips_runner(tips), clock=clock, entries=f"{MAIN},{RELEASES}")
    worker.refresh()
    del tips["main"]
    tips["release/2.16"] = SHA_C
    clock.t += fetcher.REFRESH_MIN_INTERVAL_S
    worker.refresh()
    assert {id_: t.sha for id_, t in worker.targets.items()} == {MAIN: SHA_A, R216: SHA_C}


def test_a_failing_pin_does_not_hold_up_the_rest_or_loop(tmp_path, caplog):
    mirror, clock, store = FakeMirror(tmp_path), Clock(), FakeStore()
    mirror.errors[PIN] = GitError("not our ref")
    entries = f"{PIN_ID},pytorch/pytorch@{PIN_2}"
    worker = make_worker(tmp_path, store=store, mirror=mirror, clock=clock, entries=entries)
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        drain(worker)
    assert "GitError: not our ref" in caplog.text
    assert [c for c in mirror.calls if c[0] == "fetch"] == [("fetch", PIN), ("fetch", PIN_2)]
    assert worker.targets[f"pytorch/pytorch@{PIN_2}"].published_sha == PIN_2
    clock.t += worker.cfg.poll_interval - 1
    drain(worker)
    assert mirror.calls.count(("fetch", PIN)) == 1
    clock.t += 1
    drain(worker)
    assert mirror.calls.count(("fetch", PIN)) == 2
    del mirror.errors[PIN]
    clock.t += worker.cfg.poll_interval
    drain(worker)
    assert worker.targets[PIN_ID].published_sha == PIN


def test_slow_failures_of_the_first_targets_do_not_starve_the_last(tmp_path):
    mirror, clock = FakeMirror(tmp_path), Clock()
    pins = [c * 40 for c in "123"]
    real_fetch = mirror.fetch_pin

    def slow_fetch(sha):
        clock.t += 120
        return real_fetch(sha)

    mirror.fetch_pin = slow_fetch
    mirror.errors = {sha: GitError("timed out") for sha in pins[:2]}
    worker = make_worker(tmp_path, mirror=mirror, clock=clock, entries=",".join(f"pytorch/pytorch@{p}" for p in pins))
    for _ in range(3):
        assert worker.step() is True
    assert worker.targets[f"pytorch/pytorch@{pins[2]}"].published_sha == pins[2]


def test_verify_and_gc_run_while_a_target_keeps_failing(tmp_path):
    mirror, clock, store = FakeMirror(tmp_path), Clock(), FakeStore()
    worker = make_worker(tmp_path, store=store, mirror=mirror, clock=clock, entries=f"{MAIN},{PIN_ID}")
    worker.refresh()
    mirror.errors[PIN] = GitError("not our ref")
    drain(worker)
    store.calls.clear()
    clock.t += fetcher.GC_INTERVAL_S
    assert worker.step() is True
    assert ("head", f"pytorch_pytorch/{SHA_A}.tar.gz") in store.calls
    assert mirror.calls[-2:] == [
        ("gc", frozenset({"refs/heads/main", f"refs/actions-cache/pins/{PIN}"})),
        ("fetch", PIN),
    ]


def test_gc_waits_until_the_release_branches_are_known(tmp_path):
    mirror, clock = FakeMirror(tmp_path), Clock()
    worker = make_worker(tmp_path, mirror=mirror, clock=clock, entries=f"{MAIN},{RELEASES}")
    clock.t += fetcher.GC_INTERVAL_S
    assert worker.step() is False
    assert mirror.calls == []


def test_a_bad_pin_does_not_cost_the_branches_their_mirror(tmp_path):
    mirror, clock = FakeMirror(tmp_path), Clock()
    mirror.errors[PIN] = GitError("not our ref")
    worker = make_worker(tmp_path, mirror=mirror, clock=clock, entries=f"{MAIN},{PIN_ID}")
    pins_only = make_worker(tmp_path, mirror=mirror, clock=clock, entries=PIN_ID)
    for _ in range(4):
        worker.step()
        clock.t += worker.cfg.poll_interval
    assert "remove" not in mirror.calls
    for _ in range(3):
        pins_only.step()
        clock.t += worker.cfg.poll_interval
    assert mirror.calls.count("remove") == 1


def test_one_s3_error_does_not_stop_the_other_verifications(tmp_path, caplog):
    clock, store = Clock(), FakeStore()
    worker = make_worker(tmp_path, store=store, clock=clock, entries=f"{PIN_ID},pytorch/pytorch@{PIN_2}")
    drain(worker)
    store.errors[f"pytorch_pytorch/{PIN}.tar.gz"] = RuntimeError("SlowDown")
    del store.objects[f"pytorch_pytorch/{PIN_2}.tar.gz"]
    clock.t += fetcher.VERIFY_INTERVAL_S
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        drain(worker)
    assert "RuntimeError: SlowDown" in caplog.text
    assert f"pytorch_pytorch/{PIN_2}.tar.gz" in store.objects
    assert worker.targets[PIN_ID].published_sha == PIN
    assert store.calls.count(("head", f"pytorch_pytorch/{PIN}.tar.gz")) == 3


NOW = 1_800_000_000


def ts(hours_ago, now=NOW):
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
    main_of(worker).sha, main_of(worker).published_sha = "6" * 40, "5" * 40
    worker.reconciled = True
    fetcher.prune(store, [worker], 24, now=lambda: NOW)
    deleted = sorted(c[1] for c in store.calls if c[0] == "delete")
    assert deleted == [f"pytorch_pytorch/{c * 40}.tar.gz" for c in "34"]


def put(store, sha, hours_ago):
    key = f"pytorch_pytorch/{sha}.tar.gz"
    store.objects[key] = {"digest": DIGEST, "size": 1, "mtime": ts(hours_ago)}
    return key


def changes(store):
    return sorted(c for c in store.calls if c[0] in {"renew", "delete"})


def test_prune_deletes_nothing_until_the_release_branches_are_known(tmp_path):
    store = FakeStore()
    for c, age in zip("01234", [1, 30, 40, 50, 60], strict=True):
        put(store, c * 40, age)
    worker = make_worker(
        tmp_path,
        store=store,
        runner=tips_runner({"main": "0" * 40, "release/2.16": "4" * 40}),
        entries=f"{MAIN},{RELEASES}",
    )
    fetcher.prune(store, [worker], 24, now=lambda: NOW)
    assert changes(store) == []
    worker.refresh()
    fetcher.prune(store, [worker], 24, now=lambda: NOW)
    assert changes(store) == [("delete", f"pytorch_pytorch/{'3' * 40}.tar.gz")]


def test_prune_renews_published_archives_at_fourteen_days(tmp_path):
    store = FakeStore()
    old, fresh = put(store, PIN, 14 * 24), put(store, PIN_2, 14 * 24 - 1)
    worker = make_worker(tmp_path, store=store, entries=f"{MAIN},{PIN_ID},pytorch/pytorch@{PIN_2}")
    fetcher.prune(store, [worker], 24, now=lambda: NOW)
    assert changes(store) == []
    for pin in (PIN, PIN_2):
        worker.mark_published(worker.targets[f"pytorch/pytorch@{pin}"], pin, DIGEST, 1)
    assert worker.reconciled is False
    fetcher.prune(store, [worker], 24, now=lambda: NOW)
    assert changes(store) == [("renew", old)]
    assert fresh in store.objects


def test_one_failing_key_does_not_stop_the_rest_of_the_prune(tmp_path, caplog):
    store = FakeStore()
    pinned = put(store, PIN, 20 * 24)
    for c, age in zip("0123456", range(30, 37), strict=True):
        put(store, c * 40, age)
    store.errors[f"pytorch_pytorch/{'3' * 40}.tar.gz"] = RuntimeError("AccessDenied")
    store.errors[pinned] = RuntimeError("PreconditionFailed")
    worker = make_worker(tmp_path, store=store, entries=PIN_ID)
    worker.mark_published(worker.targets[PIN_ID], PIN, DIGEST, 1)
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        fetcher.prune(store, [worker], 24, now=lambda: NOW)
    assert "RuntimeError: AccessDenied" in caplog.text
    assert "RuntimeError: PreconditionFailed" in caplog.text
    left = {key.split("/")[1][0] for key in store.objects}
    assert left == {"0", "1", "2", "3", "e"}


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
