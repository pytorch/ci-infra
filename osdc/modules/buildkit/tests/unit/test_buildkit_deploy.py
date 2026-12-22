"""Unit tests for modules/buildkit/deploy.sh: per-arch apply and the stuck-rollout unblock.

Runs the real deploy script, copied into a throwaway module directory whose
scripts/ and kubernetes/ link back to the real ones, so the real
generate_buildkit.py writes the manifests. kubectl, uv and sleep are fakes on
PATH: the fake kubectl serves a scenario from a JSON file and logs every call.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

MODULE_DIR = Path(__file__).resolve().parents[2]
DEPLOY_SH = MODULE_DIR / "deploy.sh"
OSDC_ROOT = MODULE_DIR.parents[1]
GENERATOR = MODULE_DIR / "scripts" / "python" / "generate_buildkit.py"

ARM64_TYPES = "m7gd.16xlarge:4"
AMD64_TYPES = "m6id.24xlarge:2"
AMD64_TYPES_OLD = "m6id.4xlarge:2"
REVISION = "deployment.kubernetes.io/revision"

FAKE_UV = f"""#!{sys.executable}
import json, os, sys

args = sys.argv[1:]
if args[:1] == ["run"] and args[1].endswith("cluster-config.py"):
    cfg = json.loads(os.environ["FAKE_CFG"])
    key = args[3]
    value = cfg.get(key, args[4] if len(args) > 4 else None)
    if value is None:
        sys.exit(f"fake uv: no value for {{key}}")
    print(value)
elif args[:1] == ["run"] and args[1].endswith(".py"):
    os.execv(sys.executable, [sys.executable, *args[1:]])
else:
    sys.exit(f"fake uv: unexpected call {{args}}")
"""

FAKE_KUBECTL = f"""#!{sys.executable}
import json, os, re, sys

args = sys.argv[1:]
state_path = os.environ["FAKE_STATE"]
with open(os.environ["FAKE_SCENARIO"]) as fh:
    scenario = json.load(fh)
with open(state_path) as fh:
    state = json.load(fh)
state["calls"].append(args)


def save():
    with open(state_path, "w") as fh:
        json.dump(state, fh)


def opt(name):
    for i, a in enumerate(args):
        if a == name:
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def arch_of(path):
    m = re.search(r"deployment-(arm64|amd64)\\.yaml$", path or "")
    return m.group(1) if m else None


def matches(pod, selector, field):
    for term in filter(None, (selector or "").split(",")):
        if "!=" in term:
            k, v = term.split("!=", 1)
            if pod["labels"].get(k) == v:
                return False
        else:
            k, v = term.split("=", 1)
            if pod["labels"].get(k) != v:
                return False
    if field:
        assert field.startswith("status.phase="), field
        if pod["phase"] != field.split("=", 1)[1]:
            return False
    return True


def pods(selector, field):
    return [p for p in scenario.get("pods", []) if p["name"] not in state["deleted"] and matches(p, selector, field)]


verb = args[0]
rc = 0
if verb == "kustomize":
    print("apiVersion: v1\\nkind: Namespace\\nmetadata:\\n  name: buildkit")
elif verb == "diff":
    rc = scenario.get("diff", {{}}).get(arch_of(opt("-f")) or "", 0)
elif verb == "apply":
    arch = arch_of(opt("-f"))
    if arch:
        state["applied"].append(arch)
elif verb == "rollout":
    rc = scenario.get("rollout_rc", 0)
elif verb == "delete" and args[1] == "pods":
    gone = [p["name"] for p in pods(opt("-l"), opt("--field-selector"))]
    state["deleted"].extend(gone)
elif verb == "get" and args[1] == "deployment":
    arch = args[2].removeprefix("buildkitd-")
    live = scenario["live"][arch]
    if live == "error":
        print("Unable to connect to the server", file=sys.stderr)
        rc = 1
    elif live == "absent":
        if "--ignore-not-found" not in args:
            print(f"Error from server (NotFound): deployments.apps {{args[2]}} not found", file=sys.stderr)
            rc = 1
    elif arch in state["applied"]:
        reads = state["reads_after"].get(arch, 0)
        state["reads_after"][arch] = reads + 1
        doc = live["after"]
        if reads < scenario.get("lag", {{}}).get(arch, 0):
            doc = json.loads(json.dumps(doc))
            doc["status"]["observedGeneration"] -= 1
        print(json.dumps(doc))
    else:
        print(json.dumps(live["before"]))
