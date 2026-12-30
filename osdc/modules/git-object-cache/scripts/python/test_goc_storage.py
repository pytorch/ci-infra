"""Tests of the store and its views, on real git repositories."""

import errno
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import goc_barerepo
import goc_storage
import pytest
from goc_barerepo import StorageError, link_packs, pack_dir, pack_names
from goc_config import Limits
from goc_fixtures import RepoBuilder
from goc_git import GitError, run_git
from goc_refs import MAIN_REF, Refs
from goc_state import MainObservation, Pin, ReplicaState, RepoState
from goc_storage import RepoStore

MISSING = "1" * 40
SERVE_ALL = "git -c uploadpack.allowFilter=true -c uploadpack.allowAnySHA1InWant=true upload-pack"


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Replica:
    """A store over `data`, as a restarted replica finds it, and one upstream to fill it from."""

    def __init__(self, data: Path, up: RepoBuilder | None = None, clock=None):
        self.data = data
        self.up = up
        self.state = ReplicaState.load(data / "state" / "replica-state.json")
        self.store = RepoStore(data, self.state, Limits(), clock or Clock())

    def repo(self, repo_id="root", name="acme/root") -> RepoState:
        return self.state.repos.setdefault(repo_id, RepoState(repo_id, name, epoch=0))

    def fetch(self, git_dir: Path, *oids: str, up: RepoBuilder | None = None) -> None:
        fetch(git_dir, (up or self.up).git_dir, *oids)

    def fill(self, *pins: str, refs: Refs | None = None, repo: RepoState | None = None, up=None):
        repo = repo or self.repo()
        with self.store.quarantine(repo.repo_id) as quarantine:
            self.fetch(quarantine, *pins, *(refs.refs.values() if refs else ()), up=up)
            return self.store.publish(repo, quarantine=quarantine, pins=pins, refs=refs)

    def views(self, repo: RepoState | None = None) -> list[Path]:
        repo = repo or self.repo()
        return [self.store.view_dir(repo.repo_id, handle) for handle in repo.generations]


def fetch(git_dir: Path, source: Path, *oids: str) -> None:
    lines = "".join(f"{oid}:refs/new/{i}\n" for i, oid in enumerate(dict.fromkeys(oids)))
    run_git(
        git_dir,
        *("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--stdin", f"file://{source}"),
        stdin=lines.encode(),
        config={"fetch.unpackLimit": "1", "fetch.fsckObjects": "true"},
    )


def has(git_dir: Path, oid: str) -> bool:
    try:
        run_git(git_dir, "cat-file", "-e", oid)
    except GitError:
        return False
    return True


def reaches_all(git_dir: Path, *oids: str) -> None:
    run_git(git_dir, "rev-list", "--objects", "--quiet", *oids)


def fsck(git_dir: Path, seen: set) -> None:
    """Check the repository, unless `seen` has one of the same refs over the very same pack files."""
    data = (git_dir / "packed-refs").read_bytes(), *(path.stat().st_ino for path in sorted(pack_dir(git_dir).iterdir()))
    if data not in seen:
        run_git(git_dir, "fsck", "--full", "--no-dangling")
        seen.add(data)


def files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def pack_files(git_dir: Path) -> list[str]:
    return sorted(path.name for path in pack_dir(git_dir).iterdir())


def assert_consistent(replica: Replica, seen: set | None = None) -> None:
    """What is on disk is exactly what the state names, and all of it is whole."""
    seen = set() if seen is None else seen
    assert files(replica.data / "quarantine") == files(replica.data / "trash") == []
    for repo in replica.state.repos.values():
        if not repo.current:
            assert not repo.packs
            continue
        store = replica.store.store_dir(repo.repo_id)
        assert pack_files(store) == sorted(f"{name}{suffix}" for name in repo.packs for suffix in (".pack", ".idx"))
        assert {path.name for path in (replica.data / "views" / repo.repo_id).iterdir()} == set(repo.generations)
        for view in replica.views(repo):
            assert not (view / "objects/info/alternates").exists()
            fsck(view, seen)
        fsck(store, seen)
        for git_dir in (store, replica.store.view_dir(repo.repo_id, repo.current)):
            reaches_all(git_dir, *repo.pins, *replica.store.refs(repo).refs.values())


@pytest.fixture
def up(tmp_path):
    return RepoBuilder(tmp_path / "up", "acme/root")


@pytest.fixture
def replica(tmp_path, up):
    return Replica(tmp_path / "data", up)


@pytest.fixture
def published(replica, up):
    """`replica` with main at two commits, an annotated and a lightweight tag, and a pin on main."""
    first = up.commit({"a.txt": b"one\n", "dir/b.txt": b"b\n"})
    main = up.commit({"a.txt": b"two\n"})
    refs = {MAIN_REF: main, "refs/tags/v1": up.tag("v1", first), "refs/tags/light": first}
    replica.main, replica.first = main, first
    replica.generation = replica.fill(main, refs=Refs(MAIN_REF, refs))
    return replica


