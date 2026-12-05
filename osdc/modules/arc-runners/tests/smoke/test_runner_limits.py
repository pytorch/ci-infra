"""Staging clusters must run with every AutoscalingRunnerSet at its configured maxRunners.

`just deploy` leaves unchanged Helm releases alone, so a drain from an earlier run
survives a deploy. The deploy workflow runs `just resume-runners` on staging and then
this test; `just smoke` runs it again. Production drains are deliberate, so production
is skipped.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from helpers import run_kubectl

_OSDC = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_OSDC / "modules" / "arc-runners" / "scripts" / "python"))
sys.path.insert(0, str(_OSDC / "integration-tests" / "drain-test" / "scripts" / "python"))

from drain_test_checks import require_limits, runner_limits  # noqa: E402
from runner_max_map import build_max_runners_map, load_clusters_yaml  # noqa: E402

pytestmark = [pytest.mark.live]


def test_staging_runner_limits_match_config(cluster_id: str, root_dir: Path) -> None:
    if "-staging-" not in cluster_id.lower():
        pytest.skip("only staging clusters have their runner limits restored by the deploy")
    expected = build_max_runners_map(root_dir, load_clusters_yaml(root_dir), cluster_id)
    assert expected, f"runner_max_map found no AutoscalingRunnerSets configured for {cluster_id}"
    assert all(type(v) is int and v >= 0 for v in expected.values()), f"invalid configured limits: {expected}"
    assert any(expected.values()), (
        f"configuration sets maxRunners=0 on every runner scale set of {cluster_id} (paused?); CI tests cannot run"
    )
    data = run_kubectl(["get", "autoscalingrunnersets"], namespace="arc-runners")
    assert isinstance(data, dict), f"kubectl returned {type(data).__name__}, not an object"
    assert isinstance(data.get("items"), list), "kubectl returned no AutoscalingRunnerSet list"
    require_limits(runner_limits(data["items"]), expected)
