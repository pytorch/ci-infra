"""Run the actual recipe bodies, replacing every external cluster operation."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def recipe(name, modules="agent-sandbox", failure=""):
    text = (ROOT / "justfile").read_text().split(f"\n{name} cluster:\n", 1)[1].split("\n#", 1)[0]
    text = text.replace("{{UPSTREAM}}", str(ROOT)).replace("{{CFG}}", "config").replace("{{cluster}}", "test")
    if failure == "slowpatch":
        text = text.replace("DRAINED=$((DRAINED + 1))", "SECONDS=120; DRAINED=$((DRAINED + 1))")
    stubs = r"""
    [[ $FAILURE != deadline ]] || export OSDC_DRAIN_TIMEOUT_SECS=0
    [[ $FAILURE != slowpatch ]] || export OSDC_DRAIN_TIMEOUT_SECS=60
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
            'get autoscalingrunnersets '*'-o json')
                case "$FAILURE" in
                    empty) echo '{"items":[]}' ;;
                    reopened) echo '{"items":[{"spec":{"maxRunners":3}}]}' ;;
                    *) echo '{"items":[{"spec":{"maxRunners":0}}]}' ;;
                esac ;;
            'get autoscalingrunnersets '*) echo ars ;;
            'patch '*) [[ "$FAILURE" != patch ]] ;;
            'get pods '*'-o json')
                if [[ $FAILURE == newpod ]]; then echo '{"items":[{}]}'; else echo '{"items":[]}'; fi ;;
            'get pods '*) return 0 ;;
        esac
    }
    """
    return subprocess.run(
        ["bash", "-c", stubs + text],
        env={"PATH": os.environ["PATH"], "MODULES": modules, "FAILURE": failure},
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("deadline", "timeout exhausted before sandbox verification"),
        ("empty", "Cannot confirm ARC is paused"),
        ("reopened", "Cannot confirm ARC is paused"),
        ("newpod", "Cannot confirm runner pods are gone"),
    ],
)
def test_failed_verification_stops_before_taint(failure, message):
    result = recipe("drain-runners", failure=failure)
    assert result.returncode
    assert message in result.stderr
    assert "taint-nodes" not in result.stderr


def test_wait_budget_starts_after_patching_arc():
    result = recipe("drain-runners", failure="slowpatch")
    assert result.returncode == 0, result.stderr
    assert "sandbox_drain.py wait" in result.stderr


def test_workflow_uses_default_success_gate_before_taint():
    workflow = yaml.safe_load((ROOT.parent / ".github/workflows/osdc-drain.yml").read_text())
    steps = workflow["jobs"]["drain"]["steps"]
    settle = next(step for step in steps if step.get("run") == "sleep 180")
    taint = next(step for step in steps if step.get("run", "").startswith("just taint-nodes"))
    # Status functions like !cancelled() would override the implicit success() check.
    assert settle["if"] == "${{ inputs.run_drain_runners && inputs.run_taint_nodes }}"
    assert taint["if"] == "${{ inputs.run_taint_nodes }}"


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