def pull(up: RepoBuilder, n: int, parent: str) -> str:
    return up.commit({f"pr{n}.txt": f"pull {n}\n".encode()}, ref=f"refs/pull/{n}/head", parent=parent)


# --- publishing -------------------------------------------------------------------------------


def test_publish_records_the_generation_and_its_pins(published):
    repo, generation = published.repo(), published.generation
    assert generation.handle.startswith("g")
    assert len(generation.handle) == 33
    assert generation.main_oid == published.main
    assert (generation.created_at, generation.expires_at) == (Clock.now, Clock.now + 3600)
    assert repo.current == generation.handle
    assert generation.packs == repo.packs
    assert len(repo.packs) == 1
    assert repo.pins == {published.main: Pin(Clock.now, generation.handle)}
    assert ReplicaState.load(published.state.path) == published.state
    view = published.store.view_dir("root", generation.handle)
    assert (view / "git-daemon-export-ok").exists()
    assert (view / "HEAD").read_text() == "ref: refs/heads/main\n"
    assert run_git(view, "config", "gc.auto") == b"0\n"
    assert_consistent(published)


def test_refs_come_back_as_git_reads_them(published):
    refs = published.store.refs(published.repo())
    tag = published.up.oid("refs/tags/v1")
    assert refs.head == MAIN_REF
    assert refs.refs == {MAIN_REF: published.main, "refs/tags/v1": tag, "refs/tags/light": published.first}
    assert refs.peeled == {"refs/tags/v1": published.first}
    view = published.store.view_dir("root", published.generation.handle)
    shown = run_git(view, "show-ref", "--dereference").decode().splitlines()
    assert shown == [
        f"{published.main} refs/heads/main",
        f"{published.first} refs/tags/light",
        f"{tag} refs/tags/v1",
        f"{published.first} refs/tags/v1^{{}}",
    ]


def test_the_peeled_oid_given_is_not_trusted(published):
    tag = published.up.tag("v2", published.main)
    published.fill(refs=Refs(MAIN_REF, {MAIN_REF: published.main, "refs/tags/v2": tag}, {"refs/tags/v2": MISSING}))
    assert published.store.refs(published.repo()).peeled == {"refs/tags/v2": published.main}


def test_pins_alone_make_a_view_without_refs(replica, up):
    oid = up.commit({"a": b"a"})
    generation = replica.fill(oid)
    assert generation.main_oid is None
    assert replica.store.refs(replica.repo()) == Refs()
    assert_consistent(replica)


def test_the_store_keeps_a_ref_for_every_pin(published, up):
    pin = pull(up, 1, published.first)
    published.fill(pin)
    refs = run_git(published.store.store_dir("root"), "for-each-ref", "--format=%(refname)").decode().split()
    assert {f"refs/osdc/pins/{pin}", f"refs/osdc/pins/{published.main}", MAIN_REF} < set(refs)
    served = run_git(published.store.view_dir("root", published.repo().current), "for-each-ref", "--format=%(refname)")
    assert b"refs/osdc" not in served


def test_a_fill_fetches_only_what_the_store_lacks(published, up):
    pin = pull(up, 1, published.main)
    with published.store.quarantine("root") as quarantine:
        published.fetch(quarantine, pin)
        (name,) = pack_names(quarantine)
        index = run_git(None, "show-index", stdin=(pack_dir(quarantine) / f"{name}.idx").read_bytes())
    assert len(index.splitlines()) == 3


def test_an_older_view_cannot_read_newer_objects(published, up):
    old = published.store.view_dir("root", published.generation.handle)
    before = files(old), (old / "packed-refs").read_bytes()
    pin = pull(up, 1, published.main)
    new_main = up.commit({"a.txt": b"three\n"})
    generation = published.fill(pin, refs=Refs(MAIN_REF, {MAIN_REF: new_main}))
    new = published.store.view_dir("root", generation.handle)
    assert has(new, pin)
    assert has(new, new_main)
    assert not has(old, pin)
    assert not has(old, new_main)
    shared = pack_dir(old) / pack_files(old)[1]
    assert shared.samefile(pack_dir(new) / shared.name)
    assert (files(old), (old / "packed-refs").read_bytes()) == before
    assert_consistent(published)


def test_an_existing_view_survives_every_later_change(published, up):
    repo = published.repo()
    pins = [pull(up, n, published.main) for n in range(4)]
    for pin in pins:
        published.fill(pin)
    old = published.store.view_dir("root", repo.current)
    before = files(old)
    published.store.compact(repo)
    del repo.pins[pins[0]]
    published.store.compact(repo, full=True)
    published.store.mint(repo)
    assert not has(published.store.store_dir("root"), pins[0])
    assert not has(published.store.view_dir("root", repo.current), pins[0])
    assert files(old) == before
    reaches_all(old, *pins)
    assert_consistent(published)


