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


# --- pi ---


@pytest.mark.parametrize("flag", sorted(harness.DENIED_FLAGS["pi"]))
def test_refuses_each_pi_flag(flag):
    for args in ((flag, "x"), (f"{flag}=x",)):
        with pytest.raises(ValueError, match=flag):
            harness.check_denied("pi", args)


def test_the_pi_list_is_the_one_documented():
    """The flags pi 1.8.0's --help lists that would undo the sandbox (docs/harness-denied-flags.md)."""
    assert harness.DENIED_FLAGS["pi"] == {
        "--provider",
        "--model",
        "--models",
        "--api-key",
        "--mode",
        "--print",
        "-p",
        "--continue",
        "-c",
        "--resume",
        "-r",
        "--session",
        "--session-id",
        "--fork",
        "--session-dir",
        "--agent-dir",
        "--approve",
        "-a",
        "--prompt-template",
        "--theme",
        "--export",
        "--list-models",
        "--system-prompt",
    }


def test_pi_takes_append_system_prompt_as_text():
    """The pi harness writes the value to a file of its own, so pi never reads a path a
    caller chose: the dispatcher lets it through."""
    harness.check_denied("pi", ("--append-system-prompt", "/etc/passwd"))
    harness.check_denied("pi", ("--append-system-prompt=Follow the policy",))


def test_pi_accepts_its_own_flags():
    args = (
        "--thinking",
        "low",
        "--tools",
        "read,grep",
        "--exclude-tools",
        "bash",
        "--result-schema",
        '{"type":"object"}',
    )
    harness.check_denied("pi", args)


@pytest.mark.parametrize("flag", ["-e", "--extension", "--skill"])
def test_pi_trusted_paths(flag):
    good = "/home/sandbox/.agents/skills/triaging-issues"
    harness.check_denied("pi", (flag, good))
    harness.check_denied("pi", (f"{flag}={good}",))
    for bad in (
        "/workspace/repo/x",
        "builtin:anything",
        "rel/path",
        "/home/sandbox/../etc",
        "/home/sandbox",
        "/home/sandboxer/x",
    ):
        for args in ((flag, bad), (f"{flag}={bad}",)):
            with pytest.raises(ValueError, match=f"{flag} takes only a path under /home/sandbox"):
                harness.check_denied("pi", args)


def test_a_trusted_path_flag_with_no_value():
    with pytest.raises(ValueError, match="--skill takes only a path under /home/sandbox"):
        harness.check_denied("pi", ("--skill",))


@pytest.mark.parametrize("arg", ["@/etc/passwd", "@repo/AGENTS.md", "@"])
def test_pi_refuses_attachments(arg):
    with pytest.raises(ValueError, match="attach"):
        harness.check_denied("pi", ("--thinking", "low", arg))


def test_an_at_sign_past_the_start_is_fine():
    harness.check_denied("pi", ("--result-schema", '{"description": "@b"}', "a@b"))


def test_the_attachment_rule_is_pis():
    harness.check_denied("claude-code", ("@notes.md",))


def test_pi_refuses_a_bare_double_dash():
    """pi reads everything after `--` as the prompt, the harness's own flags included."""
    with pytest.raises(ValueError, match="'--'"):
        harness.check_denied("pi", ("--thinking", "low", "--"))


def test_the_double_dash_rule_is_pis():
    harness.check_denied("claude-code", ("--",))


# --- claude-code: system-prompt files ---


@pytest.mark.parametrize("flag", ["--system-prompt-file", "--append-system-prompt-file"])
def test_claude_code_prompt_files_only_from_trusted_paths(flag):
    good = "/home/sandbox/trusted/prompt.md"
    harness.check_denied("claude-code", (flag, good))
    harness.check_denied("claude-code", (f"{flag}={good}",))
    for bad in ("/workspace/repo/AGENTS.md", "/workspace/inputs/x", "rel", "/home/sandbox/../x"):
        for args in ((flag, bad), (f"{flag}={bad}",)):
            with pytest.raises(ValueError, match=f"{flag} takes only a path under /home/sandbox"):
                harness.check_denied("claude-code", args)


