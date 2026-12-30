"""Unit tests for actions_cache_check.py (the live actions-cache observer)."""

import subprocess
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from actions_cache_check import (
    CANARY_ACTIONS,
    COPY_FAILURE,
    JOB_NAME,
    JOBS_PAGE_SIZE,
    KUBECTL_ATTEMPTS,
    RELEASE_PLACEHOLDER,
    STEP_NAME,
    ActionsCacheObserver,
    JobPodsObserver,
    archive_lookups,
    cached_items,
    canary_items,
    collect_result,
    downloaded_from_codeload,
    evaluate_diag_log,
    find_job,
    hit_marker,
    list_run_jobs,
    start_observer,
    step_status,
)
from fetcher_specs import default_repos

REPO = "pytorch/pytorch-canary"
PR_AT = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
RELEASE = "release/2.16"
CHECKOUT_SHA = "11bd71901bbe5b1630ceea73d27597364c9af683"
MAIN, REL, INFRA, CI_INFRA, CHECKOUT = ITEMS = canary_items(RELEASE)
CACHED = (MAIN, REL, INFRA, CHECKOUT)


def _lookup(repo, sha):
    return (
        f"[2026-12-22 12:00:00Z INFO ActionManager] Check if action archive '{repo}@{sha}' already exists in cache "
        "directory '/opt/actions-cache-view'\n"
    )


def _hit(repo, sha):
    path = f"/opt/actions-cache-view/{repo.replace('/', '_')}/{sha}.tar.gz"
    return (
        _lookup(repo, sha)
        + f"[2026-12-22 12:00:00Z INFO ActionManager] Found action archive '{path}' in cache directory '/opt/actions-cache-view'\n"
    )


def _codeload(repo, sha):
    url = f"https://codeload.github.com/{repo}/tar.gz/{sha}"
    return _lookup(repo, sha) + f"[2026-12-22 12:00:00Z INFO ActionManager] Save archive '{url}' into /x.tar.gz.\n"


def _trace(**changed):
    """The trace of a canary job where all is as expected, but for the downloads in *changed*."""
    parts = {
        "main": _hit("pytorch/pytorch", SHA_A),
        "release": _hit("pytorch/pytorch", SHA_B),
        "infra": _hit("pytorch/test-infra", SHA_C),
        "ci_infra": _codeload("pytorch/ci-infra", SHA_A),
        "checkout": _hit("actions/checkout", CHECKOUT_SHA),
    }
    return "".join((parts | changed).values())


GOOD = _trace()


def _job(status="in_progress", step="in_progress", runner="runner-abc", conclusion=None, name=JOB_NAME):
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "runner_name": runner,
        "steps": [{"name": "Set up job", "status": "completed"}, {"name": STEP_NAME, "status": step}],
    }