elif verb == "get" and args[1] == "replicasets":
    arch = re.search(r"arch=(\\w+)", opt("-l")).group(1)
    print(json.dumps({{"items": scenario.get("replicasets", {{}}).get(arch, [])}}))
elif verb == "get" and args[1] == "pods" and opt("-o") == "name":
    for p in pods(opt("-l"), opt("--field-selector")):
        print("pod/" + p["name"])
elif verb == "get":
    pass
else:
    print(f"fake kubectl: unexpected call {{args}}", file=sys.stderr)
    rc = 99
save()
sys.exit(rc)
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def _generate(tmp_path: Path, name: str, amd64_types: str) -> dict[str, dict]:
    out = tmp_path / name
    subprocess.run(
        [
            sys.executable,
            str(GENERATOR),
            "--arm64-instance-type",
            ARM64_TYPES,
            "--amd64-instance-type",
            amd64_types,
            "--replicas",
            "4",
            "--pods-per-node",
            "2",
            "--output-dir",
            str(out),
        ],
        check=True,
        capture_output=True,
    )
    docs = [d for d in yaml.safe_load_all((out / "deployment.yaml").read_text()) if d]
    return {d["metadata"]["labels"]["arch"]: d for d in docs}


def _live(doc: dict, generation: int) -> dict:
    live = copy.deepcopy(doc)
    live["metadata"]["generation"] = generation
    live["metadata"].setdefault("annotations", {})[REVISION] = str(generation)
    live["status"] = {"observedGeneration": generation}
    return live


def _rs(arch: str, revision: int, pod_hash: str) -> dict:
    return {
        "metadata": {
            "name": f"buildkitd-{arch}-{pod_hash}",
            "annotations": {REVISION: str(revision)},
            "labels": {"app": "buildkitd", "arch": arch, "pod-template-hash": pod_hash},
            "ownerReferences": [{"kind": "Deployment", "name": f"buildkitd-{arch}"}],
        }
    }


def _pod(name: str, arch: str, pod_hash: str, phase: str) -> dict:
    return {"name": name, "phase": phase, "labels": {"app": "buildkitd", "arch": arch, "pod-template-hash": pod_hash}}


