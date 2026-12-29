"""fetcher_http's API on a real IPv6 socket, then serve() end to end with fake git and S3, then main()."""

import http.client
import io
import json
import logging
import subprocess
import tarfile
import threading
import time

import fetcher
import fetcher_http
import pytest
from test_fetcher import (
    ENV,
    MAIN,
    REPO,
    SHA_A,
    SHA_B,
    SHA_C,
    Clock,
    FakeStore,
    main_of,
    make_config,
    make_worker,
    see,
    tips_runner,
)


def get(port, path):
    conn = http.client.HTTPConnection("::1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), json.loads(resp.read())
    finally:
        conn.close()


@pytest.fixture
def api(tmp_path):
    store, clock = FakeStore(), Clock()
    worker = make_worker(tmp_path, store=store, clock=clock)
    server = fetcher_http.StateServer(("::1", 0), [worker], store, "bkt", "us-east-1")
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server.server_address[1], worker, store, clock
    server.shutdown()
    server.server_close()
    thread.join(5)


def test_state_before_anything_is_known(api):
    port, *_ = api
    status, ctype, doc = get(port, "/v1/state")
    assert (status, ctype) == (200, "application/json")
    entry = {
        "id": MAIN,
        "kind": "branch",
        "repo": "pytorch/pytorch",
        "repo_key": "pytorch_pytorch",
        "branch": "main",
        "sha": None,
        "published_sha": None,
        "ready": False,
        "sha256": None,
        "size_bytes": None,
        "s3_key": None,
        "url": None,
        "updated_at": None,
    }
    assert doc == {
        "bucket": "bkt",
        "region": "us-east-1",
        "entries": {MAIN: entry},
        "repos": {"pytorch/pytorch": entry},
    }


PIN = "e" * 40
PIN_ID = f"pytorch/pytorch@{PIN}"


@pytest.fixture
def server():
    server = fetcher_http.StateServer(("::1", 0), [], FakeStore(), "bkt", "us-east-1")
    yield server
    server.server_close()


def test_state_has_every_entry_and_main_as_the_repo(tmp_path, server):
    tips = {"main": SHA_A, "release/2.16": SHA_A, "viable": SHA_B}
    entries = f"{PIN_ID},pytorch/pytorch:viable,pytorch/pytorch:release/*,{MAIN}"
    worker = make_worker(tmp_path, runner=tips_runner(tips), entries=entries)
    server.workers, signed = [worker], []
    server.store.presign = lambda key: signed.append(key) or f"https://{key}"
    worker.refresh()
    for id_ in (MAIN, "pytorch/pytorch:release/2.16"):
        worker.mark_published(worker.targets[id_], SHA_A, "d" * 64, 1)
    doc = fetcher_http.state_doc(server, refresh=False)
    assert {id_: (e["id"], e["kind"], e["branch"], e["sha"], e["ready"]) for id_, e in doc["entries"].items()} == {
        "pytorch/pytorch:viable": ("pytorch/pytorch:viable", "branch", "viable", SHA_B, False),
        MAIN: (MAIN, "branch", "main", SHA_A, True),
        "pytorch/pytorch:release/2.16": ("pytorch/pytorch:release/2.16", "branch", "release/2.16", SHA_A, True),
        PIN_ID: (PIN_ID, "pin", None, PIN, False),
    }
    assert doc["repos"] == {"pytorch/pytorch": doc["entries"][MAIN]}
    assert signed == [f"pytorch_pytorch/{SHA_A}.tar.gz"]
    assert doc["repos"]["pytorch/pytorch"]["url"] == f"https://pytorch_pytorch/{SHA_A}.tar.gz"


@pytest.mark.parametrize(
    ("entries", "primary"),
    [
        (f"{PIN_ID},pytorch/pytorch:viable,pytorch/pytorch:strict", "pytorch/pytorch:viable"),
        (f"{PIN_ID},pytorch/pytorch@{SHA_B}", PIN_ID),
    ],
)
def test_the_repo_without_main_is_its_first_branch_else_its_first_pin(tmp_path, server, entries, primary):
    server.workers = [make_worker(tmp_path, entries=entries)]
    assert fetcher_http.state_doc(server, refresh=False)["repos"]["pytorch/pytorch"]["id"] == primary


def test_a_glob_without_a_known_release_has_no_entry_yet(tmp_path, server):
    server.workers = [make_worker(tmp_path, entries="pytorch/pytorch:release/*")]
    doc = fetcher_http.state_doc(server, refresh=False)
    assert (doc["entries"], doc["repos"]) == ({}, {})


def publish(worker, id_):
    worker.mark_published(worker.targets[id_], SHA_A, "d" * 64, 1)


def test_readiness_waits_for_the_explicit_branches_alone(tmp_path):
    tips = {"main": SHA_A, "release/2.16": SHA_B}
    mixed = make_worker(tmp_path, runner=tips_runner(tips), entries=f"{MAIN},pytorch/pytorch:release/*,{PIN_ID}")
    workers = [mixed, make_worker(tmp_path, entries=f"actions/checkout@{PIN}")]
    mixed.refresh()
    assert fetcher_http.unpublished(workers) == [MAIN]
    publish(mixed, MAIN)
    assert fetcher_http.unpublished(workers) == []


def test_readiness_without_an_explicit_branch_waits_for_everything(tmp_path):
    glob = make_worker(tmp_path, runner=tips_runner({"release/2.16": SHA_C}), entries="pytorch/pytorch:release/*")
    pin = make_worker(tmp_path, entries=f"actions/checkout@{PIN}")
    assert fetcher_http.unpublished([glob, pin]) == ["pytorch/pytorch", f"actions/checkout@{PIN}"]
    glob.refresh()
    assert fetcher_http.unpublished([glob, pin]) == ["pytorch/pytorch:release/2.16", f"actions/checkout@{PIN}"]
    publish(glob, "pytorch/pytorch:release/2.16")
    publish(pin, f"actions/checkout@{PIN}")
    assert fetcher_http.unpublished([glob, pin]) == []


def test_state_of_a_published_archive_carries_a_presigned_url(api):
    port, worker, *_ = api
    see(worker, SHA_A)
    worker.mark_published(main_of(worker), SHA_A, "d" * 64, 123)
    repo = get(port, "/v1/state")[2]["repos"]["pytorch/pytorch"]
    key = f"pytorch_pytorch/{SHA_A}.tar.gz"
    assert repo["ready"] is True
    assert (repo["sha"], repo["published_sha"], repo["sha256"], repo["size_bytes"]) == (SHA_A, SHA_A, "d" * 64, 123)
    assert repo["s3_key"] == key
    assert repo["url"] == f"https://bkt.s3.us-east-1.amazonaws.com/{key}?X-Amz-Signature=x"
    assert repo["updated_at"].endswith("Z")


def test_a_presign_failure_is_logged_and_leaves_url_null(api, caplog):
    port, worker, store, _ = api
    see(worker, SHA_A)
    worker.mark_published(main_of(worker), SHA_A, "d" * 64, 1)

    def broken(key):
        raise RuntimeError("no credentials")

    real, store.presign = store.presign, broken
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        repo = get(port, "/v1/state")[2]["repos"]["pytorch/pytorch"]
    assert (repo["published_sha"], repo["url"]) == (SHA_A, None)
    assert "no credentials" in caplog.text
    store.presign = real
    assert get(port, "/v1/state")[2]["repos"]["pytorch/pytorch"]["url"].startswith("https://bkt.s3.")


def test_presigned_urls_are_reused_for_a_minute_and_failures_are_not():
    store, clock, signed = FakeStore(), Clock(), []

    def presign(key):
        signed.append(key)
        if key == "broken":
            raise RuntimeError("no credentials")
        return f"{key}?n={len(signed)}"

    store.presign = presign
    server = fetcher_http.StateServer(("::1", 0), [], store, "bkt", "us-east-1")
    server.clock = clock
    try:
        assert server.request_queue_size == 256
        first = server.presign("k")
        clock.t += fetcher_http.PRESIGN_REUSE_S - 1
        assert server.presign("k") == first
        clock.t += 1
        second = server.presign("k")
        assert second != first
        assert server.presign("k") == second
        for _ in range(2):
            with pytest.raises(RuntimeError, match="no credentials"):
                server.presign("broken")
        assert signed == ["k", "k", "broken", "broken"]
        clock.t += fetcher_http.PRESIGN_REUSE_S
        server.presign("other")
        assert set(server.presigned) == {"other"}
    finally:
        server.server_close()


def test_refresh_asks_git_before_answering(api):
    port, worker, *_ = api
    assert get(port, "/v1/state")[2]["repos"]["pytorch/pytorch"]["sha"] is None
    assert get(port, "/v1/state?refresh=1")[2]["repos"]["pytorch/pytorch"]["sha"] == SHA_A
    assert worker.wake.is_set()


def test_health_and_readiness(api):
    port, worker, _, clock = api
    assert get(port, "/healthz")[:1] == (503,)
    assert get(port, "/readyz") == (503, "application/json", {"ok": False, "unpublished": [MAIN]})
    alive = threading.Event()
    worker.threads = [threading.Thread(target=alive.wait, args=(5,))]
    worker.threads[0].start()
    try:
        worker.last_poll_attempt = clock.t
        assert get(port, "/healthz") == (200, "application/json", {"ok": True, "unhealthy": []})
    finally:
        alive.set()
        worker.threads[0].join(5)
    worker.mark_published(main_of(worker), SHA_A, "d" * 64, 1)
    assert get(port, "/readyz")[0] == 200


@pytest.mark.parametrize("path", ["/", "/v1/state/x", "/v2/state", "/healthz/"])
def test_unknown_paths_are_404(api, path):
    port, *_ = api
    assert get(port, path)[:1] == (404,)


class Refresher:
    def __init__(self, key, stale=True, barrier=None):
        self.repo = type("R", (), {"key": key})()
        self.stale, self.barrier, self.ran_in = stale, barrier, []

    def needs_refresh(self):
        return self.stale

    def refresh(self):
        if self.barrier:
            self.barrier.wait()
        self.ran_in.append(threading.current_thread())


def test_refresh_all_runs_stale_repos_in_parallel():
    barrier = threading.Barrier(2, timeout=5)
    workers = [Refresher("a", barrier=barrier), Refresher("b", barrier=barrier), Refresher("c", stale=False)]
    fetcher_http.refresh_all(workers)
    assert [len(w.ran_in) for w in workers] == [1, 1, 0]
    assert threading.current_thread() not in workers[0].ran_in + workers[1].ran_in


def test_refresh_all_refreshes_a_lone_stale_repo_inline_and_skips_fresh_ones():
    workers = [Refresher("a", stale=False), Refresher("b"), Refresher("c", stale=False)]
    fetcher_http.refresh_all(workers)
    assert [w.ran_in for w in workers] == [[], [threading.current_thread()], []]
    workers[1].stale = False
    fetcher_http.refresh_all(workers)
    assert workers[1].ran_in == [threading.current_thread()]


def test_v6only_failure_is_tolerated(monkeypatch):
    calls = []

    class Sock:
        def setsockopt(self, *args):
            calls.append(args)
            raise OSError("not supported")

    server = fetcher_http.StateServer.__new__(fetcher_http.StateServer)
    server.socket = Sock()
    monkeypatch.setattr(fetcher_http.ThreadingHTTPServer, "server_bind", lambda self: calls.append("bind"))
    server.server_bind()
    assert calls[-1] == "bind"


def tgz_for(sha):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{REPO.top_dir(sha)}/README")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    return buf.getvalue()


class Proc:
    def __init__(self):
        self.stdout = io.BytesIO()

    def wait(self, timeout=None):
        return 0


def test_serve_publishes_and_stops(tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "left-over.tar.gz.tmp").write_bytes(b"x")

    def run(cmd, **kw):
        sub = cmd[3] if cmd[1] == "-C" else cmd[1]
        if sub == "init":
            (tmp_path / "mirrors" / "pytorch_pytorch.git").mkdir()
            (tmp_path / "mirrors" / "pytorch_pytorch.git" / "config").write_text("")
        out = {"ls-remote": f"{SHA_B}\trefs/heads/main\n", "rev-parse": f"{SHA_B}\n"}.get(sub, "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def popen(cmd, stdin=None, stdout=None, env=None):
        if cmd[0] != "git":
            stdout.write(tgz_for(SHA_B))
        return Proc()

    servers = []

    class Recording(fetcher_http.StateServer):
        def __init__(self, *args):
            super().__init__(*args)
            servers.append(self)

        def serve_forever(self, poll_interval=0.5):
            super().serve_forever(0.01)

    monkeypatch.setattr(fetcher_http, "StateServer", Recording)
    stop, store = threading.Event(), FakeStore()
    thread = threading.Thread(
        target=fetcher.serve, args=(make_config(tmp_path), store, stop, "::1", run, popen), daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not (servers and get(servers[0].server_address[1], "/readyz")[0] == 200):
        time.sleep(0.01)
    try:
        repo = get(servers[0].server_address[1], "/v1/state")[2]["repos"]["pytorch/pytorch"]
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()
    assert (repo["sha"], repo["published_sha"], repo["ready"]) == (SHA_B, SHA_B, True)
    assert f"pytorch_pytorch/{SHA_B}.tar.gz" in store.objects
    assert list((tmp_path / "tmp").iterdir()) == []


def test_main_refuses_bad_config(monkeypatch, caplog):
    monkeypatch.delenv("ACTIONS_CACHE_BUCKET", raising=False)
    monkeypatch.setattr(fetcher.logging, "basicConfig", lambda **kw: None)
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        assert fetcher.main() == 2
    assert "bad config" in caplog.text


def test_main_serves_until_a_signal(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    handlers, served = {}, []
    monkeypatch.setattr(fetcher.logging, "basicConfig", lambda **kw: None)
    monkeypatch.setattr(fetcher.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn))
    monkeypatch.setattr(fetcher, "make_s3_client", lambda region: f"client-{region}")

    def serve(cfg, store, stop):
        handlers[fetcher.signal.SIGTERM](15, None)
        served.append((cfg.bucket, store.client, store.bucket, stop.is_set()))

    monkeypatch.setattr(fetcher, "serve", serve)
    assert fetcher.main() == 0
    bucket = ENV["ACTIONS_CACHE_BUCKET"]
    assert served == [(bucket, "client-us-east-1", bucket, True)]
    assert set(handlers) == {fetcher.signal.SIGTERM, fetcher.signal.SIGINT}
