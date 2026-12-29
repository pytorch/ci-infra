"""Tests for sync: archive download and verification, the node lock, view links, pruning and the run loop."""

import email.message
import fcntl
import hashlib
import io
import json
import logging
import os
import time
import urllib.error
import urllib.request
from unittest import mock

import pytest
import sync
from test_sync import (
    DATA,
    FETCHER,
    KEY,
    MAIN,
    SHA,
    SHA2,
    SPEC,
    TEST_INFRA_MAIN,
    FakeResponse,
    archive_response,
    cache_cfg,
    entry,
    http_error,
    install_clock,
    install_net,
    make_cfg,
)

DIGEST = hashlib.sha256(DATA).hexdigest()
RELEASES = "pytorch/pytorch:release/*"
RELEASE = "pytorch/pytorch:release/2.16"
TOOL = "actions/tool"
TOOL_SHAS = [str(i) * 40 for i in range(1, 7)]
PINS = [f"{TOOL}@{sha}" for sha in TOOL_SHAS]


@pytest.fixture
def clock(monkeypatch):
    return install_clock(monkeypatch)


@pytest.fixture
def net(monkeypatch):
    return install_net(monkeypatch)


@pytest.fixture
def cfg(tmp_path):
    return cache_cfg(tmp_path)


def parsed(cfg_, **overrides):
    return sync.parse_entry(cfg_, SPEC, entry(**overrides))


def final_path(cfg_, sha=SHA, key=KEY):
    return cfg_.cache_dir / key / f"{sha}.tar.gz"


def write_file(path, data=DATA, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def cached(cfg_, key=KEY):
    return sorted(p.name.removesuffix(".tar.gz") for p in (cfg_.cache_dir / key).iterdir())


def linked(cfg_, key=KEY):
    view = cfg_.view_dir / key
    names = sorted(p.name.removesuffix(".tar.gz") for p in view.iterdir()) if view.exists() else []
    assert all((view / f"{name}.tar.gz").read_bytes() == DATA for name in names)
    return names


def pins(count):
    return {f"{TOOL}@{sha}": entry(repo=TOOL, sha=sha, branch=None) for sha in TOOL_SHAS[:count]}


def slow_archive(clock_, seconds):
    def on_read():
        clock_.now += seconds

    return lambda: archive_response(on_read=on_read)


def tmp_files(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.startswith(".tmp."))


class OtherPodLock:
    def __init__(self, cache_dir):
        self.fd = os.open(cache_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


@pytest.fixture
def other_lock(cfg):
    lock = OtherPodLock(cfg.cache_dir)
    yield lock
    lock.release()


def lock_is_free(cfg_):
    fd = os.open(cfg_.cache_dir / ".lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


class TestEnsureArchive:
    def test_warm_hit_needs_no_network_and_no_lock(self, cfg, clock, net, other_lock):
        final = write_file(final_path(cfg))
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110) == ("warm", final)
        assert net.calls == []
        assert clock.sleeps == []

    def test_warm_corrupt_file_is_replaced(self, cfg, clock, net):
        write_file(final_path(cfg), b"x" * len(DATA))
        net.archives = [archive_response()]
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)[0] == "downloaded"
        assert final_path(cfg).read_bytes() == DATA

    def test_symlinked_final_is_replaced_by_a_regular_file(self, cfg, tmp_path, clock, net):
        outside = write_file(tmp_path / "outside.tar.gz")
        final_path(cfg).parent.mkdir(parents=True)
        final_path(cfg).symlink_to(outside)
        net.archives = [archive_response()]
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)[0] == "downloaded"
        assert not final_path(cfg).is_symlink()
        assert outside.read_bytes() == DATA

    def test_waits_for_the_lock_then_downloads(self, cfg, clock, net, other_lock):
        clock.on_sleep = lambda c: other_lock.release() if len(c.sleeps) == 3 else None
        net.archives = [archive_response()]
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)[0] == "downloaded"
        assert clock.sleeps == [0.2, 0.2, 0.2]
        assert lock_is_free(cfg)

    def test_another_pod_finished_while_waiting(self, cfg, clock, net, other_lock):
        def finish(c):
            write_file(final_path(cfg))
            other_lock.release()

        clock.on_sleep = finish
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)[0] == "warm"
        assert net.archive_calls() == []

    def test_archive_removed_during_the_unlocked_check_takes_the_lock(self, cfg, clock, net, other_lock, monkeypatch):
        write_file(final_path(cfg))
        hashed = mock.Mock(side_effect=[FileNotFoundError("removed by another pod"), DIGEST])
        monkeypatch.setattr(sync, "file_sha256", hashed)
        clock.on_sleep = lambda c: other_lock.release()
        assert sync.ensure_archive(cfg, parsed(cfg), clock.now + 110) == ("warm", final_path(cfg))
        assert hashed.call_count == 2
        assert clock.sleeps == [0.2]
        assert net.archive_calls() == []

    def test_lock_never_released(self, cfg, clock, net, other_lock):
        with pytest.raises(sync.ArchiveError, match="lock not acquired"):
            sync.ensure_archive(cfg, parsed(cfg), clock.now + 5)
        assert clock.now == pytest.approx(1005.0)
        assert net.archive_calls() == []

    def test_repo_dir_resolving_outside_the_cache_is_rejected(self, cfg, tmp_path, clock, net):
        (tmp_path / "elsewhere").mkdir()
        (cfg.cache_dir / KEY).symlink_to(tmp_path / "elsewhere")
        with pytest.raises(sync.ArchiveError, match="resolves outside"):
            sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)
        assert list((tmp_path / "elsewhere").iterdir()) == []