def test_deleted_tags_go_when_refs_are_replaced_and_stay_without_refs(published, up):
    published.fill(pull(up, 1, published.main))
    assert set(published.store.refs(published.repo()).refs) == {MAIN_REF, "refs/tags/v1", "refs/tags/light"}
    published.fill(refs=Refs(MAIN_REF, {MAIN_REF: published.main, "refs/tags/light": published.first}))
    refs = published.store.refs(published.repo())
    assert set(refs.refs) == {MAIN_REF, "refs/tags/light"}
    assert refs.peeled == {}


def test_two_fills_of_one_commit_commit_its_pack_once(published, up):
    pin = pull(up, 1, published.main)
    with published.store.quarantine("root") as one, published.store.quarantine("root") as two:
        for quarantine in (one, two):
            published.fetch(quarantine, pin)
        for quarantine in (one, two):
            published.store.publish(published.repo(), quarantine=quarantine, pins=[pin])
    assert len(published.repo().packs) == 2
    assert_consistent(published)


# --- what may not be published -----------------------------------------------------------------


def test_a_quarantine_that_lacks_a_blob_is_refused(published, up):
    pin = pull(up, 1, published.main)
    blob = run_git(up.git_dir, "rev-parse", f"{pin}:pr1.txt").decode().strip()
    before = asdict(published.repo()), files(published.data)
    listed = run_git(up.git_dir, "rev-list", "--objects", pin, f"^{published.main}").decode().splitlines()
    partial = "".join(f"{line.split()[0]}\n" for line in listed if not line.startswith(blob))
    with published.store.quarantine("root") as quarantine:
        run_git(up.git_dir, "pack-objects", "-q", str(pack_dir(quarantine) / "pack"), stdin=partial.encode())
        with pytest.raises(StorageError, match="incomplete history"):
            published.store.publish(published.repo(), quarantine=quarantine, pins=[pin])
    assert (asdict(published.repo()), files(published.data)) == before


def test_loose_objects_of_a_quarantine_do_not_count(published, up):
    pin = pull(up, 1, published.main)
    with published.store.quarantine("root") as quarantine:
        run_git(quarantine, "fetch", "-q", f"file://{up.git_dir}", f"{pin}:refs/new/0")
        assert not pack_names(quarantine)
        with pytest.raises(StorageError, match="missing"):
            published.store.publish(published.repo(), quarantine=quarantine, pins=[pin])


@pytest.mark.parametrize("what", ["{main}^{{tree}}", "{main}:a.txt", "refs/tags/v1"])
def test_a_pin_must_be_a_commit(published, up, what):
    oid = run_git(up.git_dir, "rev-parse", what.format(main=published.main)).decode().strip()
    with pytest.raises(StorageError, match="not a commit"):
        published.store.publish(published.repo(), pins=[oid])
    assert not published.store.complete(published.repo(), oid)


def test_a_branch_must_be_a_commit(published, up):
    tree = run_git(up.git_dir, "rev-parse", f"{published.main}^{{tree}}").decode().strip()
    with pytest.raises(StorageError, match="is a tree"):
        published.store.publish(published.repo(), refs=Refs(MAIN_REF, {MAIN_REF: tree}))


@pytest.mark.parametrize(
    ("pins", "refs", "message"),
    [
        ([], Refs(None, {"refs/tags/v9": MISSING}), "missing"),
        ([MISSING], None, "missing"),
        (["HEAD"], None, "not an object id"),
        ([], Refs(None, {MAIN_REF: "main\n"}), "not an object id"),
        ([], Refs("refs/heads/a\nb", {}), "not a branch or tag"),
        ([], Refs(None, {"refs/pull/1/head": MISSING}), "not a branch or tag"),
    ],
)
def test_bad_targets_are_refused(published, pins, refs, message):
    before = asdict(published.repo()), files(published.data)
    with pytest.raises(StorageError, match=message):
        published.store.publish(published.repo(), pins=pins, refs=refs)
    assert (asdict(published.repo()), files(published.data)) == before


def test_objects_that_cannot_be_read_are_refused(published, monkeypatch):
    def broken(git_dir, *args, **kwargs):
        raise GitError(args, 128, "not a git repository")

    monkeypatch.setattr(goc_barerepo, "run_git", broken)
    with pytest.raises(StorageError, match="cannot read the objects"):
        published.store.publish(published.repo(), pins=[published.first])


# --- interrupted changes -----------------------------------------------------------------------

STEPS = ("link", "replace", "rename", "unlink", "mkdir", "rmdir")


