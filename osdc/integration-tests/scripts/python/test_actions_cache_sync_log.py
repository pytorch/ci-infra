"""Unit tests for actions_cache_sync_log.py."""

import pytest
from actions_cache_sync_log import (
    SyncOutcome,
    configured_entries,
    evaluate_single_download,
    evaluate_unreachable,
    parse_sync_log,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
MAIN = "pytorch/pytorch:main"
GLOB = "pytorch/pytorch:release/*"
R15 = "pytorch/pytorch:release/2.15"
R16 = "pytorch/pytorch:release/2.16"
R17 = "pytorch/pytorch:release/2.17"
PIN = f"a/b@{SHA_C}"


def line(outcome, entry=MAIN, sha=SHA_A):
    return f"actions-cache-sync: INFO repo={entry} sha={sha} outcome={outcome} seconds=1.5\n"


def single_download(repos, *logs):
    return evaluate_single_download({str(i): text for i, text in enumerate(logs)}, configured_entries(repos))


def test_parse_sync_log_ignores_other_lines():
    text = "actions-cache-sync: WARNING fetcher attempt 1 failed\n" + line("error: HTTP 500") + line("warm", GLOB, "-")
    assert parse_sync_log(text) == [SyncOutcome(MAIN, SHA_A, "error: HTTP 500"), SyncOutcome(GLOB, "-", "warm")]


@pytest.mark.parametrize(
    ("entry", "sha", "archive"),
    [
        (R16, SHA_A, f"pytorch_pytorch/{SHA_A}.tar.gz"),
        (PIN, SHA_C, f"a_b/{SHA_C}.tar.gz"),
        (GLOB, "-", None),
    ],
)
def test_archive_is_the_link_of_a_known_commit(entry, sha, archive):
    assert SyncOutcome(entry, sha, "warm").archive == archive


def test_configured_entries_reads_a_bare_repo_as_its_main():
    assert [e.id for e in configured_entries(f"pytorch/pytorch, {GLOB}:2,{PIN}")] == [MAIN, f"{GLOB}:2", PIN]


class TestUnreachable:
    def test_pass(self):
        text = "".join(line("error: fetcher unreachable", entry, "-") for entry in (MAIN, GLOB, PIN))
        assert evaluate_unreachable(text, configured_entries(f"{MAIN},{GLOB},{PIN}"))[0] is True

    @pytest.mark.parametrize(
        ("text", "problem"),
        [(line("warm"), f"{MAIN}: warm"), ("", f"{MAIN}: no outcome logged")],
    )
    def test_any_other_outcome_fails(self, text, problem):
        passed, reason = evaluate_unreachable(text, configured_entries(MAIN))
        assert passed is False
        assert problem in reason

    def test_every_entry_must_be_logged(self):
        text = line("error: fetcher unreachable", sha="-")
        passed, reason = evaluate_unreachable(text, configured_entries(f"{MAIN},{GLOB}"))
        assert passed is False
        assert f"{GLOB}: no outcome logged" in reason
        assert MAIN not in reason


class TestSingleDownload:
    def test_one_download_shared(self):
        passed, reason = single_download(MAIN, line("warm"), line("downloaded"))
        assert (passed, reason) == (True, "2 syncs shared one download per archive (1 archive(s))")

    def test_merge_between_syncs_is_one_download_per_sha(self):
        logs = (line("downloaded"), line("downloaded", sha=SHA_B), line("warm", sha=SHA_B))
        assert single_download(MAIN, *logs)[0] is True

    @pytest.mark.parametrize(
        ("logs", "problem"),
        [
            ((line("downloaded"), line("downloaded")), f"2 syncs downloaded pytorch/pytorch@{SHA_A}"),
            ((line("warm"), line("warm")), "the cache was not cold"),
            ((line("downloaded"),), f"no sync found {MAIN} in the shared cache"),
            ((line("downloaded"), line("not ready")), f"1: {MAIN} not ready"),
            ((line("downloaded"), ""), f"1: {MAIN} no outcome logged"),
            ((line("downloaded"), line("warm") + line("warm", PIN)), f"1: logged {PIN}, which no entry selects"),
        ],
    )
    def test_failures(self, logs, problem):
        passed, reason = single_download(MAIN, *logs)
        assert passed is False
        assert problem in reason

    def test_every_entry_is_judged(self):
        logs = (line("downloaded") + line("downloaded", PIN, SHA_C), line("warm") + line("downloaded", PIN, SHA_C))
        passed, reason = single_download(f"{MAIN},{PIN}", *logs)
        assert passed is False
        assert "pytorch/pytorch" not in reason
        assert f"2 syncs downloaded a/b@{SHA_C}" in reason

    @pytest.mark.parametrize("second", ["downloaded", "warm"])
    def test_two_branches_on_one_commit_share_its_archive(self, second):
        logs = (line("downloaded") + line(second, R16), line("warm") + line("warm", R16))
        passed, reason = single_download(f"{MAIN},{GLOB}", *logs)
        assert (passed, reason) == (True, "2 syncs shared one download per archive (1 archive(s))")

    def test_reuse_within_one_sync_is_not_a_shared_cache(self):
        passed, reason = single_download(f"{MAIN},{GLOB}", line("downloaded") + line("warm", R16))
        assert passed is False
        assert f"no sync found {GLOB} in the shared cache" in reason


class TestReleaseGlob:
    def test_rollover_between_syncs(self):
        logs = (line("downloaded", R16), line("warm", R16), line("downloaded", R17, SHA_B))
        assert single_download(GLOB, *logs)[0] is True

    def test_fewer_branches_than_the_limit_are_enough(self):
        assert single_download(f"{GLOB}:3", line("downloaded", R16), line("warm", R16))[0] is True

    def test_every_selected_branch_is_judged(self):
        logs = (
            line("downloaded", R16) + line("downloaded", R15, SHA_B),
            line("warm", R16) + line("not ready", R15, SHA_B),
        )
        assert single_download(f"{GLOB}:2", *logs) == (False, f"1: {R15} not ready")

    def test_more_branches_than_the_limit_fail(self):
        logs = [line(o, R16) + line(o, R15, SHA_B) for o in ("downloaded", "warm")]
        passed, reason = single_download(GLOB, *logs)
        assert passed is False
        assert f"0: logged {R15}, which no entry selects" in reason

    @pytest.mark.parametrize(
        ("text", "problem"),
        [(line("not ready", GLOB, "-"), f"{GLOB} not ready"), ("", f"{GLOB} no outcome logged")],
    )
    def test_no_branch_fails(self, text, problem):
        passed, reason = single_download(f"{MAIN},{GLOB}", line("downloaded") + text, line("warm") + text)
        assert passed is False
        assert f"0: {problem}; 1: {problem}" in reason

    def test_an_older_branch_listed_by_itself_is_not_an_extra(self):
        logs = [line(o, R15, SHA_B) + line(o, R16) for o in ("downloaded", "warm")]
        assert single_download(f"{R15},{GLOB}", *logs)[0] is True

    def test_a_listed_branch_does_not_hide_an_unresolved_glob(self):
        logs = [line(o, R15) + line("not ready", GLOB, "-") for o in ("downloaded", "warm")]
        passed, reason = single_download(f"{R15},{GLOB}", *logs)
        assert (passed, reason) == (False, f"0: {GLOB} not ready; 1: {GLOB} not ready")

    def test_another_repos_release_does_not_count(self):
        passed, reason = single_download(GLOB, line("downloaded", "a/b:release/2.16"))
        assert passed is False
        assert f"0: {GLOB} no outcome logged" in reason
