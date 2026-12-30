"""Tests of goc_publisher.py, goc_refresh.py, goc_fillguard.py and goc_registry.py: replicas that share one
visibility record fill themselves from a real git upstream, on clocks the tests move."""

import threading
import time
from dataclasses import replace
from email.utils import formatdate
from pathlib import Path

import goc_publisher
import pytest
from goc_barerepo import StorageError, pack_dir
from goc_config import Limits, Root, ServiceConfig, dependency_repo_id
from goc_disk import FILL_RESERVE_BYTES, Collector, DiskBudget
from goc_fixtures import FakeGitHub, RepoBuilder, make_tls
from goc_fixtures_store import FileVisibilityStore
from goc_git import GitError, run_git
from goc_lookup import LookupService
from goc_metrics import Metrics
from goc_publisher import Publisher
from goc_refs import MAIN_REF
from goc_scheduler import BACKGROUND, FillScheduler
from goc_state import Dependency, ReplicaState
from goc_storage import RepoStore
from goc_upstream import Upstream, UpstreamError
from goc_visibility import VisibilityUnavailableError

ROOT = "acme/root"
LIB = "acme/lib"
LIB_ID = dependency_repo_id(LIB)
TRUNK, RELEASE = "refs/heads/trunk", "refs/heads/release/1.0"
MISSING = "1" * 40
OTHER_MISSING = "2" * 40
WAIT_S = 20
GIB = 1024**3


def until(condition):
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.005)


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class InlineScheduler:
    """Runs each job at once on the caller's thread, or refuses it."""

    def __init__(self, *_):
        self.submitted = []
        self.running = set()
        self.busy = False

    def start(self):
        pass

    close = start

    def submit(self, key, priority, job):
        if key in self.running:
            return "joined"
        if self.busy:
            return "busy"
        self.submitted.append((key, priority))
        self.running.add(key)
        try:
            job()
        finally:
            self.running.discard(key)
        return "started"


class Replica:
    """One replica over its own data directory, as a restarted one finds it."""

    def __init__(
        self,
        world,
        name,
        roots=None,
        scheduler=InlineScheduler,
        clock=None,
        max_stale_main_s=43200,
        poll=True,
        **limits,
    ):
        self.world = world
        self.name = name
        self.clock = clock or world.clock
        self.data = world.path / name
        self.config = ServiceConfig(
            roots=roots or (Root("root", "Acme/Root"),),
            replicas=("https://git-a.git-object-cache.svc",),
            max_stale_main_s=max_stale_main_s,
            limits=Limits(**limits),
        )
        self.metrics = Metrics()
        self.state = ReplicaState.load(self.data / "state" / "replica-state.json")
        self.store = RepoStore(self.data, self.state, self.config.limits, self.clock)
        self.store.reconcile()
        self.upstream = Upstream(self.config, self.metrics, world.github.origin, world.github.ca_file, self.clock)
        self.upstream.start()
        self.visibility = FileVisibilityStore(
            world.path / "visibility.json", name, self.clock, self.config.limits.withdrawal_hold_s
        )
        self.visibility.expect(self.state.incarnation, self.state.epochs)
        self.scheduler = scheduler(self.config.limits, self.metrics)
        self.scheduler.start()
        self.notified = []
        self.cancelled = []
        self.publisher = Publisher(
            self.config,
            self.state,
            self.store,
            self.upstream,
            self.visibility,
            self.scheduler,
            DiskBudget(self.data, self.config.limits, lambda: (100 * GIB, 90 * GIB)),
            self.metrics,
            notify=lambda *pin: self.notified.append(pin),
            cancel_readers=self.cancelled.append,
            clock=self.clock,
        )
        self.service = LookupService(
            self.config, self.state, self.store, self.visibility, self.publisher, self.metrics, self.clock
        )
        if poll:
            self.poll()

    def close(self):
        self.upstream.close()
        self.scheduler.close()

    def poll(self):
        self.publisher.on_record(self.visibility.read_authoritative())

    def tick(self, seconds=0.0):
        """What the server does every second, once, after this much time."""
        self.clock.now += seconds
        self.poll()
        self.publisher.refresh_due()

    def lookup(self, oid, profile="pin", repo_id="root"):
        return self.service.lookup(repo_id, oid, profile)

    def repo(self, repo_id="root"):
        return self.state.repos[repo_id]

    def refs(self, repo_id="root"):
        return self.store.refs(self.repo(repo_id)).refs

    def eligible(self, repo_id="root"):
        return self.state.eligible(self.visibility.read_authoritative(), repo_id)

    def served(self, oid, repo_id="root"):
        """Whether the current view serves the commit and everything it reaches."""
        repo = self.repo(repo_id)
        try:
            run_git(self.store.view_dir(repo_id, repo.current), "rev-list", "--objects", "--quiet", oid)
        except GitError:
            return False
        return True

    def refuse_writes(self):
        """Have the API server take no change of the visibility record, while it can be read. Returns
        the withdrawals saved and the readers ended by the time of each change."""
        before = []

        def refused(*_):
            before.append((set(ReplicaState.load(self.state.path).withdrawing), list(self.cancelled)))
            raise OSError("forbidden")

        self.visibility._write = refused
        return before

    def accept_writes(self):
        del self.visibility._write

    def gauge(self, name, **labels):
        return self.metrics.registry.get_sample_value(f"git_object_cache_{name}", labels)

    def fills(self, outcome, repo="root"):
        return self.gauge("fills_total", repo=repo, outcome=outcome) or 0


class World:
    """The upstream, the shared record, and the replicas of one test."""

    def __init__(self, path: Path):
        self.path = path
        self.clock = Clock()
        self.github = FakeGitHub(path / "github", make_tls(path / "tls"))
        self.github.start()
        self.replicas = []
        self.root = self.repo(ROOT)
        self.main = self.root.commit({"a.txt": b"one\n"})

    def repo(self, name):
        return RepoBuilder(self.path / "github", name)

    def replica(self, name="a", **options):
        replica = Replica(self, name, **options)
        self.replicas.append(replica)
        return replica

    def warm(self, name="a", **options):
        replica = self.replica(name, **options)
        replica.tick()
        assert replica.repo().main
        return replica

    def restart(self, replica, **options):
        replica.close()
        self.replicas.remove(replica)
        return self.replica(replica.name, **options)

    def pull(self, n, content=b"pull\n"):
        """A commit that only a pull request holds."""
        return self.root.commit({f"pr{n}.txt": content}, ref=f"refs/pull/{n}/head", parent=self.main)

    def asked(self, name=ROOT):
        """Requests that reached the repository upstream."""
        return self.github.count(name, "ls-refs") + self.github.count(name, "discovery")

    def default_branch(self, name):
        run_git(self.root.git_dir, "symbolic-ref", "HEAD", f"refs/heads/{name}")

    def forgotten(self, name=ROOT):
        """Make the repository private."""
        (self.path / "github" / f"{name}.git").rename(self.path / "private.git")

    def public_again(self, name=ROOT):
        (self.path / "private.git").rename(self.path / "github" / f"{name}.git")

    def close(self):
        self.github.close()
        for replica in self.replicas:
            replica.close()


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.close()


# Refreshes


def test_a_refresh_publishes_main_releases_and_version_tags_only(world):
    root = world.root
    release = root.commit({"r.txt": b"release\n"}, ref="refs/heads/release/1.0", parent=world.main)
    only_viable = root.commit({"v.txt": b"viable\n"}, ref="refs/heads/viable/strict", parent=world.main)
    ciflow = root.commit({"c.txt": b"ciflow\n"}, ref="refs/heads/work", parent=world.main)
    root.tag("ciflow/trunk/1", ciflow)
    root.tag("viable/strict/1", only_viable)
    root.tag("vision", only_viable, annotated=False)
    tag = root.tag("v1.0", release)
    a = world.warm()
    assert a.refs() == {MAIN_REF: world.main, "refs/heads/release/1.0": release, "refs/tags/v1.0": tag}
    assert a.repo().main.oid == world.main
    assert a.repo().main.observed_at == world.clock.now
    assert a.repo().tags_verified_at == 0
    assert not a.served(only_viable)
    assert not a.served(ciflow)
    assert a.eligible()