def snapshots(monkeypatch, data: Path, into: Path, action) -> list[Path]:
    """Run `action`, copying `data` as a crash would leave it before each step that changes the
    disk or runs git, and after the last."""
    link, taken, seen = os.link, [], set()

    def copy(source, target):
        """Packs keep their hardlinks. Other files are written in place, so they need a copy."""
        (link if "/objects/pack/" in source else shutil.copyfile)(source, target)

    def snapshot():
        tree = tuple(files(data)), (data / "state/replica-state.json").read_bytes()
        if tree not in seen:
            seen.add(tree)
            taken.append(into / str(len(taken)))
            with monkeypatch.context() as plain:
                for name, real in reals.items():
                    plain.setattr(os, name, real)
                shutil.copytree(data, taken[-1], copy_function=copy)

    def stepping(real):
        def step(*args, **kwargs):
            snapshot()
            return real(*args, **kwargs)

        return step

    reals = {name: getattr(os, name) for name in STEPS}
    with monkeypatch.context() as patched:
        for name, real in reals.items():
            patched.setattr(os, name, stepping(real))
        patched.setattr(goc_storage, "run_git", stepping(run_git))
        patched.setattr(goc_barerepo, "run_git", stepping(run_git))
        action()
    snapshot()
    return taken


def recover(data: Path, up: RepoBuilder, seen: set | None = None) -> Replica:
    replica = Replica(data, up)
    replica.store.reconcile()
    assert_consistent(replica, seen)
    return replica


@pytest.mark.parametrize("fresh", [False, True], ids=["more", "first"])
def test_a_publication_cut_at_any_step_is_whole_or_gone(published, up, tmp_path, monkeypatch, fresh):
    if fresh:
        published.store.purge("root")
    kept = [] if fresh else [published.main, published.first]
    pin = pull(up, 1, published.main)
    blob = run_git(up.git_dir, "rev-parse", f"{pin}:pr1.txt").decode().strip()
    other = pull(up, 2, published.first)
    refs = Refs(MAIN_REF, {MAIN_REF: published.main, "refs/tags/v2": up.tag("v2", published.main)})
    published.repo()
    published.state.save()
    cuts = snapshots(monkeypatch, published.data, tmp_path / "cuts", lambda: published.fill(pin, refs=refs))
    assert len(cuts) > 15
    outcomes, seen = set(), set()
    for cut in cuts:
        replica = recover(cut, up, seen)
        committed = pin in replica.repo().pins
        outcomes.add(committed)
        replica.fill(other)
        for git_dir in (*replica.views(), replica.store.store_dir("root")):
            assert committed or not has(git_dir, pin)
            assert committed or not has(git_dir, blob)
            reaches_all(git_dir, *kept)
        assert ("refs/tags/v2" in replica.store.refs(replica.repo()).refs) == committed
        replica.fill(pin, refs=refs)
        assert_consistent(replica, seen)
    assert outcomes == {False, True}


@pytest.mark.parametrize("full", [False, True])
def test_a_compaction_cut_at_any_step_loses_nothing(published, up, tmp_path, monkeypatch, full):
    pins = [pull(up, n, published.main) for n in range(3)]
    for pin in pins:
        published.fill(pin)
    evicted = pull(up, 8, published.main)
    published.fill(evicted)
    repo = published.repo()
    del repo.pins[evicted]
    published.store.mint(repo)
    before = list(repo.packs)
    kept = [published.main, published.first, *pins]
    cuts = snapshots(monkeypatch, published.data, tmp_path / "cuts", lambda: published.store.compact(repo, full=full))
    outcomes, seen = set(), set()
    for cut in cuts:
        replica = recover(cut, up, seen)
        swapped = replica.repo().packs != before
        outcomes.add(swapped)
        generation = replica.fill(pull(up, 9, published.main))
        for git_dir in (*replica.views()[-2:], replica.store.store_dir("root")):
            reaches_all(git_dir, *kept)
        assert has(replica.store.view_dir("root", generation.handle), evicted) != (swapped and full)
        assert_consistent(replica, seen)
    assert outcomes == {False, True}


def test_a_purge_cut_at_any_step_serves_nothing_after_a_restart(published, up, tmp_path, monkeypatch):
    (published.data / "packs/root/g1").mkdir(parents=True)
    (published.data / "packs/root/g1/key.pack").write_bytes(b"derived")
    cuts = snapshots(monkeypatch, published.data, tmp_path / "cuts", lambda: published.store.purge("root"))
    assert "root" in recover(cuts[0], up).state.repos
    gone = 0
    for cut in cuts[1:]:
        replica = recover(cut, up)
        if "root" not in replica.state.repos:
            gone += 1
            assert files(cut) == ["state/replica-state.json"]
    assert gone > 3


