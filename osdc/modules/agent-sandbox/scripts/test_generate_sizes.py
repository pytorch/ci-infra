"""Unit tests for generate_sizes: sandbox size defs to task pod templates and warm pools."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import generate_sizes
import pytest
import yaml

MODULE = Path(__file__).resolve().parent.parent
RUNNER_GENERATOR = MODULE.parent / "arc-runners" / "scripts" / "python" / "generate_runners.py"
FLEETS = MODULE.parent / "nodepools-agent-sandbox" / "defs"

SMALL = {
    "name": "l-x86iavx512-6-11",
    "instance_type": "c7a.2xlarge",
    "node_fleet": "ai-sandbox",
    "disk_size": 20,
    "vcpu": 6,
    "memory": "11Gi",
    "gpu": 0,
    "runtime": "gvisor",
}


def write_def(directory: Path, fields: dict, stem: str | None = None) -> Path:
    path = directory / f"{stem or fields['name']}.yaml"
    path.write_text(yaml.safe_dump({"sandbox": fields}))
    return path


def a_def(**overrides) -> generate_sizes.SizeDef:
    return generate_sizes.SizeDef(**{**SMALL, **overrides})


def test_def_fields_are_runner_fields_plus_runtime():
    """A sandbox def is a runner def plus a runtime: every other field must be one the
    runner generator reads, so it can carry the same meaning."""
    runner_fields = set(re.findall(r'runner\.get\("([a-z_]+)"', RUNNER_GENERATOR.read_text()))
    assert set(generate_sizes.FIELDS) - {"runtime"} <= runner_fields


def test_loads_a_valid_def(tmp_path):
    write_def(tmp_path, SMALL)
    assert generate_sizes.load_defs(tmp_path) == [a_def()]


@pytest.mark.parametrize(
    ("case", "fields", "stem", "match"),
    [
        ("missing key", {k: v for k, v in SMALL.items() if k != "vcpu"}, None, "vcpu"),
        ("unknown key", {**SMALL, "colour": "blue"}, None, "colour"),
        ("name not the file", SMALL, "other-name", "name"),
        ("a gpu", {**SMALL, "gpu": 1}, None, "gpu"),
        ("another runtime", {**SMALL, "runtime": "runc"}, None, "runtime"),
        ("a non-integer vcpu", {**SMALL, "vcpu": "2"}, None, "vcpu"),
        ("a bad memory quantity", {**SMALL, "memory": "lots"}, None, "memory"),
    ],
)
def test_rejects_a_bad_def(tmp_path, case, fields, stem, match):
    path = write_def(tmp_path, fields, stem)
    with pytest.raises(generate_sizes.SizeError, match=rf"{path.name}.*{match}"):
        generate_sizes.load_defs(tmp_path)


@pytest.mark.parametrize("field", generate_sizes.RUNNER_CAPACITY_FIELDS)
def test_rejects_runner_capacity_fields(tmp_path, field):
    """Nothing would enforce them, so a copied runner field is refused, not ignored."""
    path = write_def(tmp_path, {**SMALL, field: 4})
    with pytest.raises(generate_sizes.SizeError, match=rf"{path.name}.*{field}"):
        generate_sizes.load_defs(tmp_path)


def test_rejects_a_file_without_a_sandbox_mapping(tmp_path):
    (tmp_path / "x.yaml").write_text(yaml.safe_dump({"runner": SMALL}))
    with pytest.raises(generate_sizes.SizeError, match=r"x\.yaml"):
        generate_sizes.load_defs(tmp_path)


def test_no_defs_is_an_error(tmp_path):
    with pytest.raises(generate_sizes.SizeError, match="no size defs"):
        generate_sizes.load_defs(tmp_path)


def test_rejects_an_unknown_fleet():
    with pytest.raises(generate_sizes.SizeError, match=r"l-x86iavx512-6-11.*node_fleet.*nowhere"):
        generate_sizes.check_fit(a_def(node_fleet="nowhere"), FLEETS)


def test_rejects_an_instance_the_fleet_does_not_run():
    with pytest.raises(generate_sizes.SizeError, match=r"l-x86iavx512-6-11.*instance_type.*c7a.4xlarge"):
        generate_sizes.check_fit(a_def(instance_type="c7a.4xlarge"), FLEETS)


def test_rejects_a_size_that_never_fits():
    with pytest.raises(generate_sizes.SizeError, match=r"l-x86iavx512-6-11.*fit"):
        generate_sizes.check_fit(a_def(vcpu=16), FLEETS)


def test_accepts_a_size_that_fits():
    generate_sizes.check_fit(a_def(), FLEETS)


def test_fit_counts_what_was_measured_on_a_sandbox_node(monkeypatch):
    """The repo's daemonset scan undercounts sandbox nodes, so fit
    starts from what was measured on one."""
    monkeypatch.setattr(generate_sizes, "discovered_daemonset_overhead", lambda: (360, 902))
    assert generate_sizes.free_capacity("c7a.2xlarge") == (7170, 12824)


def test_fit_adds_daemonset_growth_since_the_measurement(monkeypatch):
    """A daemonset gaining 1.6 GiB of requests leaves no room for a 6/11 task on a
    c7a.2xlarge, so the deploy fails in CI instead of that size never scheduling on
    staging."""
    monkeypatch.setattr(generate_sizes, "discovered_daemonset_overhead", lambda: (360, 2502))
    assert generate_sizes.free_capacity("c7a.2xlarge") == (7170, 11224)
    assert generate_sizes.slots_per_node(a_def(), "c7a.2xlarge") == 0


def test_fit_never_counts_less_than_measured(monkeypatch):
    monkeypatch.setattr(generate_sizes, "discovered_daemonset_overhead", lambda: (100, 100))
    assert generate_sizes.free_capacity("c7a.2xlarge") == (7170, 12824)


def test_the_scan_leaves_out_daemonsets_that_skip_sandbox_nodes(monkeypatch):
    """The hf-cache mount skips sandbox nodes, so a change to its requests must not move
    the sandbox fit: both sides of the growth delta leave it out."""
    real = generate_sizes.discover_daemonsets(generate_sizes.OSDC_DIR)
    assert "hf-cache-mount" in {d.name for d in real}, "the scan no longer reports the mount; drop this test"
    before = generate_sizes.discovered_daemonset_overhead()
    bigger = [dataclasses.replace(d, memory_mib=d.memory_mib + 4096) if d.name == "hf-cache-mount" else d for d in real]
    monkeypatch.setattr(generate_sizes, "discover_daemonsets", lambda _root: bigger)
    assert generate_sizes.discovered_daemonset_overhead() == before


def test_packing_is_pinned():
    """CPU runners lost up to half of each node to a size that fit one slot short. A
    daemonset or size change that changes how many tasks a node holds fails here: one
    sandbox per c7a.2xlarge, alone."""
    assert generate_sizes.slots_per_node(a_def(), "c7a.2xlarge") == 1


def test_render_emits_the_template_and_pool():
    objects, sizes_json = generate_sizes.render([a_def()])
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(objects)}
    template = docs[("SandboxTemplate", "sandbox-l-x86iavx512-6-11")]
    pod = template["spec"]["podTemplate"]
    spec = pod["spec"]
    container = spec["containers"][0]
    expected = {"cpu": "6", "memory": "11Gi", "ephemeral-storage": "20Gi"}
    assert container["resources"] == {"requests": expected, "limits": expected}
    assert spec["runtimeClassName"] == "gvisor"
    assert spec["schedulerName"] == "bin-pack-scheduler"
    assert spec["nodeSelector"] == {"node-fleet": "ai-sandbox"}
    assert {"key": "node-fleet", "operator": "Equal", "value": "ai-sandbox", "effect": "NoSchedule"} in spec[
        "tolerations"
    ]
    assert pod["metadata"]["labels"]["app"] == "sandbox-task"
    assert pod["metadata"]["labels"]["osdc.io/sandbox-size"] == "l-x86iavx512-6-11"
    assert pod["metadata"]["annotations"]["karpenter.sh/do-not-disrupt"] == "true"
    assert {"name": "SANDBOX_SIZE", "value": "l-x86iavx512-6-11"} in container["env"]
    assert container["image"] == "__AGENT_IMAGE__"

    pool = docs[("SandboxWarmPool", "sandbox-l-x86iavx512-6-11")]
    assert pool["spec"] == {"replicas": 0, "sandboxTemplateRef": {"name": "sandbox-l-x86iavx512-6-11"}}

    expected_sizes = {"l-x86iavx512-6-11": {"pool": "sandbox-l-x86iavx512-6-11", "vcpu": 6, "memory": "11Gi", "gpu": 0}}
    assert json.loads(sizes_json) == expected_sizes
    configmap = docs[("ConfigMap", "sandbox-sizes")]
    assert json.loads(configmap["data"]["sizes.json"]) == expected_sizes


def test_main_writes_the_generated_files(tmp_path):
    defs = tmp_path / "defs"
    defs.mkdir()
    write_def(defs, SMALL)
    out = tmp_path / "out"
    assert generate_sizes.main(["--defs-dir", str(defs), "--fleets-dir", str(FLEETS), "--out-dir", str(out)]) == 0
    assert "sandbox-l-x86iavx512-6-11" in (out / "sandbox-sizes.yaml").read_text()
    assert "l-x86iavx512-6-11" in json.loads((out / "sizes.json").read_text())


def test_main_fails_on_a_bad_def(tmp_path, capsys):
    defs = tmp_path / "defs"
    defs.mkdir()
    write_def(defs, {**SMALL, "vcpu": 16})
    out = tmp_path / "out"
    assert generate_sizes.main(["--defs-dir", str(defs), "--fleets-dir", str(FLEETS), "--out-dir", str(out)]) == 1
    assert "fit" in capsys.readouterr().err
    assert not out.exists()


def test_the_shipped_defs_generate():
    defs = generate_sizes.load_defs(MODULE / "defs")
    for d in defs:
        generate_sizes.check_fit(d, FLEETS)
    assert [d.name for d in defs] == ["l-x86iavx512-6-11"]


BASE = MODULE / "kubernetes" / "base"
QUANTITY = re.compile(r"^(\d+(?:\.\d+)?)(m|Mi|Gi)?$")


def _milli_or_mib(key: str, value: str) -> float:
    """CPU in millicores, memory and storage in MiB."""
    number, unit = QUANTITY.match(str(value)).groups()
    number = float(number)
    if key.endswith("cpu"):
        return number if unit == "m" else number * 1000
    return {"Mi": 1, "Gi": 1024, None: 1 / (1024 * 1024)}[unit] * number


def _documents(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((BASE / name).read_text()) if d]


def _dispatcher() -> dict:
    return next(d for d in _documents("dispatcher.yaml") if d["kind"] == "Deployment")


def _dispatcher_cap() -> int:
    env = {e["name"]: e.get("value") for e in _dispatcher()["spec"]["template"]["spec"]["containers"][0]["env"]}
    return int(env["MAX_CONCURRENT_TASKS"])


def _standing_pods() -> list[tuple[int, dict]]:
    """(how many at once, container resources) for every pod that is not a task: each
    Deployment at its replicas plus one rollout surge pod, and one jwks-refresher run."""
    pods = []
    for name in (
        "dispatcher.yaml",
        "sigv4-proxy.yaml",
        "git-proxy.yaml",
        "oidc.yaml",
        "postrun.yaml",
        "mcp-gateway.yaml",
        "github-mcp-server.yaml",
        "clickhouse-mcp-server.yaml",
        "grafana-mcp-servers.yaml",
    ):
        for doc in _documents(name):
            if doc["kind"] == "Deployment":
                count, pod = doc["spec"]["replicas"] + 1, doc["spec"]["template"]["spec"]
            elif doc["kind"] == "CronJob":
                count, pod = 1, doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            else:
                continue
            pods += [(count, c.get("resources", {})) for c in pod["containers"]]
    return pods


def test_required_quota_is_the_ceiling_at_the_largest_slot():
    sizes = [a_def(), a_def(name="big", vcpu=6, memory="11Gi")]
    assert generate_sizes.required_quota(sizes, replicas=3, cap=20) == {
        "pods": 60,
        "requests.cpu": 360_000,
        "limits.cpu": 360_000,
        "requests.memory": 660 * 1024,
        "limits.memory": 660 * 1024,
        "requests.ephemeral-storage": 1200 * 1024,
        "limits.ephemeral-storage": 1200 * 1024,
    }


def test_dispatcher_ceiling_is_60():
    """The documented ceiling: 3 replicas, one per base node, each holding at most 20 tasks."""
    assert _dispatcher()["spec"]["replicas"] * _dispatcher_cap() == 60


def test_quota_covers_the_ceiling():
    """At the dispatcher's ceiling, every task at the largest slot, with every standing
    pod and its rollout surge, the quota must still admit the pods. Otherwise a claim over
    quota is created with its pod refused, and the caller hangs to the deadline instead of
    getting the dispatcher's 429."""
    defs = generate_sizes.load_defs(MODULE / "defs")
    required = generate_sizes.required_quota(defs, _dispatcher()["spec"]["replicas"], _dispatcher_cap())
    for count, resources in _standing_pods():
        required["pods"] += count
        for kind in ("requests", "limits"):
            for resource, value in resources.get(kind, {}).items():
                required[f"{kind}.{resource}"] += count * _milli_or_mib(resource, value)
    quota = next(d for d in _documents("quota.yaml") if d["kind"] == "ResourceQuota")["spec"]["hard"]
    short = {
        key: (quota.get(key), need)
        for key, need in required.items()
        if key not in quota or (int(quota[key]) if key == "pods" else _milli_or_mib(key, quota[key])) < need
    }
    assert not short, f"quota.yaml is below what the ceiling needs (have, need in millicores/MiB): {short}"