def test_a_ref_name_that_is_not_utf_8_is_served_as_it_is(world):
    world.root.set_ref("refs/tags/v1-\udcff", world.main)
    a = world.warm()
    assert a.refs() == {MAIN_REF: world.main, "refs/tags/v1-\udcff": world.main}
    view = a.store.view_dir("root", a.repo().current)
    assert b"refs/tags/v1-\xff\n" in run_git(view, "for-each-ref", "--format=%(refname)")
    a.tick(30)
    assert a.fills("unchanged") == 1


def test_a_refresh_that_finds_nothing_new_moves_the_time_and_not_the_view(world):
    a = world.warm()
    current = a.repo().current
    a.tick(1)
    assert world.github.count(ROOT, "ls-refs") == 1
    a.tick(30)
    assert world.github.count(ROOT, "ls-refs") == 2
    assert world.github.count(ROOT, "upload-pack") == 1
    assert a.repo().current == current
    assert a.repo().main.observed_at == world.clock.now
    assert a.fills("unchanged") == 1


def test_a_new_branch_on_an_old_commit_of_main_asks_upstream_for_nothing(world):
    old = world.main
    world.root.commit({"a.txt": b"two\n"})
    a = world.warm()
    world.root.set_ref("refs/heads/release/2.0", old)
    a.tick(30)
    assert a.refs()["refs/heads/release/2.0"] == old
    assert a.served(old)
    assert world.github.count(ROOT, "upload-pack") == 1
    assert world.github.count(ROOT, "discovery") == 1


def test_a_commit_the_store_holds_without_its_tree_is_repaired(world):
    a = world.warm()
    release = world.root.commit({"r.txt": b"release\n"}, ref="refs/heads/release/1.0", parent=world.main)
    base = pack_dir(a.store.store_dir("root")) / "pack"
    name = run_git(world.root.git_dir, "pack-objects", "-q", str(base), stdin=f"{release}\n".encode())
    a.repo().packs.append(f"pack-{name.decode().strip()}")
    a.tick(30)
    assert a.refs()["refs/heads/release/1.0"] == release
    assert a.served(release)


def test_deleted_tags_vanish_and_a_filtered_refresh_between_forgets_the_check(world):
    root = world.root
    for name in ("v1", "trunk/1", "trunk/2"):
        root.tag(name, world.main)
    a = world.warm()
    a.publisher.want_tags("root")
    a.tick(30)
    assert {"refs/tags/trunk/1", "refs/tags/trunk/2", "refs/tags/v1"} < set(a.refs())
    assert a.repo().tags_verified_at == world.clock.now
    root.delete_ref("refs/tags/trunk/1")
    a.tick(3601)
    assert set(a.refs()) == {MAIN_REF, "refs/tags/v1"}
    assert a.repo().tags_verified_at == 0
    a.publisher.want_tags("root")
    a.publisher.request_refresh("root")
    assert set(a.refs()) == {MAIN_REF, "refs/tags/v1", "refs/tags/trunk/2"}
    assert a.repo().tags_verified_at == world.clock.now


@pytest.mark.parametrize("every_tag", [True, False])
def test_a_changed_tag_ends_the_check_before_it_is_fetched(world, every_tag):
    world.root.tag("v1", world.main)
    a = world.warm()
    a.publisher.want_tags("root")
    a.tick(30)
    assert a.repo().tags_verified_at == world.clock.now
    if not every_tag:
        a.repo().tags_wanted_until = 0
    world.root.tag("v2", world.root.commit({"b.txt": b"b\n"}, ref="refs/heads/work", parent=world.main))
    world.github.fail(ROOT, status=502, op="upload-pack")
    a.tick(30)
    assert a.fills("transient") == 1
    assert a.repo().tags_verified_at == 0
    assert ReplicaState.load(a.state.path).repos["root"].tags_verified_at == 0
    world.github.recover(ROOT)
    a.tick(30)
    assert "refs/tags/v2" in a.refs()
    assert a.repo().tags_verified_at == (world.clock.now if every_tag else 0)


def test_a_root_with_complete_tags_lists_every_tag_always(world):
    world.root.tag("nightly", world.main)
    a = world.warm(roots=(Root("root", ROOT, complete_tags=True),))
    assert "refs/tags/nightly" in a.refs()
    assert a.repo().tags_verified_at == world.clock.now


def test_failed_refreshes_back_off_and_leave_the_observation_alone(world):
    a = world.warm()
    observed_at = a.repo().main.observed_at
    world.github.fail(ROOT, status=502)
    a.tick(30)
    a.publisher.request_refresh("root")
    a.tick(0.9)
    assert world.asked() == 2 + 1
    for failures in range(2, 8):
        a.tick(300)
        assert a.repo().failures == failures
    assert a.repo().main.observed_at == observed_at
    assert a.eligible()
    world.github.recover(ROOT)
    a.tick(300)
    assert a.repo().failures == 0
    assert a.repo().main.observed_at == int(world.clock.now)


def test_an_upstream_that_lists_no_refs_changes_nothing(world, caplog):
    a = world.warm()
    world.root.delete_ref(MAIN_REF)
    a.tick(30)
    assert a.fills("error") == 1
    assert "lists no refs" in caplog.text
    assert a.refs() == {MAIN_REF: world.main}


@pytest.mark.parametrize("with_main", [True, False])
def test_the_default_branch_is_upstream_s_head(world, with_main):
    lib = world.repo(LIB)
    pin = lib.commit({"l.txt": b"lib\n"})
    trunk = world.root.commit(
        {}, ref=TRUNK, parent=world.main, submodules={"lib": ("https://github.com/acme/lib", pin)}
    )
    world.default_branch("trunk")
    if not with_main:
        world.root.delete_ref(MAIN_REF)
    a = world.replica()
    a.tick()
    assert a.refs() == {TRUNK: trunk, **({MAIN_REF: world.main} if with_main else {})}
    view = a.store.view_dir("root", a.repo().current)
    assert run_git(view, "symbolic-ref", "HEAD").decode().strip() == TRUNK
    assert [entry["name"] for entry in listed(a)] == [LIB]
    assert trunk in a.repo().pins
    assert (a.repo().main.oid if a.repo().main else None) == (world.main if with_main else None)
    latest = a.visibility.read_authoritative().repos[ROOT].latest_main
    assert (latest.oid if latest else None) == (world.main if with_main else None)
    a.tick(30)
    assert (a.fills("published"), a.fills("unchanged")) == (1, 1)


def test_a_default_branch_that_switches_is_followed(world):
    lib = world.repo(LIB)
    pin = lib.commit({"l.txt": b"lib\n"})
    release = world.root.commit(
        {}, ref=RELEASE, parent=world.main, submodules={"lib": ("https://github.com/acme/lib", pin)}
    )
    a = world.warm()
    refs = {MAIN_REF: world.main, RELEASE: release}
    assert (a.refs(), listed(a)) == (refs, [])
    asked = world.github.count(ROOT, "upload-pack")
    world.default_branch("release/1.0")
    a.tick(30)
    assert (a.store.refs(a.repo()).head, a.refs()) == (RELEASE, refs)
    assert [entry["name"] for entry in listed(a)] == [LIB]
    assert a.repo().main.oid == world.main
    world.default_branch("main")
    a.tick(30)
    assert a.store.refs(a.repo()).head == MAIN_REF
    assert world.github.count(ROOT, "upload-pack") == asked


def test_nothing_is_discovered_while_the_default_branch_is_unknown(nested, monkeypatch):
    a = nested.replica()
    probe = a.upstream.ls_refs
    monkeypatch.setattr(a.upstream, "ls_refs", lambda *args: replace(probe(*args), head=None))
    a.tick()
    assert a.refs() == {MAIN_REF: nested.main}
    assert a.repo().main.oid == nested.main
    assert not a.state.registry
    monkeypatch.undo()
    a.tick(30)
    assert len(listed(a)) == 2