class Harness:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.module = tmp_path / "osdc" / "modules" / "buildkit"
        self.module.mkdir(parents=True)
        shutil.copy(DEPLOY_SH, self.module / "deploy.sh")
        (self.module / "scripts").symlink_to(MODULE_DIR / "scripts")
        (self.module / "kubernetes").symlink_to(MODULE_DIR / "kubernetes")
        upstream = tmp_path / "upstream" / "scripts"
        upstream.mkdir(parents=True)
        (upstream / "mise-activate.sh").write_text("")
        shutil.copy(OSDC_ROOT / "scripts" / "kubectl-apply.sh", upstream / "kubectl-apply.sh")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        _write_exec(self.bin / "kubectl", FAKE_KUBECTL)
        _write_exec(self.bin / "uv", FAKE_UV)
        _write_exec(self.bin / "sleep", "#!/usr/bin/env bash\n")
        # deploy.sh runs python3 for its JSON helpers; the venv's interpreter
        # stands in for the one mise provides.
        (self.bin / "python3").symlink_to(sys.executable)
        self.after = _generate(tmp_path, "after", AMD64_TYPES)
        self.state: dict = {}

    def run(self, scenario: dict, amd64_types: str = AMD64_TYPES) -> subprocess.CompletedProcess:
        scenario_path = self.tmp / "scenario.json"
        scenario_path.write_text(json.dumps(scenario))
        state_path = self.tmp / "state.json"
        state_path.write_text(json.dumps({"calls": [], "applied": [], "deleted": [], "reads_after": {}}))
        cfg = {"buildkit.arm64_instance_types": ARM64_TYPES, "buildkit.amd64_instance_types": amd64_types}
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "OSDC_UPSTREAM": str(self.tmp / "upstream"),
            "OSDC_ROOT": str(self.tmp / "osdc"),
            "FAKE_CFG": json.dumps(cfg),
            "FAKE_SCENARIO": str(scenario_path),
            "FAKE_STATE": str(state_path),
        }
        done = subprocess.run(
            ["bash", str(self.module / "deploy.sh"), "test-cluster", "test-cluster", "us-east-1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.state = json.loads(state_path.read_text())
        return done

    def calls(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.state["calls"] if c[: len(prefix)] == list(prefix)]

    def rollouts(self) -> list[str]:
        return [c[2] for c in self.calls("rollout", "status")]


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def _unchanged(harness: Harness, arch: str) -> dict:
    return {"before": _live(harness.after[arch], 3)}


def _changed(harness: Harness, arch: str, before_doc: dict) -> dict:
    return {"before": _live(before_doc, 3), "after": _live(harness.after[arch], 4)}


def test_split_manifests_hold_one_deployment_each(harness):
    done = harness.run({"live": {"arm64": "absent", "amd64": "absent"}})
    assert done.returncode == 0, done.stderr
    for arch in ("arm64", "amd64"):
        (doc,) = [
            d for d in yaml.safe_load_all((harness.module / "generated" / f"deployment-{arch}.yaml").read_text()) if d
        ]
        assert doc == harness.after[arch]
    assert (harness.module / "generated" / "deployment.yaml").exists()


def test_unchanged_arches_are_not_applied_or_touched(harness):
    scenario = {
        "diff": {"arm64": 0, "amd64": 0},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _unchanged(harness, "amd64")},
        "pods": [_pod("arm-new", "arm64", "a2", "Pending"), _pod("arm-old", "arm64", "a1", "Running")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["applied"] == []
    assert harness.state["deleted"] == []
    assert harness.rollouts() == []
    assert harness.calls("delete", "pods") == []


def test_amd64_resize_leaves_arm64_pending_pods_alone(harness):
    before = _generate(harness.tmp, "before", AMD64_TYPES_OLD)
    assert (
        before["amd64"]["spec"]["template"]["spec"]["containers"][0]["resources"]
        != (harness.after["amd64"]["spec"]["template"]["spec"]["containers"][0]["resources"])
    )
    scenario = {
        "diff": {"arm64": 0, "amd64": 1},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _changed(harness, "amd64", before["amd64"])},
        "replicasets": {"amd64": [_rs("amd64", 3, "x1"), _rs("amd64", 4, "x2")]},
        "pods": [
            _pod("arm-pending", "arm64", "a2", "Pending"),
            _pod("arm-running", "arm64", "a1", "Running"),
            _pod("amd-new", "amd64", "x2", "Pending"),
            _pod("amd-old-1", "amd64", "x1", "Running"),
            _pod("amd-old-2", "amd64", "x1", "Running"),
        ],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["applied"] == ["amd64"]
    assert sorted(harness.state["deleted"]) == ["amd-old-1", "amd-old-2"]
    assert harness.rollouts() == ["deployment/buildkitd-amd64"]
    assert all("arch=arm64" not in " ".join(c) for c in harness.calls("delete"))


def test_only_old_replicaset_running_pods_are_deleted(harness):
    before = _generate(harness.tmp, "before", AMD64_TYPES_OLD)
    scenario = {
        "diff": {"arm64": 0, "amd64": 1},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _changed(harness, "amd64", before["amd64"])},
        "replicasets": {"amd64": [_rs("amd64", 2, "x0"), _rs("amd64", 3, "x1"), _rs("amd64", 4, "x2")]},
        "pods": [
            _pod("old-running-1", "amd64", "x1", "Running"),
            _pod("old-running-2", "amd64", "x0", "Running"),
            _pod("old-pending", "amd64", "x1", "Pending"),
            _pod("new-running", "amd64", "x2", "Running"),
            _pod("new-pending", "amd64", "x2", "Pending"),
        ],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert sorted(harness.state["deleted"]) == ["old-running-1", "old-running-2"]


def test_new_revision_is_waited_for_before_choosing_pods(harness):
    before = _generate(harness.tmp, "before", AMD64_TYPES_OLD)
    scenario = {
        "diff": {"arm64": 0, "amd64": 1},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _changed(harness, "amd64", before["amd64"])},
        "lag": {"amd64": 2},
        "replicasets": {"amd64": [_rs("amd64", 3, "x1"), _rs("amd64", 4, "x2")]},
        "pods": [_pod("old", "amd64", "x1", "Running"), _pod("new", "amd64", "x2", "Pending")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["deleted"] == ["old"]
    assert harness.state["reads_after"]["amd64"] == 3


def test_placement_change_without_pending_new_pods_deletes_nothing(harness):
    before = _generate(harness.tmp, "before", AMD64_TYPES_OLD)
    scenario = {
        "diff": {"arm64": 0, "amd64": 1},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _changed(harness, "amd64", before["amd64"])},
        "replicasets": {"amd64": [_rs("amd64", 3, "x1"), _rs("amd64", 4, "x2")]},
        "pods": [_pod("old", "amd64", "x1", "Running"), _pod("new", "amd64", "x2", "Running")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["deleted"] == []
    assert "no Pending pod of the new ReplicaSet seen" in done.stdout
    assert harness.rollouts() == ["deployment/buildkitd-amd64"]


def test_non_placement_change_with_pending_pod_deletes_nothing(harness):
    before = copy.deepcopy(harness.after["amd64"])
    before["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": "EXTRA", "value": "1"})
    scenario = {
        "diff": {"arm64": 0, "amd64": 1},
        "live": {"arm64": _unchanged(harness, "arm64"), "amd64": _changed(harness, "amd64", before)},
        "replicasets": {"amd64": [_rs("amd64", 3, "x1"), _rs("amd64", 4, "x2")]},
        "pods": [_pod("old", "amd64", "x1", "Running"), _pod("new", "amd64", "x2", "Pending")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["applied"] == ["amd64"]
    assert harness.state["deleted"] == []
    assert harness.calls("delete") == []
    assert "placement and pod size unchanged" in done.stdout


def test_first_install_applies_without_deleting(harness):
    scenario = {
        "diff": {"arm64": 1, "amd64": 1},
        "live": {"arm64": "absent", "amd64": "absent"},
        "pods": [_pod("new", "amd64", "x2", "Pending")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["applied"] == ["arm64", "amd64"]
    assert harness.state["deleted"] == []
    assert harness.rollouts() == ["deployment/buildkitd-arm64", "deployment/buildkitd-amd64"]


def test_failed_diff_applies_without_deleting(harness):
    scenario = {
        "diff": {"arm64": 2, "amd64": 0},
        "live": {"arm64": "error", "amd64": _unchanged(harness, "amd64")},
        "pods": [_pod("old", "arm64", "a1", "Running"), _pod("new", "arm64", "a2", "Pending")],
    }
    done = harness.run(scenario)
    assert done.returncode == 0, done.stderr
    assert harness.state["applied"] == ["arm64"]
    assert harness.state["deleted"] == []
    assert harness.calls("get", "deployment") == []
    assert harness.rollouts() == ["deployment/buildkitd-arm64"]


def test_unreadable_live_deployment_fails_the_deploy(harness):
    scenario = {
        "diff": {"arm64": 1, "amd64": 0},
        "live": {"arm64": "error", "amd64": _unchanged(harness, "amd64")},
        "pods": [_pod("old", "arm64", "a1", "Running"), _pod("new", "arm64", "a2", "Pending")],
    }
    done = harness.run(scenario)
    assert done.returncode != 0
    assert "could not read deployment/buildkitd-arm64" in done.stderr
    assert harness.state["applied"] == []
    assert harness.state["deleted"] == []


def test_unexpected_resource_in_generated_manifest_fails(harness):
    fake_scripts = harness.tmp / "fake-scripts" / "python"
    fake_scripts.mkdir(parents=True)
    extra = textwrap.dedent(
        """\
        apiVersion: v1
        kind: Service
        metadata:
          name: extra
        """
    )
    generated = (harness.after["arm64"], harness.after["amd64"])
    body = "\n---\n".join(yaml.safe_dump(d) for d in generated) + "\n---\n" + extra
    _write_exec(
        fake_scripts / "generate_buildkit.py",
        textwrap.dedent(
            f"""\
            import pathlib, sys
            out = pathlib.Path(sys.argv[sys.argv.index("--output-dir") + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / "deployment.yaml").write_text({body!r})
            (out / "nodepools.yaml").write_text("kind: NodePool\\nmetadata:\\n  name: buildkit-arm64\\n")
            """
        ),
    )
    (harness.module / "scripts").unlink()
    (harness.module / "scripts").symlink_to(fake_scripts.parent)
    done = harness.run({"live": {"arm64": "absent", "amd64": "absent"}})
    assert done.returncode != 0
    assert "holds unexpected resources" in done.stderr
    assert harness.state["applied"] == []