def _proc(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _observer(runs=None, jobs_pages=None, run_results=None, timeout_s=60, **kwargs):
    clock = FakeClock()
    pages = list(jobs_pages or [])
    gh = MagicMock(side_effect=lambda endpoint: pages.pop(0) if pages else None)
    run = MagicMock(side_effect=list(run_results or []))
    fetch_runs = MagicMock(return_value=runs if runs is not None else [{"databaseId": 7, "createdAt": "t"}])
    obs = ActionsCacheObserver(
        "osdc-integration-test-x",
        PR_AT,
        REPO,
        timeout_s=timeout_s,
        poll_s=15,
        fetch_runs=fetch_runs,
        gh=gh,
        run=run,
        sleep=clock.sleep,
        clock=clock,
        items=ITEMS,
        cached=CACHED,
        **kwargs,
    )
    return obs, gh, run, fetch_runs, clock


# ── Pure logic ──────────────────────────────────────────────────────────


class TestEvaluateDiagLog:
    def test_every_item_as_expected_passes(self):
        passed, reason = evaluate_diag_log(GOOD, ITEMS, CACHED)
        assert passed is True
        assert reason == (
            f"action archives served from the cache for pytorch/pytorch@main, pytorch/pytorch@{RELEASE}, "
            f"pytorch/test-infra@main, actions/checkout@{CHECKOUT_SHA} "
            "and downloaded from codeload for pytorch/ci-infra@main"
        )

    @pytest.mark.parametrize(
        ("changed", "name"),
        [
            ({"main": _codeload("pytorch/pytorch", SHA_A)}, "pytorch/pytorch@main"),
            ({"release": _codeload("pytorch/pytorch", SHA_B)}, f"pytorch/pytorch@{RELEASE}"),
            ({"infra": _codeload("pytorch/test-infra", SHA_C)}, "pytorch/test-infra@main"),
            ({"checkout": _codeload("actions/checkout", CHECKOUT_SHA)}, f"actions/checkout@{CHECKOUT_SHA}"),
        ],
    )
    def test_each_cached_item_is_judged_by_its_own_download(self, changed, name):
        passed, reason = evaluate_diag_log(_trace(**changed), ITEMS, CACHED)
        assert passed is False
        assert reason.split("; ")[0] == f"no cache hit for {name}"
        assert f"archives the runner looked up: actions/checkout@{CHECKOUT_SHA}, " in reason

    def test_refs_on_the_same_commit_each_need_their_hit(self):
        same = _trace(release=_hit("pytorch/pytorch", SHA_A))
        assert evaluate_diag_log(same, ITEMS, CACHED)[0] is True
        passed, reason = evaluate_diag_log(_trace(release=_codeload("pytorch/pytorch", SHA_A)), ITEMS, CACHED)
        assert passed is False
        assert reason.startswith(f"no cache hit for pytorch/pytorch@{RELEASE};")

    def test_a_download_that_never_happened_fails(self):
        passed, reason = evaluate_diag_log(_trace(release="", ci_infra=""), ITEMS, CACHED)
        assert passed is False
        assert reason.startswith(f"no archive lookup for pytorch/pytorch@{RELEASE}, pytorch/ci-infra@main;")

    def test_a_pin_must_resolve_to_itself(self):
        passed, reason = evaluate_diag_log(_trace(checkout=_hit("actions/checkout", SHA_A)), ITEMS, CACHED)
        assert passed is False
        assert reason.startswith(f"another commit looked up for actions/checkout@{CHECKOUT_SHA};")

    def test_nested_actions_come_after_the_items(self):
        assert evaluate_diag_log(GOOD + _codeload("pytorch/pytorch", SHA_C), ITEMS, CACHED)[0] is True

    def test_a_hit_of_another_commit_does_not_count(self):
        text = _trace(main=_lookup("pytorch/pytorch", SHA_A) + _hit("pytorch/pytorch", SHA_B).splitlines()[1] + "\n")
        assert evaluate_diag_log(text, ITEMS, CACHED)[1].startswith("no cache hit for pytorch/pytorch@main;")

    def test_copy_failure_fails_even_with_hits(self):
        passed, reason = evaluate_diag_log(GOOD + f"{COPY_FAILURE} 'x' to 'y'. Error: boom\n", ITEMS, CACHED)
        assert passed is False
        assert "fell back to codeload" in reason
        assert "no cache hit" not in reason

    def test_no_cache_lookup_at_all(self):
        passed, reason = evaluate_diag_log("Save archive 'https://codeload.github.com/a/b/c' into x.", ITEMS, CACHED)
        assert passed is False
        assert "no archive lookup for pytorch/pytorch@main, " in reason
        assert "never looked in a cache dir" in reason

    def test_hit_outside_view_dir_does_not_count(self):
        text = _trace(main=_hit("pytorch/pytorch", SHA_A).replace("'/opt/actions-cache-view/", "'/elsewhere/"))
        assert evaluate_diag_log(text, ITEMS, CACHED)[0] is False

    def test_hit_marker(self):
        assert hit_marker("pytorch_pytorch") == "Found action archive '/opt/actions-cache-view/pytorch_pytorch/"

    def test_uncached_item_without_a_download_fails(self):
        passed, reason = evaluate_diag_log(_trace(ci_infra=_lookup("pytorch/ci-infra", SHA_A)), ITEMS, CACHED)
        assert passed is False
        assert reason.startswith("no codeload download for pytorch/ci-infra@main;")

    def test_uncached_item_served_from_the_cache_fails(self):
        passed, reason = evaluate_diag_log(GOOD, ITEMS, (MAIN, INFRA, CHECKOUT))
        assert passed is False
        assert f"unexpected cache hit for pytorch/pytorch@{RELEASE}" in reason
        assert f"no codeload download for pytorch/pytorch@{RELEASE}" in reason

    def test_uncached_release_and_pin_must_come_from_codeload(self):
        text = _trace(release=_codeload("pytorch/pytorch", SHA_B), checkout=_codeload("actions/checkout", CHECKOUT_SHA))
        passed, reason = evaluate_diag_log(text, ITEMS, (MAIN, INFRA))
        assert passed is True
        assert f"downloaded from codeload for pytorch/pytorch@{RELEASE}, pytorch/ci-infra@main, actions/" in reason

    def test_archive_lookups_split_the_trace_and_ignore_repo_case(self):
        text = "noise\n" + _hit("PyTorch/pytorch", SHA_A) + _codeload("pytorch/pytorch", SHA_B)
        found = archive_lookups(text)["pytorch/pytorch"]
        assert [sha for sha, _ in found] == [SHA_A, SHA_B]
        assert ["Found action" in trace for _, trace in found] == [True, False]
        assert archive_lookups("nothing") == {}

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://codeload.github.com/pytorch/test-infra/tar.gz/abc", True),
            ("https://api.github.com/repos/PyTorch/test-infra/tarball/abc", True),
            ("https://codeload.github.com/pytorch/test-infra-extra/tar.gz/abc", False),
            ("https://codeload.github.com/other/test-infra/tar.gz/abc", False),
        ],
    )
    def test_downloaded_from_codeload(self, url, expected):
        assert downloaded_from_codeload(f"Save archive '{url}' into /x.", "pytorch_test-infra") is expected


