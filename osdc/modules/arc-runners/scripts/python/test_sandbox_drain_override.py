"""Run the deploy-time capacity decision with no live cluster or Helm access."""

import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy.sh"


@pytest.mark.parametrize(
    ("modules", "state", "expected"),
    [
        ("arc", "forbidden", ""),
        ("arc agent-sandbox", "", ""),  # first install, before the sandbox module
        ("agent-sandbox", "normal:initial", ""),
        ("arc agent-sandbox nodepools", "paused:abc", "--set maxRunners=0"),
        ("agent-sandbox", "forbidden", None),
        ("agent-sandbox", "invalid", None),
    ],
)
def test_maintenance_override(modules, state, expected):
    script = DEPLOY.read_text()
    assert '"${drain_args[@]}"' in script
    decision = script[script.index("drain_args=()") : script.index("deploy_one_runner()")]
    result = subprocess.run(
        [
            "bash",
            "-euc",
            """
            CFG=fake CLUSTER=test
            uv() { echo "$MODULES"; }
            kubectl() { [[ $STATE != forbidden ]] || return 1; echo "$STATE"; }
            """
            + decision
            + '\nprintf "%s" "${drain_args[*]}"',
        ],
        env={"MODULES": modules, "STATE": state},
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == expected
