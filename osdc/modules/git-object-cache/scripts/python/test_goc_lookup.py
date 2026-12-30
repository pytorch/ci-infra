"""Tests of goc_lookup.py: what each profile answers, on replicas filled from a real git upstream."""

import random
import threading

import pytest
from goc_config import dependency_repo_id
from goc_git import run_git
from goc_refs import MAIN_REF
from goc_scheduler import FillScheduler
from goc_state import MainObservation
from goc_visibility import VisibilityUnavailableError
from test_goc_publisher import LIB, MISSING, RELEASE, ROOT, WAIT_S, World, until

LIB_ID = dependency_repo_id(LIB)
KEYS = {
    "version",
    "repoId",
    "oid",
    "profile",
    "status",
    "generation",
    "main",
    "tagsComplete",
    "dependencies",
    "retryAfterMs",
}
PROFILES = ["pin", "pin-main", "pin-main-tags"]


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.close()


def pinned(world, name="a", **options):
    """A warm replica that holds a pull request's commit."""
    replica = world.warm(name, **options)
    world.oid = world.root.oid("refs/pull/1/head") or world.pull(1)
    assert replica.lookup(world.oid)["status"] == "pending"
    return replica


def empty(answer, status):
    assert set(answer) == KEYS
    assert (answer["status"], answer["generation"], answer["main"]) == (status, None, None)
    assert answer["tagsComplete"] is False
    assert (answer["retryAfterMs"] is None) == (status != "pending")


def test_a_commit_is_pending_then_a_hit(world):
    a = world.warm()
    oid = world.pull(1)
    first = a.lookup(oid)
    empty(first, "pending")
    assert 500 <= first["retryAfterMs"] <= 1500
    assert a.lookup(oid) == {
        "version": 1,
        "repoId": "root",
        "oid": oid,
        "profile": "pin",
        "status": "hit",
        "generation": a.repo().current,
        "main": None,
        "tagsComplete": False,
        "dependencies": [],
        "retryAfterMs": None,
    }
    sample = a.metrics.registry.get_sample_value
    labels = {"repo": "root", "profile": "pin"}
    assert sample("git_object_cache_lookups_total", {**labels, "status": "hit"}) == 1
    assert sample("git_object_cache_lookups_total", {**labels, "status": "pending"}) == 1
    assert sample("git_object_cache_lookup_seconds_count") == 2


@pytest.mark.parametrize(("configured", "low", "high"), [(1, 500, 500), (9000, 1500, 1500), (1000, 750, 1250)])
def test_the_retry_advice_is_spread_and_bounded(world, configured, low, high):
    a = world.warm(retry_after_ms=configured)
    advice = {a.service._retry_after_ms() for _ in range(50)}
    assert low <= min(advice) <= max(advice) <= high


def test_overload_is_busy_and_a_missing_commit_a_miss(world):
    a = world.warm()
    a.scheduler.busy = True
    empty(a.lookup(MISSING), "busy")
    a.scheduler.busy = False
    empty(a.lookup(MISSING), "pending")
    empty(a.lookup(MISSING), "miss")
    empty(a.lookup(MISSING, repo_id=LIB_ID), "miss")


def test_nothing_is_served_without_the_visibility_record(world, monkeypatch, caplog):
    a = pinned(world)

    def down():
        raise VisibilityUnavailableError("api down")

    monkeypatch.setattr(a.visibility, "read_authoritative", down)
    empty(a.lookup(world.oid), "miss")
    assert "api down" in caplog.text


# Main


def test_pin_main_hits_with_a_fresh_main(world):
    a = pinned(world)
    answer = a.lookup(world.oid, "pin-main")
    assert answer["status"] == "hit"
    assert answer["main"] == {"oid": world.main, "observedAt": world.clock.now, "refresh": "fresh"}
    assert answer["tagsComplete"] is False
    assert a.repo().generations[answer["generation"]].main_oid == world.main


