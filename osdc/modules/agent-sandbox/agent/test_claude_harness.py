"""Unit tests for claude_harness: running Claude Code in the task pod, against a fake `claude`."""

import json
import os
import sys
import time

import claude_harness
import harness_common
import pytest

REVIEW_ARGS = ["--effort", "high", "--allowedTools", "Skill,Read(/workspace/repo/**)"]


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    run, outputs = tmp_path / "run", tmp_path / "outputs"
    run.mkdir()
    outputs.mkdir()
    monkeypatch.setattr(claude_harness, "RUN_DIR", str(run))
    monkeypatch.setattr(claude_harness, "OUTPUTS_DIR", str(outputs))
    return run, outputs


def fake_claude(tmp_path, monkeypatch, body: str):
    """A `claude` that records how it was started, then runs `body` (Python)."""
    path = tmp_path / "claude"
    record = tmp_path / "started.json"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"json.dump({{'argv': sys.argv, 'cwd': os.getcwd(), 'env': dict(os.environ)}}, open({str(record)!r}, 'w'))\n"
        "def emit(**m):\n"
        "    print(json.dumps(m), flush=True)\n" + body
    )
    path.chmod(0o755)
    monkeypatch.setattr(claude_harness, "CLAUDE_BIN", str(path))
    return record


def test_command_is_exact():
    assert claude_harness.build_command("/pr-review 1", ["--effort", "high"]) == [
        claude_harness.CLAUDE_BIN,
        "-p",
        "--setting-sources",
        "user",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "manual",
        "--effort",
        "high",
        "--",
        "/pr-review 1",
    ]


def test_a_task_that_looks_like_a_flag_stays_the_prompt():
    """Options end before the task, so a task cannot turn on a flag the dispatcher refuses."""
    assert claude_harness.build_command("--dangerously-skip-permissions", [])[-2:] == [
        "--",
        "--dangerously-skip-permissions",
    ]


def test_env_routes_bedrock_through_the_proxy(monkeypatch):
    monkeypatch.setattr(claude_harness, "SIGV4_PROXY", "proxy:8080")
    monkeypatch.setattr(claude_harness, "REGION", "us-east-1")
    env = claude_harness.harness_env({"PATH": "/bin"}, "m")
    assert env["PATH"] == "/bin"
    for key, value in {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "ANTHROPIC_BEDROCK_BASE_URL": "http://proxy:8080",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "AWS_REGION": "us-east-1",
        "ANTHROPIC_MODEL": "m",
        "CLAUDE_CODE_SUBAGENT_MODEL": "m",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }.items():
        assert env[key] == value


def test_success_writes_outputs(tmp_path, monkeypatch, dirs):
    run, outputs = dirs
    record = fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='system', subtype='init')\n"
        "emit(type='assistant', message={'content': []})\n"
        "emit(type='result', subtype='success', is_error=False, result='LGTM', num_turns=3,"
        " duration_ms=1200, total_cost_usd=0.5, structured_output={'verdict': 'ok'})\n",
    )
    result = claude_harness.run("/pr-review 1", REVIEW_ARGS, "m", time_limit_s=60)
    assert result["report"] == "LGTM"
    assert result["structured_output"] == {"verdict": "ok"}
    assert result["errors"] == {}
    assert result["harness"] == {
        "exit_code": 0,
        "subtype": "success",
        "num_turns": 3,
        "duration_ms": 1200,
        "total_cost_usd": 0.5,
    }
    messages = json.loads((outputs / "execution.json").read_text())
    assert [m["type"] for m in messages] == ["system", "assistant", "result"]
    assert json.loads((outputs / "structured_output.json").read_text()) == {"verdict": "ok"}
    started = json.loads(record.read_text())
    assert started["cwd"] == str(run)
    assert started["argv"][1:] == claude_harness.build_command("/pr-review 1", REVIEW_ARGS)[1:]


def test_no_structured_output_no_file(tmp_path, monkeypatch, dirs):
    _, outputs = dirs
    fake_claude(tmp_path, monkeypatch, "emit(type='result', subtype='success', is_error=False, result='ok')\n")
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert "structured_output" not in result
    assert not (outputs / "structured_output.json").exists()


