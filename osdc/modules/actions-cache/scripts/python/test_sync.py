"""Tests for sync: configuration, fetcher state, untrusted-entry validation and the wait loop."""

import dataclasses
import email.message
import hashlib
import json
import logging
import urllib.error

import pytest
import sync

FETCHER = "http://actions-cache-fetcher.actions-cache.svc.cluster.local:8080/v1/state"
BUCKET = "pytorch-actions-cache-test"
REGION = "us-east-1"
HOST = f"{BUCKET}.s3.{REGION}.amazonaws.com"
REPO = "pytorch/pytorch"
KEY = "pytorch_pytorch"
SHA = "a" * 40
SHA2 = "b" * 40
DATA = b"archive-bytes-" * 1000


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []
        self.on_sleep = None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(self)


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None, on_read=None):
        self.body = body
        self.pos = 0
        self.status = status
        self.headers = email.message.Message()
        for name, value in (headers or {}).items():
            self.headers[name] = value
        self.on_read = on_read

    def read(self, n):
        if self.on_read:
            self.on_read()
        chunk = self.body[self.pos : self.pos + n]
        self.pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "error", email.message.Message(), None)


def archive_response(body=DATA, sha256=None, **kwargs):
    headers = {"x-amz-meta-archive-sha256": sha256 or hashlib.sha256(body).hexdigest()}
    return FakeResponse(body, headers=headers, **kwargs)


class FakeNet:
    """Answers fetcher and S3 URLs from queues; the last item of a queue repeats."""

    def __init__(self):
        self.states = []
        self.archives = []
        self.calls = []

    @staticmethod
    def _next(queue):
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if url.startswith(FETCHER):
            item = self._next(self.states)
            if isinstance(item, FakeResponse):
                return item
            return FakeResponse(json.dumps({"bucket": BUCKET, "region": REGION, "repos": item}).encode())
        item = self._next(self.archives)
        return item() if callable(item) else item

    def state_calls(self):
        return [url for url, _ in self.calls if url.startswith(FETCHER)]

    def archive_calls(self):
        return [url for url, _ in self.calls if not url.startswith(FETCHER)]


def entry(sha=SHA, published=None, body=DATA, repo=REPO, **overrides):
    published = sha if published is None else published
    key = repo.replace("/", "_")
    raw = {
        "repo": repo,
        "repo_key": key,
        "branch": "main",
        "sha": sha,
        "published_sha": published,
        "ready": sha == published,
        "sha256": hashlib.sha256(body).hexdigest(),
        "size_bytes": len(body),
        "s3_key": f"{key}/{published}.tar.gz",
        "url": f"https://{HOST}/{key}/{published}.tar.gz?X-Amz-Signature=abc&X-Amz-Expires=600",
    }
    raw.update(overrides)
    return raw


def make_cfg(tmp_path, repos=(REPO,), wait=110):
    return sync.Config(
        fetcher_url=FETCHER,
        repos=tuple(repos),
        bucket=BUCKET,
        region=REGION,
        wait_timeout=wait,
        cache_dir=tmp_path / "cache",
        view_dir=tmp_path / "view",
    )


def install_clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(sync, "_monotonic", fake.monotonic)
    monkeypatch.setattr(sync, "_sleep", fake.sleep)
    return fake


def install_net(monkeypatch):
    fake = FakeNet()
    monkeypatch.setattr(sync, "_urlopen", fake)
    return fake


def cache_cfg(tmp_path):
    (tmp_path / "cache").mkdir()
    return make_cfg(tmp_path)


@pytest.fixture
def clock(monkeypatch):
    return install_clock(monkeypatch)


@pytest.fixture
def net(monkeypatch):
    return install_net(monkeypatch)


@pytest.fixture
def cfg(tmp_path):
    return cache_cfg(tmp_path)


VALID_ENV = {
    "ACTIONS_CACHE_FETCHER_URL": FETCHER,
    "ACTIONS_CACHE_REPOS": "pytorch/pytorch:main,pytorch/test-infra:main",
    "ACTIONS_CACHE_BUCKET": BUCKET,
    "ACTIONS_CACHE_REGION": REGION,
}


