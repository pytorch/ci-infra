#!/usr/bin/env python3
"""Offline capacity benchmark: what CPU, memory, disk and API traffic a replica needs for a rate of job starts.

Each replica is a process of its own that runs the production service. GitHub and the Kubernetes
API are stand-ins in this process. Real checkouts prove the flow and give the requests, which the
load then repeats over HTTPS, throwing the answers away.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import functools
import http.client
import json
import multiprocessing
import os
import platform
import random
import re
import shutil
import ssl
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import goc_bench_load as load
import goc_disk
from goc_config import GENERATION_HEADER, PROFILE_MAIN, PROFILE_PIN, dependency_repo_id
from goc_fixtures import FakeGitHub, RepoBuilder, make_tls
from goc_git import config_env, git_version, run_git
from goc_refs import MAIN_REF

if TYPE_CHECKING:
    from collections.abc import Iterator

    from goc_fixtures import ServerTls

FETCH_ARGS = {"treeless": "--filter=tree:0", "shallow": "--depth=1"}
# (files, KiB packed) of each PyTorch submodule at its pin.
SHAPES = (
    *((21, 112), (45, 260), (44, 348), (192, 312), (281, 388), (372, 1076), (250, 1000), (7, 44), (238, 1680)),
    *((143, 880), (118, 228), (2250, 5644), (567, 3316), (7641, 9948), (1888, 4064), (142, 772), (4, 52)),
    *((296, 336), (179, 416), (1163, 9636), (1857, 2412), (266, 1000), (371, 1284), (2141, 21176), (10912, 7636)),
    *((5498, 16704), (330, 1836), (1013, 5296), (1950, 4404), (1096, 14316), (1678, 1308), (4850, 12324)),
    *((7933, 42548), (7734, 103744)),
)
LOAD_PROCESSES = 16
FILL_BUDGET_S = 15
WARM_TIMEOUT_S = 1500
LABEL_RE = re.compile(r'(\w+)="([^"]*)"')
NODES = {"m7i.12xlarge (Meta)": 48, "m7i.4xlarge (LF)": 16, "m5.4xlarge (staging)": 16}
CROSS_AZ_USD_PER_GB = 0.02
CROSS_AZ_SHARE = {"3 AZs": 2 / 3, "5 workload AZs (LF)": 4 / 5}


@dataclass(frozen=True)
class Scenario:
    """Job starts per minute, and how many of them are on one head: the others are each on their own."""

    what: str
    replicas: int
    spread: bool
    starts: int
    same_head: int
    submodules: float | None = None
    fetch: str = "treeless"


SCENARIOS = {
    "split": Scenario("both replicas, 110 starts/min", 2, True, 110, 59),
    "one-head": Scenario("all 59 starts of one head on one of two replicas", 2, False, 59, 59),
    "survivor": Scenario("one replica left, 110 starts/min", 1, False, 110, 59),
    "all-submodules": Scenario("one replica left, every start takes submodules", 1, False, 110, 59, 1.0),
    "shallow": Scenario("one replica left, 20 starts/min at depth 1 with submodules", 1, False, 20, 11, 1.0, "shallow"),
}


class GitHub(FakeGitHub):
    """The given clone, with submodules of its own added to its main, and pull requests on top."""

    def __init__(self, directory: Path, tls: ServerTls, source: Path, dependencies: int, delay_s: float):
        super().__init__(directory, tls)
        self._root = RepoBuilder(directory, load.ROOT.name).git_dir
        clone = ("-C", str(source))
        objects = run_git(None, *clone, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        (self._root / "objects/info/alternates").write_bytes(objects)
        base = run_git(None, *clone, "rev-parse", "--verify", "main^{commit}").decode().strip()
        nested = [self._dependency(dependencies + i, {}) for i in range((dependencies + 4) // 5)]
        direct = [self._dependency(i, dict(nested[i : i + 1])) for i in range(dependencies)]
        self.dependencies = dict(direct + nested)  # name -> commit
        listed = run_git(None, *clone, "ls-tree", "-r", "-z", base).decode().split("\0")
        links = [entry.partition("\t")[2] for entry in listed if entry.startswith("160000")]
        modules = "".join(f'[submodule "{n}"]\n\tpath = {n}\n\turl = https://github.com/{n}.git\n' for n, _ in direct)
        change = [f"D {path}\n" for path in links] + [f"M 160000 {oid} {name}\n" for name, oid in direct]
        self._commit({MAIN_REF: "".join(change) + _file(".gitmodules", modules)}, base)
        self.main = self._oids(MAIN_REF)[0]
        self._heads = 0
        for name in (load.ROOT.name, *self.dependencies):
            self.fail(name, hang_s=delay_s)

    def _dependency(self, index: int, nested: dict[str, str]) -> tuple[str, str]:
        files, kib = SHAPES[index % len(SHAPES)]
        size = kib * 1024 // files
        noise = random.Random(index).randbytes(size * files)  # noqa: S311
        content = {f"d{i % 97}/f{i}": noise[i * size : (i + 1) * size] for i in range(files)}
        repo = RepoBuilder(self.root, f"bench/dep-{index:03}")
        links = {name: (f"https://github.com/{name}.git", oid) for name, oid in nested.items()}
        return repo.name, repo.commit(content, submodules=links)

    def _commit(self, changes: dict[str, str], parent: str) -> None:
        """One commit on `parent` per ref, dated now: older than its parent, it would slow git's walks."""
        who = f"committer Bench <bench@example.com> {int(time.time())} +0000"
        commits = [f"commit {ref}\n{who}\ndata 5\nbench\nfrom {parent}\n{change}\n" for ref, change in changes.items()]
        run_git(self._root, "fast-import", "--quiet", "--force", stdin="".join(commits).encode())

    def _oids(self, *revisions: str) -> list[str]:
        return run_git(self._root, "rev-parse", *revisions).decode().split()

    def heads(self, count: int) -> list[load.Head]:
        """New commits on main, as pull requests make them."""
        numbers = range(self._heads + 1, self._heads + count + 1)
        self._heads += count
        content = {f"refs/pull/{n}/head": f"{n} {time.time_ns()}" for n in numbers}
        self._commit({ref: _file("bench-head.txt", text) for ref, text in content.items()}, self.main)
        return [load.Head(*self._oids(ref, f"{ref}^{{tree}}", f"{ref}:bench-head.txt")) for ref in content]

    def phase(self, name: str, exchanges: list[load.Exchange]) -> str:
        """What a connection fetched: named as the pack cache's phases."""
        body = b"".join(exchange.plain() for exchange in exchanges)
        if b"filter tree:0" in body or b"deepen" in body:
            return "history" if b"filter" in body else "shallow"
        want = body.partition(b"want ")[2][:40].decode()
        return run_git(self.root / f"{name}.git", "cat-file", "-t", want).decode().strip()


