"""Offline tests for base/kubernetes/tls-mitigation.yaml and its disable-tls.sh script.

The script runs against a temporary root (TLS_MITIGATION_ROOT) with stub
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
_MANIFEST = _OSDC / "base" / "kubernetes" / "tls-mitigation.yaml"
_KUSTOMIZATION = _OSDC / "base" / "kubernetes" / "kustomization.yaml"
sys.path.insert(0, str(_OSDC / "scripts" / "python"))

from daemonset_overhead import discover_daemonsets  # noqa: E402

KERNEL = "6.12.115-140.210.amzn2023.x86_64"
OVERRIDE = "install tls /bin/false"
TLS_KO = f"/lib/modules/{KERNEL}/kernel/net/tls/tls.ko"
LSMOD_HEADER = "Module                  Size  Used by\n"
NO_TLS_LSMOD = LSMOD_HEADER + "overlay               200704  12\n"


def _docs() -> list[dict]:
    return [d for d in yaml.safe_load_all(_MANIFEST.read_text()) if d]


def _doc(kind: str) -> dict:
    matches = [d for d in _docs() if d["kind"] == kind]
    assert len(matches) == 1, f"expected one {kind}, found {len(matches)}"
    return matches[0]


def _pod_spec() -> dict:
    return _doc("DaemonSet")["spec"]["template"]["spec"]


def _script() -> str:
    return _doc("ConfigMap")["data"]["disable-tls.sh"]


# ============================================================================
# Manifest
# ============================================================================


class TestManifest:
    def test_only_configmap_and_daemonset(self) -> None:
        assert sorted(d["kind"] for d in _docs()) == ["ConfigMap", "DaemonSet"]

    def test_pod_has_no_taint_plumbing_and_runs_on_linux_only(self) -> None:
        spec = _pod_spec()
        assert spec["automountServiceAccountToken"] is False
        assert spec["hostPID"] is True
        assert "hostNetwork" not in spec
        assert "serviceAccountName" not in spec
        assert spec["nodeSelector"] == {"kubernetes.io/os": "linux"}
        assert spec["priorityClassName"] == "system-node-critical"
        assert spec["tolerations"] == [{"operator": "Exists"}]
        assert [v["name"] for v in spec["volumes"]] == ["scripts"]
        assert spec["volumes"][0]["configMap"]["name"] == "tls-mitigation-script"

    def test_init_container_runs_script_in_host_mount_namespace(self) -> None:
        (init,) = _pod_spec()["initContainers"]
        assert init["name"] == "disable-tls"
        assert init["securityContext"] == {"privileged": True}
        assert "nsenter -t 1 -m -- /bin/bash < /scripts/disable-tls.sh" in init["args"][0]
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
        assert annotations["tls-mitigation.osdc.io/script-sha256"] == expected, (
            "disable-tls.sh changed: set the DaemonSet pod template annotation "
            f"tls-mitigation.osdc.io/script-sha256 to {expected}"
        )

    def test_images_pinned_by_digest(self) -> None:
        spec = _pod_spec()
        for container in spec["initContainers"] + spec["containers"]:
            assert re.fullmatch(r"[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}", container["image"]), container["image"]

    def test_script_blocks_tls_only(self) -> None:
        install_lines = [line.strip() for line in _script().splitlines() if line.strip().startswith("install ")]
        assert install_lines == [OVERRIDE]
        assert not re.search(r"\bblacklist\b", _script())

    def test_kustomization_lists_manifest_without_transformers(self) -> None:
        kustomization = yaml.safe_load(_KUSTOMIZATION.read_text())
        assert "tls-mitigation.yaml" in kustomization["resources"]
        # No patches, generators or other transformers: the manual rollout applies this file alone.
        assert set(kustomization) <= {"apiVersion", "kind", "resources"}

    def test_overhead_discovered(self) -> None:
        found = {d.name: d for d in discover_daemonsets(_OSDC, include_eks_addons=False, include_helm=False)}
        ds = found["tls-mitigation"]
        assert (ds.cpu_millicores, ds.memory_mib, ds.gpu_only) == (10, 32, False)


# ============================================================================
# disable-tls.sh
# ============================================================================

# --show-depends output follows kmod 31: a softdep on tls wins over its install
# rule. STUB_DEPENDS_<name> replaces the output for one name (tcp-ulp-tls is
# spelled tcp_ulp_tls there); STUB_DEPENDS_FAIL names one that fails.
_MODPROBE_STUB = f"""#!/bin/bash
echo "$*" >>"$STUB_LOG"
config() {{
  cat "$TLS_MITIGATION_ROOT"/etc/modprobe.d/*.conf 2>/dev/null | grep -v '^#' || true
}}
case "$1" in
  --showconfig)
    if [ -n "${{STUB_SHOWCONFIG_FAIL:-}}" ]; then exit 1; fi
    config
    echo "alias tcp-ulp-tls tls"
    echo "softdep ext4 pre: crc32c"
    echo "softdep cifs "
    ;;
  --show-depends)
    if [ "${{STUB_DEPENDS_FAIL:-}}" = "$2" ]; then exit 1; fi
    override="STUB_DEPENDS_${{2//-/_}}"
    if [ -n "${{!override:-}}" ]; then
      printf '%b\\n' "${{!override}}"
    elif config | grep -q '^softdep tls '; then
      echo "insmod /lib/modules/{KERNEL}/kernel/lib/crc16.ko "
      echo "insmod {TLS_KO} "
    elif config | grep -qx '{OVERRIDE}'; then
      echo "install /bin/false "
    else
      echo "insmod {TLS_KO} "
    fi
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
        self.conf = self.modprobe_d / "disable-tls.conf"
        self.sys_tls = self.root / "sys" / "module" / "tls"
        self.builtin = self.root / "lib" / "modules" / KERNEL / "modules.builtin"
        self.bin.mkdir()
        for name, body in (("modprobe", _MODPROBE_STUB), ("lsmod", _LSMOD_STUB), ("uname", _UNAME_STUB)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.builtin.parent.mkdir(parents=True)
        self.builtin.write_text("kernel/fs/ext4/ext4.ko\nkernel/net/tls_extra.ko\n")
        self.lsmod.write_text(NO_TLS_LSMOD)
        self.log.write_text("")

    def add_rule(self, rule: str) -> None:
        self.modprobe_d.mkdir(parents=True, exist_ok=True)
        (self.modprobe_d / "00-test.conf").write_text(f"{rule}\n")

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        full_env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TLS_MITIGATION_ROOT": str(self.root),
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
        return sorted(p.name for p in self.modprobe_d.iterdir() if p.name not in ("disable-tls.conf", "00-test.conf"))


@pytest.fixture
def node(tmp_path: Path) -> Node:
    return Node(tmp_path)


def _assert_never_unloads(node: Node) -> None:
    for call in node.modprobe_calls():
        assert call.split()[0] in ("--showconfig", "--show-depends"), call


class TestScriptMitigates:
    def test_fresh_node(self, node: Node) -> None:
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert OVERRIDE in node.conf.read_text().splitlines()
        assert stat.S_IMODE(node.conf.stat().st_mode) == 0o644
        assert node.leftovers() == []
        assert "modprobe refuses tls." in result.stdout
        assert "modprobe refuses tcp-ulp-tls." in result.stdout
        assert "tls mitigation verified" in result.stdout
        assert "--show-depends tls" in node.modprobe_calls()
        assert "--show-depends tcp-ulp-tls" in node.modprobe_calls()
        _assert_never_unloads(node)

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
        node.conf.write_text("install tls /bin/true\n")
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert node.conf.read_text() == expected
        assert node.leftovers() == []

    def test_symlinked_file_replaced(self, node: Node, tmp_path: Path) -> None:
        target = tmp_path / "elsewhere.conf"
        target.write_text("install tls /bin/false\n")
        node.modprobe_d.mkdir(parents=True)
        node.conf.symlink_to(target)
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert not node.conf.is_symlink()
        assert target.read_text() == "install tls /bin/false\n"

    @pytest.mark.parametrize(
        "rule",
        [
            "install bonding /bin/true",
            "install tls_sw /bin/true",
            "install tl[s] /bin/false",
            "softdep bonding pre: crc16",
            # fnmatch(3) reads extglob syntax literally, so kmod never applies these to tls.
            "install !(foo) /bin/true",
            "install @(tls) /bin/true",
            "softdep !(foo) pre: crc16",
        ],
    )
    def test_unrelated_or_blocking_rule_allowed(self, node: Node, rule: str) -> None:
        node.add_rule(rule)
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr

    def test_dependency_loaded_before_the_refusal_allowed(self, node: Node) -> None:
        result = node.run(STUB_DEPENDS_tls=f"insmod /lib/modules/{KERNEL}/kernel/lib/crc16.ko \ninstall /bin/false ")
        assert result.returncode == 0, result.stdout + result.stderr


class TestScriptFailsClosed:
    @pytest.mark.parametrize("row", ["tls 155648 0", "tls 155648 3", "tls 155648 1 bonding", "tls 155648 1 mlx5_core"])
    def test_loaded_tls_is_never_unloaded(self, node: Node, row: str) -> None:
        node.lsmod.write_text(LSMOD_HEADER + row + "\n")
        result = node.run()
        assert result.returncode != 0
        assert "tls is already loaded (lsmod: 'tls 155648" in result.stderr
        assert f"{row.split(maxsplit=2)[-1]}')" in result.stderr
        assert "Never unload tls in place" in result.stderr
        assert OVERRIDE in node.conf.read_text().splitlines()
        _assert_never_unloads(node)

    def test_sys_module_present_while_lsmod_omits_it(self, node: Node) -> None:
        node.sys_tls.mkdir(parents=True)
        result = node.run()
        assert result.returncode != 0
        assert "/sys/module/tls is present" in result.stderr

    # The last case has no newline after its final line.
    @pytest.mark.parametrize(
        "entry", ["kernel/net/tls/tls.ko\n", "kernel/net/tls/tls.ko.zst\n", "kernel/net/tls/tls.ko"]
    )
    def test_built_in(self, node: Node, entry: str) -> None:
        node.builtin.write_text(f"kernel/fs/ext4/ext4.ko\n{entry}")
        result = node.run()
        assert result.returncode != 0
        assert "built into kernel" in result.stderr

    def test_missing_modules_builtin(self, node: Node) -> None:
        node.builtin.unlink()
        result = node.run()
        assert result.returncode != 0
        assert "modules.builtin not found" in result.stderr

    def test_override_missing_from_showconfig(self, node: Node) -> None:
        node.bin.joinpath("modprobe").write_text('#!/bin/bash\necho "alias tcp-ulp-tls tls"\n')
        result = node.run()
        assert result.returncode != 0
        assert "does not hold 'install tls /bin/false'" in result.stderr

    @pytest.mark.parametrize(
        "rule",
        [
            "install tls /bin/true",
            "install tl[s] /sbin/modprobe --ignore-install tls",
            "install tl* /bin/true",
            "install tcp_ulp_tls /bin/true",
            "install tcp-ulp-tls /bin/true",
        ],
    )
    def test_override_shadowed_by_install_rule(self, node: Node, rule: str) -> None:
        node.add_rule(rule)
        result = node.run()
        assert result.returncode != 0
        assert f"another tls install rule: '{rule}'" in result.stderr

    @pytest.mark.parametrize(
        "rule",
        ["softdep tls pre: crc16", "softdep tl* post: crc16", "softdep tcp_ulp_tls post: crc16"],
    )
    def test_softdep_overrides_install_rule(self, node: Node, rule: str) -> None:
        node.add_rule(rule)
        result = node.run()
        assert result.returncode != 0
        assert f"tls softdep rule, which overrides the install block: '{rule}'" in result.stderr

    @pytest.mark.parametrize(
        ("name", "ko"),
        [("tls", TLS_KO), ("tcp_ulp_tls", TLS_KO), ("tls", TLS_KO + ".zst")],
    )
    def test_effective_resolution_loads_tls(self, node: Node, name: str, ko: str) -> None:
        result = node.run(**{f"STUB_DEPENDS_{name}": f"insmod {ko} "})
        assert result.returncode != 0
        assert f"would load tls: 'insmod {ko} '" in result.stderr

    @pytest.mark.parametrize("command", ["install /bin/true ", "install /bin/false x=1 "])
    def test_effective_resolution_runs_another_command(self, node: Node, command: str) -> None:
        result = node.run(STUB_DEPENDS_tcp_ulp_tls=command)
        assert result.returncode != 0
        assert f"--show-depends tcp-ulp-tls runs another install command: '{command}'" in result.stderr

    def test_alias_redirected_without_refusal(self, node: Node) -> None:
        result = node.run(STUB_DEPENDS_tcp_ulp_tls=f"insmod /lib/modules/{KERNEL}/kernel/drivers/net/dummy.ko ")
        assert result.returncode != 0
        assert "--show-depends tcp-ulp-tls does not run 'install /bin/false'" in result.stderr

    @pytest.mark.parametrize("name", ["tls", "tcp-ulp-tls"])
    def test_show_depends_fails(self, node: Node, name: str) -> None:
        result = node.run(STUB_DEPENDS_FAIL=name)
        assert result.returncode != 0
        assert f"modprobe --show-depends {name} failed" in result.stderr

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