@pytest.mark.parametrize("fault", [{"status": 502}, {"status": 429, "headers": {"Retry-After": "90000"}}])
def test_a_stale_main_is_a_hit_inside_the_window_only(world, fault):
    a = pinned(world)
    observed_at = world.clock.now
    world.github.fail(ROOT, **fault)
    state = "transient" if fault["status"] == 502 else "backoff"
    assert a.lookup(world.oid, "pin-main")["main"]["refresh"] == "fresh"
    for age in (30, 61, 3601, 43200):
        a.tick(observed_at + age - world.clock.now)
        answer = a.lookup(world.oid, "pin-main")
        assert answer["main"] == {"oid": world.main, "observedAt": observed_at, "refresh": state}
        empty(a.lookup(world.oid, "pin-main-tags"), "miss")
    world.clock.now += 1
    empty(a.lookup(world.oid, "pin-main"), "miss")
    assert a.lookup(world.oid)["status"] == "hit"


def test_no_stale_main_is_served_when_the_window_is_zero(world):
    a = pinned(world, max_stale_main_s=0)
    world.github.fail(ROOT, status=502)
    world.clock.now += 60
    assert a.lookup(world.oid, "pin-main")["status"] == "hit"
    world.clock.now += 1
    empty(a.lookup(world.oid, "pin-main"), "miss")
    world.github.recover(ROOT)
    a.tick(300)
    assert a.lookup(world.oid, "pin-main")["status"] == "hit"
    world.github.fail(ROOT, status=502)
    a.tick(30)
    empty(a.lookup(world.oid, "pin-main"), "miss")


def test_slow_fills_do_not_make_main_late(world):
    a = world.replica(scheduler=FillScheduler, max_concurrent_fills=2)
    a.publisher.refresh_due()
    until(lambda: a.state.repos.get("root") and a.repo().main and a.gauge("fills_running") == 0)
    gate = world.github.gate(ROOT)
    for n in range(3):
        empty(a.lookup(world.pull(n)), "pending")
    until(lambda: a.gauge("fills_running") == 2)
    for _ in range(3):
        a.tick(30)
        until(lambda: a.repo().main.observed_at == world.clock.now and a.gauge("fills_running") == 2)
    assert a.lookup(world.main, "pin-main")["main"]["refresh"] == "fresh"
    gate.set()


def test_a_refresh_that_is_only_late_is_no_reason_to_serve_a_stale_main(world):
    a = pinned(world)
    a.scheduler.busy = True
    a.tick(61)
    for _ in range(2):
        empty(a.lookup(world.oid, "pin-main"), "miss")
    assert a.lookup(world.oid)["status"] == "hit"
    a.scheduler.busy = False
    asked = world.asked()
    empty(a.lookup(world.oid, "pin-main"), "miss")
    assert world.asked() == asked + 1
    assert a.lookup(world.oid, "pin-main")["main"]["refresh"] == "fresh"


def test_a_failure_of_the_replica_itself_is_no_reason_to_serve_a_stale_main(world, monkeypatch):
    a = pinned(world)
    world.root.tag("v1", world.root.commit({"r.txt": b"r\n"}, ref="refs/heads/work", parent=world.main))
    monkeypatch.setattr("goc_fillguard.FILL_RESERVE_BYTES", 200 * 1024**3)
    a.tick(30)
    assert a.fills("error") == 1
    empty(a.lookup(world.oid, "pin-main"), "miss")


def test_an_answer_too_large_for_the_replica_is_no_reason_to_serve_a_stale_main(world):
    a = pinned(world, max_fetch_bytes=20_000)
    world.root.commit({"big": random.Random(0).randbytes(100_000)}, ref=RELEASE)  # noqa: S311
    a.tick(30)
    empty(a.lookup(world.oid, "pin-main"), "miss")
    assert a.lookup(world.oid)["status"] == "hit"
    assert a.fills("invalid") >= 1


def test_a_replica_that_just_started_serves_no_stale_main_before_it_tried(world):
    a = pinned(world)
    world.github.fail(ROOT, status=502)
    a.tick(30)
    assert a.lookup(world.oid, "pin-main")["main"]["refresh"] == "transient"
    a = world.restart(a)
    a.scheduler.busy = True
    empty(a.lookup(world.oid, "pin-main"), "miss")
    a.scheduler.busy = False
    a.tick()
    assert a.lookup(world.oid, "pin-main")["main"]["refresh"] == "transient"


