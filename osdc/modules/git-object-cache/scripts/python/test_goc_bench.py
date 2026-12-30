"""Tests for goc_bench.py and goc_bench_load.py, on repositories of a few files."""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import goc_bench
import goc_bench_load as load
import goc_disk
import pytest
from goc_fixtures import RepoBuilder, make_tls
from goc_kube import KubeClient, KubeConflict

HEAD = load.Head("a" * 40, "b" * 40, "c" * 40)


class ThreadContext:
    """multiprocessing's context with threads for processes, so that coverage sees the replicas."""

    @staticmethod
    def Pipe():
        ours, theirs = multiprocessing.Pipe()
        # The benchmark closes its copy of the end it passed on, and here there is no other copy.
        return ours, SimpleNamespace(send=theirs.send, recv=theirs.recv, close=lambda: None)

    class Process(threading.Thread):
        pid = os.getpid()


@pytest.fixture
def arguments(tmp_path, monkeypatch):
    monkeypatch.setattr(goc_bench, "SHAPES", ((3, 12), (5, 40)))
    monkeypatch.setattr(goc_bench, "LOAD_PROCESSES", 2)
    library = RepoBuilder(tmp_path / "source", "bench/library").commit({"a": b"a\n"})
    repo = RepoBuilder(tmp_path / "source", "pytorch/pytorch")
    files = {f"src/{i}": b"%d\n" % i * 100 for i in range(20)}
    repo.commit(files, submodules={"third_party/library": ("https://github.com/bench/library", library)})
    where = ["--repo", str(repo.git_dir), "--work", str(tmp_path)]
    return [*where, "--duration", "1", "--upstream-delay-s", "0", "--dependencies", "1"]


@pytest.fixture
def in_threads(monkeypatch):
    monkeypatch.setattr(goc_disk, "_statvfs", goc_disk._statvfs)
    monkeypatch.setattr(goc_bench.multiprocessing, "get_context", lambda _method: ThreadContext)
    pool = lambda workers, _context: concurrent.futures.ThreadPoolExecutor(workers)  # noqa: E731
    monkeypatch.setattr(goc_bench.concurrent.futures, "ProcessPoolExecutor", pool)


def test_replicas_and_load_in_their_own_processes(arguments, tmp_path, capsys):
    goc_bench.main([*arguments, "--cpus", "0", "--starts", "330", "--scenario", "split", "--json"])
    report = json.loads(capsys.readouterr().out)
    rows = report["scenarios"]["split"]
    assert (rows["job starts"], rows["job starts with submodules"]) == (6, 2)
    assert (rows["errors"], rows["first errors"]) == (0, "-")
    assert rows["cold fill s"]
    assert rows["CPU s"] > 0
    assert rows["CPU cores, server process alone"] < rows["CPU cores, average"]
    assert rows["memory peak GiB, resident"] > 0.02
    assert rows["packs, history"]["miss"] >= 4
    assert rows["Kubernetes API requests/s"] > 1
    assert not list(tmp_path.glob("goc-bench-*"))


def test_report(arguments, in_threads, monkeypatch, capsys):
    limited = []
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(8)))
    monkeypatch.setattr(os, "sched_setaffinity", lambda _pid, cpus: limited.append(sorted(cpus)))
    goc_bench.main([*arguments, "--cpus", "2", "--starts", "660", "--scenario", "shallow"])
    report = capsys.readouterr().out
    assert limited == [[4, 5, 6, 7], [0, 1], [0, 1]]
    assert "job starts with submodules                 2\n" in report
    assert "packs, shallow" not in report
    assert "first errors                               -\n" in report
    assert "cross-AZ traffic of 1,000 job starts" in report


def test_the_volume_is_walked_once_a_second_however_often_a_fetch_asks(tmp_path, monkeypatch):
    walks = []
    monkeypatch.setattr(goc_disk, "area_bytes", lambda data: walks.append(data) or {"total": len(walks)})
    load._used_bytes.cache_clear()
    assert {load._used_bytes(tmp_path, 7) for _ in range(1000)} == {1}
    assert load._used_bytes(tmp_path, 8) == 2


