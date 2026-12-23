"""Tests for sync: archive download and verification, the node lock, view links, pruning and the run loop."""

import email.message
import fcntl
import hashlib
import io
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
    REPO,
    SHA,
    SHA2,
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
    return sync.parse_entry(cfg_, REPO, entry(**overrides))


def final_path(cfg_, sha=SHA, key=KEY):
    return cfg_.cache_dir / key / f"{sha}.tar.gz"


def write_file(path, data=DATA, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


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
        sync.prune(cfg, {KEY: shas[0]}, clock.now + 110)
        expected = sorted([*(f"{s}.tar.gz" for s in (shas[0], *shas[3:])), ".tmp.fresh.2", "notes.txt", "sub"])
        assert sorted(p.name for p in repo_dir.iterdir()) == expected
        assert other.exists()
        assert lock_is_free(cfg)

    def test_symlinked_or_missing_repo_dirs_are_left_alone(self, tmp_path, clock):
        cfg = make_cfg(tmp_path, repos=(REPO, "pytorch/test-infra"))
        outside = tmp_path / "outside"
        for i in range(5):
            write_file(outside / f"{str(i) * 40}.tar.gz")
        cfg.cache_dir.mkdir()
        (cfg.cache_dir / KEY).symlink_to(outside)
        sync.prune(cfg, {}, clock.now + 110)
        assert len(list(outside.iterdir())) == 5

    def test_skipped_when_the_lock_is_busy(self, cfg, clock, other_lock, caplog):
        for i in range(5):
            write_file(cfg.cache_dir / KEY / f"{str(i) * 40}.tar.gz")
        with caplog.at_level(logging.WARNING):
            sync.prune(cfg, {}, clock.now)
        assert len(list((cfg.cache_dir / KEY).iterdir())) == 5
        assert "skipping prune" in caplog.text


class TestRun:
    def test_fetcher_unreachable(self, cfg, clock, net, caplog):
        net.states = [urllib.error.URLError("refused")]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {REPO: "error: fetcher unreachable"}
        assert not cfg.view_dir.exists()
        assert clock.now - 1000.0 <= 3.0
        assert f"repo={REPO} sha=- outcome=error: fetcher unreachable seconds=" in caplog.text

    def test_download_and_summary_line(self, cfg, clock, net, caplog):
        net.states = [{REPO: entry()}]
        net.archives = [archive_response()]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {REPO: "downloaded"}
        assert f"repo={REPO} sha={SHA} outcome=downloaded seconds=0.0" in caplog.text
        assert (cfg.view_dir / KEY / f"{SHA}.tar.gz").read_bytes() == DATA

    def test_not_ready_then_ready(self, cfg, clock, net):
        net.states = [{}, {REPO: entry(sha=SHA, published=SHA2)}, {REPO: entry()}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {REPO: "downloaded"}
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER, FETCHER]
        assert clock.sleeps == [2.0, 2.0]

    def test_newer_sha_adopted_while_waiting(self, cfg, clock, net):
        net.states = [{REPO: entry(sha=SHA, published=SHA2)}, {REPO: entry(sha=SHA2, published=SHA2)}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {REPO: "downloaded"}
        assert (cfg.view_dir / KEY / f"{SHA2}.tar.gz").exists()
        assert not (cfg.view_dir / KEY / f"{SHA}.tar.gz").exists()

    def test_deadline_with_nothing_ready(self, tmp_path, clock, net, caplog):
        cfg = make_cfg(tmp_path, wait=10)
        net.states = [{REPO: entry(sha=SHA, published=SHA2)}]
        with caplog.at_level(logging.INFO):
            assert sync.run(cfg) == {REPO: "not ready"}
        assert clock.now == pytest.approx(1010.0)
        assert not (cfg.view_dir / KEY).exists()
        assert f"repo={REPO} sha={SHA} outcome=not ready seconds=10.0" in caplog.text

    def test_poll_failure_is_logged_and_retried(self, cfg, clock, net, caplog):
        net.states = [{}, urllib.error.URLError("blip"), {REPO: entry()}]
        net.archives = [archive_response()]
        with caplog.at_level(logging.WARNING):
            assert sync.run(cfg) == {REPO: "downloaded"}
        assert "fetcher poll failed: URLError" in caplog.text

    def test_invalid_entry_is_an_error_and_not_linked(self, cfg, clock, net):
        net.states = [{REPO: entry(url=f"https://evil.com/{KEY}/{SHA}.tar.gz")}]
        assert sync.run(cfg)[REPO].startswith("error: archive url")
        assert net.archive_calls() == []
        assert not cfg.view_dir.exists()

    def test_unexpected_error_in_one_repo(self, tmp_path, clock, net, monkeypatch, caplog):
        cfg = make_cfg(tmp_path, repos=(REPO, "pytorch/test-infra"))
        other = entry(repo="pytorch/test-infra")
        net.states = [{REPO: entry(), "pytorch/test-infra": other}]
        net.archives = [archive_response()]
        real = sync.ensure_archive

        def flaky(cfg_, e, deadline):
            if e.repo_key == KEY:
                raise OSError("disk on fire")
            return real(cfg_, e, deadline)

        monkeypatch.setattr(sync, "ensure_archive", flaky)
        with caplog.at_level(logging.INFO):
            results = sync.run(cfg)
        assert results == {REPO: "error: OSError: disk on fire", "pytorch/test-infra": "downloaded"}
        assert "Traceback" in caplog.text

    def test_warm_hit_skips_the_lock_and_prune(self, cfg, clock, net, other_lock):
        write_file(final_path(cfg))
        old = [write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 9999) for i in range(1, 5)]
        net.states = [{REPO: entry()}]
        assert sync.run(cfg) == {REPO: "warm"}
        assert net.archive_calls() == []
        assert clock.sleeps == []
        assert all(p.exists() for p in old)
        assert (cfg.view_dir / KEY / f"{SHA}.tar.gz").read_bytes() == DATA

    def test_404_then_success_after_repoll(self, cfg, clock, net):
        net.states = [{REPO: entry()}]
        net.archives = [http_error(404), archive_response()]
        assert sync.run(cfg) == {REPO: "downloaded"}
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER]
        assert clock.sleeps == [2.0]

    def test_persistent_403_gives_up_after_one_retry(self, cfg, clock, net):
        net.states = [{REPO: entry()}]
        net.archives = [http_error(403)]
        assert sync.run(cfg) == {REPO: "not published yet (HTTP 403)"}
        assert len(net.archive_calls()) == sync.S3_REFUSALS_BEFORE_CODELOAD
        assert net.state_calls() == [f"{FETCHER}?refresh=1", FETCHER]
        assert clock.sleeps == [2.0]
        assert not (cfg.view_dir / KEY).exists()

    def test_prunes_at_the_end_after_a_download(self, cfg, clock, net):
        stale = write_file(cfg.cache_dir / KEY / ".tmp.dead.1", mtime=time.time() - 3600)
        old = [write_file(final_path(cfg, str(i) * 40), mtime=time.time() - 9999 + i) for i in range(1, 5)]
        net.states = [{REPO: entry(sha=SHA2)}]
        net.archives = [archive_response()]
        assert sync.run(cfg) == {REPO: "downloaded"}
        assert not stale.exists()
        assert [p.exists() for p in old] == [False, False, True, True]

    def test_deadline_hit_by_a_download_skips_the_rest(self, tmp_path, clock, net):
        cfg = make_cfg(tmp_path, repos=(REPO, "pytorch/test-infra"))

        def slow():
            clock.now += 200

        net.states = [{REPO: entry(), "pytorch/test-infra": entry(repo="pytorch/test-infra")}]
        net.archives = [archive_response(on_read=slow)]
        results = sync.run(cfg)
        assert results == {REPO: "error: deadline reached during download", "pytorch/test-infra": "not ready"}
        assert len(net.archive_calls()) == 1
        assert not cfg.view_dir.exists()