def test_a_root_without_main_serves_pins_and_misses_every_main(world):
    world.root.set_ref("refs/heads/trunk", world.main)
    world.default_branch("trunk")
    world.root.delete_ref(MAIN_REF)
    a = world.replica()
    a.tick()
    asked = world.asked()
    assert a.lookup(world.main)["status"] == "hit"
    for profile in PROFILES[1:]:
        empty(a.lookup(world.main, profile), "miss")
    assert world.asked() == asked


def test_a_stale_main_asks_for_a_refresh(world):
    a = pinned(world)
    newer = world.root.commit({"a.txt": b"two\n"})
    world.clock.now += 61
    a.lookup(world.oid, "pin-main")
    assert a.repo().main.oid == newer
    assert a.lookup(world.oid, "pin-main")["main"]["oid"] == newer


@pytest.mark.parametrize("skew", [-1_800_000_000, 31])
def test_an_impossible_observation_time_is_a_miss_until_refreshed(world, skew):
    a = pinned(world)
    a.repo().main = MainObservation(world.main, int(world.clock.now) + skew)
    empty(a.lookup(world.oid, "pin-main"), "miss")
    assert a.lookup(world.oid, "pin-main")["main"]["observedAt"] == world.clock.now


def test_a_clock_slightly_behind_is_no_reason_to_miss(world):
    a = pinned(world)
    a.repo().main = MainObservation(world.main, int(world.clock.now) + 30)
    assert a.lookup(world.oid, "pin-main")["main"]["refresh"] == "fresh"


def test_a_newer_main_only_the_peer_saw_is_a_miss_until_published(world):
    a, b = pinned(world, "a"), world.warm("b")
    newer = world.root.commit({"a.txt": b"two\n"})
    b.publisher.request_refresh("root")
    a.scheduler.busy = True
    for profile in PROFILES[1:]:
        empty(a.lookup(world.oid, profile), "miss")
    assert a.lookup(world.oid)["status"] == "hit"
    a.scheduler.busy = False
    empty(a.lookup(world.oid, "pin-main"), "miss")
    answer = a.lookup(world.oid, "pin-main")
    assert answer["main"]["oid"] == newer
    assert a.repo().generations[answer["generation"]].main_oid == newer


@pytest.mark.parametrize("profile", PROFILES)
def test_a_default_branch_that_switches_while_no_branch_moves_reaches_every_new_answer(world, profile):
    world.root.set_ref(RELEASE, world.main)
    a = pinned(world)
    a.lookup(world.oid, "pin-main-tags")

    def head():
        view = a.lookup(world.oid, profile)["generation"]
        return run_git(a.store.view_dir("root", view), "symbolic-ref", "HEAD").decode().strip()

    a.tick(30)
    assert head() == MAIN_REF
    world.default_branch("release/1.0")
    a.tick(30)
    assert head() == RELEASE


# Tags


def test_pin_main_tags_needs_every_tag_verified(world):
    world.root.tag("trunk/1", world.main)
    a = pinned(world)
    assert a.lookup(world.oid, "pin-main")["tagsComplete"] is False
    empty(a.lookup(world.oid, "pin-main-tags"), "miss")
    answer = a.lookup(world.oid, "pin-main-tags")
    assert (answer["status"], answer["tagsComplete"]) == ("hit", True)
    assert "refs/tags/trunk/1" in a.refs()
    assert a.lookup(world.oid, "pin-main")["tagsComplete"] is True
    world.github.fail(ROOT, status=502)
    world.clock.now += 61
    empty(a.lookup(world.oid, "pin-main-tags"), "miss")
    assert a.lookup(world.oid, "pin-main")["tagsComplete"] is False


def test_a_new_tag_that_cannot_be_fetched_ends_the_claim_to_have_them_all(world):
    a = pinned(world)
    a.lookup(world.oid, "pin-main-tags")
    assert a.lookup(world.oid, "pin-main-tags")["status"] == "hit"
    world.root.tag("trunk/2", world.root.commit({"b.txt": b"b\n"}, ref="refs/heads/work", parent=world.main))
    world.github.fail(ROOT, status=502, op="upload-pack")
    a.tick(30)
    empty(a.lookup(world.oid, "pin-main-tags"), "miss")
    answer = a.lookup(world.oid, "pin-main")
    assert (answer["status"], answer["main"]["refresh"], answer["tagsComplete"]) == ("hit", "transient", False)
    world.github.recover(ROOT)
    a.tick(30)
    assert a.lookup(world.oid, "pin-main-tags")["status"] == "hit"