class TestLoadConfig:
    def test_defaults(self):
        cfg = sync.load_config(dict(VALID_ENV))
        assert cfg.repos == ("pytorch/pytorch", "pytorch/test-infra")
        assert cfg.wait_timeout == 110
        assert str(cfg.cache_dir) == "/mnt/actions-cache"
        assert str(cfg.view_dir) == "/opt/actions-cache-view"

    def test_custom_values(self):
        env = dict(
            VALID_ENV,
            ACTIONS_CACHE_REPOS=" pytorch/pytorch , pytorch/pytorch:release/2.9,a-b/c.d_e",
            ACTIONS_CACHE_WAIT_TIMEOUT="30",
            ACTIONS_CACHE_DIR="/tmp/c",
            ACTIONS_CACHE_VIEW_DIR="/tmp/v",
            ACTIONS_CACHE_REGION="us-gov-west-1",
        )
        cfg = sync.load_config(env)
        assert cfg.repos == ("pytorch/pytorch", "a-b/c.d_e")
        assert cfg.wait_timeout == 30
        assert str(cfg.cache_dir) == "/tmp/c"
        assert str(cfg.view_dir) == "/tmp/v"

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("ACTIONS_CACHE_FETCHER_URL", ""),
            ("ACTIONS_CACHE_FETCHER_URL", "ftp://fetcher/v1/state"),
            ("ACTIONS_CACHE_FETCHER_URL", "http://fetcher/v1 state"),
            ("ACTIONS_CACHE_FETCHER_URL", "http://user@fetcher/v1/state"),
            ("ACTIONS_CACHE_BUCKET", ""),
            ("ACTIONS_CACHE_BUCKET", "Upper-Case"),
            ("ACTIONS_CACHE_BUCKET", "with.dot"),
            ("ACTIONS_CACHE_REGION", ""),
            ("ACTIONS_CACHE_REGION", "us_east_1"),
            ("ACTIONS_CACHE_REGION", "evil.com/x-1"),
            ("ACTIONS_CACHE_WAIT_TIMEOUT", "0"),
            ("ACTIONS_CACHE_WAIT_TIMEOUT", "-5"),
            ("ACTIONS_CACHE_WAIT_TIMEOUT", "abc"),
            ("ACTIONS_CACHE_WAIT_TIMEOUT", "\u00b2"),
            ("ACTIONS_CACHE_WAIT_TIMEOUT", "99999"),
            ("ACTIONS_CACHE_REPOS", ""),
            ("ACTIONS_CACHE_REPOS", "pytorch"),
            ("ACTIONS_CACHE_REPOS", "pytorch/pytorch:"),
            ("ACTIONS_CACHE_REPOS", "pytorch/pytorch,"),
            ("ACTIONS_CACHE_REPOS", "../etc/passwd"),
            ("ACTIONS_CACHE_REPOS", "py_torch/pytorch"),
            ("ACTIONS_CACHE_REPOS", "pytorch/pytorch:main;rm"),
            ("ACTIONS_CACHE_REPOS", "pytorch/py/torch"),
            ("ACTIONS_CACHE_DIR", "relative/cache"),
            ("ACTIONS_CACHE_VIEW_DIR", "relative/view"),
        ],
    )
    def test_invalid(self, name, value):
        with pytest.raises(sync.ConfigError):
            sync.load_config(dict(VALID_ENV, **{name: value}))


class TestMain:
    def test_bad_config_exits_zero(self, monkeypatch, caplog):
        monkeypatch.setattr(sync.os, "environ", {})
        with caplog.at_level(logging.ERROR):
            assert sync.main() == 0
        assert "bad configuration" in caplog.text

    def test_unexpected_error_logged_with_traceback(self, monkeypatch, caplog):
        monkeypatch.setattr(sync.os, "environ", dict(VALID_ENV))

        def boom(cfg):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(sync, "run", boom)
        with caplog.at_level(logging.ERROR):
            assert sync.main() == 0
        assert "RuntimeError: kaboom" in caplog.text
        assert "Traceback" in caplog.text

    def test_full_run_exits_zero(self, monkeypatch, tmp_path, clock, net):
        env = dict(
            VALID_ENV,
            ACTIONS_CACHE_REPOS=REPO,
            ACTIONS_CACHE_DIR=str(tmp_path / "c"),
            ACTIONS_CACHE_VIEW_DIR=str(tmp_path / "v"),
        )
        monkeypatch.setattr(sync.os, "environ", env)
        net.states = [{REPO: entry()}]
        net.archives = [archive_response()]
        assert sync.main() == 0
        assert (tmp_path / "v" / KEY / f"{SHA}.tar.gz").read_bytes() == DATA


class TestFetchState:
    def test_refresh_query(self, cfg, net):
        net.states = [{}]
        assert sync.fetch_state(cfg, True, 5.0) == {}
        assert sync.fetch_state(cfg, False, 5.0) == {}
        assert net.calls == [(f"{FETCHER}?refresh=1", 5.0), (FETCHER, 5.0)]

    def test_refresh_appends_to_existing_query(self, tmp_path, net):
        cfg = dataclasses.replace(make_cfg(tmp_path), fetcher_url=f"{FETCHER}?x=1")
        net.states = [{}]
        sync.fetch_state(cfg, True, 1.0)
        assert net.calls[0][0] == f"{FETCHER}?x=1&refresh=1"

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            (FakeResponse(b"{}", status=204), "HTTP 204"),
            (FakeResponse(b" " * (sync.MAX_STATE_BYTES + 1)), "too large"),
            (FakeResponse(b"[]"), "no repos"),
            (FakeResponse(b'{"repos": []}'), "no repos"),
        ],
    )
    def test_bad_responses(self, cfg, net, response, message):
        net.states = [response]
        with pytest.raises(ValueError, match=message):
            sync.fetch_state(cfg, False, 1.0)


