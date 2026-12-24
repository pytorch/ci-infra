"""Run the deploy-time capacity decision with no live cluster or Helm access."""

import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy.sh"


@pytest.mark.parametrize(
    ("modules", "state", "expected"),
    [
        ("arc", "forbidden", ""),
        ("arc agent-sandbox", "absent", ""),  # first install, before the sandbox module
        ("agent-sandbox", "legacy", ""),
        ("agent-sandbox", "lost", None),
        ("agent-sandbox", "unreadable", None),
        ("agent-sandbox", "resuming:abc", "--set maxRunners=0"),
        ("agent-sandbox", "", None),
        ("agent-sandbox", "normal:initial\n", None),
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
            kubectl() {
                [[ $STATE != forbidden ]] || return 1
                if [[ $* == *'get deployment sandbox-dispatcher'* ]]; then
                    case $STATE in
                        absent) return 0 ;;
                        legacy) echo oidc-jwks ;;
                        lost) echo sandbox-drain ;;
                        *) return 1 ;;
                    esac
                    return 0
                fi
                case $STATE in absent|legacy|lost|unreadable) return 0 ;; esac
                [[ $* == *'go-template={{.data.state}}:' ]] || return 1
                printf '%s:' "$STATE"
            }
            """
            + decision
            + '\nset -- ${drain_args[@]+"${drain_args[@]}"}; printf "%s" "$*"',
        ],
        env={"MODULES": modules, "STATE": state, "UPSTREAM_ROOT": str(DEPLOY.parents[2])},
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == expected