def test_a_deleted_tag_moves_the_commit_to_a_view_without_it(world):
    world.root.tag("trunk/1", world.main)
    a = pinned(world)
    a.lookup(world.oid, "pin-main-tags")
    before = a.lookup(world.oid, "pin-main-tags")
    world.root.delete_ref("refs/tags/trunk/1")
    a.tick(30)
    # The old view has the right main but a tag too many.
    assert a.lookup(world.oid, "pin-main")["tagsComplete"] is False
    after = a.lookup(world.oid, "pin-main-tags")
    assert after["tagsComplete"] is True
    assert after["generation"] != before["generation"]
    packed = (a.store.view_dir("root", after["generation"]) / "packed-refs").read_text()
    assert "trunk/1" not in packed
    assert a.lookup(world.oid, "pin-main")["generation"] == after["generation"]


def test_a_tags_answer_never_rests_on_a_view_filtered_meanwhile(world, monkeypatch):
    world.root.tag("trunk/1", world.main)
    a = pinned(world)
    a.lookup(world.oid, "pin-main-tags")
    pick = a.service._handle

    def filtered_meanwhile(*args, **options):
        a.repo().tags_wanted_until = 0
        world.clock.now += 30
        a.publisher.request_refresh("root")
        return pick(*args, **options)

    monkeypatch.setattr(a.service, "_handle", filtered_meanwhile)
    empty(a.lookup(world.oid, "pin-main-tags"), "miss")


# Views


def test_the_jobs_of_one_commit_share_a_view_while_others_are_filled(world):
    a = pinned(world)
    handles = set()
    done = threading.Event()

    def fill():
        for n in range(2, 10):
            a.lookup(world.pull(n))
        done.set()

    thread = threading.Thread(target=fill)
    thread.start()
    asked = 0
    while asked < 50 or not done.is_set():
        handles.add(a.lookup(world.oid, PROFILES[asked % 2])["generation"])
        asked += 1
    thread.join(WAIT_S)
    assert len(a.repo().pins) == 10
    assert len(handles) == 1
    assert handles != {a.repo().current}


def test_a_hit_writes_nothing(world, monkeypatch):
    a = pinned(world)

    def save():
        raise AssertionError("a hit wrote the state")

    monkeypatch.setattr(a.state, "save", save)
    world.clock.now += 7
    assert a.lookup(world.oid)["status"] == "hit"
    assert a.repo().pins[world.oid].last_used == world.clock.now


def test_an_outage_longer_than_a_view_lives_gives_a_fresh_handle_and_the_old_time(world):
    a = pinned(world)
    observed_at = world.clock.now
    first = a.lookup(world.oid, "pin-main")
    world.github.fail(ROOT, status=503)
    a.tick(1801)
    second = a.lookup(world.oid, "pin-main")
    assert second["generation"] not in {None, first["generation"]}
    a = world.restart(a)
    a.tick()
    assert a.lookup(world.oid, "pin-main") == second
    a = world.restart(a)
    a.tick(3601)
    third = a.lookup(world.oid, "pin-main")
    assert third["generation"] not in {None, first["generation"], second["generation"]}
    assert third["main"] == {"oid": world.main, "observedAt": observed_at, "refresh": "transient"}
    assert a.repo().generations[third["generation"]].expires_at == world.clock.now + 3600
    assert a.served(world.oid)


