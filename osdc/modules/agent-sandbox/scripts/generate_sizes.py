#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6.0"]
# ///
"""Render the sandbox size defs (../defs/*.yaml) into Kubernetes objects.

A size def is a runner def (modules/arc-runners/defs) plus `runtime`, with the same field
names and meanings. Each def becomes a SandboxTemplate and a SandboxWarmPool named
`sandbox-<size>`, from sandbox-template.yaml.tpl; all of them together become the
`sandbox-sizes` ConfigMap the dispatcher reads at startup. deploy.sh runs this before
applying the module and applies the output (generated/) with the kustomize output.

A def is refused, failing the deploy, if it is malformed, carries a runner capacity field
nothing here would enforce, asks for a GPU or another runtime, names a fleet or instance
type the gVisor fleets do not have, or does not fit even once on its instance type.

Usage: uv run scripts/generate_sizes.py [--defs-dir DIR] [--fleets-dir DIR] [--out-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
MODULE_DIR = SCRIPT_DIR.parent
OSDC_DIR = MODULE_DIR.parent.parent
for _path in (OSDC_DIR / "scripts" / "python", MODULE_DIR.parent / "arc-runners" / "scripts" / "python"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from analyze_node_utilization import compute_allocatable, compute_daemonset_overhead  # noqa: E402
from daemonset_overhead import discover_daemonsets  # noqa: E402
from generate_runners import parse_memory_bytes  # noqa: E402

TEMPLATE = SCRIPT_DIR / "sandbox-template.yaml.tpl"
DEFS_DIR = MODULE_DIR / "defs"
FLEETS_DIR = MODULE_DIR.parent / "nodepools-agent-sandbox" / "defs"
OUT_DIR = MODULE_DIR / "generated"
NAMESPACE = "ai-sandbox"

# The fields of a size def, in the runner def's names. Every one but `runtime` is a field
# the runner generator reads, with the same meaning.
FIELDS = ("name", "instance_type", "node_fleet", "disk_size", "vcpu", "memory", "gpu", "runtime")
INT_FIELDS = ("disk_size", "vcpu", "gpu")
# Runner def fields that size capacity. Nothing in the sandbox enforces them (its ceiling
# is the dispatcher's per-replica cap), so a def copied from a runner def must drop them.
RUNNER_CAPACITY_FIELDS = ("max_runners", "proactive_capacity", "hud_failure_base_capacity", "max_burst_capacity")
# Daemonset requests measured on a live ai-sandbox node (millicores, MiB), and what the
# repo's daemonset scan counted at the time, both without the hf-cache mount, which does
# not run on sandbox nodes. The scan undercounts sandbox nodes, so fit starts from the
# measurement and adds whatever the scan has grown by since: a daemonset gaining requests
# then moves the packing pin in CI.
FLEET_DAEMONSET_MEASURED = (740, 1338)
SCAN_AT_MEASUREMENT = (360, 902)
# Daemonsets the scan counts on every CPU node that do not run on sandbox nodes.
NOT_ON_SANDBOX_NODES = frozenset({"hf-cache-mount"})


class SizeError(ValueError):
    """A size def that must not be deployed."""


@dataclass(frozen=True)
class SizeDef:
    name: str
    instance_type: str
    node_fleet: str
    disk_size: int
    vcpu: int
    memory: str
    gpu: int
    runtime: str

    @property
    def memory_mib(self) -> int:
        return parse_memory_bytes(self.memory) // (1024 * 1024)


def _parse(path: Path) -> SizeDef:
    document = yaml.safe_load(path.read_text())
    if not isinstance(document, dict) or not isinstance(document.get("sandbox"), dict):
        raise SizeError(f"{path.name}: expected a top-level `sandbox:` mapping")
    fields = document["sandbox"]
    capacity = sorted(set(fields) & set(RUNNER_CAPACITY_FIELDS))
    if capacity:
        raise SizeError(f"{path.name}: {capacity} size runner capacity; nothing enforces them for a sandbox size")
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise SizeError(f"{path.name}: unknown field(s) {unknown}")
    missing = [f for f in FIELDS if f not in fields]
    if missing:
        raise SizeError(f"{path.name}: missing field(s) {missing}")
    for field in INT_FIELDS:
        value = fields[field]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SizeError(f"{path.name}: {field} must be a non-negative integer, got {value!r}")
    if fields["vcpu"] < 1 or fields["disk_size"] < 1:
        raise SizeError(f"{path.name}: vcpu and disk_size must be at least 1")
    if fields["name"] != path.stem:
        raise SizeError(f"{path.name}: name {fields['name']!r} must match the file name")
    if fields["gpu"] != 0:
        raise SizeError(f"{path.name}: gpu must be 0; a GPU size needs its own fleet and RuntimeClass first")
    if fields["runtime"] != "gvisor":
        raise SizeError(f"{path.name}: runtime must be gvisor, got {fields['runtime']!r}")
    memory = str(fields["memory"])
    try:
        if not memory.endswith(("Gi", "Mi")) or parse_memory_bytes(memory) <= 0:
            raise ValueError
    except ValueError:
        raise SizeError(f"{path.name}: memory must be a quantity in Gi or Mi, got {memory!r}") from None
    return SizeDef(**{f: fields[f] for f in FIELDS})


def load_defs(defs_dir: Path = DEFS_DIR) -> list[SizeDef]:
    """Every def in `defs_dir`, sorted by name. Raises SizeError on any problem."""
    files = sorted(defs_dir.glob("*.yaml"))
    if not files:
        raise SizeError(f"no size defs in {defs_dir}")
    return [_parse(path) for path in files]


def _fleet_instances(fleets_dir: Path) -> dict[str, set[str]]:
    """Fleet name -> instance types, from the nodepools-agent-sandbox defs."""
    fleets: dict[str, set[str]] = {}
    for path in sorted(fleets_dir.glob("*.yaml")):
        document = yaml.safe_load(path.read_text()) or {}
        for fleet in [document["fleet"]] if "fleet" in document else document.get("fleets", []):
            fleets[fleet["name"]] = {i["type"] for i in fleet.get("instances", [])}
    return fleets


def discovered_daemonset_overhead() -> tuple[int, int]:
    """Daemonset requests on a sandbox node from the repo's manifests (millicores, MiB):
    the scan of a CPU node, less the daemonsets that skip sandbox nodes."""
    found = [d for d in discover_daemonsets(OSDC_DIR) if d.name not in NOT_ON_SANDBOX_NODES]
    return compute_daemonset_overhead(found, False)


def free_capacity(instance_type: str) -> tuple[int, int]:
    """Millicores and MiB a node of `instance_type` leaves for task pods: allocatable after
    kube-reserved and eviction, less the fleet's daemonsets."""
    node = compute_allocatable(instance_type, [])
    scanned = discovered_daemonset_overhead()
    daemonset_cpu, daemonset_mem = (
        measured + max(0, now - then)
        for measured, now, then in zip(FLEET_DAEMONSET_MEASURED, scanned, SCAN_AT_MEASUREMENT, strict=True)
    )
    return node["allocatable_cpu_m"] - daemonset_cpu, node["allocatable_mem_mi"] - daemonset_mem