def _file(path: str, text: str) -> str:
    return f"M 100644 inline {path}\ndata {len(text)}\n{text}\n"


class Bench:
    def __init__(self, args: argparse.Namespace, work: Path):
        self.args, self.work = args, work
        self.tls = make_tls(work / "tls")
        self.trust = ssl.create_default_context(cafile=str(self.tls.ca_file))
        self.kube = load.KubeStandIn(self.tls, args.api_latency_ms / 1000)
        self.github = GitHub(work / "github", self.tls, args.repo, args.dependencies, args.upstream_delay_s)
        self.github.start()
        threading.Thread(target=self.kube.serve_forever, daemon=True).start()
        self.fill_s = 0.0
        self._recorded: dict[str, tuple[load.Head, load.Checkout, tuple[load.Checkout, ...]]] = {}
        cpus = sorted(os.sched_getaffinity(0))
        self._cpus = [frozenset(cpus[i * args.cpus : (i + 1) * args.cpus]) for i in range(2)]
        if args.cpus:
            os.sched_setaffinity(0, cpus[2 * args.cpus :])

    def close(self) -> None:
        self.github.close()
        self.kube.shutdown()
        self.kube.server_close()

    def data_dir(self, index: int) -> Path:
        return self.work / f"replica-{index}" / "data"

    @contextlib.contextmanager
    def replicas(self, count: int) -> Iterator[tuple[list[int], list[tuple[int, int, int]]]]:
        """Running, warm and with an empty pack cache: their pids, and their client, peer and ops ports."""
        context = multiprocessing.get_context("spawn")
        began = time.monotonic()
        running = []
        for index in range(count):
            shutil.rmtree(self.data_dir(index) / "packs", ignore_errors=True)
            ours, theirs = context.Pipe()
            spec = load.ReplicaSpec(
                *(index, self.data_dir(index).parent, self.tls.ca_file.parent),
                *(f"https://localhost:{self.kube.server_port}", self.github.origin),
                *(self.args.volume_gib * 1024**3, self._cpus[index]),
            )
            process = context.Process(target=load.replica, args=(spec, theirs), daemon=True)
            process.start()
            theirs.close()
            running.append((process, ours))
        try:
            ports = [pipe.recv() for _, pipe in running]
            for index, (_, pipe) in enumerate(running):
                # Nothing listens on port 1: notifications to a lost replica fail.
                pipe.send([f"https://localhost:{ports[1 - index][1] if count == 2 else 1}"])
            for client_port, _, _ in ports:
                self._wait_until_warm(client_port)
            self.fill_s = self.fill_s or time.monotonic() - began
            yield [process.pid for process, _ in running], ports
        finally:
            for process, pipe in running:
                with contextlib.suppress(BrokenPipeError):  # it died, which recv or the jobs reported
                    pipe.send(None)
                process.join(60)

    def _wait_until_warm(self, port: int) -> None:
        client = load.Client(port, self.trust, load.JobResult())
        deadline = time.monotonic() + WARM_TIMEOUT_S
        missing = len(self.github.dependencies)
        while missing:
            if time.monotonic() > deadline:
                raise TimeoutError(f"a replica still lacks {missing} dependencies")
            time.sleep(0.2)
            with contextlib.suppress(http.client.HTTPException):  # a miss, until main is published
                known = client.lookup(load.ROOT.repo_id, self.github.main, PROFILE_MAIN)["dependencies"]
                missing = len(self.github.dependencies) - sum(len(dep["pins"]) for dep in known)

    def recorded(self, fetch: str) -> tuple[load.Head, load.Checkout, tuple[load.Checkout, ...]]:
        """The requests of a real checkout of a head and of every submodule."""
        if fetch not in self._recorded:
            head = self.github.heads(1)[0]
            with self.replicas(1) as (_, [(port, _, _)]):
                check_out = functools.partial(self._check_out, port, fetch)
                extra = ["+refs/heads/main:refs/remotes/origin/main"] if fetch == "treeless" else []
                root = check_out(load.ROOT.canonical, load.ROOT.repo_id, head.oid, *extra)
                pins = self.github.dependencies.items()
                deps = tuple(check_out(name, dependency_repo_id(name), oid) for name, oid in pins)
            self._recorded[fetch] = (head, root, deps)
        return self._recorded[fetch]

    def _check_out(self, port: int, fetch: str, name: str, repo_id: str, oid: str, *extra: str) -> load.Checkout:
        profile = PROFILE_MAIN if extra else PROFILE_PIN
        handle = load.Client(port, self.trust, load.JobResult()).lookup(repo_id, oid, profile)["generation"]
        recorder = load.Recorder(port, self.trust)
        threading.Thread(target=recorder.serve_forever, args=(0.05,), daemon=True).start()
        target = self.work / "checkout"
        settings = {
            "remote.origin.url": f"http://127.0.0.1:{recorder.server_port}/v1/git/{repo_id}.git",
            "http.extraHeader": f"{GENERATION_HEADER}: {handle}",
            # Larger requests would go out chunked, after a probe.
            "http.postBuffer": str(16 * 1024**2),
        }
        git = functools.partial(run_git, target / ".git", timeout=600, env=config_env(settings))
        try:
            run_git(None, "init", "--quiet", str(target))
            git("fetch", "--quiet", "--no-tags", FETCH_ARGS[fetch], "origin", oid, *extra)
            git("--work-tree", str(target), "checkout", "--quiet", "--detach", oid)
        finally:
            recorder.shutdown()
            recorder.server_close()
            shutil.rmtree(target, ignore_errors=True)
        sessions = [(self.github.phase(name, exchanges), tuple(exchanges)) for exchanges in recorder.sessions]
        return load.Checkout(repo_id, oid, tuple(sessions))

    def run(self, scenario: Scenario) -> dict:
        args, chance = self.args, random.Random(1)  # noqa: S311
        scale = args.starts / 110 * args.duration / 60
        starts, same = (max(1, round(count * scale)) for count in (scenario.starts, scenario.same_head))
        share = args.submodule_share if scenario.submodules is None else scenario.submodules
        head, root, _ = self.recorded(scenario.fetch)
        _, _, dependencies = self.recorded(args.dependency_fetch or scenario.fetch)
        first, *others = self.github.heads(1 + starts - same)
        heads = chance.sample([first] * same + others, starts)
        with_submodules = set(chance.sample(range(starts), round(share * starts)))
        with self.replicas(scenario.replicas) as (pids, ports):
            targets = [port for port, _, _ in ports[: 2 if scenario.spread else 1]]
            plan = load.Plan(self.tls.ca_file, head, root, dependencies)
            before = [goc_disk.area_bytes(self.data_dir(index)) for index in range(len(pids))]
            upstream, api, busy = len(self.github.requests), (self.kube.requests, self.kube.bytes), os.getloadavg()[0]
            sampler = load.Sampler(pids, min(1.0, args.duration / 4))
            with concurrent.futures.ProcessPoolExecutor(LOAD_PROCESSES, multiprocessing.get_context("spawn")) as pool:
                list(pool.map(time.sleep, [0.5] * LOAD_PROCESSES))
                times = [time.monotonic() + 0.5 + i * args.duration / starts for i in range(starts)]
                asked = chance.choices(targets, k=starts)
                jobs = list(map(load.Job, times, asked, heads, [i in with_submodules for i in range(starts)]))
                sampler.start()
                shares = [jobs[i::LOAD_PROCESSES] for i in range(LOAD_PROCESSES)]
                results = [r for done in pool.map(functools.partial(load.run_jobs, plan), shares) for r in done]
                sampler.stop()
            metrics = sum((load.scrape(port) for _, _, port in ports), Counter())
            disk = [goc_disk.area_bytes(self.data_dir(index)) for index in range(len(pids))]
        seconds = sampler.samples[-1][0] - sampler.samples[0][0]
        requests = self.github.requests[upstream:]
        read_s = metrics["visibility_read_seconds_sum", ""]
        return {
            "load average of the host, before and after": [busy, os.getloadavg()[0]],
            **_jobs(results),
            **{key: max(sampler.summary(i)[key] for i in range(len(pids))) for key in sampler.summary(0)},
            "CPU s per start, all replicas": sum(sampler.summary(i)["CPU s"] for i in range(len(pids))) / starts,
            "git requests/s": sum(result.git_requests for result in results) / seconds,
            **_packs(metrics),
            "disk GB": {area: max(used[area] for used in disk) / 1e9 for area in disk[0]},
            "disk GB, growth": max(now["total"] - then["total"] for now, then in zip(disk, before, strict=True)) / 1e9,
            "Kubernetes API requests/s": (self.kube.requests - api[0]) / seconds,
            "Kubernetes API kB/s": (self.kube.bytes - api[1]) / seconds / 1e3,
            "visibility read ms, mean": read_s / metrics["visibility_read_seconds_count", ""] * 1e3,
            "GitHub requests": len(requests),
            "GitHub MB": sum(exchange.bytes_out for exchange in requests) / 1e6,
            "errors": sum(len(result.errors) for result in results) + _git_errors(metrics),
            "first errors": "; ".join([error for result in results for error in result.errors][:3]) or "-",
        }