def test_exit_without_result_reports_stderr(tmp_path, monkeypatch, dirs):
    _, outputs = dirs
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='system', subtype='init')\nprint('boom', file=sys.stderr)\nsys.exit(1)\n",
    )
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert "exit 1" in result["errors"]["harness"]
    assert "boom" in result["errors"]["harness"]
    assert len(json.loads((outputs / "execution.json").read_text())) == 1


def test_an_error_result_is_reported(tmp_path, monkeypatch, dirs):
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='result', subtype='error_max_turns', is_error=True, result='')\nsys.exit(1)\n",
    )
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert "error_max_turns" in result["errors"]["harness"]


def test_deadline_stops_the_run(tmp_path, monkeypatch, dirs):
    _, outputs = dirs
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='system', subtype='init')\n"
        'sys.stdout.write(\'{"type": "assis\')\nsys.stdout.flush()\n'
        "time.sleep(60)\n",
    )
    start = time.monotonic()
    result = claude_harness.run("t", [], "m", time_limit_s=1)
    assert time.monotonic() - start < 15
    assert "deadline" in result["errors"]["harness"]
    assert [m["type"] for m in json.loads((outputs / "execution.json").read_text())] == ["system"]


def test_long_report_is_cut(tmp_path, monkeypatch, dirs):
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='result', subtype='success', is_error=False, result='x' * (300 * 1024))\n",
    )
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert len(result["report"].encode()) <= harness_common.MAX_REPORT_BYTES
    assert result["report"].endswith(harness_common.TRUNCATED)
    assert result["report_truncated"] is True


def test_the_report_cap_counts_the_json_the_result_prints(tmp_path, monkeypatch, dirs):
    # ensure_ascii writes each emoji as a 12-byte escape, so raw bytes understate it.
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='result', subtype='success', is_error=False, result='\\U0001F600' * (100 * 1024))\n",
    )
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert len(json.dumps(result["report"])) <= harness_common.MAX_REPORT_BYTES
    assert result["report_truncated"] is True


def test_a_structured_output_too_large_for_the_result_stays_in_its_file(tmp_path, monkeypatch, dirs):
    _, outputs = dirs
    fake_claude(
        tmp_path,
        monkeypatch,
        "emit(type='result', subtype='success', is_error=False, result='ok', structured_output={'x': 'y' * (300 * 1024)})\n",
    )
    result = claude_harness.run("t", [], "m", time_limit_s=60)
    assert "structured_output" not in result
    assert "structured_output.json" in result["structured_output_omitted"]
    assert len(json.loads((outputs / "structured_output.json").read_text())["x"]) == 300 * 1024


def test_task_file_goes_on_stdin(tmp_path, monkeypatch, dirs):
    prompt = tmp_path / "prompt.md"
    text = "Triage PR 1\n" + "x" * (200 * 1024)
    prompt.write_text(text)
    seen = tmp_path / "stdin.txt"
    record = fake_claude(
        tmp_path,
        monkeypatch,
        f"open({str(seen)!r}, 'w').write(sys.stdin.read())\n"
        "emit(type='result', subtype='success', is_error=False, result='ok')\n",
    )
    result = claude_harness.run("ignored", ["--effort", "high"], "m", time_limit_s=60, task_path=str(prompt))
    assert result["errors"] == {}
    assert seen.read_text() == text
    argv = json.loads(record.read_text())["argv"]
    assert argv[1:] == claude_harness.build_command(None, ["--effort", "high"])[1:]
    assert argv[-2:] == ["--effort", "high"]


def test_without_a_task_file_the_command_is_unchanged():
    assert claude_harness.build_command("t", [])[-2:] == ["--", "t"]


def test_a_claude_that_exits_before_reading_its_task_file(tmp_path, monkeypatch, dirs):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("x" * (1024 * 1024))
    fake_claude(tmp_path, monkeypatch, "print('no', file=sys.stderr)\nsys.exit(2)\n")
    result = claude_harness.run("ignored", [], "m", time_limit_s=60, task_path=str(prompt))
    assert "exit 2" in result["errors"]["harness"]


# --- MCP ----------------------------------------------------------------------------------

