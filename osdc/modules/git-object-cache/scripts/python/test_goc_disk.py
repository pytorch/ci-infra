"""Tests of the disk budget and the collector. Fills and views are real; usage and the clock are injected."""

import os
from pathlib import Path

import goc_disk
import pytest
from goc_barerepo import PACK_SUFFIXES, StorageError, inspect, pack_dir, pack_names
from goc_config import Limits, Root, ServiceConfig
from goc_disk import FILL_RESERVE_BYTES, Collector, DiskBudget, DiskPressureError, area_bytes
from goc_fixtures import RepoBuilder
from goc_git import run_git
from goc_metrics import Metrics
from goc_refs import MAIN_REF, Refs
from goc_state import Pin, ReplicaState, RepoState
from goc_storage import RepoStore

MIB = 1024**2
GIB = 1024**3
OID = "{:040x}".format


def sparse(path: Path, size: int) -> Path:
    path.touch()
    os.truncate(path, size)
    return path


def budget(total: int, free: int, **limits) -> DiskBudget:
    return DiskBudget(Path("/unused"), Limits(**limits), lambda: (total, free))


# --- budget -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "free", "available"),
    [
        (100 * GIB, 50 * GIB, 30 * GIB),
        (20 * GIB, 15 * GIB, 7 * GIB),
        (10 * GIB, 6 * GIB, 1 * GIB),
        (100 * GIB, 5 * GIB, -15 * GIB),
    ],
    ids=["ratio", "minimum", "at-most-half", "pressure"],
)
def test_available_keeps_headroom(total, free, available):
    assert budget(total, free).available() == available


def test_reservations_add_up_and_are_given_back():
    disk = budget(100, 100, min_free_bytes=10, min_free_ratio=0.1)
    with disk.reserve(60):
        assert disk.available() == 30
        with pytest.raises(DiskPressureError, match="31 bytes wanted, 30 available"), disk.reserve(31):
            pass
        with disk.reserve(30):
            assert disk.available() == 0
    assert disk.available() == 90


def test_a_failed_write_gives_its_reservation_back():
    disk = budget(100, 100, min_free_bytes=10)
    with pytest.raises(RuntimeError), disk.reserve(50):
        raise RuntimeError
    assert disk.available() == 80


def test_the_usage_is_that_of_the_volume(tmp_path):
    total, free = DiskBudget(tmp_path, Limits()).usage()
    disk = os.statvfs(tmp_path)
    assert total == disk.f_blocks * disk.f_frsize
    assert 0 < free <= total


# --- area_bytes -------------------------------------------------------------------------------


def test_area_bytes_counts_a_hardlink_once(tmp_path):
    def put(path, size):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(b"x" * size)

    put("stores/r.git/objects/pack/a.pack", 100)
    put("views/r/g1/r.git/HEAD", 5)
    put("views/r/g1/r.git/old.pack", 40)
    put("packs/r/g1/k.pack", 7)
    put("packs/.staging/k/k.pack", 3)
    put("quarantine/r/1.git/b.pack", 11)
    os.link(tmp_path / "stores/r.git/objects/pack/a.pack", tmp_path / "views/r/g1/r.git/a.pack")
    os.link(tmp_path / "views/r/g1/r.git/old.pack", tmp_path / "views/r/old.pack")
    assert area_bytes(tmp_path) == {
        "stores": 100,
        "views": 45,
        "packs": 7,
        "staging": 3,
        "quarantine": 11,
        "total": 166,
    }


def test_area_bytes_skips_a_file_deleted_meanwhile(tmp_path, monkeypatch):
    (tmp_path / "views").mkdir()
    (tmp_path / "views/kept").write_bytes(b"xx")
    monkeypatch.setattr(goc_disk.os, "walk", lambda root: [(str(root), [], ["gone", "kept"])])
    assert area_bytes(tmp_path)["total"] == 2


# --- collector --------------------------------------------------------------------------------