class TestDownload:
    def test_success(self, cfg, clock, net):
        net.archives = [archive_response(sha256=DIGEST.upper())]
        sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)
        assert final_path(cfg).stat().st_mode & 0o777 == 0o644
        assert tmp_files(cfg.cache_dir / KEY) == []
        assert net.archive_calls() == [entry()["url"]]
        assert lock_is_free(cfg)

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            (FakeResponse(DATA), "header missing or different"),
            (archive_response(sha256="0" * 64), "header missing or different"),
            (archive_response(DATA[:-1], sha256=DIGEST), "size mismatch"),
            (archive_response(DATA + b"x", sha256=DIGEST), "size mismatch"),
            (archive_response(b"y" * len(DATA), sha256=DIGEST), "sha256 mismatch"),
            (archive_response(status=206), "HTTP 206"),
            (http_error(500), "HTTP 500"),
            (http_error(302), "HTTP 302"),
        ],
    )
    def test_rejected(self, cfg, clock, net, response, message):
        net.archives = [response]
        with pytest.raises(sync.ArchiveError, match=message):
            sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)
        assert not final_path(cfg).exists()
        assert tmp_files(cfg.cache_dir / KEY) == []
        assert lock_is_free(cfg)

    @pytest.mark.parametrize("response", [http_error(403), http_error(404), FakeResponse(status=404)])
    def test_not_published_yet(self, cfg, clock, net, response):
        net.archives = [response]
        with pytest.raises(sync.RetryLater):
            sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)
        assert lock_is_free(cfg)

    def test_redirects_are_not_followed(self):
        headers = email.message.Message()
        headers["Location"] = "https://evil.example.com/archive.tar.gz"
        request = urllib.request.Request("https://example.invalid/archive.tar.gz")
        assert sync._NoRedirect().http_error_302(request, io.BytesIO(), 302, "Found", headers) is None

    def test_deadline_reached_while_reading(self, cfg, clock, net):
        def slow():
            clock.now += 200

        net.archives = [archive_response(on_read=slow)]
        with pytest.raises(sync.ArchiveError, match="deadline reached during download"):
            sync.ensure_archive(cfg, parsed(cfg), clock.now + 110)
        assert not final_path(cfg).exists()
        assert tmp_files(cfg.cache_dir / KEY) == []


class TestLink:
    def test_replaces_an_existing_link_atomically(self, cfg, monkeypatch):
        final = write_file(final_path(cfg))
        view = cfg.view_dir / KEY
        view.mkdir(parents=True)
        (view / f"{SHA}.tar.gz").symlink_to("/nonexistent/old.tar.gz")
        (view / f".tmp.{SHA}.{os.getpid()}").symlink_to("/nonexistent/stale")
        replaced = []
        real_replace = os.replace

        def recording_replace(src, dst):
            replaced.append((os.readlink(src), os.fspath(dst)))
            real_replace(src, dst)

        monkeypatch.setattr(sync.os, "replace", recording_replace)
        sync.link(cfg, parsed(cfg), final)
        target = view / f"{SHA}.tar.gz"
        assert replaced == [(os.fspath(final), os.fspath(target))]
        assert os.readlink(target) == os.fspath(final)
        assert target.resolve().is_relative_to(cfg.cache_dir.resolve())
        assert target.read_bytes() == DATA
        assert tmp_files(view) == []