def test_a_step_that_fails_leaves_the_repository_as_it_was(published, up, monkeypatch):
    repo, store = published.repo(), published.store
    pin = pull(up, 1, published.main)
    real = {name: getattr(os, name) for name in ("link", "replace", "fsync", "mkdir")}
    with store.quarantine("root") as quarantine:
        published.fetch(quarantine, pin)
        before = asdict(repo), files(published.data / "views"), files(published.data / "stores")
        failed = 0
        while repo.packs == before[0]["packs"]:
            left = failed

            def failing(name):
                def step(*args, **kwargs):
                    nonlocal left
                    left -= 1
                    if left == -1:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real[name](*args, **kwargs)

                return step

            with monkeypatch.context() as patched:
                for name in real:
                    patched.setattr(os, name, failing(name))
                try:
                    store.publish(repo, quarantine=quarantine, pins=[pin])
                except OSError:
                    assert (asdict(repo), files(published.data / "views"), files(published.data / "stores")) == before
                    failed += 1
    assert failed > 20
    assert pin in repo.pins
    assert_consistent(published)


def test_a_publication_stands_when_only_the_store_refs_fail(published, up, monkeypatch, caplog):
    def full_disk(path, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    pin = pull(up, 1, published.main)
    monkeypatch.setattr(goc_storage, "atomic_write", full_disk)
    generation = published.fill(pin)
    assert published.repo().current == generation.handle
    assert "the store's refs are out of date" in caplog.text


# --- views as an upstream ----------------------------------------------------------------------


def test_a_view_serves_clones_filters_and_exact_oids(published, up, tmp_path):
    pin = pull(up, 1, published.first)
    generation = published.fill(pin)
    view = published.store.view_dir("root", generation.handle)
    before = files(view)
    url = f"file://{view}"

    run_git(None, "clone", "--quiet", url, str(tmp_path / "full"))
    clone = tmp_path / "full" / ".git"
    assert (tmp_path / "full" / "a.txt").read_text() == "two\n"
    assert run_git(clone, "symbolic-ref", "HEAD") == b"refs/heads/main\n"
    assert run_git(clone, "rev-parse", "origin/main", "v1^{commit}", "light").decode().split() == [
        published.main,
        published.first,
        published.first,
    ]

    options = ("--quiet", "--upload-pack", SERVE_ALL)
    run_git(None, "clone", "--bare", "--filter=blob:none", *options, url, str(tmp_path / "partial.git"))
    missing = run_git(tmp_path / "partial.git", "rev-list", "--objects", "--all", "--missing=print").decode()
    assert "\n?" in missing

    run_git(None, "init", "--quiet", "--bare", str(tmp_path / "exact.git"))
    run_git(tmp_path / "exact.git", "fetch", *options, "--depth=1", url, pin)
    assert run_git(tmp_path / "exact.git", "cat-file", "-p", f"{pin}:pr1.txt") == b"pull 1\n"
    assert files(view) == before


# --- mint, drop, purge -------------------------------------------------------------------------


def test_mint_gives_a_new_handle_over_the_same_data(tmp_path, up):
    clock = Clock()
    replica = Replica(tmp_path / "data", up, clock)
    main = up.commit({"a": b"a"})
    old = replica.fill(main, refs=Refs(MAIN_REF, {MAIN_REF: main}))
    expires_at, clock.now = old.expires_at, clock.now + 1000
    new = replica.store.mint(replica.repo())
    repo = replica.repo()
    assert new.handle != old.handle
    assert (new.main_oid, new.expires_at) == (main, expires_at + 1000)
    assert repo.generations[old.handle].expires_at == expires_at
    assert repo.current == new.handle
    assert repo.pins[main].generation == old.handle
    old_view, new_view = (replica.store.view_dir("root", g.handle) for g in (old, new))
    assert pack_files(old_view) == pack_files(new_view)
    assert (old_view / "packed-refs").read_bytes() == (new_view / "packed-refs").read_bytes()


def test_mint_needs_something_published(replica):
    with pytest.raises(StorageError, match="nothing published"):
        replica.store.mint(replica.repo())


def test_dropping_a_view_forgets_it_everywhere(published):
    repo, old = published.repo(), published.generation.handle
    with pytest.raises(StorageError, match="current view"):
        published.store.drop_generation(repo, old)
    published.store.mint(repo)
    published.store.drop_generation(repo, old)
    assert not published.store.view_dir("root", old).parent.exists()
    assert repo.pins[published.main] == Pin(Clock.now)
    assert ReplicaState.load(published.state.path) == published.state
    assert_consistent(published)


def test_purge_leaves_nothing_and_does_not_break_an_open_reader(published, up):
    repo, store = published.repo(), published.store
    derived = published.data / "packs/root/g1/key.pack"
    derived.parent.mkdir(parents=True)
    derived.write_bytes(b"derived")
    view = store.view_dir("root", repo.current)
    pack = pack_dir(view) / pack_files(view)[1]
    content = pack.read_bytes()
    pin = pull(up, 1, published.main)
    with pack.open("rb") as reader, store.quarantine("root") as quarantine:
        published.fetch(quarantine, pin)
        store.purge("root")
        assert reader.read() == content
        with pytest.raises(StorageError, match="no longer in the replica's state"):
            store.publish(repo, quarantine=quarantine, pins=[pin])
        published.repo()
        with pytest.raises(StorageError, match="no longer in the replica's state"):
            store.publish(repo, quarantine=quarantine, pins=[pin])
        store.purge("root")
    assert files(published.data) == ["state/replica-state.json"]
    assert ReplicaState.load(published.state.path).repos == {}


def test_purge_deletes_the_data_even_when_the_state_cannot_be_saved(published, monkeypatch):
    def full_disk():
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(published.state, "save", full_disk)
    with pytest.raises(OSError, match="No space"):
        published.store.purge("root")
    assert files(published.data) == ["state/replica-state.json"]
    restarted = Replica(published.data)
    restarted.store.reconcile()
    assert restarted.state.repos == {}


def test_a_directory_that_cannot_be_deleted_is_logged(published, monkeypatch, caplog):
    published.store.mint(published.repo())

    def busy(path):
        raise OSError(errno.EBUSY, "busy")

    monkeypatch.setattr(shutil, "rmtree", busy)
    published.store.drop_generation(published.repo(), published.generation.handle)
    assert "cannot delete" in caplog.text
    assert not published.store.view_dir("root", published.generation.handle).exists()


def test_leftover_packs_that_cannot_be_deleted_are_logged(published, monkeypatch, caplog):
    def broken(names, git_dir):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(goc_storage, "keep_packs", broken)
    published.store.mint(published.repo())
    assert "leftover packs" in caplog.text


# --- completeness ------------------------------------------------------------------------------


def test_complete(published, up):
    repo, store = published.repo(), published.store
    pin = pull(up, 1, published.main)
    assert store.complete(repo, published.main)
    assert store.complete(repo, published.first)
    assert not store.complete(repo, pin)
    assert not store.complete(RepoState("new", "acme/new", 0), pin)
    published.fill(pin)
    del repo.pins[pin]
    assert store.complete(repo, pin)
    store.compact(repo, full=True)
    assert not store.complete(repo, pin)


# --- compaction --------------------------------------------------------------------------------


def test_compact_rolls_all_but_the_largest_pack(published, up):
    repo, store = published.repo(), published.store
    big = up.commit({"big.bin": os.urandom(100_000)}, ref="refs/pull/7/head", parent=published.main)
    published.fill(big)
    largest = repo.packs[-1]
    store.compact(repo)
    assert len(repo.packs) == 2
    pins = [pull(up, n, published.main) for n in range(3)]
    for pin in pins:
        published.fill(pin)
    store.compact(repo)
    assert len(repo.packs) == 2
    assert repo.packs[0] == largest
    assert ReplicaState.load(published.state.path) == published.state
    store.mint(repo)
    assert_consistent(published)
    store.compact(repo, full=True)
    assert len(repo.packs) == 1
    packs = list(repo.packs)
    store.compact(repo, full=True)
    assert repo.packs == packs
    assert_consistent(published)


def test_compact_full_of_nothing_reachable(replica, up):
    repo = replica.repo()
    replica.store.compact(repo, full=True)
    replica.fill(up.commit({"a": b"a"}))
    repo.pins.clear()
    replica.store.compact(repo, full=True)
    assert repo.packs == []
    replica.fill(up.commit({"a": b"b"}))
    assert_consistent(replica)


class Blocked:
    """Runs a compaction in a thread, held at its pack step until `with` ends."""

    def __init__(self, monkeypatch, store, repo, full):
        self.arrived, self.go = threading.Event(), threading.Event()

        def held(git_dir, *args, **kwargs):
            if args[0] == "pack-objects":
                out = run_git(git_dir, *args, **kwargs)
                self.arrived.set()
                assert self.go.wait(30)
                return out
            return run_git(git_dir, *args, **kwargs)

        monkeypatch.setattr(goc_storage, "run_git", held)
        self.pool = ThreadPoolExecutor(1)
        self.future = self.pool.submit(store.compact, repo, full=full)

    def __enter__(self):
        assert self.arrived.wait(30)
        return self.future

    def __exit__(self, *exc):
        self.go.set()
        self.pool.shutdown()


@pytest.mark.parametrize("full", [False, True])
def test_publish_and_mint_go_through_during_a_compaction(published, up, monkeypatch, full):
    repo, store = published.repo(), published.store
    pins = [pull(up, n, published.main) for n in range(3)]
    for pin in pins:
        published.fill(pin)
    late = pull(up, 5, published.main)
    new_main = up.commit({"a.txt": b"three\n"})
    before = list(repo.packs)
    with Blocked(monkeypatch, store, repo, full) as compaction:
        published.fill(late, refs=Refs(MAIN_REF, {MAIN_REF: new_main}))
        minted = store.mint(repo)
        assert not compaction.done()
        assert repo.packs[:-1] == before
        added = repo.packs[-1]
    compaction.result()
    assert added in repo.packs
    assert len(repo.packs) == (2 if full else 3)
    assert repo.current == minted.handle
    store.mint(repo)
    assert_consistent(published)
    reaches_all(store.store_dir("root"), *pins, late, new_main)


def test_a_full_compaction_gives_up_rather_than_lose_a_late_pin(published, up, monkeypatch):
    """The late pin rests on objects that nothing reached when the repack listed them."""
    repo, store = published.repo(), published.store
    pin = pull(up, 1, published.main)
    published.fill(pin)
    del repo.pins[pin]
    before = list(repo.packs)
    with Blocked(monkeypatch, store, repo, True) as compaction:
        store.publish(repo, pins=[pin])
    with pytest.raises(StorageError, match="incomplete history"):
        compaction.result()
    assert repo.packs == before
    assert_consistent(published)
    monkeypatch.undo()
    store.compact(repo, full=True)
    store.mint(repo)
    assert_consistent(published)


def test_a_compaction_gives_up_when_the_repository_changed(published, up, monkeypatch):
    repo, store = published.repo(), published.store
    published.fill(pull(up, 1, published.main))
    before = list(repo.packs)
    with Blocked(monkeypatch, store, repo, True) as compaction:
        repo.epoch += 1
    with pytest.raises(StorageError, match="changed while"):
        compaction.result()
    assert repo.packs == before
    with Blocked(monkeypatch, store, repo, True) as compaction:
        monkeypatch.undo()
        store.compact(repo, full=True)
    with pytest.raises(StorageError, match="changed while"):
        compaction.result()
    store.mint(repo)
    assert_consistent(published)
    with Blocked(monkeypatch, store, repo, True) as compaction:
        store.purge("root")
    with pytest.raises(StorageError, match="no longer"):
        compaction.result()
    assert files(published.data) == ["state/replica-state.json"]


def test_concurrent_fills_and_compactions_lose_nothing(published, up, tmp_path):
    store = published.store
    other_up = RepoBuilder(tmp_path / "up", "acme/other")
    other_main = other_up.commit({"x": b"x"})
    repos = {"root": (published.repo(), up), "other": (published.repo("other", "acme/other"), other_up)}
    published.fill(other_main, repo=repos["other"][0], up=other_up)
    pins = {
        "root": [pull(up, n, published.main) for n in range(8)],
        "other": [pull(other_up, n, other_main) for n in range(8)],
    }
    opened = threading.Barrier(8)
    stop = threading.Event()

    def fill(repo_id, n):
        repo, source = repos[repo_id]
        with store.quarantine(repo_id) as quarantine:
            opened.wait(30)
            published.fetch(quarantine, pins[repo_id][n], up=source)
            return store.publish(repo, quarantine=quarantine, pins=[pins[repo_id][n]])

    def compacting():
        rounds = 0
        while not stop.is_set() or rounds < 2:
            for repo, _ in repos.values():
                store.compact(repo, full=rounds % 2 == 0)
            rounds += 1

    with ThreadPoolExecutor(9) as pool:
        compactor = pool.submit(compacting)
        fills = [pool.submit(fill, repo_id, n) for n in range(8) for repo_id in repos]
        try:
            generations = [future.result(60) for future in fills]
        finally:
            stop.set()
        compactor.result(60)
    for i, generation in enumerate(generations):
        repo_id = ("root", "other")[i % 2]
        reaches_all(store.view_dir(repo_id, generation.handle), pins[repo_id][i // 2])
    for repo_id, (repo, _) in repos.items():
        assert set(pins[repo_id]) < set(repo.pins)
        store.mint(repo)
    assert_consistent(published)


# --- restart -----------------------------------------------------------------------------------


def test_reconcile_keeps_a_repository_that_never_published(published):
    waiting = published.repo("dep-x", "acme/x")
    waiting.cooldown_until, waiting.negatives = 5.0, {MISSING: 9.0}
    published.repo().main = MainObservation(published.main, 7)
    published.state.save()
    restarted = Replica(published.data)
    restarted.store.reconcile()
    assert restarted.state == published.state


def test_reconcile_deletes_what_the_state_does_not_name(published):
    data = published.data
    for leftover in (
        "stores/gone.git/objects/pack/pack-1.pack",
        "stores/root.git.tmp/HEAD",
        "views/gone/g1/gone.git/HEAD",
        "views/root/g1.tmp/root.git/HEAD",
        "views/root/g2/root.git/HEAD",
        "packs/gone/g1/key.pack",
        "quarantine/root/1.git/HEAD",
        "trash/1/HEAD",
    ):
        (data / leftover).parent.mkdir(parents=True)
        (data / leftover).write_text("left over")
    for kept in ("packs/.staging/key", "packs/root/g3/key.pack"):
        (data / kept).parent.mkdir(parents=True)
        (data / kept).write_text("the pack cache's")
    (pack_dir(published.store.store_dir("root")) / "pack-2.idx").write_text("left over")
    restarted = recover(data, published.up)
    assert [path for path in files(data) if "left over" in (data / path).read_bytes().decode(errors="replace")] == []
    assert (data / "packs/.staging/key").exists()
    assert (data / "packs/root/g3/key.pack").exists()
    assert restarted.state == published.state


def test_reconcile_drops_what_lost_its_data(published):
    repo, first = published.repo(), published.generation.handle
    published.store.mint(repo)
    shutil.rmtree(published.store.view_dir("root", first).parent)
    restarted = recover(published.data, published.up)
    assert first not in restarted.repo().generations
    assert restarted.repo().pins[published.main].generation is None

    shutil.rmtree(published.store.view_dir("root", repo.current).parent)
    assert recover(published.data, published.up).state.repos == {}
    assert files(published.data) == ["state/replica-state.json"]


def test_reconcile_drops_a_repository_that_lost_a_pack(published, caplog):
    (pack_dir(published.store.store_dir("root")) / f"{published.repo().packs[0]}.pack").unlink()
    assert recover(published.data, published.up).state.repos == {}
    assert "dropping its unusable data" in caplog.text


@pytest.mark.parametrize("suffix", [".pack", ".idx"])
@pytest.mark.parametrize("left", [0.0, 0.5, 0.99])
def test_reconcile_drops_a_repository_whose_pack_was_cut_short(published, up, suffix, left):
    path = pack_dir(published.store.store_dir("root")) / f"{published.repo().packs[0]}{suffix}"
    path.chmod(0o644)
    os.truncate(path, int(path.stat().st_size * left))
    restarted = recover(published.data, up)
    assert restarted.state.repos == {}
    assert files(published.data) == ["state/replica-state.json"]
    restarted.fill(published.main)
    assert_consistent(restarted)


def test_reconcile_drops_a_repository_whose_pack_and_index_are_empty(published, up):
    for path in pack_dir(published.store.store_dir("root")).iterdir():
        path.chmod(0o644)
        os.truncate(path, 0)
    assert recover(published.data, up).state.repos == {}


def test_reconcile_drops_only_the_old_view_whose_replaced_pack_was_cut_short(published, up):
    repo, old = published.repo(), published.generation.handle
    published.fill(pull(up, 1, published.main))
    replaced = repo.packs[0]
    published.store.compact(repo, full=True)
    current = published.store.mint(repo).handle
    path = pack_dir(published.store.view_dir("root", old)) / f"{replaced}.pack"
    path.chmod(0o644)
    os.truncate(path, 50)
    restarted = recover(published.data, up)
    assert set(restarted.repo().generations) == {current}
    assert restarted.repo().packs == repo.packs


@pytest.mark.parametrize("older", [False, True], ids=["current", "older"])
@pytest.mark.parametrize(
    ("pattern", "count"), [("*.idx", 1), ("*.pack", 1), ("*", None)], ids=["no-idx", "no-pack", "empty"]
)
def test_reconcile_drops_a_view_that_lost_packs(published, up, pattern, count, older):
    published.fill(pull(up, 1, published.main))
    lossy = published.repo().current
    if older:
        published.store.mint(published.repo())
    assert len(published.repo().generations[lossy].packs) == 2
    for path in sorted(pack_dir(published.store.view_dir("root", lossy)).glob(pattern))[:count]:
        path.unlink()
    restarted = recover(published.data, up)
    if older:
        assert set(restarted.repo().generations) == set(published.repo().generations) - {lossy}
        assert restarted.repo().packs == published.repo().packs
    else:
        assert restarted.state.repos == {}


def test_a_store_half_created_by_a_crash_is_made_again(replica, up):
    building = replica.store.store_dir("root").with_name("root.git.tmp")
    (building / "objects").mkdir(parents=True)
    replica.fill(up.commit({"a": b"a"}))
    assert not building.exists()
    assert_consistent(replica)


def test_link_packs_keeps_a_pack_already_there(published, tmp_path):
    store = published.store.store_dir("root")
    view = published.store.view_dir("root", published.generation.handle)
    link_packs(published.repo().packs, view, store)
    assert pack_files(store) == pack_files(view)
