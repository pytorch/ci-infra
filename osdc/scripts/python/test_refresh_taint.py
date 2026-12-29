"""Exercise the rendered refresh recipes without cluster credentials or network access."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
KEY = "deploy.osdc.io/refresh-pending"
TAINT = {"key": KEY, "value": "true", "effect": "NoSchedule"}
OTHER = {**TAINT, "effect": "NoExecute"}
WRONG = {**TAINT, "value": "false"}


def fleet(**nodes):
    return json.dumps({"items": [{"metadata": {"name": n}, "spec": {"taints": ts}} for n, ts in nodes.items()]})


def run_recipe(tmp_path, action, before, after, *, fail_write=False):
    body = subprocess.check_output(
        ["just", "--dry-run", f"{action}-nodes", "test"], cwd=ROOT, stderr=subprocess.STDOUT, text=True
    )
    stubs = r"""
    mise() { :; }
    just() { [[ $* == 'kubeconfig test' ]]; }
    kubectl() {
        case "$*" in
            'get nodes -l workload-type=github-runner -o json')
                if [[ -f listed ]]; then data=$AFTER; else touch listed; data=$BEFORE; fi
                [[ -n $data ]] || return 1
                echo "$data" ;;
            'taint nodes '*) echo "$*"; return "$WRITE_RC" ;;
            *) return 2 ;;
        esac
    }
    """
    return subprocess.run(
        ["bash", "-c", stubs + body],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "BEFORE": before, "AFTER": after, "WRITE_RC": str(int(fail_write))},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


@pytest.mark.parametrize("action", ["taint", "untaint"])
@pytest.mark.parametrize("first", [True, False])
def test_failed_list(tmp_path, action, first):
    nodes = fleet(runner=[])
    assert run_recipe(tmp_path, action, "" if first else nodes, nodes if first else "").returncode


@pytest.mark.parametrize("action", ["taint", "untaint"])
def test_empty_fleet(tmp_path, action):
    assert run_recipe(tmp_path, action, fleet(), "").returncode == 0


@pytest.mark.parametrize("action", ["taint", "untaint"])
def test_vanished_during_write(tmp_path, action):
    result = run_recipe(tmp_path, action, fleet(old=[WRONG]), fleet(new=[WRONG]), fail_write=True)
    assert "taint nodes old" in result.stdout
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("action", "remaining"), [("taint", OTHER), ("taint", WRONG), ("untaint", WRONG)])
def test_successful_write_but_wrong_final_state(tmp_path, action, remaining):
    result = run_recipe(tmp_path, action, fleet(runner=[WRONG]), fleet(runner=[remaining]))
    assert result.returncode != 0
    assert "runner" in result.stderr


@pytest.mark.parametrize(
    ("action", "desired", "args"),
    [("taint", [TAINT], "=true:NoSchedule --overwrite"), ("untaint", [OTHER], ":NoSchedule-")],
)
def test_only_change_mismatches(tmp_path, action, desired, args):
    before = fleet(ok=desired, fix=[WRONG])
    result = run_recipe(tmp_path, action, before, fleet(ok=desired, fix=desired))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"taint nodes fix {KEY}{args}"


def test_resume_requires_success_but_not_untaint():
    workflow = yaml.safe_load((ROOT.parent / ".github/workflows/osdc-undrain.yml").read_text())
    steps = workflow["jobs"]["undrain"]["steps"]
    untaint = next(s for s in steps if s.get("run", "").startswith("just untaint-nodes"))
    resume = next(s for s in steps if s.get("run", "").startswith("just resume-runners"))
    assert steps.index(untaint) < steps.index(resume)
    assert untaint["if"] == "${{ inputs.run_untaint_nodes }}"
    assert resume["if"] == "${{ inputs.run_resume_runners }}"
    assert resume["env"]["OSDC_UNTAINT_NODES"] == "no"
