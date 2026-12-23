"""Unit tests for actions_cache_sync_log.py."""

import pytest
from actions_cache_sync_log import (
    SyncOutcome,
    configured_repos,
    evaluate_single_download,
    evaluate_unreachable,
    parse_sync_log,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
REPO = "pytorch/pytorch"


def line(outcome, repo=REPO, sha=SHA_A):
    return f"actions-cache-sync: INFO repo={repo} sha={sha} outcome={outcome} seconds=1.5\n"


def test_parse_sync_log_ignores_other_lines():
    text = "actions-cache-sync: WARNING fetcher attempt 1 failed\n" + line("error: HTTP 500") + line("warm", "a/b", "-")
    assert parse_sync_log(text) == [SyncOutcome(REPO, SHA_A, "error: HTTP 500"), SyncOutcome("a/b", "-", "warm")]


def test_configured_repos_drops_branches_and_duplicates():
    assert configured_repos("pytorch/pytorch:main, pytorch/test-infra,pytorch/pytorch") == (
        "pytorch/pytorch",
        "pytorch/test-infra",
    )


class TestUnreachable:
    def test_pass(self):
        text = line("error: fetcher unreachable", sha="-")
        assert evaluate_unreachable(text, (REPO,))[0] is True

    @pytest.mark.parametrize(
        ("text", "problem"),
        [(line("warm"), f"{REPO}: warm"), ("", f"{REPO}: no outcome logged")],
    )
    def test_any_other_outcome_fails(self, text, problem):
        passed, reason = evaluate_unreachable(text, (REPO,))
        assert passed is False
        assert problem in reason


class TestSingleDownload:
    def test_one_download_shared(self):
        passed, reason = evaluate_single_download({"0": line("warm"), "1": line("downloaded")}, (REPO,))
        assert (passed, reason) == (True, "2 syncs shared one download per archive (1 archive(s))")

    def test_merge_between_syncs_is_one_download_per_sha(self):
        logs = {
            "0": line("downloaded"),
            "1": line("downloaded", sha=SHA_B),
            "2": line("warm", sha=SHA_B),
        }
        assert evaluate_single_download(logs, (REPO,))[0] is True

    @pytest.mark.parametrize(
        ("logs", "problem"),
        [
            ({"0": line("downloaded"), "1": line("downloaded")}, "2 syncs downloaded"),
            ({"0": line("warm"), "1": line("warm")}, "the cache was not cold"),
            ({"0": line("downloaded")}, "no sync found pytorch/pytorch in the shared cache"),
            ({"0": line("downloaded"), "1": line("not ready")}, "1: pytorch/pytorch not ready"),
            ({"0": line("downloaded"), "1": ""}, "1: pytorch/pytorch no outcome logged"),
        ],
    )
    def test_failures(self, logs, problem):
        passed, reason = evaluate_single_download(logs, (REPO,))
        assert passed is False
        assert problem in reason

    def test_every_repo_is_judged(self):
        logs = {
            "0": line("downloaded") + line("downloaded", "a/b"),
            "1": line("warm") + line("downloaded", "a/b"),
        }
        passed, reason = evaluate_single_download(logs, (REPO, "a/b"))
        assert passed is False
        assert REPO not in reason
        assert "2 syncs downloaded a/b" in reason