class TestCanaryItems:
    def test_the_release_branch_is_filled_in(self):
        assert RELEASE_PLACEHOLDER in [ref for _, ref in CANARY_ACTIONS]
        assert REL == ("pytorch/pytorch", RELEASE)
        assert not any("{{" in ref for _, ref in ITEMS)

    @pytest.mark.parametrize(
        ("repos", "cached"),
        [
            ("pytorch/pytorch:main", (MAIN,)),
            ("pytorch/test-infra:main, pytorch/pytorch", (MAIN, INFRA)),
            (["pytorch/pytorch:main", "pytorch/pytorch:release/*"], (MAIN, REL)),
            ("pytorch/pytorch:release/*:3", (REL,)),
            (f"pytorch/pytorch:{RELEASE},pytorch/test-infra:main", (REL, INFRA)),
            ("pytorch/pytorch:release/2.15", ()),
            ("pytorch/test-infra:release/*", ()),
            (f"actions/checkout@{CHECKOUT_SHA}", (CHECKOUT,)),
            (f"actions/checkout@{SHA_A}", ()),
            ("pytorch/vision:main", ()),
            ("pytorch/ci-infra:main", (CI_INFRA,)),
        ],
    )
    def test_cached_items_follow_actions_cache_repos(self, repos, cached):
        assert cached_items(ITEMS, repos) == cached

    @pytest.mark.parametrize("repos", [None, ""])
    def test_unset_repos_mean_the_module_default(self, repos):
        assert cached_items(ITEMS, repos) == cached_items(ITEMS, default_repos())

    def test_the_default_leaves_ci_infra_to_codeload(self):
        assert CI_INFRA not in cached_items(ITEMS, None)

    def test_a_malformed_entry_is_an_error(self):
        with pytest.raises(ValueError, match="bad repo entry"):
            cached_items(ITEMS, "pytorch/pytorch@main")


class TestJobHelpers:
    def test_find_job(self):
        jobs = [_job(name="other"), _job()]
        assert find_job(jobs) is jobs[1]
        assert find_job([_job(name="other")]) is None

    def test_step_status(self):
        assert step_status(_job(step="queued")) == "queued"
        assert step_status({"steps": [{"name": "x", "status": "completed"}]}) is None
        assert step_status({"steps": None}) is None