def test_many_lookups_of_expired_views_mint_one(world):
    a = pinned(world)
    before = set(a.repo().generations)
    world.clock.now += 1801
    handles = []
    threads = [threading.Thread(target=lambda: handles.append(a.lookup(world.oid)["generation"])) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
    assert len(handles) == 20
    assert set(handles) == set(a.repo().generations) - before == {a.repo().current}


def test_a_view_that_cannot_be_made_is_a_miss(world, monkeypatch, caplog):
    a = pinned(world)
    world.clock.now += 1801

    def full(_repo):
        raise OSError("disk full")

    monkeypatch.setattr(a.store, "mint", full)
    empty(a.lookup(world.oid), "miss")
    assert "disk full" in caplog.text


@pytest.mark.parametrize("profile", PROFILES[:2])
def test_a_commit_evicted_while_answering_is_a_miss(world, monkeypatch, profile):
    a = pinned(world)
    pick = a.service._pick

    def evicted(repo, oid, *args):
        repo.pins.pop(oid, None)
        return pick(repo, oid, *args)

    monkeypatch.setattr(a.service, "_pick", evicted)
    empty(a.lookup(world.oid, profile), "miss")


# Withdrawals and dependencies


@pytest.fixture
def with_lib(world):
    world.lib = world.repo(LIB)
    world.lib_oid = world.lib.commit({"l.txt": b"lib\n"})
    world.main = world.root.commit({}, submodules={"lib": ("https://github.com/Acme/Lib", world.lib_oid)})
    return world


def test_a_root_lists_its_dependencies_whatever_the_status(with_lib):
    a = pinned(with_lib)
    listed = [{"repoId": LIB_ID, "name": "Acme/Lib", "aliases": [], "pins": [with_lib.lib_oid]}]
    for oid, status in ((with_lib.oid, "hit"), (MISSING, "pending"), (MISSING, "miss")):
        answer = a.lookup(oid)
        assert (answer["status"], answer["dependencies"]) == (status, listed)
    a.scheduler.busy = True
    assert a.lookup("2" * 40)["dependencies"] == listed


def test_the_published_main_hits_at_once(world):
    a = world.warm()
    a.scheduler.busy = True
    for profile in PROFILES[:2]:
        assert a.lookup(world.main, profile)["status"] == "hit"


def test_a_dependency_is_served_and_lists_nothing(with_lib):
    a = pinned(with_lib)
    answer = a.lookup(with_lib.lib_oid, repo_id=LIB_ID)
    assert (answer["status"], answer["dependencies"]) == ("hit", [])
    assert a.served(with_lib.lib_oid, LIB_ID)
    for profile in PROFILES[1:]:
        empty(a.lookup(with_lib.lib_oid, profile, LIB_ID), "miss")


def test_a_withdrawn_root_answers_nothing_at_once(with_lib):
    a, b = pinned(with_lib, "a"), with_lib.warm("b")
    b.visibility.withdraw(ROOT, "HTTP 404")
    asked = with_lib.asked()
    for profile in PROFILES:
        answer = a.lookup(with_lib.oid, profile)
        empty(answer, "miss")
        assert answer["dependencies"] == []
    with_lib.clock.now += 300
    empty(a.lookup(with_lib.oid), "miss")
    assert with_lib.asked() == asked


def test_a_withdrawal_still_to_be_recorded_ends_every_answer_and_every_fill(with_lib):
    a = pinned(with_lib)
    assert a.lookup(with_lib.oid)["dependencies"]
    with_lib.forgotten()
    a.refuse_writes()
    a.publisher.request_pin("root", MISSING)
    assert set(a.state.withdrawing) == {ROOT}
    submitted = len(a.scheduler.submitted)
    for profile in PROFILES:
        answer = a.lookup(with_lib.oid, profile)
        empty(answer, "miss")
        assert answer["dependencies"] == []
    assert a.publisher.request_pin("root", with_lib.oid, from_peer=True) == "miss"
    assert len(a.scheduler.submitted) == submitted


def test_a_withdrawn_dependency_recovers_when_asked_for_after_the_hold(with_lib):
    a = pinned(with_lib)
    a.visibility.withdraw(LIB, "HTTP 404")
    with_lib.clock.now += 299
    asked = with_lib.asked(LIB)
    empty(a.lookup(with_lib.lib_oid, repo_id=LIB_ID), "miss")
    assert with_lib.asked(LIB) == asked
    with_lib.clock.now += 1
    empty(a.lookup(with_lib.lib_oid, repo_id=LIB_ID), "miss")
    assert a.lookup(with_lib.lib_oid, repo_id=LIB_ID)["status"] == "hit"
    assert a.repo(LIB_ID).epoch == 1


def test_a_cold_replica_fills_itself_from_lookups_alone(world):
    a = world.replica(scheduler=FillScheduler)
    oid = world.pull(1)
    seen = []

    def hit():
        seen.append(a.lookup(oid, "pin-main")["status"])
        return seen[-1] == "hit"

    until(hit)
    assert set(seen[:-1]) == {"pending"}
    assert a.refs() == {MAIN_REF: world.main}
