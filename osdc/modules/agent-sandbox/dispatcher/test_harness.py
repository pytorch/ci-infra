"""Unit tests for harness: the shape of a request's harness_args, and each harness's deny-list."""

import harness
import pytest


def test_accepts_the_review_args():
    args = [
        "--effort",
        "high",
        "--allowedTools",
        "Skill,Read(/workspace/repo/**)",
        "--max-turns",
        "60",
        "--permission-mode",
        "acceptEdits",
        "--permission-mode=plan",
    ]
    assert harness.check_args(args) == tuple(args)
    harness.check_denied("claude-code", tuple(args))


def test_names_where_the_args_came_from():
    with pytest.raises(ValueError, match=r"^x\.sandbox\.harness_args must be a list"):
        harness.check_args("--effort high", "x.sandbox.harness_args")


def test_accepts_an_empty_list():
    assert harness.check_args([]) == ()


@pytest.mark.parametrize("flag", sorted(harness.DENIED_FLAGS["claude-code"]))
def test_refuses_each_denied_flag(flag):
    for args in ((flag, "x"), (f"{flag}=x",)):
        with pytest.raises(ValueError, match=flag):
            harness.check_denied("claude-code", args)


@pytest.mark.parametrize("mode", ["bypassPermissions", "auto"])
def test_refuses_the_modes_that_approve_on_their_own(mode):
    for args in (("--permission-mode", mode), (f"--permission-mode={mode}",)):
        with pytest.raises(ValueError, match=mode):
            harness.check_denied("claude-code", args)


def test_permission_mode_without_a_value_is_not_refused():
    harness.check_denied("claude-code", ("--permission-mode",))


def test_the_deny_list_belongs_to_the_harness():
    """Another harness has its own flags: Claude Code's list does not apply to it."""
    harness.check_denied("some-other-harness", ("--model", "x"))


@pytest.mark.parametrize(
    "value",
    [
        "--effort high",
        [1],
        ["--effort", None],
        ["x"] * (harness.MAX_ARGS + 1),
        ["a" * (harness.MAX_ARGS_BYTES - 1), "bb"],
    ],
    ids=["not-a-list", "int", "none", "too-many", "too-long"],
)
def test_refuses_bad_shapes(value):
    with pytest.raises(ValueError, match="harness_args"):
        harness.check_args(value)


def test_accepts_the_caps_exactly():
    args = ["a" * (harness.MAX_ARGS_BYTES // harness.MAX_ARGS)] * harness.MAX_ARGS
    assert sum(len(a) for a in args) == harness.MAX_ARGS_BYTES
    assert len(harness.check_args(args)) == harness.MAX_ARGS


def test_refuses_text_with_no_utf8_form():
    with pytest.raises(ValueError, match="Unicode"):
        harness.check_args(["\ud800"])


def test_refuses_a_nul_byte():
    with pytest.raises(ValueError, match="NUL"):
        harness.check_args(["a\x00b"])