class TestPrune:
    def test_keeps_linked_and_newest_three(self, cfg, clock):
        now = time.time()
        repo_dir = cfg.cache_dir / KEY
        shas = [str(i) * 40 for i in range(1, 7)]
        for i, sha in enumerate(shas):
            write_file(repo_dir / f"{sha}.tar.gz", mtime=now - 1000 + i)
        write_file(repo_dir / ".tmp.old.1", mtime=now - 3600)
        write_file(repo_dir / ".tmp.fresh.2", mtime=now - 60)
        write_file(repo_dir / "notes.txt", mtime=now - 9999)
        (repo_dir / "sub").mkdir()
        other = write_file(cfg.cache_dir / "pytorch_vision" / f"{'9' * 40}.tar.gz", mtime=now - 9999)
        sync.prune(cfg, {KEY: {shas[0]}}, {MAIN: entry(sha=shas[5])}, clock.now + 110)
        expected = sorted([*(f"{s}.tar.gz" for s in (shas[0], *shas[3:])), ".tmp.fresh.2", "notes.txt", "sub"])
        assert sorted(p.name for p in repo_dir.iterdir()) == expected
        assert other.exists()
        assert lock_is_free(cfg)

    def test_keeps_every_commit_the_state_names_for_the_repo(self, cfg, clock):
        shas = [str(i) * 40 for i in range(1, 9)]
        for i, sha in enumerate(shas):
            write_file(final_path(cfg, sha), mtime=time.time() - 1000 + i)
        state = {
            MAIN: entry(sha=shas[0], published=shas[1]),
            RELEASE: entry(sha=shas[2], published_sha=["x"]),
            "junk": entry(sha=None, published_sha={}),
            "list": [],
            TEST_INFRA_MAIN: entry(repo="pytorch/test-infra", sha=shas[3]),
        }
        sync.prune(cfg, {}, state, clock.now + 110)
        assert cached(cfg) == sorted([*shas[:3], *shas[5:]])

    @pytest.mark.parametrize(
        "state",
        [
            {},
            {MAIN: entry()},
            {RELEASE: entry(sha=SHA2)},
            {MAIN: entry(), RELEASE: entry(sha=None)},
            {MAIN: entry(sha=None), RELEASE: entry(sha=SHA2)},
            {MAIN: entry(), RELEASE: "junk"},
        ],
    )
    def test_deletes_nothing_of_a_repo_with_a_branch_the_state_does_not_name(self, tmp_path, clock, state):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES))
        for i in range(6):
            write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 1000 + i)
        stale = write_file(cfg.cache_dir / KEY / ".tmp.dead.1", mtime=time.time() - 3600)
        sync.prune(cfg, {}, state, clock.now + 110)
        assert cached(cfg) == [str(i) * 40 for i in range(6)]
        assert not stale.exists()

    def test_keeps_configured_pins_the_state_does_not_name(self, tmp_path, clock):
        cfg = make_cfg(tmp_path, entries=PINS[:2])
        for i, sha in enumerate(TOOL_SHAS):
            write_file(final_path(cfg, sha, "actions_tool"), mtime=time.time() - 1000 + i)
        sync.prune(cfg, {}, {}, clock.now + 110)
        assert cached(cfg, "actions_tool") == [*TOOL_SHAS[:2], *TOOL_SHAS[3:]]

    def test_symlinked_or_missing_repo_dirs_are_left_alone(self, tmp_path, clock):
        cfg = make_cfg(tmp_path, entries=(MAIN, TEST_INFRA_MAIN))
        outside = tmp_path / "outside"
        for i in range(5):
            write_file(outside / f"{str(i) * 40}.tar.gz")
        cfg.cache_dir.mkdir()
        (cfg.cache_dir / KEY).symlink_to(outside)
        state = {MAIN: entry(), TEST_INFRA_MAIN: entry(repo="pytorch/test-infra")}
        sync.prune(cfg, {}, state, clock.now + 110)
        assert len(list(outside.iterdir())) == 5

    def test_skipped_when_the_lock_is_busy(self, cfg, clock, other_lock, caplog):
        for i in range(5):
            write_file(cfg.cache_dir / KEY / f"{str(i) * 40}.tar.gz")
        with caplog.at_level(logging.WARNING):
            sync.prune(cfg, {}, {}, clock.now)
        assert len(list((cfg.cache_dir / KEY).iterdir())) == 5
        assert "skipping prune" in caplog.text