class TestInitialState:
    def test_unreachable_gives_up_quickly(self, cfg, clock, net):
        net.states = [urllib.error.URLError("connection refused")]
        assert sync.initial_state(cfg, clock.now + 110) is None
        assert [url.endswith("?refresh=1") for url, _ in net.calls] == [True, False, False]
        assert clock.now - 1000.0 <= 3.0

    def test_slow_failures_are_bounded(self, cfg, clock, monkeypatch):
        def slow_fail(url, timeout):
            clock.now += timeout
            raise TimeoutError("timed out")

        monkeypatch.setattr(sync, "_urlopen", slow_fail)
        assert sync.initial_state(cfg, clock.now + 110) is None
        assert clock.now - 1000.0 == pytest.approx(5.0)

    def test_slow_refresh_falls_back_to_the_published_state(self, cfg, clock, net, monkeypatch):
        def slow_refresh(url, timeout):
            if url.endswith("?refresh=1"):
                net.calls.append((url, timeout))
                clock.now += timeout
                raise TimeoutError("ls-remote is slow")
            return net(url, timeout)

        net.states = [{REPO: entry()}]
        monkeypatch.setattr(sync, "_urlopen", slow_refresh)
        assert sync.initial_state(cfg, clock.now + 110) == {REPO: entry()}
        assert [(url.endswith("?refresh=1"), timeout) for url, timeout in net.calls] == [(True, 3.0), (False, 1.0)]

    def test_retries_stop_at_the_deadline(self, cfg, clock, monkeypatch):
        def slow_fail(url, timeout):
            clock.now += timeout
            raise TimeoutError("timed out")

        monkeypatch.setattr(sync, "_urlopen", slow_fail)
        assert sync.initial_state(cfg, clock.now + 1) is None
        assert clock.now - 1000.0 == pytest.approx(1.0)

    def test_retry_then_success(self, cfg, clock, net):
        net.states = [urllib.error.URLError("refused"), {REPO: entry()}]
        assert sync.initial_state(cfg, clock.now + 110) == {REPO: entry()}
        assert clock.sleeps == [0.5]


class TestParseEntry:
    def test_valid(self, cfg):
        parsed = sync.parse_entry(cfg, REPO, entry())
        assert parsed == sync.Entry(KEY, SHA, hashlib.sha256(DATA).hexdigest(), len(DATA), entry()["url"])

    @pytest.mark.parametrize(
        "raw",
        [None, [], {}, entry(sha=None), entry(published_sha=None), entry(sha=SHA2, published=SHA)],
    )
    def test_not_ready(self, cfg, raw):
        assert sync.parse_entry(cfg, REPO, raw) is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"sha": "A" * 40, "published_sha": "A" * 40},
            {"sha": "../" + "a" * 37, "published_sha": "../" + "a" * 37},
            {"sha": 123},
            {"published_sha": "a" * 39},
            {"repo_key": "../pytorch_pytorch"},
            {"repo_key": "pytorch_vision"},
            {"repo_key": None},
            {"sha256": "z" * 64},
            {"sha256": "a" * 63},
            {"sha256": None},
            {"size_bytes": -1},
            {"size_bytes": 0},
            {"size_bytes": True},
            {"size_bytes": "100"},
            {"size_bytes": 1.5},
            {"url": None},
            {"url": f"http://{HOST}/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://evil.example.com/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://{HOST}.evil.com/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://{HOST}:8443/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://user:pw@{HOST}/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://evil.com@{HOST}/{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://{HOST}/{KEY}/../{KEY}/{SHA}.tar.gz?sig"},
            {"url": f"https://{HOST}/{KEY}/{SHA2}.tar.gz?sig"},
            {"url": f"https://{HOST}/{KEY}/{SHA}.tar.gz#frag?sig"},
            {"url": f"https://{HOST}/{KEY}/{SHA}.tar.gz?sig\nHost: evil"},
            {"url": f"https://{HOST.upper()}/{KEY}/{SHA}.tar.gz?sig"},
        ],
    )
    def test_invalid(self, cfg, overrides):
        with pytest.raises(sync.ArchiveError):
            sync.parse_entry(cfg, REPO, entry(**overrides))


def test_net_timeout_clamps(clock):
    assert sync.net_timeout(clock.now + 100) == 15.0
    assert sync.net_timeout(clock.now + 7) == 7.0
    assert sync.net_timeout(clock.now + 0.2) == 1.0
    assert sync.net_timeout(clock.now - 5) == 1.0