def test_the_published_heads_are_pins_and_come_back_from_the_store(world):
    release = world.root.commit({"r.txt": b"release\n"}, ref=RELEASE, parent=world.main)
    world.root.tag("v1", world.root.commit({"t.txt": b"t\n"}, ref="refs/heads/other", parent=world.main))
    a = world.warm()
    assert set(a.repo().pins) == {world.main, release}
    shared = a.repo().pins[release]
    del a.repo().pins[world.main]
    asked = world.asked()
    a.tick(30)
    assert set(a.repo().pins) == {world.main, release}
    assert a.repo().pins[release] == shared
    assert world.asked() == asked + 1


@pytest.mark.parametrize("branch", [MAIN_REF, RELEASE])
@pytest.mark.parametrize("first", ["refresh", "pin"])
def test_a_refresh_and_a_client_fetch_a_new_branch_tip_once(world, first, branch):
    a = world.replica(scheduler=FillScheduler)
    a.publisher.refresh_due()
    until(lambda: a.state.repos.get("root") and a.repo().refresh == "fresh")
    before = world.github.count(ROOT, "upload-pack")
    newer = world.root.commit({"a.txt": b"two\n"}, ref=branch, parent=world.main)
    gate = world.github.gate(ROOT)
    asks = {
        "refresh": lambda: a.publisher.request_refresh("root"),
        "pin": lambda: a.publisher.request_pin("root", newer),
    }
    asks.pop(first)()
    assert gate.arrived.wait(WAIT_S)
    for ask in asks.values():
        ask()
    until(lambda: a.publisher._fill_guard._fetching.get(("root", newer), [None, 0])[1] == 2)
    gate.set()
    until(lambda: a.gauge("fills_running") == 0)
    assert newer in a.repo().pins
    assert a.refs()[branch] == newer
    assert world.github.count(ROOT, "upload-pack") == before + 1


def test_a_refresh_that_waited_for_a_throttled_fill_asks_nothing(world, monkeypatch):
    a = world.warm()
    world.root.commit({"a.txt": b"two\n"})
    probe = a.upstream.ls_refs

    def throttled_meanwhile(*args):
        a.repo().cooldown_until = world.clock.now + 100
        return probe(*args)

    monkeypatch.setattr(a.upstream, "ls_refs", throttled_meanwhile)
    before = world.github.count(ROOT, "upload-pack")
    a.tick(30)
    assert world.github.count(ROOT, "upload-pack") == before
    assert (a.fills("cooldown"), a.repo().refresh, a.repo().main.oid) == (1, "backoff", world.main)


@pytest.mark.parametrize("form", ["seconds", "http-date"])
def test_a_long_retry_after_is_kept_in_full_and_across_a_restart(world, form):
    a = world.warm()
    until_time = world.clock.now + 30 + 7200
    value = "7200" if form == "seconds" else formatdate(until_time, usegmt=True)
    world.github.fail(ROOT, status=429, headers={"Retry-After": value})
    a.tick(30)
    asked = world.asked()
    assert a.repo().cooldown_until == until_time
    a = world.restart(a)
    assert a.repo().cooldown_until == until_time
    world.github.recover(ROOT)
    a.tick(7199)
    a.publisher.request_refresh("root")
    assert a.publisher.request_pin("root", world.pull(1)) == "pending"
    assert a.fills("cooldown") == 1
    assert world.asked() == asked
    a.tick(1)
    assert world.asked() == asked + 1
    assert a.repo().main.observed_at == world.clock.now


def test_a_deadline_already_over_is_no_reason_to_ask_at_once(world):
    a = world.warm()
    world.github.fail(ROOT, status=429, headers={"Retry-After": "0"})
    a.tick(30)
    asked = world.asked()
    a.publisher.request_refresh("root")
    a.tick(29)
    assert world.asked() == asked
    a.tick(1)
    assert world.asked() == asked + 1


def test_a_throttled_answer_without_a_deadline_gets_a_growing_one(world):
    a = world.warm()
    world.github.fail(ROOT, status=429)
    a.tick(30)
    assert 1 <= a.repo().cooldown_until - world.clock.now <= 2
    a.tick(30)
    assert 2 <= a.repo().cooldown_until - world.clock.now <= 4


def test_a_warm_commit_of_main_is_pinned_during_a_cooldown(world):
    first = world.main
    world.root.commit({"a.txt": b"two\n"})
    a = world.warm()
    a.repo().cooldown_until = world.clock.now + 100
    asked = world.asked()
    assert a.publisher.request_pin("root", first) == "pending"
    assert first in a.repo().pins
    assert world.asked() == asked


def test_a_refresh_queued_before_a_cooldown_asks_nothing(world, monkeypatch):
    a = world.warm()
    jobs = []
    monkeypatch.setattr(a.scheduler, "submit", lambda _key, _priority, job: jobs.append(job))
    a.tick(30)
    a.repo().cooldown_until = world.clock.now + 60
    asked = world.asked()
    jobs.pop()()
    assert world.asked() == asked
    assert a.fills("cooldown") == 1


def test_the_gauges_show_the_main_s_age_and_state(world):
    a = world.warm()

    def states():
        return [a.gauge("main_refresh_state", repo="root", state=state) for state in ("fresh", "backoff", "transient")]

    assert states() == [1, 0, 0]
    world.github.fail(ROOT, status=429, headers={"Retry-After": "500"})
    a.tick(30)
    assert states() == [0, 1, 0]
    assert a.gauge("main_age_seconds", repo="root") == 30
    assert a.gauge("cooldown_seconds", repo="root") == 500
    world.github.recover(ROOT)
    world.github.fail(ROOT, status=502)
    a.tick(500)
    assert states() == [0, 0, 1]
    world.github.recover(ROOT)
    a.scheduler.busy = True
    a.tick(300)
    assert states() == [0, 0, 1]
    a.scheduler.busy = False
    a.tick()
    a.scheduler.busy = True
    a.tick(60)
    assert states() == [1, 0, 0]
    a.tick(1)
    assert states() == [0, 0, 0]


def test_a_cooldown_that_a_fill_began_holds_the_refresh_back(world):
    a = world.warm()
    world.github.fail(ROOT, status=429, headers={"Retry-After": "120"}, op="upload-pack")
    a.publisher.request_pin("root", world.pull(1))
    asked = world.asked()
    a.tick(29)
    a.publisher.request_refresh("root")
    assert a.repo().refresh == "fresh"
    a.tick(1)
    assert a.repo().refresh == "backoff"
    assert world.asked() == asked
    a.tick(90)
    assert a.repo().refresh == "fresh"


@pytest.mark.parametrize("fault", ["full disk", "transfer cut for lack of room", "damaged object"])
def test_a_local_failure_is_not_upstream_s(world, monkeypatch, fault):
    a = world.warm()
    world.root.commit({"a.txt": b"two\n"}, ref=RELEASE)
    if fault == "full disk":
        a.publisher._fill_guard._budget.usage = lambda: (100 * GIB, 0)
    elif fault == "damaged object":
        monkeypatch.setattr("goc_storage.verify", lambda *_: (_ for _ in ()).throw(StorageError("incomplete history")))
    else:

        def cut(_repo_id, _name, _git_dir, _wants, has_room):
            a.publisher._fill_guard._budget.usage = lambda: (100 * GIB, 0)
            assert not has_room()
            a.publisher._fill_guard._budget.usage = lambda: (100 * GIB, 90 * GIB)
            raise UpstreamError("transient", "cut")

        monkeypatch.setattr(a.upstream, "fetch", cut)
    a.tick(30)
    assert a.fills("error") == 1
    assert a.repo().refresh == ""
    assert a.repo().failures == 1


def volume(replica, fills=1):
    """Put the replica on a volume with room for the reservations of this many fills. Returns its
    budget and the bytes free."""
    budget = replica.publisher._fill_guard._budget
    free = [10 * GIB + fills * FILL_RESERVE_BYTES]
    budget.usage = lambda: (50 * GIB, free[0])
    assert budget.available() == fills * FILL_RESERVE_BYTES
    return budget, free


@pytest.mark.parametrize("others", [0, 1, 3])
def test_fills_may_use_all_the_room_they_reserved(world, monkeypatch, others):
    a = world.warm()
    budget, free = volume(a, 1 + others)
    fetch = a.upstream.fetch

    def download(*args):
        free[0] -= (1 + others) * FILL_RESERVE_BYTES
        assert args[-1]()
        fetch(*args)
        free[0] -= 1
        assert not args[-1]()

    monkeypatch.setattr(a.upstream, "fetch", download)
    oid = world.pull(1)
    with budget.reserve(others * FILL_RESERVE_BYTES):
        a.publisher.request_pin("root", oid)
    assert oid in a.repo().pins
    assert budget.target == FILL_RESERVE_BYTES


