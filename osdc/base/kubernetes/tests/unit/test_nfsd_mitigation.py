"""Offline tests for base/kubernetes/nfsd-mitigation.yaml and its disable-nfsd.sh script.

The script runs against a temporary root (NFSD_MITIGATION_ROOT) with stub
modprobe, lsmod and uname commands first on PATH.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_OSDC = Path(__file__).resolve().parents[4]
_MANIFEST = _OSDC / "base" / "kubernetes" / "nfsd-mitigation.yaml"
_KUSTOMIZATION = _OSDC / "base" / "kubernetes" / "kustomization.yaml"
sys.path.insert(0, str(_OSDC / "scripts" / "python"))

from daemonset_overhead import discover_daemonsets  # noqa: E402

KERNEL = "6.12.115-140.210.amzn2023.x86_64"
OVERRIDE = "install nfsd /bin/false"
NFSD_LSMOD = "Module                  Size  Used by\nnfsd                  999424  0\nsunrpc 700416  1 nfsd\n"
NO_NFSD_LSMOD = "Module                  Size  Used by\noverlay               200704  12\n"


def _docs() -> list[dict]:
    return [d for d in yaml.safe_load_all(_MANIFEST.read_text()) if d]


def _doc(kind: str) -> dict:
    matches = [d for d in _docs() if d["kind"] == kind]
    assert len(matches) == 1, f"expected one {kind}, found {len(matches)}"
    return matches[0]


def _pod_spec() -> dict:
    return _doc("DaemonSet")["spec"]["template"]["spec"]


def _script() -> str:
    return _doc("ConfigMap")["data"]["disable-nfsd.sh"]


# ============================================================================
# Manifest
# ============================================================================


class TestManifest:
    def test_only_configmap_and_daemonset(self) -> None:
        assert sorted(d["kind"] for d in _docs()) == ["ConfigMap", "DaemonSet"]

    def test_pod_has_no_taint_plumbing(self) -> None:
        spec = _pod_spec()
        assert spec["automountServiceAccountToken"] is False
        assert spec["hostPID"] is True
        assert "hostNetwork" not in spec
        assert "serviceAccountName" not in spec
        assert "nodeSelector" not in spec
        assert spec["priorityClassName"] == "system-node-critical"
        assert spec["tolerations"] == [{"operator": "Exists"}]
        assert [v["name"] for v in spec["volumes"]] == ["scripts"]
        assert spec["volumes"][0]["configMap"]["name"] == "nfsd-mitigation-script"

    def test_init_container_runs_script_in_host_mount_namespace(self) -> None:
        (init,) = _pod_spec()["initContainers"]
        assert init["name"] == "disable-nfsd"
        assert init["securityContext"] == {"privileged": True}
        assert "nsenter -t 1 -m -- /bin/bash < /scripts/disable-nfsd.sh" in init["args"][0]
        assert "taint_remover" not in init["args"][0]
        assert "env" not in init
        assert "envFrom" not in init
        assert [m["name"] for m in init["volumeMounts"]] == ["scripts"]

    def test_sleep_container_is_unprivileged(self) -> None:
        (sleep,) = _pod_spec()["containers"]
        assert sleep["securityContext"] == {
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "runAsGroup": 65534,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        assert sleep["resources"]["requests"] == {"cpu": "10m", "memory": "32Mi"}

    def test_script_hash_annotation_matches_script(self) -> None:
        annotations = _doc("DaemonSet")["spec"]["template"]["metadata"]["annotations"]
        expected = hashlib.sha256(_script().encode()).hexdigest()
        assert annotations["nfsd-mitigation.osdc.io/script-sha256"] == expected, (
            "disable-nfsd.sh changed: set the DaemonSet pod template annotation "
            f"nfsd-mitigation.osdc.io/script-sha256 to {expected}"
        )

    def test_images_pinned_by_digest(self) -> None:
        spec = _pod_spec()
        for container in spec["initContainers"] + spec["containers"]:
            assert re.fullmatch(r"[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}", container["image"]), container["image"]

    def test_script_blocks_nfsd_only(self) -> None:
        install_lines = [line.strip() for line in _script().splitlines() if line.strip().startswith("install ")]
        assert install_lines == [OVERRIDE]
        for module in ("sunrpc", "lockd", "grace", "nfs", "nfsv4"):
            assert not re.search(rf"\b(install|blacklist)\s+{module}\b", _script())

    def test_kustomization_lists_manifest_without_transformers(self) -> None:
        kustomization = yaml.safe_load(_KUSTOMIZATION.read_text())
        assert "nfsd-mitigation.yaml" in kustomization["resources"]
        transformer_keys = {
            "patches",
            "patchesStrategicMerge",
            "patchesJson6902",
            "images",
            "namePrefix",
            "nameSuffix",
            "namespace",
            "commonLabels",
            "commonAnnotations",
            "labels",
            "replacements",
            "transformers",
            "generators",
            "configMapGenerator",
            "secretGenerator",
        }
        assert not transformer_keys & kustomization.keys()

    def test_overhead_discovered(self) -> None:
        found = {d.name: d for d in discover_daemonsets(_OSDC, include_eks_addons=False, include_helm=False)}
        ds = found["nfsd-mitigation"]
        assert (ds.cpu_millicores, ds.memory_mib, ds.gpu_only) == (10, 32, False)


# ============================================================================
# disable-nfsd.sh
# ============================================================================

_MODPROBE_STUB = """#!/bin/bash
echo "$*" >>"$STUB_LOG"
case "$1" in
  -r)
    if [ "${STUB_UNLOAD:-ok}" = ok ]; then
      rm -rf "$NFSD_MITIGATION_ROOT/sys/module/nfsd"
      exit 0
    fi
    echo "modprobe: FATAL: Module nfsd is in use." >&2
    exit 1
    ;;
  --showconfig)
    if [ -n "${STUB_SHOWCONFIG_FAIL:-}" ]; then exit 1; fi
    cat "$NFSD_MITIGATION_ROOT"/etc/modprobe.d/*.conf 2>/dev/null | grep -v '^#' || true
    echo "alias fs-nfsd nfsd"
    ;;
esac
"""

_LSMOD_STUB = """#!/bin/bash
cat "$STUB_LSMOD"
"""

_UNAME_STUB = f"""#!/bin/bash
echo {KERNEL}
"""


class Node:
    """A temporary host root with stub commands, and a way to run the script on it."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "modprobe.log"
        self.lsmod = tmp_path / "lsmod.txt"
        self.modprobe_d = self.root / "etc" / "modprobe.d"
        self.conf = self.modprobe_d / "disable-nfsd.conf"
        self.sys_nfsd = self.root / "sys" / "module" / "nfsd"
        self.builtin = self.root / "lib" / "modules" / KERNEL / "modules.builtin"
        self.bin.mkdir()
        for name, body in (("modprobe", _MODPROBE_STUB), ("lsmod", _LSMOD_STUB), ("uname", _UNAME_STUB)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.builtin.parent.mkdir(parents=True)
        self.builtin.write_text("kernel/fs/ext4/ext4.ko\nkernel/fs/knfsd.ko\n")
        self.lsmod.write_text(NO_NFSD_LSMOD)
        self.log.write_text("")

    def load_nfsd(self) -> None:
        self.lsmod.write_text(NFSD_LSMOD)
        self.sys_nfsd.mkdir(parents=True)

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        full_env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NFSD_MITIGATION_ROOT": str(self.root),
            "STUB_LOG": str(self.log),
            "STUB_LSMOD": str(self.lsmod),
            **env,
        }
        return subprocess.run(
            ["bash", "-c", _script()], capture_output=True, text=True, env=full_env, timeout=30, check=False
        )

    def modprobe_calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def leftovers(self) -> list[str]:
        return sorted(p.name for p in self.modprobe_d.iterdir() if p.name != "disable-nfsd.conf")


@pytest.fixture
def node(tmp_path: Path) -> Node:
    return Node(tmp_path)


def _assert_not_forced(node: Node) -> None:
    for call in node.modprobe_calls():
        assert "-f" not in call.split()
        assert "--force" not in call


class TestScriptMitigates:
    def test_fresh_node(self, node: Node) -> None:
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert OVERRIDE in node.conf.read_text().splitlines()
        assert stat.S_IMODE(node.conf.stat().st_mode) == 0o644
        assert node.leftovers() == []
        assert "nfsd mitigation verified" in result.stdout

    def test_rerun_leaves_file_untouched(self, node: Node) -> None:
        assert node.run().returncode == 0
        before = node.conf.stat()
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        after = node.conf.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        assert "is up to date" in result.stdout

    def test_drifted_file_rewritten(self, node: Node) -> None:
        assert node.run().returncode == 0
        expected = node.conf.read_text()
        node.conf.write_text("install nfsd /bin/true\n")
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert node.conf.read_text() == expected
        assert node.leftovers() == []

    def test_symlinked_file_replaced(self, node: Node, tmp_path: Path) -> None:
        target = tmp_path / "elsewhere.conf"
        target.write_text("install nfsd /bin/false\n")
        node.modprobe_d.mkdir(parents=True)
        node.conf.symlink_to(target)
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert not node.conf.is_symlink()
        assert target.read_text() == "install nfsd /bin/false\n"

    @pytest.mark.parametrize(
        "rule",
        [
            "install nfs /bin/true",
            "install nfsv4 /bin/true",
            "install nfs[d] /bin/false",
            # fnmatch(3) reads extglob syntax literally, so kmod never applies these to nfsd.
            "install !(foo) /bin/true",
            "install @(nfsd) /bin/true",
        ],
    )
    def test_unrelated_or_blocking_install_rule_allowed(self, node: Node, rule: str) -> None:
        node.modprobe_d.mkdir(parents=True)
        (node.modprobe_d / "00-nfs.conf").write_text(f"{rule}\n")
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr

    def test_loaded_and_unloadable(self, node: Node) -> None:
        node.load_nfsd()
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "-r nfsd" in node.modprobe_calls()
        assert not node.sys_nfsd.exists()
        _assert_not_forced(node)


class TestScriptFailsClosed:
    def test_loaded_and_in_use(self, node: Node) -> None:
        node.load_nfsd()
        result = node.run(STUB_UNLOAD="fail")
        assert result.returncode != 0
        assert "could not be unloaded" in result.stderr
        assert "Never force-unload nfsd" in result.stderr
        _assert_not_forced(node)

    @pytest.mark.parametrize("entry", ["kernel/fs/nfsd/nfsd.ko", "kernel/fs/nfsd/nfsd.ko.zst"])
    def test_built_in(self, node: Node, entry: str) -> None:
        node.builtin.write_text(f"kernel/fs/ext4/ext4.ko\n{entry}\n")
        result = node.run()
        assert result.returncode != 0
        assert "built into kernel" in result.stderr

    def test_built_in_last_line_without_newline(self, node: Node) -> None:
        node.builtin.write_text("kernel/fs/ext4/ext4.ko\nkernel/fs/nfsd/nfsd.ko")
        result = node.run()
        assert result.returncode != 0
        assert "built into kernel" in result.stderr

    def test_missing_modules_builtin(self, node: Node) -> None:
        node.builtin.unlink()
        result = node.run()
        assert result.returncode != 0
        assert "modules.builtin not found" in result.stderr

    def test_sys_module_still_present(self, node: Node) -> None:
        node.sys_nfsd.mkdir(parents=True)
        result = node.run()
        assert result.returncode != 0
        assert "/sys/module/nfsd is present" in result.stderr

    def test_override_missing_from_showconfig(self, node: Node) -> None:
        node.bin.joinpath("modprobe").write_text('#!/bin/bash\necho "alias fs-nfsd nfsd"\n')
        result = node.run()
        assert result.returncode != 0
        assert "does not hold 'install nfsd /bin/false'" in result.stderr

    def test_override_shadowed(self, node: Node) -> None:
        node.modprobe_d.mkdir(parents=True)
        (node.modprobe_d / "00-nfs.conf").write_text("install nfsd /bin/true\n")
        result = node.run()
        assert result.returncode != 0
        assert "another nfsd install rule" in result.stderr

    @pytest.mark.parametrize(
        "rule",
        [
            "install nfs[d] /sbin/modprobe --ignore-install nfsd",
            "install nfs* /bin/true",
            "install fs_nfsd /bin/true",
            "install fs-nfsd /bin/true",
        ],
    )
    def test_override_shadowed_by_pattern_or_alias(self, node: Node, rule: str) -> None:
        node.modprobe_d.mkdir(parents=True)
        (node.modprobe_d / "00-nfs.conf").write_text(f"{rule}\n")
        result = node.run()
        assert result.returncode != 0
        assert f"another nfsd install rule: '{rule}'" in result.stderr

    def test_showconfig_fails(self, node: Node) -> None:
        result = node.run(STUB_SHOWCONFIG_FAIL="1")
        assert result.returncode != 0
        assert "modprobe --showconfig failed" in result.stderr

    def test_lsmod_fails(self, node: Node) -> None:
        node.bin.joinpath("lsmod").write_text("#!/bin/bash\nexit 1\n")
        result = node.run()
        assert result.returncode != 0
        assert "lsmod failed" in result.stderr

    def test_override_path_is_directory(self, node: Node) -> None:
        node.conf.mkdir(parents=True)
        result = node.run()
        assert result.returncode != 0
        assert "is a directory" in result.stderr