def _spread(values: list[float], unit: float = 1.0) -> list[float]:
    """p50, p95 and maximum."""
    ranked = sorted(values)
    return [ranked[min(len(ranked) - 1, int(share * len(ranked)))] * unit for share in (0.5, 0.95, 1)] if ranked else []


def _jobs(results: list[load.JobResult]) -> dict:
    received = sum((result.received for result in results), Counter())
    fills = [fill for result in results for fill in result.fills]
    rows = {"job starts": len(results), "job starts with submodules": sum(result.submodules for result in results)}
    for submodules, what in ((False, "root alone"), (True, "with submodules")):
        rows[f"job s, {what}"] = _spread([sum(r.phases.values()) for r in results if r.submodules == submodules])
    for phase in dict.fromkeys(phase for result in results for phase in result.phases):
        rows[f"  {phase} s"] = _spread([result.phases[phase] for result in results if phase in result.phases])
    return {
        **rows,
        "cold fill s": _spread(fills),
        f"cold fills over {FILL_BUDGET_S} s": sum(fill > FILL_BUDGET_S for fill in fills),
        "lookup ms": _spread([lookup for result in results for lookup in result.lookups], 1e3),
        "GB served": received.total() / 1e9,
        "Gbit/s, peak second": max(received.values(), default=0) * 8 / 1e9,
    }