def test_a_fill_cut_for_lack_of_room_gets_more_from_the_next_collections(world, monkeypatch):
    a = world.warm()
    budget, free = volume(a)
    evicted = []
    fetch = a.upstream.fetch

    def download(*args):
        before = free[0]
        try:
            for _ in range(3):
                free[0] -= FILL_RESERVE_BYTES
                if not args[-1]():
                    raise UpstreamError("transient", "cut")
        finally:
            free[0] = before
        fetch(*args)

    def evict(size):
        evicted.append(size)
        free[0] += size
        return size

    monkeypatch.setattr(a.upstream, "fetch", download)
    collector = Collector(
        *(a.store, a.state, budget, a.config.limits, a.config, evict, lambda _handle: False, a.metrics, a.clock)
    )
    oid = world.pull(1)
    for _ in range(2):
        a.publisher.request_pin("root", oid)
        assert oid not in a.repo().pins
        collector.run_once()
        world.clock.now += a.config.limits.negative_ttl_transient_s
    a.publisher.request_pin("root", oid)
    assert oid in a.repo().pins
    assert a.fills("error") == 2
    assert evicted == [FILL_RESERVE_BYTES, 2 * FILL_RESERVE_BYTES]


def test_a_commit_found_in_the_store_does_not_end_the_back_off(world):
    first = world.main
    world.root.commit({"a.txt": b"two\n"})
    a = world.warm()
    world.github.fail(ROOT, status=502)
    a.tick(30)
    asked = world.asked()
    assert a.publisher.request_pin("root", first) == "pending"
    assert first in a.repo().pins
    assert a.repo().failures == 1
    a.publisher.request_refresh("root")
    assert world.asked() == asked


def test_a_restart_forgets_a_failure_and_keeps_a_success(world):
    a = world.warm()
    a = world.restart(a)
    assert a.repo().refresh == "fresh"
    world.github.fail(ROOT, status=502)
    a.tick(30)
    a = world.restart(a)
    assert a.repo().refresh == ""
    a.tick()
    assert a.repo().refresh == "transient"


# The main other replicas saw


def test_a_newer_main_seen_by_the_peer_makes_a_refresh_due_at_once(world):
    a, b = world.warm("a"), world.warm("b")
    newer = world.root.commit({"a.txt": b"two\n"})
    b.publisher.request_refresh("root")
    assert b.repo().main.oid == newer
    assert a.repo().main.oid == world.main
    a.tick(1)
    assert a.repo().main.oid == newer


def test_a_main_the_peer_saw_deleted_is_gone_here_too_and_can_come_back(world):
    a, b = world.warm("a"), world.warm("b")
    world.root.set_ref(TRUNK, world.main)
    world.default_branch("trunk")
    world.root.delete_ref(MAIN_REF)
    b.publisher.request_refresh("root")
    entry = a.visibility.read_authoritative().repos[ROOT]
    assert (entry.main_oid, entry.main_seq) == (None, 2)
    world.github.fail(ROOT, status=502)
    assert a.lookup(world.main, "pin-main")["status"] == "miss"
    assert a.repo().refresh == "transient"
    for replica in (a, b):
        assert replica.lookup(world.main, "pin-main")["status"] == "miss"
        assert replica.lookup(world.main)["status"] == "hit"
    world.github.recover(ROOT)
    a.tick(60)
    assert a.repo().main is None
    world.root.set_ref(MAIN_REF, world.main)
    world.clock.now += 30
    for replica in (a, b):
        replica.tick()
        assert replica.lookup(world.main, "pin-main")["main"]["oid"] == world.main
    assert a.visibility.read_authoritative().repos[ROOT].main_seq == 3


def test_a_record_polled_before_a_refresh_does_not_call_its_main_outdated(world):
    a = world.warm()
    a.poll()
    newer = world.root.commit({"a.txt": b"two\n"})
    a.publisher.request_refresh("root")
    assert a.repo().main.oid == newer
    asked = world.asked()
    a.publisher.refresh_due()
    assert world.asked() == asked


def test_replicas_with_opposite_clocks_agree_on_the_newest_main(world):
    a = world.warm("a", clock=Clock(world.clock.now + 20))
    b = world.warm("b", clock=Clock(world.clock.now - 20))
    for n in range(4):
        newer = world.root.commit({"a.txt": b"%d\n" % n})
        first, second = (a, b) if n % 2 else (b, a)
        first.publisher.request_refresh("root")
        second.tick(1)
        assert first.repo().main.oid == second.repo().main.oid == newer
    assert a.visibility.read_authoritative().repos[ROOT].main_seq == 5


def overtake(a, b, monkeypatch, commit, times):
    """Have replica b publish a new main while a's probe is in flight, this many times."""
    probe = a.upstream.ls_refs

    def slow(*args):
        nonlocal times
        listed = probe(*args)
        if times:
            times -= 1
            commit()
            b.publisher.request_refresh("root")
        return listed

    monkeypatch.setattr(a.upstream, "ls_refs", slow)


def test_a_probe_overtaken_by_the_peer_s_is_repeated(world, monkeypatch):
    a, b = world.warm("a"), world.warm("b")
    overtake(a, b, monkeypatch, lambda: world.root.commit({"a.txt": b"two\n"}), times=1)
    # The first main is newer than the published one, yet older than what the peer then sees.
    world.root.commit({"a.txt": b"between\n"})
    a.publisher.request_refresh("root")
    assert a.repo().main.oid == b.repo().main.oid == world.root.oid(MAIN_REF)


def test_a_probe_overtaken_every_time_publishes_nothing_until_the_next_tick(world, monkeypatch):
    a, b = world.warm("a"), world.warm("b")
    numbers = iter(range(10))
    overtake(a, b, monkeypatch, lambda: world.root.commit({"a.txt": b"%d\n" % next(numbers)}), times=3)
    world.root.commit({"a.txt": b"between\n"})
    a.publisher.request_refresh("root")
    assert a.repo().main.oid == world.main
    assert a.fills("superseded") == 1
    a.tick()
    assert a.repo().main.oid == b.repo().main.oid


# Pins


def test_a_pull_request_s_commit_is_fetched_once_and_the_peer_is_told(world):
    a = world.warm()
    oid = world.pull(1)
    assert a.publisher.request_pin("root", oid) == "pending"
    assert oid in a.repo().pins
    assert a.served(oid)
    assert a.refs() == {MAIN_REF: world.main}
    assert a.notified == [("root", oid)]
    assert a.publisher.request_pin("root", world.pull(2), from_peer=True) == "pending"
    assert a.notified == [("root", oid)]


def test_unknown_repositories_are_a_miss(world):
    a = world.warm()
    assert a.publisher.repo_name("root") == ROOT
    assert a.publisher.repo_name(LIB_ID) is None
    assert a.publisher.request_pin(LIB_ID, MISSING) == "miss"
    a.publisher.request_refresh(LIB_ID)
    a.publisher.want_tags(LIB_ID)
    assert not world.asked(LIB)


def test_a_commit_upstream_lacks_is_remembered_for_a_while(world):
    a = world.warm()
    a.publisher.request_pin("root", MISSING)
    asked = world.asked()
    assert a.publisher.request_pin("root", MISSING) == "miss"
    world.clock.now += 59
    assert a.publisher.request_pin("root", MISSING) == "miss"
    assert world.asked() == asked
    world.clock.now += 1
    assert a.publisher.request_pin("root", MISSING) == "pending"
    assert world.asked() == asked + 1
    assert a.fills("not_found") == 2
    assert a.eligible()


def test_a_transient_failure_is_remembered_briefly(world):
    a = world.warm()
    oid = world.pull(1)
    world.github.fail(ROOT, status=503, times=1)
    a.publisher.request_pin("root", oid)
    assert a.publisher.request_pin("root", oid) == "miss"
    world.clock.now += 15
    assert a.publisher.request_pin("root", oid) == "pending"
    assert oid in a.repo().pins
    assert oid not in a.repo().negatives