class World:
    """A replica with a root and dependencies, a disk of adjustable size, and its collector."""

    def __init__(self, tmp_path: Path, **limits):
        self.now = 1_800_000_000.0
        self.total, self.free = 1000 * GIB, 900 * GIB
        self.reading: set[str] = set()
        self.evicted: list[int] = []
        self.freed = 1
        self.ups: dict[str, RepoBuilder] = {}
        self.up_root = tmp_path / "up"
        self.limits = Limits(**limits)
        self.config = ServiceConfig((Root("root", "acme/root"),), ("https://git-a.test",), limits=self.limits)
        self.state = ReplicaState(tmp_path / "data/state/replica-state.json")
        self.store = RepoStore(tmp_path / "data", self.state, self.limits, lambda: self.now)
        self.metrics = Metrics()
        self.budget = DiskBudget(tmp_path / "data", self.limits, lambda: (self.total, self.free))
        self.collector = Collector(
            self.store,
            self.state,
            self.budget,
            self.limits,
            self.config,
            self.evict,
            self.reading.__contains__,
            self.metrics,
            lambda: self.now,
        )

    def evict(self, size: int) -> int:
        self.evicted.append(size)
        return self.freed

    def fill(self, repo_id: str) -> str:
        """Publish one more commit of its own branch, in a pack of its own, and pin it."""
        name = f"acme/{repo_id}"
        if repo_id not in self.ups:
            self.ups[repo_id] = RepoBuilder(self.up_root, name)
            self.state.repos[repo_id] = RepoState(repo_id, name, 0)
        up, repo = self.ups[repo_id], self.state.repos[repo_id]
        n = len(repo.packs) + len(repo.pins)
        main = up.oid(MAIN_REF) or up.commit({"base": b"base"})
        oid = up.commit({f"f{n}": str(self.now).encode()}, ref=f"refs/pull/{n}/head", parent=main)
        with self.store.quarantine(repo_id) as quarantine:
            wants = f"{main}:refs/new/0\n{oid}:refs/new/1\n".encode()
            run_git(
                quarantine,
                *("fetch", "-q", "--no-tags", "--stdin", f"file://{up.git_dir}"),
                stdin=wants,
                config={"fetch.unpackLimit": "1"},
            )
            self.store.publish(repo, quarantine=quarantine, pins=[oid], refs=Refs(MAIN_REF, {MAIN_REF: main}))
        return oid

    def value(self, name: str, **labels) -> float | None:
        return self.metrics.registry.get_sample_value(f"git_object_cache_{name}", labels)

    def pressure(self) -> None:
        self.free = self.total // 10

    def on_disk(self, repo_id: str) -> set[str]:
        return {path.name for path in (self.store.data_dir / "views" / repo_id).iterdir()}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_derived_packs_over_their_share_are_evicted(world):
    packs = world.store.data_dir / "packs/root/g1"
    packs.mkdir(parents=True)
    sparse(packs / "key.pack", 500 * GIB)
    world.collector.run_once()
    assert world.evicted == [150 * GIB]
    assert world.value("gc_runs_total", action="evict_packs") == 1
    world.total = 2000 * GIB
    world.free = 1999 * GIB
    world.collector.run_once()
    assert world.evicted == [150 * GIB]


def test_derived_packs_go_first_under_pressure(world):
    world.free, world.freed = 150 * GIB, 0
    world.collector.run_once()
    assert world.evicted == [50 * GIB + FILL_RESERVE_BYTES]
    assert world.value("gc_runs_total", action="evict_packs") is None


def test_cached_packs_make_room_for_a_fill(world):
    packs = world.store.data_dir / "packs/root/g1"
    packs.mkdir(parents=True)
    cached = [sparse(packs / f"{n}.pack", 100 * MIB) for n in range(51)]

    def evict(size):
        freed = 0
        while freed < size:
            cached.pop().unlink()
            freed += 100 * MIB
        world.free += freed
        return freed

    world.collector.evict_packs = evict
    world.total, world.free = 50 * GIB, 10 * GIB + 100 * MIB
    with pytest.raises(DiskPressureError), world.budget.reserve(FILL_RESERVE_BYTES):
        pass
    world.collector.run_once()
    with world.budget.reserve(FILL_RESERVE_BYTES):
        pass
    assert len(cached) == 49


def test_the_room_kept_for_a_fill_grows_with_each_one_cut_up_to_the_largest_fetch(tmp_path):
    world = World(tmp_path, max_fetch_bytes=3 * FILL_RESERVE_BYTES)
    world.free, world.freed = 200 * GIB, 0
    for _ in range(3):
        world.collector.run_once()
        world.budget.want_more()
    assert world.evicted == [n * FILL_RESERVE_BYTES for n in (1, 2, 3)]


