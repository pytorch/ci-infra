"""Offline tests for the CVE-2026-145930 gate in base/kubernetes/registry-mirror-config.yaml.

While base/kubernetes/tls-mitigation.yaml is deployed, registry-mirror-config keeps
the node-init.osdc.io/registry-mirror startup taint until tls-mitigation has written
its per-boot marker. This file outlives tls-mitigation and its tests, so retiring
the mitigation cannot remove one side of the gate without the other.
"""

from __future__ import annotations

import select
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

_KUBERNETES = Path(__file__).resolve().parents[2]
_MIRROR = _KUBERNETES / "registry-mirror-config.yaml"
_TLS = _KUBERNETES / "tls-mitigation.yaml"
_KUSTOMIZATION = _KUBERNETES / "kustomization.yaml"

MARKER = "/run/osdc-tls-mitigation/verified"
TAINT = "node-init.osdc.io/registry-mirror"
MOUNT = {"name": "tls-mitigation-marker", "mountPath": "/run/osdc-tls-mitigation", "readOnly": True}
VOLUME = {
    "name": "tls-mitigation-marker",
    "hostPath": {"path": "/run/osdc-tls-mitigation", "type": "DirectoryOrCreate"},
}


def _pod_spec(manifest: Path) -> dict:
    (ds,) = [d for d in yaml.safe_load_all(manifest.read_text()) if d and d["kind"] == "DaemonSet"]
    return ds["spec"]["template"]["spec"]


def _init() -> dict:
    (init,) = _pod_spec(_MIRROR)["initContainers"]
    return init


def _tls_deployed() -> bool:
    return "tls-mitigation.yaml" in yaml.safe_load(_KUSTOMIZATION.read_text())["resources"]


needs_gate = pytest.mark.skipif(MARKER not in _init()["args"][0], reason="registry-mirror-config has no tls gate")


def test_gate_exists_exactly_while_tls_mitigation_is_deployed() -> None:
    # A wait with no tls-mitigation behind it keeps every new node tainted;
    # tls-mitigation without the wait gates nothing.
    deployed = _tls_deployed()
    assert (MARKER in _init()["args"][0]) == deployed
    assert (MOUNT in _init()["volumeMounts"]) == deployed
    assert (VOLUME in _pod_spec(_MIRROR)["volumes"]) == deployed


@needs_gate
def test_wait_sits_between_configuring_and_removing_the_taint() -> None:
    args = _init()["args"][0]
    assert args.index("/scripts/configure-mirrors.sh") < args.index(MARKER) < args.index("taint_remover.py")


@needs_gate
def test_runs_on_the_same_nodes_as_tls_mitigation() -> None:
    mirror, tls = _pod_spec(_MIRROR), _pod_spec(_TLS)
    assert (mirror["nodeSelector"], mirror["tolerations"]) == (tls["nodeSelector"], tls["tolerations"])


@pytest.fixture
def start_gate(tmp_path: Path) -> Iterator[Callable[[], subprocess.Popen[str]]]:
    """Run the real init command with the mirror script, marker and remover moved under tmp_path."""
    procs: list[subprocess.Popen[str]] = []
    remover = tmp_path / "remover"
    remover.write_text('#!/bin/bash\necho "$*" >removed\n')
    remover.chmod(0o755)
    command = (
        _init()["args"][0]
        .replace("/scripts/configure-mirrors.sh", "true")
        .replace(MARKER, "./verified")
        .replace("python3 /scripts/taint-remover/taint_remover.py", "./remover")
        .replace("sleep 2", "sleep 0.1")
    )

    def start() -> subprocess.Popen[str]:
        proc = subprocess.Popen(["bash", "-c", command], cwd=tmp_path, stdout=subprocess.PIPE, text=True)
        procs.append(proc)
        return proc

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


@needs_gate
def test_marker_present_removes_the_taint(tmp_path: Path, start_gate: Callable[[], subprocess.Popen[str]]) -> None:
    (tmp_path / "verified").touch()
    assert start_gate().wait(timeout=10) == 0
    assert (tmp_path / "removed").read_text() == f"{TAINT}\n"


@needs_gate
def test_taint_stays_until_the_marker_appears(tmp_path: Path, start_gate: Callable[[], subprocess.Popen[str]]) -> None:
    proc = start_gate()
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], 10)
    assert ready, "the wait printed nothing"
    assert "Waiting 0s for tls-mitigation" in proc.stdout.readline()
    assert proc.poll() is None
    assert not (tmp_path / "removed").exists()
    (tmp_path / "verified").touch()
    assert proc.wait(timeout=10) == 0
    assert (tmp_path / "removed").read_text() == f"{TAINT}\n"