def test_the_remembered_failures_are_bounded(world, monkeypatch):
    monkeypatch.setattr(goc_publisher, "MAX_NEGATIVES", 2)
    a = world.warm()
    for digit in "345":
        a.publisher.request_pin("root", digit * 40)
        world.clock.now += 1
    assert set(a.repo().negatives) == {"4" * 40, "5" * 40}
    world.clock.now += 58
    a.publisher.request_pin("root", MISSING)
    assert set(a.repo().negatives) == {"5" * 40, MISSING}


def test_a_full_disk_or_a_bad_object_is_an_error_and_a_short_miss(world, caplog, monkeypatch):
    a = world.warm()
    tag = world.root.tag("work", world.main)
    a.publisher.request_pin("root", tag)
    assert "not a commit" in caplog.text
    assert a.publisher.request_pin("root", tag) == "miss"
    monkeypatch.setattr("goc_fillguard.FILL_RESERVE_BYTES", 200 * GIB)
    oid = world.pull(1)
    a.publisher.request_pin("root", oid)
    assert "DiskPressureError" in caplog.text
    assert a.fills("error") == 2
    assert oid not in a.repo().pins


def test_a_root_never_published_is_refreshed_before_it_takes_pins(world):
    a = world.replica()
    oid = world.pull(1)
    a.scheduler.busy = True
    assert a.publisher.request_pin("root", oid) == "busy"
    a.scheduler.busy = False
    assert a.publisher.request_pin("root", oid) == "pending"
    assert a.repo().main.oid == world.main
    assert set(a.repo().pins) == {world.main, oid}
    a.scheduler.busy = True
    assert a.publisher.request_pin("root", world.pull(2)) == "busy"


def deferring(replica):
    """Have the scheduler accept the root's refresh and run it when the test calls what this returns, with
    room for the jobs that follow from it or without."""
    submit = replica.scheduler.submit
    accepted = []

    def later(key, _priority, job):
        assert key == ("root", "refs")
        accepted.append(job)
        return "started" if len(accepted) == 1 else "joined"

    def run(*, full=False):
        replica.scheduler.submit = (lambda *_: "busy") if full else submit
        accepted[0]()
        replica.scheduler.submit = submit

    replica.scheduler.submit = later
    return run


def test_commits_asked_for_before_the_first_refresh_are_filled_after_it(world):
    a = world.replica(max_pending_fills=2)
    first, told, late = (world.pull(n) for n in range(3))
    refresh = deferring(a)
    for _ in range(2):
        assert a.publisher.request_pin("root", first) == "pending"
        assert a.publisher.request_pin("root", told, from_peer=True) == "pending"
        assert a.publisher.request_pin("root", late) == "busy"
    assert a.notified == [("root", first)]
    refresh()
    assert set(a.repo().pins) == {world.main, first, told}
    assert a.notified == [("root", first)]


def test_an_early_commit_with_no_room_in_the_queue_waits_for_the_next_refresh(world):
    a = world.replica()
    oid = world.pull(1)
    refresh = deferring(a)
    assert a.publisher.request_pin("root", oid) == "pending"
    refresh(full=True)
    assert set(a.repo().pins) == {world.main}
    a.tick(30)
    assert oid in a.repo().pins


def test_a_commit_refused_before_the_first_refresh_is_never_filled(world):
    a = world.replica()
    a.scheduler.busy = True
    assert a.publisher.request_pin("root", world.pull(1)) == "busy"
    a.scheduler.busy = False
    world.github.fail(ROOT, status=500, times=1)
    a.tick()
    assert a.publisher.request_pin("root", world.pull(2)) == "miss"
    a.tick(30)
    assert set(a.repo().pins) == {world.main}
    assert a.notified == []


def test_a_root_never_published_misses_while_it_backs_off(world):
    a = world.replica()
    world.github.fail(ROOT, status=500)
    assert a.publisher.request_pin("root", MISSING) == "pending"
    assert a.publisher.request_pin("root", MISSING) == "miss"
    assert world.asked() == 1