def slots_per_node(size: SizeDef, instance_type: str) -> int:
    """How many tasks of `size` one node of `instance_type` holds."""
    cpu_m, mem_mi = free_capacity(instance_type)
    return max(0, min(cpu_m // (size.vcpu * 1000), mem_mi // size.memory_mib))


def check_fit(size: SizeDef, fleets_dir: Path = FLEETS_DIR) -> None:
    """Raise SizeError unless the size's fleet runs its instance type and one task fits."""
    fleets = _fleet_instances(fleets_dir)
    where = f"{size.name}.yaml"
    if size.node_fleet not in fleets:
        raise SizeError(f"{where}: node_fleet {size.node_fleet!r} has no def in {fleets_dir} ({sorted(fleets)})")
    if size.instance_type not in fleets[size.node_fleet]:
        raise SizeError(
            f"{where}: instance_type {size.instance_type!r} is not one fleet {size.node_fleet!r} runs "
            f"({sorted(fleets[size.node_fleet])})"
        )
    if slots_per_node(size, size.instance_type) < 1:
        cpu_m, mem_mi = free_capacity(size.instance_type)
        raise SizeError(
            f"{where}: {size.vcpu} vCPU / {size.memory} does not fit on {size.instance_type}, which leaves "
            f"{cpu_m}m / {mem_mi} MiB for task pods"
        )


def required_quota(sizes: list[SizeDef], replicas: int, cap: int) -> dict[str, int]:
    """What the dispatcher's ceiling (replicas x cap tasks of any size) needs from the
    namespace ResourceQuota for task pods alone, at the largest slot per resource:
    millicores for CPU, MiB for memory and storage. quota.yaml adds the standing pods."""
    tasks = replicas * cap
    cpu_m = tasks * max(s.vcpu for s in sizes) * 1000
    mem_mi = tasks * max(s.memory_mib for s in sizes)
    disk_mi = tasks * max(s.disk_size for s in sizes) * 1024
    return {
        "pods": tasks,
        "requests.cpu": cpu_m,
        "limits.cpu": cpu_m,
        "requests.memory": mem_mi,
        "limits.memory": mem_mi,
        "requests.ephemeral-storage": disk_mi,
        "limits.ephemeral-storage": disk_mi,
    }


def render(sizes: list[SizeDef]) -> tuple[str, str]:
    """(every size's SandboxTemplate and SandboxWarmPool plus the sandbox-sizes ConfigMap as
    YAML, the sizes.json the ConfigMap carries)."""
    template = TEMPLATE.read_text()
    documents = []
    for size in sizes:
        rendered = template
        for placeholder, value in (
            ("__SIZE__", size.name),
            ("__NODE_FLEET__", size.node_fleet),
            ("__VCPU__", str(size.vcpu)),
            ("__MEMORY__", size.memory),
            ("__DISK__", str(size.disk_size)),
        ):
            rendered = rendered.replace(placeholder, value)
        documents.append(rendered.strip() + "\n")
    sizes_json = json.dumps(
        {
            size.name: {"pool": f"sandbox-{size.name}", "vcpu": size.vcpu, "memory": size.memory, "gpu": size.gpu}
            for size in sizes
        },
        indent=2,
        sort_keys=True,
    )
    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "sandbox-sizes", "namespace": NAMESPACE, "labels": {"osdc.io/module": "agent-sandbox"}},
        "data": {"sizes.json": sizes_json + "\n"},
    }
    documents.append(
        "# The sizes the dispatcher knows (dispatcher/sizes.py), read once at startup.\n"
        + yaml.safe_dump(configmap, sort_keys=False)
    )
    return "---\n".join(documents), sizes_json + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--defs-dir", type=Path, default=DEFS_DIR)
    parser.add_argument("--fleets-dir", type=Path, default=FLEETS_DIR)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)
    try:
        sizes = load_defs(args.defs_dir)
        for size in sizes:
            check_fit(size, args.fleets_dir)
    except SizeError as exc:
        print(f"[agent-sandbox] invalid sandbox size: {exc}", file=sys.stderr)
        return 1
    objects, sizes_json = render(sizes)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "sandbox-sizes.yaml").write_text(objects)
    (args.out_dir / "sizes.json").write_text(sizes_json)
    for size in sizes:
        print(f"[agent-sandbox] size {size.name}: {size.vcpu} vCPU / {size.memory} on {size.node_fleet}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
