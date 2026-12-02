"""Unit tests for harness.check_args: the shape and deny-list of a request's harness_args."""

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


def test_accepts_an_empty_list():
    assert harness.check_args([]) == ()


@pytest.mark.parametrize("flag", sorted(harness.DENIED_FLAGS))
def test_refuses_each_denied_flag(flag):
    for args in ([flag, "x"], [f"{flag}=x"]):
        with pytest.raises(ValueError, match=flag):
            harness.check_args(args)


@pytest.mark.parametrize("args", [["--permission-mode", "bypassPermissions"], ["--permission-mode=bypassPermissions"]])
def test_refuses_bypass_permissions(args):
    with pytest.raises(ValueError, match="bypassPermissions"):
        harness.check_args(args)


def test_permission_mode_without_a_value_is_not_refused():
    assert harness.check_args(["--permission-mode"]) == ("--permission-mode",)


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