@pytest.mark.parametrize("cut", [False, True])
def test_pins_go_when_a_fill_has_no_room(world, cut):
    pins = []
    for _ in range(2):
        world.now += 1
        pins.append(world.fill("root"))
    world.free = 200 * GIB + FILL_RESERVE_BYTES
    world.collector.run_once()
    assert set(world.state.repos["root"].pins) == set(pins)
    if cut:
        world.budget.want_more()
    else:
        world.free -= 1
    world.collector.run_once()
    assert set(world.state.repos["root"].pins) == {pins[1]}


def test_only_expired_unread_views_are_dropped(world):
    world.fill("root")
    repo = world.state.repos["root"]
    first = repo.current
    second = world.store.mint(repo).handle
    current = world.store.mint(repo).handle
    world.now += 3600 + 59
    world.collector.run_once()
    assert world.on_disk("root") == {first, second, current}
    world.now += 1
    world.reading.add(second)
    world.collector.run_once()
    assert world.on_disk("root") == set(repo.generations) == {second, current}
    assert world.value("gc_runs_total", action="drop_generation") == 1
    world.reading.clear()
    world.now += 10**6
    world.collector.run_once()
    assert world.on_disk("root") == {current}
    assert ReplicaState.load(world.state.path) == world.state


def test_pins_past_the_bound_go_oldest_first(tmp_path):
    world = World(tmp_path, max_pins_per_root=3, max_pins_per_dep=1)
    for repo_id in ("root", "dep-a"):
        repo = world.state.repos[repo_id] = RepoState(repo_id, f"acme/{repo_id}", 0)
        repo.pins = {OID(n): Pin(last_used) for n, last_used in enumerate([50.0, 10.0, 40.0, 20.0, 30.0])}
    world.collector.run_once()
    assert set(world.state.repos["root"].pins) == {OID(0), OID(2), OID(4)}
    assert set(world.state.repos["dep-a"].pins) == {OID(0)}
    assert world.value("gc_runs_total", action="drop_pins") == 1
    assert world.value("gc_runs_total", action="repack") is None
    world.collector.run_once()
    assert world.value("gc_runs_total", action="drop_pins") == 1


def test_pressure_drops_the_oldest_quarter_and_repacks(world):
    pins = []
    for repo_id in ("dep-a", "root", "root", "root", "root"):
        world.now += 1
        pins.append(world.fill(repo_id))
    world.pressure()
    root, dep = world.state.repos["root"], world.state.repos["dep-a"]
    old_views = set(root.generations)
    world.collector.run_once()
    assert set(dep.pins) == set()
    assert set(root.pins) == set(pins[2:])
    for repo, dropped, kept in ((dep, pins[0], []), (root, pins[1], pins[2:])):
        assert len(repo.packs) == 1
        store = world.store.store_dir(repo.repo_id)
        with pytest.raises(StorageError):
            inspect(store, {dropped})
        assert pack_names(world.store.view_dir(repo.repo_id, repo.current)) == set(repo.packs)
        run_git(store, "rev-list", "--objects", "--quiet", "--all", *kept)
    assert old_views < set(root.generations)
    assert world.value("gc_runs_total", action="repack") == 2


def test_pressure_repacks_again_only_once_the_replaced_packs_can_go(world):
    for _ in range(3):
        world.now += 1
        world.fill("root")
    world.pressure()
    repo = world.state.repos["root"]
    world.collector.run_once()
    assert len(repo.pins) == 2
    world.now += 3600 + 60
    world.collector.run_once()
    assert len(repo.pins) == 2
    assert world.value("gc_runs_total", action="repack") == 1
    world.now += 1
    world.collector.run_once()
    assert len(repo.pins) == 1
    assert world.value("gc_runs_total", action="repack") == 2


def test_no_repack_when_it_does_not_fit(world):
    world.fill("root")
    world.free = 10
    world.collector.run_once()
    assert len(world.state.repos["root"].pins) == 1
    assert world.value("gc_runs_total", action="repack") is None


def test_each_repack_must_still_fit_when_its_turn_comes(world, monkeypatch, caplog):
    for repo_id in ("dep-a", "root", "root", "dep-a", "dep-a"):
        world.now += 1
        world.fill(repo_id)
    world.pressure()
    compact = world.store.compact

    def filling_the_volume(repo, *, full):
        compact(repo, full=full)
        world.free = 10

    monkeypatch.setattr(world.store, "compact", filling_the_volume)
    world.collector.run_once()
    assert len(world.state.repos["dep-a"].packs) == 1
    assert len(world.state.repos["root"].packs) == 2
    assert world.value("gc_runs_total", action="repack") == 1
    assert "no room to repack acme/root" in caplog.text