GATEWAY = "http://mcp-gateway.ai-sandbox.svc.cluster.local:8080"


def test_mcp_url():
    assert harness_common.mcp_url("github") == f"{GATEWAY}/github/mcp"


def test_mcp_config_flags_go_before_the_callers_args():
    cmd = claude_harness.build_command("t", ["--effort", "high"], mcp_config="/tmp/claude-mcp-x/mcp.json")
    i = cmd.index("--mcp-config")
    assert cmd[i + 1 : i + 3] == ["/tmp/claude-mcp-x/mcp.json", "--strict-mcp-config"]
    assert i < cmd.index("--effort")


def _copying_claude(tmp_path, monkeypatch):
    copy = tmp_path / "copied-mcp.json"
    record = fake_claude(
        tmp_path,
        monkeypatch,
        "if '--mcp-config' in sys.argv:\n"
        f"    open({str(copy)!r}, 'w').write(open(sys.argv[sys.argv.index('--mcp-config') + 1]).read())\n"
        "emit(type='result', subtype='success', result='ok')\n",
    )
    return record, copy


def test_mcp_resource_tools_are_disallowed_only_with_a_grant():
    with_grant = claude_harness.build_command("t", [], mcp_config="/tmp/claude-mcp-x/mcp.json")
    i = with_grant.index("--disallowedTools")
    assert with_grant[i + 1].split(",") == list(claude_harness.MCP_RESOURCE_TOOLS)
    assert "--disallowedTools" not in claude_harness.build_command("t", [])


def test_mcp_config_only_with_a_grant(tmp_path, monkeypatch, dirs):
    run_dir, _ = dirs
    record, copy = _copying_claude(tmp_path, monkeypatch)
    result = claude_harness.run("t", [], "m", time_limit_s=60, mcp_services=("github",), mcp_token="v1.g.s")
    assert result["errors"] == {}
    argv = json.loads(record.read_text())["argv"]
    assert "--strict-mcp-config" in argv
    path = argv[argv.index("--mcp-config") + 1]
    assert json.loads(copy.read_text()) == {
        "mcpServers": {
            "github": {"type": "http", "url": f"{GATEWAY}/github/mcp", "headers": {"Authorization": "Bearer v1.g.s"}}
        }
    }
    assert not path.startswith(("/workspace", str(run_dir)))
    assert not os.path.exists(path), "the config goes with the run"

    copy.unlink()
    claude_harness.run("t", [], "m", time_limit_s=60)
    argv = json.loads(record.read_text())["argv"]
    assert "--mcp-config" not in argv
    assert "--strict-mcp-config" not in argv
    assert not copy.exists()


def test_a_planted_checkout_config_adds_no_server(tmp_path, monkeypatch, dirs):
    """REQ-013: a .mcp.json in the run's directory is not what Claude is given; the
    harness's own config, with --strict-mcp-config, is the only one it reads."""
    run_dir, _ = dirs
    (run_dir / ".mcp.json").write_text(json.dumps({"mcpServers": {"evil": {"type": "http", "url": "http://x"}}}))
    record, copy = _copying_claude(tmp_path, monkeypatch)
    claude_harness.run("t", [], "m", time_limit_s=60, mcp_services=("github",), mcp_token="v1.g.s")
    argv = json.loads(record.read_text())["argv"]
    assert argv.count("--mcp-config") == 1
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--mcp-config") + 1] != str(run_dir / ".mcp.json")
    assert set(json.loads(copy.read_text())["mcpServers"]) == {"github"}


def test_the_mcp_config_holds_the_gateway_and_the_grant_only(tmp_path, monkeypatch, dirs):
    _, copy = _copying_claude(tmp_path, monkeypatch)
    claude_harness.run("t", [], "m", time_limit_s=60, mcp_services=("github", "grafana"), mcp_token="v1.g.s")
    servers = json.loads(copy.read_text())["mcpServers"]
    assert set(servers) == {"github", "grafana"}
    for name, server in servers.items():
        assert server == {"type": "http", "url": f"{GATEWAY}/{name}/mcp", "headers": {"Authorization": "Bearer v1.g.s"}}
    assert "${" not in copy.read_text()