class TestListRunJobs:
    def test_follows_pagination(self):
        page1 = {"total_count": JOBS_PAGE_SIZE + 1, "jobs": [_job(name=f"j{i}") for i in range(JOBS_PAGE_SIZE)]}
        page2 = {"total_count": JOBS_PAGE_SIZE + 1, "jobs": [_job()]}
        gh = MagicMock(side_effect=[page1, page2])
        jobs = list_run_jobs(REPO, 7, gh=gh)
        assert len(jobs) == JOBS_PAGE_SIZE + 1
        assert gh.call_args_list[0].args[0] == f"/repos/{REPO}/actions/runs/7/jobs?per_page=100&page=1"
        assert gh.call_args_list[1].args[0].endswith("&page=2")

    def test_stops_at_total_count(self):
        page = {"total_count": JOBS_PAGE_SIZE, "jobs": [_job()] * JOBS_PAGE_SIZE}
        gh = MagicMock(return_value=page)
        assert len(list_run_jobs(REPO, 7, gh=gh)) == JOBS_PAGE_SIZE
        gh.assert_called_once()

    def test_api_failure_returns_none(self):
        assert list_run_jobs(REPO, 7, gh=MagicMock(return_value=None)) is None

    def test_failure_on_later_page_returns_none(self):
        page1 = {"total_count": 500, "jobs": [_job()] * JOBS_PAGE_SIZE}
        assert list_run_jobs(REPO, 7, gh=MagicMock(side_effect=[page1, ["not", "a", "dict"]])) is None

    def test_missing_jobs_key(self):
        assert list_run_jobs(REPO, 7, gh=MagicMock(return_value={"total_count": 0})) == []


# ── Observer ────────────────────────────────────────────────────────────


class TestObserver:
    def test_pass_end_to_end(self):
        obs, _, run, fetch_runs, _ = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[_proc(stdout=GOOD)],
        )
        obs.run()
        assert obs.result["status"] == "passed"
        assert "runner runner-abc" in obs.result["reason"]
        assert obs.result["duration_s"] == 0
        cmd = run.call_args.args[0]
        assert cmd[:6] == ["kubectl", "-n", "arc-runners", "exec", "runner-abc", "-c"]
        assert cmd[6:] == ["runner", "--", "sh", "-c", "cat /home/runner/_diag/Worker_*.log"]
        assert run.call_args.kwargs["check"] is False
        assert fetch_runs.call_args.kwargs["canary_repo"] == REPO

    def test_missing_hit_fails(self):
        obs, *_ = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[_proc(stdout=_trace(main=_codeload("pytorch/pytorch", SHA_A)))],
        )
        obs.run()
        assert obs.result["status"] == "failed"
        assert "no cache hit for pytorch/pytorch@main" in obs.result["reason"]

    def test_waits_through_no_run_queued_job_and_missing_job(self):
        clock_runs = [
            [],
            [{"databaseId": 7, "createdAt": "t"}],
            [{"databaseId": 7, "createdAt": "t"}],
            [{"databaseId": 7, "createdAt": "t"}],
            [{"databaseId": 7, "createdAt": "t"}],
        ]
        obs, _, _, fetch_runs, clock = _observer(
            jobs_pages=[
                {"total_count": 1, "jobs": [_job(name="other")]},
                {"total_count": 1, "jobs": [_job(status="queued", step=None, runner=None)]},
                {"total_count": 1, "jobs": [_job(step="in_progress", runner="")]},
                {"total_count": 1, "jobs": [_job()]},
            ],
            run_results=[_proc(stdout=GOOD)],
            timeout_s=600,
        )
        fetch_runs.side_effect = clock_runs
        obs.run()
        assert obs.result["status"] == "passed"
        assert fetch_runs.call_count == 5
        assert clock.now == 60

    def test_newest_run_checked_first(self):
        runs = [{"databaseId": 1, "createdAt": "2026-12-22T12:00:00Z"}, {"databaseId": 2, "createdAt": None}]
        runs.append({"databaseId": 3, "createdAt": "2026-12-22T12:05:00Z"})
        obs, gh, *_ = _observer(
            runs=runs,
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[_proc(stdout=GOOD)],
        )
        obs.run()
        assert "/runs/3/" in gh.call_args_list[0].args[0]

    def test_job_list_failure_keeps_polling_until_timeout(self):
        obs, _, run, *_ = _observer(jobs_pages=[], timeout_s=30)
        obs.run()
        assert obs.result["status"] == "failed"
        assert "timed out after 30s" in obs.result["reason"]
        assert "could not list the jobs of run 7" in obs.result["reason"]
        run.assert_not_called()

    def test_job_not_found_times_out(self):
        obs, *_ = _observer(jobs_pages=[{"total_count": 1, "jobs": [_job(name="other")]}] * 10, timeout_s=30)
        obs.run()
        assert obs.result["status"] == "failed"
        assert f"job {JOB_NAME} not in the run yet" in obs.result["reason"]

    def test_job_completed_before_step_seen(self):
        obs, _, run, *_ = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job(status="completed", step="completed", conclusion="failure")]}]
        )
        obs.run()
        assert obs.result["status"] == "failed"
        assert "finished (failure) before step" in obs.result["reason"]
        run.assert_not_called()

    def test_kubectl_retries_then_succeeds(self):
        obs, _, run, _, clock = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[
                _proc(returncode=1, stderr="error: unable to upgrade connection"),
                subprocess.TimeoutExpired(cmd="kubectl", timeout=60),
                _proc(stdout=GOOD),
            ],
        )
        obs.run()
        assert obs.result["status"] == "passed"
        assert run.call_count == 3
        assert clock.now == 20

    def test_kubectl_failure_exhausts_attempts(self):
        obs, _, run, *_ = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[_proc(returncode=1, stderr="pods not found")] * (KUBECTL_ATTEMPTS - 1) + [_proc(stdout="")],
        )
        obs.run()
        assert obs.result["status"] == "failed"
        assert "could not read the _diag log of pod runner-abc" in obs.result["reason"]
        assert "kubectl exec exited 0" in obs.result["reason"]
        assert run.call_count == KUBECTL_ATTEMPTS

    def test_unexpected_exception_becomes_failed_result(self, caplog):
        obs, _, _, fetch_runs, _ = _observer()
        fetch_runs.side_effect = RuntimeError("gh exploded")
        obs.run()
        assert obs.result["status"] == "failed"
        assert obs.result["reason"] == "observer error: RuntimeError: gh exploded"
        assert "Traceback" in caplog.text

    def test_the_base_class_has_no_verdict_of_its_own(self):
        base = JobPodsObserver("b", PR_AT, REPO, job_names=("j",), step_name="s")
        with pytest.raises(NotImplementedError):
            base.capture("runner")
        with pytest.raises(NotImplementedError):
            base.judge({})

    def test_thread_is_daemon(self):
        obs, *_ = _observer()
        assert obs.daemon is True