class TestRun:
    def test_fetcher_unreachable(self, cfg, clock, net, caplog):
        net.states = [urllib.error.URLError("refused")]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {MAIN: "error: fetcher unreachable"}
        assert not cfg.view_dir.exists()
        assert clock.now - 1000.0 <= 3.0
        assert f"repo={MAIN} sha=- outcome=error: fetcher unreachable seconds=" in caplog.text

    def test_download_and_summary_line(self, cfg, clock, net, caplog):
        net.states = [{MAIN: entry()}]
        net.archives = [archive_response()]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {MAIN: "downloaded"}
        assert f"repo={MAIN} sha={SHA} outcome=downloaded seconds=0.0" in caplog.text
        assert (cfg.view_dir / KEY / f"{SHA}.tar.gz").read_bytes() == DATA

    def test_not_ready_then_ready(self, cfg, clock, net):
        net.states = [{}, {MAIN: entry(sha=SHA, published=SHA2)}, {MAIN: entry()}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {MAIN: "downloaded"}
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER, FETCHER]
        assert clock.sleeps == [2.0, 2.0]

    def test_newer_sha_adopted_while_waiting(self, cfg, clock, net):
        net.states = [{MAIN: entry(sha=SHA, published=SHA2)}, {MAIN: entry(sha=SHA2, published=SHA2)}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {MAIN: "downloaded"}
        assert (cfg.view_dir / KEY / f"{SHA2}.tar.gz").exists()
        assert not (cfg.view_dir / KEY / f"{SHA}.tar.gz").exists()

    def test_deadline_with_nothing_ready(self, tmp_path, clock, net, caplog):
        cfg = make_cfg(tmp_path, wait=10)
        net.states = [{MAIN: entry(sha=SHA, published=SHA2)}]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {MAIN: "not ready"}
        assert clock.now == pytest.approx(1010.0)
        assert not (cfg.view_dir / KEY).exists()
        assert f"repo={MAIN} sha={SHA} outcome=not ready seconds=10.0" in caplog.text

    def test_poll_failure_is_logged_and_retried(self, cfg, clock, net, caplog):
        net.states = [{}, urllib.error.URLError("blip"), {MAIN: entry()}]
        net.archives = [archive_response()]
        with caplog.at_level(logging.WARNING):
            assert sync.run(cfg) == {MAIN: "downloaded"}
        assert "fetcher poll failed: URLError" in caplog.text

    def test_invalid_entry_is_an_error_and_not_linked(self, cfg, clock, net):
        net.states = [{MAIN: entry(url=f"https://evil.com/{KEY}/{SHA}.tar.gz")}]
        assert sync.run(cfg)[MAIN].startswith("error: archive url")
        assert net.archive_calls() == []
        assert not cfg.view_dir.exists()

    def test_unexpected_error_in_one_repo(self, tmp_path, clock, net, monkeypatch, caplog):
        cfg = make_cfg(tmp_path, entries=(MAIN, TEST_INFRA_MAIN))
        other = entry(repo="pytorch/test-infra")
        net.states = [{MAIN: entry(), TEST_INFRA_MAIN: other}]
        net.archives = [archive_response()]
        real = sync.ensure_archive

        def flaky(cfg_, e, deadline):
            if e.repo_key == KEY:
                raise OSError("disk on fire")
            return real(cfg_, e, deadline)

        monkeypatch.setattr(sync, "ensure_archive", flaky)
        with caplog.at_level(logging.INFO):
            results = sync.run(cfg)
        assert results == {MAIN: "error: OSError: disk on fire", TEST_INFRA_MAIN: "downloaded"}
        assert "Traceback" in caplog.text

    def test_warm_hit_skips_the_lock_and_prune(self, cfg, clock, net, other_lock):
        write_file(final_path(cfg))
        old = [write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 9999) for i in range(1, 5)]
        net.states = [{MAIN: entry()}]
        assert sync.run(cfg) == {MAIN: "warm"}
        assert net.archive_calls() == []
        assert clock.sleeps == []
        assert all(p.exists() for p in old)
        assert (cfg.view_dir / KEY / f"{SHA}.tar.gz").read_bytes() == DATA

    def test_404_then_success_after_repoll(self, cfg, clock, net):
        net.states = [{MAIN: entry()}]
        net.archives = [http_error(404), archive_response()]
        assert sync.run(cfg) == {MAIN: "downloaded"}
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER]
        assert clock.sleeps == [2.0]

    def test_persistent_403_gives_up_after_one_retry(self, cfg, clock, net):
        net.states = [{MAIN: entry()}]
        net.archives = [http_error(403)]
        assert sync.run(cfg) == {MAIN: "not published yet (HTTP 403)"}
        assert len(net.archive_calls()) == sync.S3_REFUSALS_BEFORE_CODELOAD
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER]
        assert clock.sleeps == [2.0]
        assert not (cfg.view_dir / KEY).exists()

    def test_prunes_at_the_end_after_a_download(self, cfg, clock, net):
        stale = write_file(cfg.cache_dir / KEY / ".tmp.dead.1", mtime=time.time() - 3600)
        old = [write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 9999 + i) for i in range(1, 5)]
        net.states = [{MAIN: entry(sha=SHA2)}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {MAIN: "downloaded"}
        assert not stale.exists()
        assert [p.exists() for p in old] == [False, False, True, True]

    def test_a_download_of_another_repo_costs_no_release_archive_the_state_lacks(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES, TEST_INFRA_MAIN), wait=5)
        for i in range(4):
            write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 1000 + i)
        net.states = [{MAIN: entry(sha=None), TEST_INFRA_MAIN: entry(repo="pytorch/test-infra")}]
        net.archives = [archive_response()]
        assert sync.run(cfg)[TEST_INFRA_MAIN] == "downloaded"
        assert cached(cfg) == [str(i) * 40 for i in range(4)]

    def test_deadline_hit_by_a_download_skips_the_rest(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, TEST_INFRA_MAIN))

        def slow():
            clock.now += 200

        net.states = [{MAIN: entry(), TEST_INFRA_MAIN: entry(repo="pytorch/test-infra")}]
        net.archives = [archive_response(on_read=slow)]
        results = sync.run(cfg)
        assert results == {MAIN: "error: deadline reached during download", TEST_INFRA_MAIN: "not ready"}
        assert len(net.archive_calls()) == 1
        assert not cfg.view_dir.exists()