def test_a_cold_burst_is_one_fill_per_replica_that_ends_with_nobody_waiting(world):
    replicas = [world.replica(name, scheduler=FillScheduler) for name in "ab"]
    for replica in replicas:
        replica.publisher.refresh_due()
        until(lambda replica=replica: replica.state.repos.get("root") and replica.repo().main)
    before = world.github.count(ROOT, "upload-pack")
    gate = world.github.gate(ROOT)
    oid = world.pull(1)
    answers = []

    def ask(replica):
        answers.append(replica.lookup(oid)["status"])

    threads = [threading.Thread(target=ask, args=(replica,)) for replica in replicas for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
    assert answers == ["pending"] * 40
    until(lambda: world.github.count(ROOT, "upload-pack") == before + 2)
    gate.set()
    for replica in replicas:
        until(lambda replica=replica: oid in replica.repo().pins)
        assert replica.notified == [("root", oid)]
    assert world.github.count(ROOT, "upload-pack") == before + 2


# Withdrawals


def test_a_withdrawal_reaches_a_replica_that_only_sees_failures(world):
    a, b = world.warm("a"), world.warm("b")
    world.github.fail(ROOT, status=504)
    b.tick(30)
    assert b.fills("transient") == 1
    assert b.eligible()
    world.github.recover(ROOT)
    world.forgotten()
    a.tick()
    assert a.fills("withdrawn") == 1
    assert set(a.cancelled) == {ROOT}
    assert a.repo().current is None
    assert b.repo().current
    assert b.eligible() is None
    b.poll()
    assert b.cancelled == [ROOT]
    assert b.repo().current is None
    assert not b.store.store_dir("root").exists()
    b.poll()
    assert b.cancelled == [ROOT]


def test_readers_end_before_the_data_goes(world, monkeypatch):
    a = world.warm()
    present = []
    a.publisher._fill_guard._cancel_readers = lambda name: present.append((name, a.store.store_dir("root").is_dir()))
    a.visibility.withdraw(ROOT, "gone")
    a.poll()
    assert present == [(ROOT, True)]


def test_a_fill_that_a_withdrawal_overtakes_publishes_nothing(world):
    a, b = world.warm("a"), world.replica("b", scheduler=FillScheduler)
    b.publisher.refresh_due()
    until(lambda: b.state.repos.get("root") and b.repo().main)
    gate = world.github.gate(ROOT)
    oid = world.pull(1)
    assert b.publisher.request_pin("root", oid) == "pending"
    assert gate.arrived.wait(WAIT_S)
    a.visibility.withdraw(ROOT, "HTTP 404")
    gate.set()
    until(lambda: b.fills("withdrawn"))
    assert b.lookup(oid)["status"] == "miss"
    b.poll()
    assert not b.repo().pins
    assert not list((b.data / "quarantine" / "root").iterdir())


def test_a_poll_never_waits_for_a_publication(world):
    a = world.warm()
    a.visibility.withdraw(ROOT, "gone")
    end = held_lock(a)
    a.poll()
    assert a.cancelled == [ROOT]
    assert a.repo().current
    assert a.eligible() is None
    world.clock.now += 300
    a.publisher.request_pin("root", world.pull(1))
    assert a.fills("error") == 1
    end()
    a.poll()
    assert a.repo().current is None


def test_a_withdrawn_root_is_probed_again_after_the_hold(world):
    a, b = world.warm("a"), world.warm("b")
    world.forgotten()
    a.tick(30)
    b.poll()
    world.public_again()
    asked = world.asked()
    for replica in (a, b):
        replica.publisher.refresh_due()
    a.tick(299)
    b.publisher.refresh_due()
    assert world.asked() == asked
    a.tick(2)
    b.tick(300)
    for replica in (a, b):
        assert replica.eligible()
        assert replica.repo().epoch == 1
        assert replica.served(world.main)


def test_a_repository_that_was_never_public_is_not_asked_about_all_the_time(world):
    world.forgotten()
    a = world.replica()
    a.tick()
    assert a.publisher.request_pin("root", world.main) == "miss"
    a.tick(299)
    assert world.asked() == 1
    entry = a.visibility.read_authoritative().repos[ROOT]
    assert (entry.public, entry.epoch) == (False, 1)
    world.public_again()
    a.tick(1)
    assert a.eligible()


@pytest.mark.parametrize("again", [False, True], ids=["first fill", "after the hold"])
def test_a_success_older_than_the_peer_s_withdrawal_admits_nothing(world, monkeypatch, again):
    a, b = world.replica("a"), world.replica("b")

    def gone(*_):
        raise UpstreamError("withdrawn", "HTTP 404")

    monkeypatch.setattr(b.upstream, "ls_refs", gone)
    if again:
        b.tick()
        world.clock.now += 300
    probe = a.upstream.ls_refs

    def overtaken(*args):
        listed = probe(*args)
        b.tick()
        return listed

    monkeypatch.setattr(a.upstream, "ls_refs", overtaken)
    a.tick()
    assert a.fills("withdrawn") == 1
    entry = a.visibility.read_authoritative().repos[ROOT]
    assert (entry.public, entry.epoch) == (False, 1)
    assert a.eligible() is None
    assert a.repo().current is None


def test_a_withdrawal_that_cannot_be_recorded_ends_the_serving_here_and_is_recorded_later(world):
    a, b = world.warm("a"), world.warm("b")
    world.forgotten()
    before = a.refuse_writes()
    a.tick(30)
    assert before == [({ROOT}, [ROOT])]
    assert a.fills("error") == 1
    assert a.repo().current is None
    assert not a.store.store_dir("root").exists()
    assert b.lookup(world.main)["status"] == "hit"

    a = world.restart(a)
    a.refuse_writes()
    world.public_again()
    asked = world.asked()
    a.tick(1)
    a.tick(31)
    assert a.lookup(world.main)["status"] == "miss"
    assert world.asked() == asked
    assert not a.cancelled
    assert b.eligible()

    a.accept_writes()
    a.tick(1)
    entry = b.visibility.read_authoritative().repos[ROOT]
    assert (entry.public, entry.epoch, entry.updated_by) == (False, 1, "a")
    assert "HTTP 401" in entry.reason
    assert b.lookup(world.main)["status"] == "miss"
    assert not a.state.withdrawing
    assert not ReplicaState.load(a.state.path).withdrawing
    a.tick(300)
    assert a.lookup(world.main)["status"] == "hit"


def test_a_withdrawal_ends_the_serving_even_when_the_state_cannot_be_saved(world, monkeypatch):
    a = world.warm()
    world.forgotten()

    def full():
        raise OSError("disk full")

    monkeypatch.setattr(a.state, "save", full)
    a.refuse_writes()
    a.publisher.request_pin("root", MISSING)
    assert a.cancelled
    assert a.eligible() is None


def held_lock(replica, repo_id="root"):
    """Hold a repository as a publication does, on another thread. Returns what ends it."""
    held, release = threading.Event(), threading.Event()

    def publication():
        with replica.store.repo_lock(repo_id):
            held.set()
            release.wait(WAIT_S)

    thread = threading.Thread(target=publication)
    thread.start()
    held.wait(WAIT_S)

    def end():
        release.set()
        thread.join(WAIT_S)

    return end


@pytest.mark.parametrize("refused", [False, True])
def test_a_withdrawal_during_a_publication_is_recorded_once_and_cleaned_up_after_it(world, refused):
    a = world.warm()
    world.forgotten()
    end = held_lock(a)
    if refused:
        a.refuse_writes()
    a.publisher.request_pin("root", MISSING)
    assert a.repo().current
    assert a.eligible() is None
    if refused:
        a.tick(1)
        a.accept_writes()
    a.tick(1)
    recorded = a.visibility.read_authoritative().repos[ROOT]
    assert (recorded.public, recorded.epoch) == (False, 1)
    a.tick(1)
    a.tick(1)
    assert a.visibility.read_authoritative().repos[ROOT] == recorded
    assert set(a.state.withdrawing) == {ROOT}
    end()
    a.tick(1)
    assert a.repo().current is None
    assert not a.state.withdrawing


@pytest.mark.parametrize("kind", ["withdrawn", "throttled"])
def test_an_answer_for_a_repository_purged_meanwhile_is_kept(nested, monkeypatch, kind):
    a = nested.warm()

    def purged_meanwhile(*_):
        a.publisher._fill_guard.forget(a.repo(LIB_ID))
        raise UpstreamError(kind, "HTTP 404")

    monkeypatch.setattr(a.upstream, "fetch", purged_meanwhile)
    a.publisher.request_pin(LIB_ID, MISSING)
    assert a.fills(kind, "dependency") == 1
    assert LIB_ID not in a.state.repos
    assert a.visibility.read_authoritative().repos[LIB].public == (kind == "throttled")
    assert not a.state.withdrawing


def test_a_withdrawal_that_cannot_be_recorded_does_not_stop_the_others(world, monkeypatch, caplog):
    a = world.warm()
    a.state.withdrawing.update({"a/first": "HTTP 404", "b/second": "HTTP 451"})
    withdraw = a.visibility.withdraw

    def refused(name, reason):
        if name == "a/first":
            raise VisibilityUnavailableError("down")
        return withdraw(name, reason)

    monkeypatch.setattr(a.visibility, "withdraw", refused)
    a.tick(30)
    assert a.state.withdrawing == {"a/first": "HTTP 404"}
    assert "a/first: the withdrawal is still to be recorded" in caplog.text
    assert a.visibility.read_authoritative().repos["b/second"].reason == "HTTP 451"
    assert a.fills("unchanged") == 1


def test_a_record_restored_to_an_older_epoch_is_refused_after_a_restart(world):
    a = world.warm()
    path = world.path / "visibility.json"
    older = path.read_text()
    world.forgotten()
    a.publisher.request_pin("root", MISSING)
    world.public_again()

    path.write_text(older)
    a = world.restart(a, poll=False)
    asked = world.asked()
    with pytest.raises(VisibilityUnavailableError, match=ROOT):
        a.poll()
    a.publisher.refresh_due()
    a.publisher.request_pin("root", world.main)
    assert a.lookup(world.main)["status"] == "miss"
    assert world.asked() == asked

    path.unlink()
    a = world.restart(a)
    assert a.state.epochs == {}
    a.tick()
    assert a.lookup(world.main)["status"] == "hit"


def test_a_recreated_record_is_followed_once_no_publication_holds_the_data(world):
    a = world.warm()
    end = held_lock(a)
    (world.path / "visibility.json").unlink()
    a.poll()
    assert a.repo().current
    assert a.eligible() is None
    end()
    a.poll()
    assert a.repo().current is None
    assert a.state.incarnation == a.visibility.read_authoritative().incarnation


def test_a_first_publication_from_before_a_recreated_record_is_never_served(world, monkeypatch):
    a, b = world.replica("a"), world.replica("b")
    publish = a.store.publish

    def overtaken(*args, **kwargs):
        b.visibility.withdraw(ROOT, "HTTP 404")
        (world.path / "visibility.json").unlink()
        a.poll()
        b.tick()
        return publish(*args, **kwargs)

    monkeypatch.setattr(a.store, "publish", overtaken)
    a.tick()
    monkeypatch.undo()
    assert b.eligible()
    assert a.state.incarnation == b.state.incarnation
    assert a.repo().current is None
    assert a.fills("error") == 1
    a.tick(30)
    assert a.eligible()


def test_a_recreated_record_purges_everything(world):
    lib = world.repo(LIB)
    pin = lib.commit({"l.txt": b"lib\n"})
    world.main = world.root.commit({}, submodules={"lib": ("https://github.com/acme/lib", pin)})
    a = world.warm()
    a.repo(LIB_ID).cooldown_until = world.clock.now + 5000
    a.state.save()
    (world.path / "visibility.json").unlink()
    a = world.restart(a)
    assert sorted(a.cancelled) == [LIB, ROOT]
    assert [repo.current for repo in a.state.repos.values()] == [None, None]
    assert not list((a.data / "stores").iterdir())
    assert a.state.incarnation == a.visibility.read_authoritative().incarnation
    assert a.repo(LIB_ID).cooldown_until == world.clock.now + 5000
    a.repo(LIB_ID).cooldown_until = 0
    a.tick(1)
    assert a.eligible()
    assert a.eligible(LIB_ID)


# Dependencies


@pytest.fixture
def nested(world):
    """root -> lib -> (relative) deep, and root -> lib at another commit."""
    world.deep = world.repo("other/deep")
    world.deep_oid = world.deep.commit({"d.txt": b"deep\n"})
    world.deep_newer = world.deep.commit({"d.txt": b"deeper\n"})
    world.lib = world.repo(LIB)
    world.lib_old = world.lib.commit({"l.txt": b"lib\n"})
    world.lib_oid = world.lib.commit({}, submodules={"deep": ("../../Other/Deep.git", world.deep_oid)})
    world.main = world.root.commit(
        {},
        submodules={
            "third_party/lib": ("https://github.com/Acme/Lib.git", world.lib_oid),
            "third_party/old": ("https://github.com/acme/lib", world.lib_old),
        },
    )
    return world


def listed(replica):
    return replica.publisher.dependencies(replica.visibility.read_authoritative(), "root")


def test_the_published_main_registers_its_submodules_and_theirs(nested):
    a = nested.warm()
    deep_id = dependency_repo_id("other/deep")
    assert listed(a) == [
        {"repoId": LIB_ID, "name": "acme/lib", "aliases": [], "pins": sorted([nested.lib_oid, nested.lib_old])},
        {"repoId": deep_id, "name": "Other/Deep", "aliases": [], "pins": [nested.deep_oid]},
    ]
    assert a.served(nested.lib_oid, LIB_ID)
    assert a.refs(deep_id) == {MAIN_REF: nested.deep_newer}
    assert a.publisher.repo_name(deep_id) == "other/deep"
    again = nested.restart(a)
    before = nested.github.count(LIB, "upload-pack")
    again.tick(30)
    assert listed(again) == listed(a)
    assert nested.github.count(LIB, "upload-pack") == before


def test_a_walk_queued_before_a_purge_does_nothing(nested, monkeypatch):
    a = nested.replica()
    jobs = []
    monkeypatch.setattr(a.scheduler, "submit", lambda _key, _priority, job: jobs.append(job))
    a.tick()
    jobs.pop()()
    a.visibility.withdraw(ROOT, "gone")
    a.poll()
    jobs.pop()()
    assert not a.state.registry


def test_a_pull_request_can_pin_known_repositories_and_never_add_one(nested):
    a = nested.warm()
    newer = nested.lib.commit({"l.txt": b"newer\n"}, ref="refs/heads/dev")
    extra = nested.repo("evil/extra")
    extra_oid = extra.commit({"e.txt": b"extra\n"})
    oid = nested.root.commit(
        {},
        ref="refs/pull/1/head",
        parent=nested.main,
        submodules={
            "third_party/lib": ("https://github.com/acme/lib", newer),
            "extra": ("https://github.com/evil/extra", extra_oid),
        },
    )
    a.publisher.request_pin("root", oid)
    assert oid in a.repo().pins
    assert a.publisher.request_pin(dependency_repo_id("evil/extra"), extra_oid) == "miss"
    assert a.publisher.request_pin(LIB_ID, newer) == "pending"
    assert newer in listed(a)[0]["pins"]
    assert [entry["name"] for entry in listed(a)] == ["acme/lib", "Other/Deep"]
    assert nested.asked("evil/extra") == 0


def test_a_hostile_gitmodules_registers_nothing(world):
    urls = [
        "https://user:pw@github.com/a/b",
        "http://github.com/a/b",
        "https://example.com/a/b",
        "file:///etc",
        "../../../../x",
    ]
    world.main = world.root.commit({}, submodules={f"m{n}": (url, MISSING) for n, url in enumerate(urls)})
    a = world.warm()
    assert a.repo().main.oid == world.main
    assert listed(a) == []
    assert a.state.registry.get("root", {}) == {}


def test_a_commit_whose_gitmodules_git_refuses_stays_out(world):
    a = world.warm()
    oid = world.root.commit({}, ref="refs/pull/1/head", submodules={"m": ("--upload-pack=touch /tmp/x", MISSING)})
    a.publisher.request_pin("root", oid)
    assert a.publisher.request_pin("root", oid) == "miss"
    assert oid not in a.repo().pins
    assert a.eligible()


def test_a_branch_git_refuses_is_no_reason_for_a_stale_main(world):
    a = world.warm()
    world.root.commit({}, ref="refs/heads/release/1.0", submodules={"m": ("--upload-pack=touch /tmp/x", MISSING)})
    a.tick(30)
    assert a.repo().refresh == ""
    assert a.fills("invalid") == 1


def test_a_withdrawn_dependency_is_not_listed_and_recovers(nested):
    a = nested.warm()
    nested.forgotten(LIB)
    a.publisher.request_pin(LIB_ID, MISSING)
    assert [entry["name"] for entry in listed(a)] == ["Other/Deep"]
    assert a.eligible()
    nested.public_again(LIB)
    a.tick(100)
    assert a.publisher.request_pin(LIB_ID, nested.lib_oid) == "pending"
    assert a.eligible(LIB_ID) is None
    nested.clock.now += 300
    a.publisher.request_pin(LIB_ID, nested.lib_oid)
    assert listed(a)[0]["pins"] == [nested.lib_oid]


def test_a_warm_dependency_that_goes_private_is_noticed_and_comes_back_by_itself(nested):
    a = nested.warm("a")
    a.tick(1)
    assert nested.github.count(LIB, "ls-refs") == 1
    b = nested.warm("b")
    nested.forgotten(LIB)
    a.tick(899)
    b.tick()
    for replica in (a, b):
        assert replica.eligible(LIB_ID) is None
        assert replica.repo(LIB_ID).current is None
        answer = replica.lookup(nested.main)
        assert (answer["status"], [dep["name"] for dep in answer["dependencies"]]) == ("hit", ["Other/Deep"])
    nested.public_again(LIB)
    a.tick(900)
    b.tick()
    for replica in (a, b):
        dependencies = replica.lookup(nested.main)["dependencies"]
        assert {dep["repoId"]: dep["pins"] for dep in dependencies}[LIB_ID] == sorted([nested.lib_oid, nested.lib_old])
        assert replica.repo(LIB_ID).epoch == 1


def test_a_check_changes_nothing_but_on_a_clear_answer(nested):
    a = nested.warm()
    nested.github.fail(LIB, status=502, times=1)
    a.tick(900)
    assert a.fills("transient", "dependency") == 1
    assert a.eligible(LIB_ID)
    nested.github.fail(LIB, status=429, headers={"Retry-After": "5000"}, times=1)
    a.tick(900)
    assert a.eligible(LIB_ID)
    until_time = nested.clock.now + 5000
    assert ReplicaState.load(a.state.path).repos[LIB_ID].cooldown_until == until_time
    asked = nested.asked(LIB)
    a.tick(900)
    assert a.fills("cooldown", "dependency") == 1
    assert nested.asked(LIB) == asked


def test_every_dependency_is_checked_after_a_start_a_few_at_a_time(nested):
    roots = (Root("root", ROOT), Root("other", "acme/other"))
    nested.repo("acme/other").commit(
        {},
        submodules={
            "lib": ("https://github.com/acme/lib", nested.lib_old),
            "root": (f"https://github.com/{ROOT}", nested.main),
        },
    )
    a = nested.warm(roots=roots)
    a.tick(1)
    assert set(a.state.registry["other"]) == {LIB, ROOT, "other/deep"}
    nested.forgotten()
    a = nested.restart(a, roots=roots, max_background_fills=1)
    a.scheduler.busy = True
    a.tick()
    a.scheduler.busy = False
    a.scheduler.submitted.clear()
    for _ in range(3):
        a.tick(1)
    checks = [(key, priority) for key, priority in a.scheduler.submitted if key[1] == "check"]
    assert sorted(checks) == sorted(
        ((repo_id, "check"), BACKGROUND) for repo_id in (LIB_ID, dependency_repo_id("other/deep"))
    )
    assert a.eligible() is None


def test_checks_leave_the_queue_to_the_clients(nested):
    a = nested.restart(nested.warm(), max_background_fills=1)
    held = []
    a.scheduler.submit = lambda key, _priority, job: held.append((key[1], job)) or "started"
    for _ in range(3):
        a.tick(1)
    checks = [job for kind, job in held if kind == "check"]
    assert len(checks) == 1
    checks[0]()
    a.tick(1)
    assert [kind for kind, _ in held].count("check") == 2


def test_the_listed_pins_are_the_latest_used(nested):
    a = nested.warm(max_pins_per_dep=2)
    nested.clock.now += 5
    newer = nested.lib.commit({"l.txt": b"newer\n"})
    a.publisher.request_pin(LIB_ID, newer)
    nested.clock.now += 5
    nested.main = nested.root.commit({}, submodules={"l": ("https://github.com/acme/lib", nested.lib_old)})
    a.publisher.request_refresh("root")
    assert listed(a)[0]["pins"] == sorted([newer, nested.lib_old])


def test_a_dependency_main_dropped_goes_after_the_retention(nested):
    a = nested.warm()
    nested.root.commit({"a.txt": b"x\n"}, submodules={})
    nested.root.commit({"third_party/lib": None, "third_party/old": None})
    a.tick(86400)
    assert len(listed(a)) == 2
    nested.root.commit({"a.txt": b"y\n"})
    a.tick(14 * 86400)
    assert listed(a) == []
    assert set(a.state.repos) == {"root"}
    assert set(a.cancelled) == {LIB, "other/deep"}
    assert a.publisher.request_pin(LIB_ID, nested.lib_oid) == "miss"


def test_the_registry_keeps_the_latest_seen(nested):
    a = nested.warm()
    nested.clock.now += 10
    b_lib = nested.repo("new/one")
    oid = b_lib.commit({"x": b"x\n"})
    nested.root.commit(
        {"third_party/lib": None, "third_party/old": None}, submodules={"n": ("https://github.com/new/one", oid)}
    )
    a = nested.restart(a, max_deps_per_root=1)
    a.tick(30)
    assert [entry["name"] for entry in listed(a)] == ["new/one"]


def test_a_walk_that_missed_a_submodule_is_repeated(nested):
    nested.github.fail(LIB, status=500)
    a = nested.warm()
    assert listed(a) == []
    nested.github.recover(LIB)
    a.tick(60)
    assert listed(a) == []
    a.tick(300)
    assert len(listed(a)) == 2


def test_a_walk_asks_no_more_for_what_just_failed(nested):
    twin = nested.repo("acme/twin")
    twin.commit({}, submodules={"lib": ("https://github.com/acme/lib", MISSING)})
    nested.main = nested.root.commit(
        {},
        submodules={
            "lib": ("https://github.com/acme/lib", MISSING),
            "twin": ("https://github.com/acme/twin", twin.oid(MAIN_REF)),
        },
    )
    a = nested.warm(roots=(Root("twin", "acme/twin"), Root("root", ROOT)))
    assert nested.github.count(LIB, "upload-pack") <= 1
    assert a.fills("not_found", "dependency") == 1
    assert {name: dep.repo_id for name, dep in a.state.registry["root"].items()} == {"acme/twin": "twin"}


def test_a_root_that_is_another_s_submodule_waits_for_its_own_refresh(nested):
    roots = (Root("root", ROOT), Root("lib", "acme/lib-renamed", ("acme/lib",)))
    nested.repo("acme/lib-renamed")
    a = nested.replica(roots=roots)
    a.tick()
    assert "lib" not in a.state.registry.get("root", {})
    assert a.repo("lib").current is None


def test_the_names_of_a_root_are_one_dependency_that_carries_them(nested):
    renamed = nested.repo("acme/lib-renamed")
    oid = renamed.commit({"l.txt": b"renamed\n"})
    nested.root.commit(
        {},
        submodules={
            "old": ("https://github.com/acme/lib", oid),
            "new": ("https://github.com/ACME/Lib-Renamed", oid),
        },
    )
    a = nested.replica(roots=(Root("lib", "Acme/Lib-Renamed", ("Acme/Lib",)), Root("root", ROOT)))
    a.tick()
    assert listed(a) == [{"repoId": "lib", "name": "Acme/Lib-Renamed", "aliases": ["Acme/Lib"], "pins": [oid]}]
    assert set(a.state.registry["root"]) == {"acme/lib-renamed"}


def test_an_alias_of_a_root_no_longer_configured_is_a_dependency_of_its_own(nested):
    a = nested.replica(roots=(Root("lib", "Acme/Lib-Renamed", ("Acme/Lib",)), Root("root", ROOT)))
    a.state.registry["root"] = {"acme/lib-renamed": Dependency("lib", "Acme/Lib", nested.clock.now)}
    a.state.save()
    a = nested.restart(a)
    (entry,) = a.state.registry["root"].items()
    assert entry == (LIB, Dependency(LIB_ID, "Acme/Lib", nested.clock.now))


def test_the_first_fills_of_a_dependency_wait_for_one_another(nested):
    a = nested.warm()
    record = nested.restart(a, scheduler=FillScheduler)
    record.publisher._fill_guard.forget(record.repo(LIB_ID))
    before = nested.github.count(LIB, "ls-refs")
    gate = nested.github.gate(LIB)
    record.publisher.request_pin(LIB_ID, nested.lib_oid)
    assert gate.arrived.wait(WAIT_S)
    record.publisher.request_pin(LIB_ID, nested.lib_old)
    gate.set()
    until(lambda: {nested.lib_oid, nested.lib_old} <= set(record.state.repos.get(LIB_ID).pins))
    assert nested.github.count(LIB, "ls-refs") == before + 1
    assert nested.github.count(LIB, "upload-pack") <= 3
    until(lambda: not record.publisher._fill_guard._fetching)


def test_a_walk_and_a_client_fetch_the_same_commit_once(nested):
    a = nested.warm()
    newer = nested.lib.commit({"l.txt": b"newer\n"})
    before = nested.github.count(LIB, "upload-pack")
    gate = nested.github.gate(LIB)
    fills = [threading.Thread(target=a.publisher._fill_pin, args=(LIB_ID, LIB, newer)) for _ in range(2)]
    for fill in fills:
        fill.start()
    assert gate.arrived.wait(WAIT_S)
    gate.set()
    for fill in fills:
        fill.join(WAIT_S)
    assert newer in a.repo(LIB_ID).pins
    assert nested.github.count(LIB, "upload-pack") == before + 1


# A changed configuration


def test_a_dependency_that_became_a_root_starts_anew_under_its_id(nested):
    a = nested.warm()
    a = nested.restart(a, roots=(Root("root", ROOT), Root("lib", LIB)))
    assert LIB_ID not in a.state.repos
    assert a.publisher.repo_name(LIB_ID) is None
    assert a.state.registry["root"][LIB].repo_id == "lib"
    a.tick(30)
    assert a.repo("lib").main.oid == nested.lib_oid
    assert listed(a)[0]["repoId"] == "lib"


def test_restored_names_of_what_became_one_root_are_merged(nested):
    a = nested.warm()
    roots = (Root("root", ROOT), Root("lib", LIB, ("Other/Deep",)))
    a.state.registry["root"][LIB].last_seen -= 100
    a.state.save()
    a = nested.restart(a, roots=roots)
    assert a.state.registry["root"] == {LIB: Dependency("lib", "Other/Deep", nested.clock.now)}


def test_an_id_given_to_another_repository_loses_its_data(nested):
    a = nested.warm()
    a = nested.restart(a, roots=(Root("root", LIB),))
    assert a.state.repos == {}
    assert a.state.registry == {}
    a.tick(30)
    assert a.repo().name == LIB
    assert a.repo().main.oid == nested.lib_oid


def test_a_restart_keeps_the_cooldown_of_a_dependency_that_never_published(nested):
    nested.github.fail(LIB, status=429, headers={"Retry-After": "5000"})
    a = nested.warm()
    a = nested.restart(a)
    assert a.repo(LIB_ID).cooldown_until == nested.clock.now + 5000


def test_registered_names_of_removed_roots_go(world):
    a = world.warm()
    a.state.registry["gone"] = {LIB: Dependency(LIB_ID, "acme/lib", world.clock.now)}
    a.state.save()
    a = world.restart(a)
    assert a.publisher.repo_name(LIB_ID) is None