# ── Wiring ──────────────────────────────────────────────────────────────


class TestStartObserver:
    @pytest.mark.parametrize("modules", [set(), {"arc-runners"}, {"actions-cache"}])
    def test_not_started_without_both_modules(self, modules, monkeypatch):
        started = MagicMock()
        monkeypatch.setattr(ActionsCacheObserver, "start", started)
        assert start_observer(modules, "b", PR_AT, REPO, RELEASE) is None
        started.assert_not_called()

    def test_started_with_both_modules(self, monkeypatch):
        started = MagicMock()
        monkeypatch.setattr(ActionsCacheObserver, "start", started)
        obs = start_observer({"arc-runners", "actions-cache", "eks"}, "b", PR_AT, REPO, RELEASE)
        assert (obs._items, obs._cached) == (ITEMS, cached_items(ITEMS, None))
        started.assert_called_once()

    def test_expects_only_the_configured_repos(self, monkeypatch):
        monkeypatch.setattr(ActionsCacheObserver, "start", MagicMock())
        repos = "pytorch/pytorch:release/*"
        obs = start_observer({"arc-runners", "actions-cache"}, "b", PR_AT, REPO, RELEASE, repos)
        assert (obs._items, obs._cached) == (ITEMS, (REL,))

    def test_not_started_when_no_job_repo_is_cached(self, monkeypatch):
        started = MagicMock()
        monkeypatch.setattr(ActionsCacheObserver, "start", started)
        modules = {"arc-runners", "actions-cache"}
        assert start_observer(modules, "b", PR_AT, REPO, RELEASE, "pytorch/vision:main") is None
        started.assert_not_called()


class TestCollectResult:
    def test_returns_finished_result(self):
        obs, *_ = _observer(
            jobs_pages=[{"total_count": 1, "jobs": [_job()]}],
            run_results=[_proc(stdout=GOOD)],
        )
        obs.start()
        assert collect_result(obs, timeout=10)["status"] == "passed"

    def test_still_running_is_failed(self):
        obs = MagicMock()
        obs.is_alive.return_value = True
        result = collect_result(obs, timeout=5)
        obs.join.assert_called_once_with(5)
        assert result["status"] == "failed"
        assert "still running" in result["reason"]

    def test_no_result_is_failed(self):
        obs = MagicMock()
        obs.is_alive.return_value = False
        obs.result = None
        assert collect_result(obs, timeout=1)["status"] == "failed"