class TestRunOrder:
    """Waited entries come first, and best-effort ones fill the time between two polls of them."""

    def test_a_late_main_is_served_within_one_step_of_slow_pins(self, tmp_path, clock, net, caplog):
        cfg = make_cfg(tmp_path, entries=(*PINS[:4], MAIN))
        net.states = [lambda: pins(4) | ({MAIN: entry()} if clock.now >= 1012 else {})]
        net.archives = [slow_archive(clock, 4), slow_archive(clock, 4), archive_response, slow_archive(clock, 11)]
        with caplog.at_level(logging.INFO):
            results = sync.run(cfg)
        assert results == dict.fromkeys((MAIN, *PINS[:4]), "downloaded")
        assert list(results) == [PINS[0], PINS[1], MAIN, PINS[2], PINS[3]]
        assert f"repo={MAIN} sha={SHA} outcome=downloaded seconds=16.0" in caplog.text
        assert len(net.state_calls()) == 3
        assert clock.sleeps == [0.0, 0.0]

    def test_a_pin_slower_than_its_slice_is_dropped_while_main_is_pending(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, PINS[0]))
        net.states = [pins(1), pins(1) | {MAIN: entry()}]
        net.archives = [slow_archive(clock, 11), archive_response]
        assert sync.run(cfg) == {PINS[0]: "error: deadline reached during download", MAIN: "downloaded"}
        assert net.calls[1][1] == sync.BEST_EFFORT_SLICE
        assert clock.now == pytest.approx(1011.0)

    def test_an_unpublishable_main_costs_no_ready_archive(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES, *PINS[:2]), wait=30)
        net.states = [pins(2) | {MAIN: entry(sha=SHA, published=SHA2), RELEASE: entry(sha=SHA2)}]
        net.archives = [archive_response]
        results = sync.run(cfg)
        assert results == dict.fromkeys((RELEASE, *PINS[:2]), "downloaded") | {MAIN: "not ready"}
        assert list(results) == [RELEASE, *PINS[:2], MAIN]
        assert linked(cfg) == [SHA2]
        assert linked(cfg, "actions_tool") == TOOL_SHAS[:2]
        assert clock.now == pytest.approx(1030.0)
        assert len(net.archive_calls()) == 3

    def test_best_effort_work_counts_toward_the_poll_interval(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, PINS[0]))
        net.states = [pins(1), {MAIN: entry()}]
        net.archives = [slow_archive(clock, 0.5), archive_response]
        assert sync.run(cfg) == {PINS[0]: "downloaded", MAIN: "downloaded"}
        assert clock.sleeps == [1.0]

    def test_a_refused_archive_gets_the_poll_interval_after_a_slow_pass(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, TEST_INFRA_MAIN))
        net.states = [{MAIN: entry(), TEST_INFRA_MAIN: entry(repo="pytorch/test-infra")}]
        net.archives = [http_error(404), slow_archive(clock, 5), archive_response]
        assert sync.run(cfg) == {TEST_INFRA_MAIN: "downloaded", MAIN: "downloaded"}
        assert clock.sleeps == [2.0]

    def test_a_held_lock_costs_a_pin_its_slice_and_main_nothing(self, tmp_path, cfg, clock, net, other_lock):
        cfg = make_cfg(tmp_path, entries=(MAIN, *PINS[:2]))
        clock.on_sleep = lambda c: other_lock.release() if c.now > 1010.9 else None
        net.states = [pins(2), pins(2) | {MAIN: entry()}]
        net.archives = [archive_response]
        results = sync.run(cfg)
        assert list(results.items()) == [
            (PINS[0], "error: cache lock not acquired before the deadline"),
            (MAIN, "downloaded"),
            (PINS[1], "downloaded"),
        ]
        assert clock.now == pytest.approx(1011.0)

    def test_best_effort_entries_are_tried_once(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(RELEASES, *PINS[:3]))
        unpublished = {PINS[1]: entry(repo=TOOL, sha=TOOL_SHAS[1], published_sha=None)}
        net.states = [pins(1) | unpublished]
        net.archives = [http_error(403)]
        assert sync.run(cfg) == {
            RELEASES: "not ready",
            PINS[0]: "not published yet (HTTP 403)",
            PINS[1]: "not ready",
            PINS[2]: "not ready",
        }
        assert (len(net.state_calls()), len(net.archive_calls()), clock.sleeps) == (1, 1, [])

    def test_entries_the_deadline_cuts_off_are_not_ready(self, tmp_path, clock, net, caplog):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES, PINS[0]))
        net.states = [pins(1) | {MAIN: entry(), RELEASE: entry(sha=SHA2)}]
        net.archives = [slow_archive(clock, 200)]
        with caplog.at_level(logging.INFO):
            results = sync.run(cfg)
        assert results == {
            MAIN: "error: deadline reached during download",
            RELEASES: "not ready",
            PINS[0]: "not ready",
        }
        assert f"repo={PINS[0]} sha=- outcome=not ready" in caplog.text

    def test_an_unreachable_fetcher_is_reported_for_every_entry(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, f"{RELEASES}:2", PINS[0]))
        net.states = [urllib.error.URLError("refused")]
        assert sync.run(cfg) == dict.fromkeys((MAIN, f"{RELEASES}:2", PINS[0]), "error: fetcher unreachable")