def _packs(metrics: Counter) -> dict[str, dict[str, int]]:
    rows = defaultdict(dict)
    for (name, labels), count in metrics.items():
        if name == "pack_requests_total":
            label = dict(LABEL_RE.findall(labels))
            rows[f"packs, {label['phase']}"][label["outcome"]] = int(count)
    return dict(rows)


def _git_errors(metrics: Counter) -> int:
    failed = (n for (name, labels), n in metrics.items() if name == "git_requests_total" and '"ok"' not in labels)
    return int(sum(failed))


def _model(results: dict[str, dict]) -> list[str]:
    lines = ["MODEL, computed from the above. How live traffic spreads and what else runs on a node are not measured."]
    for name, rows in results.items():
        mean, peak = rows["CPU cores, average"], rows["CPU cores, peak second"]
        nodes = [f"{node} {mean / cpus:.0%} (peak {peak / cpus:.0%})" for node, cpus in NODES.items()]
        lines.append(f"  {name}: the busiest replica takes this share of a node's vCPUs: {', '.join(nodes)}")
        gigabytes = rows["GB served"] / rows["job starts"] * 1000
        costs = [f"{where} ${gigabytes * share * CROSS_AZ_USD_PER_GB:.2f}" for where, share in CROSS_AZ_SHARE.items()]
        lines.append(f"  {name}: cross-AZ traffic of 1,000 job starts ({gigabytes:,.0f} GB served): {', '.join(costs)}")
    return lines


