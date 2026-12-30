"""Tests of the fill scheduler: priorities, joining, bounds and failures."""

import logging
import threading

import pytest
from goc_config import Limits
from goc_metrics import Metrics
from goc_scheduler import BACKGROUND, BUSY, JOINED, ON_DEMAND, REFRESH, STARTED, FillScheduler

WAIT_S = 10


class Jobs:
    """Jobs that note when they start, and run until released."""

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.order = []
        self.running = {}
        self.release = {}

    def submit(self, name, priority, *, hold=False):
        started, release = threading.Event(), threading.Event()
        if not hold:
            release.set()

        def job():
            self.order.append(name)
            started.set()
            assert release.wait(WAIT_S)

        outcome = self.scheduler.submit(("repo", name), priority, job)
        if outcome == STARTED:
            self.running[name], self.release[name] = started, release
        return outcome

    def started(self, name):
        assert self.running[name].wait(WAIT_S)

    def finish(self, *names):
        for name in names:
            self.release[name].set()


@pytest.fixture
def make():
    schedulers = []

    def build(**limits):
        metrics = Metrics()
        scheduler = FillScheduler(Limits(**limits), metrics)
        scheduler.start()
        jobs = Jobs(scheduler)
        jobs.metrics = metrics
        schedulers.append((scheduler, jobs))
        return jobs

    yield build
    for scheduler, jobs in schedulers:
        jobs.finish(*jobs.release)
        scheduler.close()


def gauge(metrics, name):
    return metrics.registry.get_sample_value(f"git_object_cache_{name}")


def occupied(jobs):
    """Have a fill hold the only thread for all jobs, and a refresh the one for refreshes."""
    for name, priority in (("first", ON_DEMAND), ("refreshing", REFRESH)):
        jobs.submit(name, priority, hold=True)
        jobs.started(name)
    return jobs


def test_the_best_priority_runs_first_and_equals_in_order(make):
    jobs = occupied(make(max_concurrent_fills=1))
    for name, priority in [
        ("b1", BACKGROUND),
        ("r1", REFRESH),
        ("p1", ON_DEMAND),
        ("b2", BACKGROUND),
        ("p2", ON_DEMAND),
    ]:
        assert jobs.submit(name, priority) == STARTED
    assert gauge(jobs.metrics, "fills_queued") == 5
    assert gauge(jobs.metrics, "fills_running") == 2
    jobs.finish("first")
    jobs.started("b2")
    assert jobs.order == ["first", "refreshing", "p1", "p2", "r1", "b1", "b2"]
    jobs.finish("refreshing")


def test_a_queued_job_joined_at_a_better_priority_moves_up_and_never_down(make):
    jobs = occupied(make(max_concurrent_fills=1))
    jobs.submit("refresh", REFRESH)
    jobs.submit("warm", BACKGROUND)
    assert jobs.submit("warm", ON_DEMAND) == JOINED
    assert jobs.submit("warm", BACKGROUND) == JOINED
    jobs.finish("first")
    jobs.started("refresh")
    assert jobs.order == ["first", "refreshing", "warm", "refresh"]
    jobs.finish("refreshing")


def test_one_job_per_key_at_a_time_and_again_after_it_ended(make):
    jobs = make(max_concurrent_fills=4)
    jobs.submit("same", ON_DEMAND, hold=True)
    jobs.started("same")
    assert jobs.submit("same", ON_DEMAND) == JOINED
    jobs.finish("same")
    again = threading.Event()
    while jobs.scheduler.submit(("repo", "same"), ON_DEMAND, again.set) == JOINED:
        pass
    assert again.wait(WAIT_S)
    assert jobs.order == ["same"]


def test_a_full_queue_is_busy_but_still_lets_callers_join(make):
    jobs = make(max_concurrent_fills=1, max_pending_fills=2)
    jobs.submit("running", ON_DEMAND, hold=True)
    jobs.started("running")
    assert [jobs.submit(name, ON_DEMAND) for name in ("one", "two", "three")] == [STARTED, STARTED, BUSY]
    assert jobs.submit("two", ON_DEMAND) == JOINED
    assert jobs.submit("running", ON_DEMAND) == JOINED
    jobs.finish("running")
    jobs.started("two")
    assert "three" not in jobs.order


def test_background_jobs_leave_threads_to_the_others(make):
    jobs = make(max_concurrent_fills=3, max_background_fills=2)
    for name in ("b1", "b2"):
        jobs.submit(name, BACKGROUND, hold=True)
        jobs.started(name)
    jobs.submit("b3", BACKGROUND)
    jobs.submit("pin", ON_DEMAND)
    jobs.started("pin")
    assert not jobs.running["b3"].is_set()
    jobs.finish("b1")
    jobs.started("b3")


def test_a_background_job_someone_waits_for_starts_despite_the_background_bound(make):
    jobs = make(max_concurrent_fills=2, max_background_fills=1)
    jobs.submit("b1", BACKGROUND, hold=True)
    jobs.started("b1")
    jobs.submit("b2", BACKGROUND)
    assert jobs.submit("b2", ON_DEMAND) == JOINED
    jobs.started("b2")


def test_refreshes_run_while_fills_hold_every_thread_and_nothing_else_does(make):
    jobs = make(max_concurrent_fills=2)
    for name in ("a", "b"):
        jobs.submit(name, ON_DEMAND, hold=True)
        jobs.started(name)
    jobs.submit("waits", ON_DEMAND)
    jobs.submit("later", BACKGROUND)
    for name in ("first", "second"):
        jobs.submit(name, REFRESH)
        jobs.started(name)
    assert jobs.order == ["a", "b", "first", "second"]
    jobs.finish("a")
    jobs.started("waits")
    jobs.started("later")
    jobs.finish("b")


def test_a_failing_job_is_logged_and_its_thread_goes_on(make, caplog):
    jobs = make(max_concurrent_fills=1)

    def fail():
        raise ValueError("broken job")

    with caplog.at_level(logging.ERROR, "git-object-cache"):
        jobs.scheduler.submit(("repo", "bad"), ON_DEMAND, fail)
        jobs.submit("good", ON_DEMAND)
        jobs.started("good")
    assert "broken job" in caplog.text


def test_close_drops_the_queue_and_takes_nothing_more(make):
    jobs = make(max_concurrent_fills=1)
    jobs.submit("running", ON_DEMAND, hold=True)
    jobs.started("running")
    jobs.submit("queued", ON_DEMAND)
    closing = threading.Thread(target=jobs.scheduler.close)
    closing.start()
    while jobs.scheduler.submit(("repo", "late"), ON_DEMAND, lambda: None) != BUSY:
        pass
    jobs.finish("running")
    closing.join(WAIT_S)
    assert not closing.is_alive()
    assert jobs.order == ["running"]