class TestRunEntries:
    @pytest.mark.parametrize(
        ("glob", "wanted"),
        [
            (RELEASES, ["2.16"]),
            (f"{RELEASES}:2", ["2.16", "2.9.1"]),
            (f"{RELEASES}:9", ["2.16", "2.9.1", "2.9"]),
        ],
    )
    def test_a_glob_takes_the_newest_releases_of_its_own_repo(self, tmp_path, clock, net, glob, wanted):
        cfg = make_cfg(tmp_path, entries=(glob,))
        ids = [f"pytorch/pytorch:release/{v}" for v in ("2.9", "2.16", "2.9.1", "2.17-rc", f"{'9' * 5000}.1")]
        ids += ["pytorch/pytorch-x:release/3.0", "x/pytorch/pytorch:release/3.0", "release/3.0", MAIN, glob]
        net.states = [{i: entry() for i in ids}]
        net.archives = [archive_response]
        assert list(sync.run(cfg)) == [f"pytorch/pytorch:release/{v}" for v in wanted]

    def test_a_release_that_is_also_an_explicit_entry_is_handled_once(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(RELEASE, f"{RELEASES}:2"))
        older = "pytorch/pytorch:release/2.15"
        net.states = [{older: entry(sha=SHA2), RELEASE: entry()}]
        net.archives = [archive_response]
        assert sync.run(cfg) == {RELEASE: "downloaded", older: "downloaded"}

        net.states = [{RELEASE: entry()}]
        assert sync.run(cfg) == {RELEASE: "warm"}

    def test_a_fetcher_without_entries_still_serves_its_branches(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES, PINS[0]))
        net.states = [FakeResponse(json.dumps({"repos": {"pytorch/pytorch": entry()}}).encode())]
        net.archives = [archive_response]
        assert sync.run(cfg) == {MAIN: "downloaded", RELEASES: "not ready", PINS[0]: "not ready"}
        assert clock.sleeps == []

    def test_a_pin_with_another_commit_is_refused(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=PINS[:2])
        net.states = [pins(2) | {PINS[0]: entry(repo=TOOL, sha=SHA)}]
        net.archives = [archive_response]
        assert sync.run(cfg) == {
            PINS[0]: "error: commit from fetcher is not the pinned one",
            PINS[1]: "downloaded",
        }
        assert linked(cfg, "actions_tool") == [TOOL_SHAS[1]]

    @pytest.mark.parametrize("digest", [DIGEST, "0" * 64])
    def test_two_entries_of_one_commit_share_its_archive(self, tmp_path, clock, net, digest):
        cfg = make_cfg(tmp_path, entries=(MAIN, RELEASES))
        net.states = [{MAIN: entry(), RELEASE: entry(sha256=digest)}]
        net.archives = [archive_response]
        assert sync.run(cfg) == {MAIN: "downloaded", RELEASE: "warm"}
        assert len(net.archive_calls()) == 1
        assert linked(cfg) == [SHA]

    @pytest.mark.parametrize(
        ("raw", "outcome"),
        [
            (None, "not ready"),
            ("text", "not ready"),
            ([[]], "not ready"),
            ({}, "not ready"),
            ({"sha": {}, "published_sha": []}, "error: invalid sha from fetcher"),
            (entry(repo=TOOL, sha=TOOL_SHAS[0], repo_key=["actions_tool"]), "error: repo_key from fetcher"),
            (entry(repo=TOOL, sha=TOOL_SHAS[0], size_bytes="1"), "error: invalid size_bytes"),
        ],
    )
    def test_a_malformed_item_does_not_stop_the_others(self, tmp_path, clock, net, raw, outcome):
        cfg = make_cfg(tmp_path, entries=(PINS[0], RELEASES, PINS[1], MAIN))
        net.states = [pins(2) | {MAIN: entry(), RELEASE: entry(sha=SHA2), PINS[0]: raw, "": raw}]
        net.archives = [archive_response]
        results = sync.run(cfg)
        assert results.pop(PINS[0]).startswith(outcome)
        assert results == dict.fromkeys((MAIN, RELEASE, PINS[1]), "downloaded")

    def test_prune_keeps_more_active_archives_than_the_newest_three(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, entries=PINS)
        now = time.time()
        for i, sha in enumerate(TOOL_SHAS[:4]):
            write_file(final_path(cfg, sha, "actions_tool"), mtime=now - 5000 + i)
        for i, digit in enumerate("abcd"):
            write_file(final_path(cfg, digit * 40, "actions_tool"), mtime=now - 1000 + i)
        busy = entry(repo=TOOL, sha=TOOL_SHAS[3], url="https://evil.example.com/x")
        net.states = [pins(5) | {PINS[3]: busy}]
        net.archives = [archive_response]
        results = sync.run(cfg)
        assert [results[pin].split(":")[0] for pin in PINS] == [
            "warm",
            "warm",
            "warm",
            "error",
            "downloaded",
            "not ready",
        ]
        assert linked(cfg, "actions_tool") == [*TOOL_SHAS[:3], TOOL_SHAS[4]]
        assert cached(cfg, "actions_tool") == [*TOOL_SHAS[:5], "c" * 40, "d" * 40]
