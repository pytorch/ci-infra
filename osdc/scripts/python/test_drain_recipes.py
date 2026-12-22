"""Run the actual recipe bodies, replacing every external cluster operation."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def recipe(name, modules="agent-sandbox", failure=""):
    text = (ROOT / "justfile").read_text().split(f"\n{name} cluster:\n", 1)[1].split("\n#", 1)[0]
    text = text.replace("{{UPSTREAM}}", str(ROOT)).replace("{{CFG}}", "config").replace("{{cluster}}", "test")
    stubs = r"""
    just() { echo "$*" >&2; }
    uv() {
        echo "$*" >&2
        case "$*" in
            *enabled-modules*) echo "$MODULES" ;;
            *runner_max_map*) echo '{"ars":3}' ;;
            *sandbox_drain.py*)
                [[ "$FAILURE" != resume ]] || return 1
                echo paused:abc ;;
        esac
    }
    exec 3>&2
    kubectl() {
        echo "$*" >&3
        case "$*" in
            'get autoscalingrunnersets '*'-o json') echo '{"items":[{"spec":{"maxRunners":0}}]}' ;;
            'get autoscalingrunnersets '*) echo ars ;;
            'patch '*) [[ "$FAILURE" != patch ]] ;;
            'get pods '*'-o json') echo '{"items":[]}' ;;
            'get pods '*) return 0 ;;
        esac
    }
    """
    return subprocess.run(
        ["bash", "-c", stubs + text],
        env={"PATH": "/usr/bin:/bin", "MODULES": modules, "FAILURE": failure},
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )


def test_drain_order():
    result = recipe("drain-runners")
    assert not result.returncode, result.stderr
    log = result.stderr
    assert log.index("sandbox_drain.py pause") < log.index("patch autoscalingrunnerset")
    assert log.index("get pods") < log.index("sandbox_drain.py wait --state paused:abc") < log.index("taint-nodes")


def test_resume_order():
    result = recipe("resume-runners")
    assert not result.returncode, result.stderr
    log = result.stderr
    assert log.index("untaint-nodes") < log.index("sandbox_drain.py resume") < log.index("patch autoscalingrunnerset")


def test_resume_failure_keeps_arc_closed():
    result = recipe("resume-runners", failure="resume")
    assert result.returncode
    assert "patch autoscalingrunnerset" not in result.stderr


def test_arc_patch_failure_cannot_report_drained():
    assert recipe("drain-runners", failure="patch").returncode


@pytest.mark.parametrize("name", ["drain-runners", "resume-runners"])
def test_no_sandbox(name):
    result = recipe(name, modules="arc")
    assert not result.returncode, result.stderr
    assert "sandbox_drain.py" not in result.stderr