@pytest.mark.parametrize(
    ("harness_name", "flag"),
    [
        ("claude-code", "--system-prompt-file"),
        ("claude-code", "--append-system-prompt-file"),
        ("pi", "-e"),
        ("pi", "--extension"),
        ("pi", "--skill"),
        ("pi", "--result-schema"),
    ],
)
def test_a_file_loading_flag_may_not_reach_into_the_trusted_checkout(harness_name, flag):
    inside = (
        "/home/sandbox/trusted",
        "/home/sandbox/trusted/prompt.md",
        "/home/sandbox/trusted/a/b.md",
        "/home/sandbox/x/../trusted/a.json",
    )
    for path in inside:
        for args in ((flag, path), (f"{flag}={path}",)):
            with pytest.raises(ValueError, match=r"may not load from the trusted checkout|takes only a path"):
                harness.check_denied(harness_name, args, True)
    # Beside the checkout, or with none, only the TRUSTED_ROOT rule applies.
    harness.check_denied(harness_name, (flag, "/home/sandbox/trusted-skills/x.md"), True)
    harness.check_denied(harness_name, (flag, "/home/sandbox/trusted/prompt.md"))


def test_the_checkout_rule_is_what_refuses_a_canonical_path_inside_it():
    with pytest.raises(ValueError, match="may not load from the trusted checkout"):
        harness.check_denied("pi", ("--skill", "/home/sandbox/trusted/s"), True)
    with pytest.raises(ValueError, match="may not load from the trusted checkout"):
        harness.check_denied("pi", ("--result-schema", "/home/sandbox/x/../trusted/a.json"), True)


def test_an_inline_result_schema_is_not_a_path():
    harness.check_denied("pi", ("--result-schema", '{"type": "object"}'), True)


def test_claude_code_inline_addendum_is_unchanged():
    harness.check_denied("claude-code", ("--append-system-prompt", "/workspace/repo/AGENTS.md"))


# --- A caller cannot override the manifest -----------------------------------------------


@pytest.mark.parametrize(
    ("manifest_args", "caller_args", "flag"),
    [
        (("--tools", ""), ("--tools", "bash"), "--tools"),
        (("--tools", "read"), ("-t", "read,bash"), "--tools"),  # one flag, two spellings
        (("-t", "read"), ("--tools=read,bash",), "--tools"),
        (("--append-system-prompt", "manifest"), ("--append-system-prompt=caller",), "--append-system-prompt"),
        (("--result-schema", "{}"), ("--result-schema", '{"type":"object"}'), "--result-schema"),
        (("--thinking", "low"), ("--thinking", "high"), "--thinking"),
    ],
)
def test_pi_refuses_a_caller_value_for_a_flag_the_manifest_set(manifest_args, caller_args, flag):
    with pytest.raises(ValueError, match=rf"{flag}.*manifest sets"):
        harness.check_overrides("pi", manifest_args, caller_args)


@pytest.mark.parametrize(
    ("manifest_args", "caller_args"),
    [
        (("--exclude-tools", "bash"), ("--exclude-tools", "grep")),  # denies add up: only narrows
        (("--tools", ""), ("--exclude-tools", "read")),
        ((), ("--tools", "read")),  # the manifest set nothing
        (("--thinking", "low"), ("--tools", "read")),
    ],
)
def test_pi_lets_a_caller_narrow_or_set_what_the_manifest_left_open(manifest_args, caller_args):
    harness.check_overrides("pi", manifest_args, caller_args)


def test_claude_code_refuses_a_caller_value_for_a_flag_the_manifest_set():
    with pytest.raises(ValueError, match=r"--max-turns.*manifest sets"):
        harness.check_overrides("claude-code", ("--max-turns", "5"), ("--max-turns", "50"))
    # Denies add up, as for pi.
    harness.check_overrides("claude-code", ("--disallowedTools", "Bash"), ("--disallowedTools", "Write"))


def test_claude_refuses_strict_mcp_config():
    """The harness sets it with its own --mcp-config when the manifest grants MCP services."""
    for args in (("--strict-mcp-config",), ("--mcp-config", "x.json")):
        with pytest.raises(ValueError, match="mcp-config"):
            harness.check_denied("claude-code", args)