def _text(value: str | float | list | dict) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return ", ".join(f"{key} {_text(item)}" for key, item in value.items() if item)
    if isinstance(value, list):
        return " / ".join(map(_text, value)) or "-"
    return f"{value:.3g}" if isinstance(value, float) and value < 100 else f"{value:.0f}"


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True, help="a clone of pytorch/pytorch, only read")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="default: all of them")
    parser.add_argument("--starts", type=int, default=110, help="job starts per minute that stand for the full load")
    parser.add_argument("--duration", type=float, default=60, help="seconds of load per scenario")
    parser.add_argument("--dependencies", type=int, default=35, help="submodules of main, a fifth more are nested")
    parser.add_argument("--submodule-share", type=float, default=0.25, help="assumed share of starts that take them")
    parser.add_argument("--dependency-fetch", choices=FETCH_ARGS, help="default: as the root is fetched")
    parser.add_argument("--cpus", type=int, default=8, help="CPUs of each replica, 0: all")
    parser.add_argument("--volume-gib", type=int, default=50)
    parser.add_argument("--api-latency-ms", type=float, default=5)
    parser.add_argument("--upstream-delay-s", type=float, default=0.5, help="added to every request to GitHub")
    parser.add_argument("--work", type=Path, help="where to put a temporary directory of up to 15 GB")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _arguments(argv)
    with (
        tempfile.TemporaryDirectory(prefix="goc-bench-", dir=args.work) as work,
        contextlib.closing(Bench(args, Path(work))) as bench,
    ):
        results = {name: bench.run(SCENARIOS[name]) for name in args.scenario or SCENARIOS}
    cpu = re.search(r"model name\s*: (.*)", Path("/proc/cpuinfo").read_text())
    host = [cpu[1] if cpu else platform.machine(), git_version(), f"Python {platform.python_version()}"]
    if args.json:
        print(json.dumps({"host": host, "first fill s": bench.fill_s, "scenarios": results}))
        return
    print(f"{', '.join(host)}, {args.cpus or 'all'} CPUs per replica\nfirst fill of a replica: {bench.fill_s:.0f} s")
    for name, rows in results.items():
        print(f"\n{name}: {SCENARIOS[name].what}")
        for label, value in rows.items():
            print(f"  {label:42} {_text(value)}")
    print("\n".join(["", *_model(results)]))


if __name__ == "__main__":
    main()