def test_packs_are_not_rolled_up_when_that_does_not_fit(tmp_path, caplog):
    world = World(tmp_path, max_packs_per_repo=3)
    for _ in range(4):
        world.fill("root")
    repo, packs = world.state.repos["root"], pack_dir(world.store.store_dir("root"))
    before = repo.packs
    sizes = [sum((packs / f"{name}{suffix}").stat().st_size for suffix in PACK_SUFFIXES) for name in before]
    world.free = sum(sizes) - max(sizes)
    world.collector.run_once()
    assert repo.packs == before
    assert "no room to compact acme/root" in caplog.text
    world.free += 1
    world.collector.run_once()
    assert len(repo.packs) == 2


def test_many_packs_are_compacted_and_the_current_view_moves_to_them(tmp_path):
    world = World(tmp_path, max_packs_per_repo=3)
    pins = [world.fill("root") for _ in range(3)]
    world.collector.run_once()
    repo = world.state.repos["root"]
    assert len(repo.packs) == 3
    pins.append(world.fill("root"))
    world.collector.run_once()
    assert len(repo.packs) == 2
    view = world.store.view_dir("root", repo.current)
    assert pack_names(view) == set(repo.packs)
    run_git(view, "rev-list", "--objects", "--quiet", *pins)
    assert world.value("gc_runs_total", action="compact") == 1


def test_one_failing_repository_does_not_stop_the_others(tmp_path, caplog):
    world = World(tmp_path, max_packs_per_repo=1)
    for repo_id in ("dep-a", "root"):
        for _ in range(3):
            world.fill(repo_id)
    broken = world.state.repos["dep-a"]
    (pack_dir(world.store.store_dir("dep-a")) / f"{broken.packs[0]}.pack").unlink()
    world.pressure()
    world.collector.run_once()
    assert "sizing acme/dep-a failed" in caplog.text
    assert "compacting acme/dep-a failed" in caplog.text
    assert len(world.state.repos["root"].packs) == 1
    assert world.value("pins", repo="root") == 2


def test_a_failing_pack_cache_does_not_stop_the_rest(world, caplog):
    def broken(size):
        raise OSError("no such device")

    world.fill("root")
    world.collector.evict_packs = broken
    world.pressure()
    world.collector.run_once()
    assert "evicting derived packs failed" in caplog.text
    assert world.value("generations", repo="root") == 2


def test_gauges_and_expired_negatives(world):
    world.fill("root")
    world.fill("dep-a")
    world.fill("dep-b")
    world.state.repos["root"].negatives = {OID(1): world.now + 1, OID(2): world.now}
    world.state.repos["dep-a"].negatives = {OID(3): world.now + 1}
    world.collector.run_once()
    assert set(world.state.repos["root"].negatives) == {OID(1)}
    assert world.value("negative_entries") == 2
    assert world.value("generations", repo="root") == 1
    assert world.value("generations", repo="dependency") == 2
    assert world.value("pins", repo="root") == 1
    assert world.value("pins", repo="dependency") == 2
    assert world.value("disk_free_bytes") == world.free
    for area, size in area_bytes(world.store.data_dir).items():
        assert world.value("disk_bytes", area=area) == size
    assert world.value("disk_bytes", area="stores") > 0
    assert ReplicaState.load(world.state.path) == world.state


@pytest.mark.parametrize("size", [50, 80, 100])
def test_the_available_gauge_reaches_zero_when_fills_are_refused(world, size):
    headroom = max(8 * GIB, size * GIB // 5)
    for spare in (3 * GIB, 0, -GIB):
        world.total, world.free = size * GIB, headroom + spare
        world.collector.run_once()
        assert world.value("disk_available_bytes") == spare
        assert world.value("disk_free_bytes") == world.free


def test_the_available_gauge_leaves_out_what_running_fills_reserved(world):
    world.total, world.free = 100 * GIB, 30 * GIB
    with world.budget.reserve(4 * GIB):
        world.collector.run_once()
    assert world.value("disk_available_bytes") == 6 * GIB


def test_gauges_return_to_zero_after_a_purge(world):
    world.fill("root")
    world.fill("dep-a")
    world.collector.run_once()
    for repo_id in ("root", "dep-a"):
        world.store.purge(repo_id)
    world.collector.run_once()
    for label in ("root", "dependency"):
        assert world.value("generations", repo=label) == world.value("pins", repo=label) == 0
    assert world.value("disk_bytes", area="total") == 0