def test_a_failed_job_is_reported(tmp_path):
    tls = make_tls(tmp_path)
    plan = load.Plan(tls.ca_file, HEAD, load.Checkout("pt", HEAD.oid, ()), ())
    (result,) = load.run_jobs(plan, [load.Job(0.0, 1, HEAD, False)])
    assert "ConnectionRefusedError" in result.errors[0]
    assert goc_bench._jobs([result])["cold fill s"] == []


@pytest.mark.parametrize(("why", "status"), [("busy", 200), ("HTTP 500", 500)])
def test_answers_that_are_no_success_raise(monkeypatch, why, status):
    answer = SimpleNamespace(status=status, read=lambda: b'{"status": "busy"}', readinto=lambda _buffer: 0)
    connection = SimpleNamespace(request=lambda *_: None, getresponse=lambda: answer, close=lambda: None)
    client = load.Client(1, ssl.create_default_context(), load.JobResult())
    monkeypatch.setattr(client, "_connect", lambda: connection)
    ask = {
        "busy": lambda: client.lookup("pt", HEAD.oid, "pin"),
        "HTTP 500": lambda: client.replay("pt", "g1", (load.Exchange("GET", "info/refs", {}, b""),), [b""]),
    }[why]
    with pytest.raises(load.http.client.HTTPException, match=why):
        ask()


def test_the_kubernetes_stand_in_refuses_an_outdated_write(tmp_path):
    kube = load.KubeStandIn(make_tls(tmp_path), 0)
    threading.Thread(target=kube.serve_forever, args=(0.01,), daemon=True).start()
    (tmp_path / "token").write_text("t")
    client = KubeClient(f"https://localhost:{kube.server_port}", tmp_path / "token", tmp_path / "ca.crt")
    read = client.request("GET", "/x")
    assert client.request("PUT", "/x", {**read, "data": {"a": "b"}})["metadata"]["resourceVersion"] == "2"
    with pytest.raises(KubeConflict):
        client.request("PUT", "/x", read)
    assert kube.requests == 3
    kube.shutdown()
    kube.server_close()


def test_a_replica_that_never_gets_warm(monkeypatch):
    bench = SimpleNamespace(trust=None, github=SimpleNamespace(dependencies={"a/b": HEAD.oid}))
    monkeypatch.setattr(goc_bench, "WARM_TIMEOUT_S", -1)
    with pytest.raises(TimeoutError, match="lacks 1"):
        goc_bench.Bench._wait_until_warm(bench, 1)


def test_requests_are_rewritten_for_another_head():
    other = load.Head("d" * 40, "e" * 40, "f" * 40)
    plain = load.Exchange("POST", "git-upload-pack", {}, f"want {HEAD.oid} {HEAD.tree} {HEAD.blob}".encode())
    packed = load.Exchange("POST", "", {"Content-Encoding": "gzip"}, load.gzip.compress(plain.body))
    wanted = f"want {other.oid} {other.tree} {other.blob}".encode()
    assert plain.for_head(HEAD, other) == wanted
    assert load.gzip.decompress(packed.for_head(HEAD, other)) == wanted


def test_usage_counts_descendants_that_run_and_that_ended():
    burn = "import time\nwhile time.process_time() < 0.3: pass\n"
    code = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {burn!r}])\nprint(flush=True)\ninput()"
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as parent:
        parent.stdout.readline()
        seen = load.usage(parent.pid)
        assert seen.cpu - seen.own >= 0.25
        assert seen.rss > seen.anonymous > 0
        parent.stdin.close()


def test_samples_until_stopped():
    sampler = load.Sampler([os.getpid()], 0.02)
    sampler.start()
    deadline = time.monotonic() + 10
    while len(sampler.samples) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    sampler.stop()
    summary = sampler.summary(0)
    assert summary["CPU cores, peak second"] >= 0
    assert summary["memory peak GiB, resident"] > 0
