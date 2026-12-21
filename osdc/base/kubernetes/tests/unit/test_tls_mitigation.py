"""Offline tests for base/kubernetes/tls-mitigation.yaml and its disable-tls.sh script.

The script runs against a temporary root (TLS_MITIGATION_ROOT) with stub
modprobe, lsmod and uname commands first on PATH.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

_OSDC = Path(__file__).resolve().parents[4]
_MANIFEST = _OSDC / "base" / "kubernetes" / "tls-mitigation.yaml"
_KUSTOMIZATION = _OSDC / "base" / "kubernetes" / "kustomization.yaml"
_MIRROR = _OSDC / "base" / "kubernetes" / "registry-mirror-config.yaml"
sys.path.insert(0, str(_OSDC / "scripts" / "python"))

from daemonset_overhead import discover_daemonsets  # noqa: E402

KERNEL = "6.12.115-140.210.amzn2023.x86_64"
OVERRIDE = "install tls /bin/false"
TLS_KO = f"/lib/modules/{KERNEL}/kernel/net/tls/tls.ko"
ANNOTATION = "tls-mitigation.osdc.io/script-sha256"
MARKER = "/run/osdc-tls-mitigation/verified"
LSMOD_HEADER = "Module                  Size  Used by\n"
NO_TLS_LSMOD = LSMOD_HEADER + "overlay               200704  12\n"


def _docs(manifest: Path = _MANIFEST) -> list[dict]:
    return [d for d in yaml.safe_load_all(manifest.read_text()) if d]


def _doc(kind: str, manifest: Path = _MANIFEST) -> dict:
    matches = [d for d in _docs(manifest) if d["kind"] == kind]
    assert len(matches) == 1, f"expected one {kind}, found {len(matches)}"
    return matches[0]


def _pod_spec() -> dict:
    return _doc("DaemonSet")["spec"]["template"]["spec"]


def _script() -> str:
    return _doc("ConfigMap")["data"]["disable-tls.sh"]


def _annotation() -> str:
    return _doc("DaemonSet")["spec"]["template"]["metadata"]["annotations"][ANNOTATION]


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

    def test_init_container_runs_checked_script_in_host_mount_namespace(self) -> None:
        (init,) = _pod_spec()["initContainers"]
        assert init["name"] == "disable-tls"
        assert init["securityContext"] == {"privileged": True}
        assert "cp /scripts/disable-tls.sh /tmp/disable-tls.sh" in init["args"][0]
        assert 'echo "${SCRIPT_SHA256}  /tmp/disable-tls.sh" | sha256sum -c -' in init["args"][0]
        assert "nsenter -t 1 -m -- /bin/bash < /tmp/disable-tls.sh" in init["args"][0]
        assert "taint_remover" not in init["args"][0]
        # Downward API only: nothing can set TLS_MITIGATION_ROOT on a node.
        assert {e["name"]: e["valueFrom"]["fieldRef"]["fieldPath"] for e in init["env"]} == {
            "NODE_NAME": "spec.nodeName",
            "SCRIPT_SHA256": f"metadata.annotations['{ANNOTATION}']",
        }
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
        expected = hashlib.sha256(_script().encode()).hexdigest()
        assert _annotation() == expected, (
            f"disable-tls.sh changed: set the DaemonSet pod template annotation {ANNOTATION} to {expected}"
        )

    def test_images_pinned_by_digest(self) -> None:
        spec = _pod_spec()
        for container in spec["initContainers"] + spec["containers"]:
            assert re.fullmatch(r"[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}", container["image"]), container["image"]

    def test_script_blocks_tls_only(self) -> None:
        install_lines = [line.strip() for line in _script().splitlines() if line.strip().startswith("install ")]
        assert install_lines == [OVERRIDE]
        assert not [line for line in _script().splitlines() if line.strip().startswith("blacklist ")]

    def test_kustomization_lists_manifest_without_transformers(self) -> None:
        kustomization = yaml.safe_load(_KUSTOMIZATION.read_text())
        assert "tls-mitigation.yaml" in kustomization["resources"]
        # No patches, generators or other transformers: the manual rollout applies this file and
        # registry-mirror-config.yaml alone.
        assert set(kustomization) <= {"apiVersion", "kind", "resources"}

    def test_overhead_discovered(self) -> None:
        found = {d.name: d for d in discover_daemonsets(_OSDC, include_eks_addons=False, include_helm=False)}
        ds = found["tls-mitigation"]
        assert (ds.cpu_millicores, ds.memory_mib, ds.gpu_only) == (10, 32, False)


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum")
class TestInitCommand:
    """The init container's own command, its paths moved to relative ones under tmp_path."""

    def run(self, tmp_path: Path, mounted: str, sha: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        (tmp_path / "mounted.sh").write_text(mounted)
        nsenter = tmp_path / "nsenter"
        nsenter.write_text("#!/bin/bash\ncat >ran.sh\n")
        nsenter.chmod(0o755)
        command = (
            _pod_spec()["initContainers"][0]["args"][0]
            .replace("/tmp/disable-tls.sh", "./copy.sh")
            .replace("/scripts/disable-tls.sh", "./mounted.sh")
            .replace("/proc/1/root/usr/bin/nsenter", "./nsenter")
        )
        env = {**os.environ, "SCRIPT_SHA256": sha}
        result = subprocess.run(
            ["bash", "-c", command], cwd=tmp_path, capture_output=True, text=True, env=env, timeout=30, check=False
        )
        return result, tmp_path / "ran.sh"

    def test_current_script_runs(self, tmp_path: Path) -> None:
        result, ran = self.run(tmp_path, _script(), _annotation())
        assert result.returncode == 0, result.stdout + result.stderr
        assert ran.read_text() == _script()

    def test_stale_mounted_script_never_runs(self, tmp_path: Path) -> None:
        result, ran = self.run(tmp_path, _script() + "# older\n", _annotation())
        assert result.returncode != 0
        assert "does not match this pod's script-sha256 annotation" in result.stderr
        assert "Replacing the node does not fix this" in result.stderr
        assert not ran.exists()

    def test_missing_hash_never_runs(self, tmp_path: Path) -> None:
        result, ran = self.run(tmp_path, _script(), "")
        assert result.returncode != 0
        assert not ran.exists()


# ============================================================================
# The gate: registry-mirror-config keeps its startup taint until the marker exists
# ============================================================================


def _mirror_spec() -> dict:
    return _doc("DaemonSet", _MIRROR)["spec"]["template"]["spec"]


class TestRegistryMirrorGate:
    def test_gate_in_lockstep_with_tls_mitigation(self) -> None:
        (init,) = _mirror_spec()["initContainers"]
        args = init["args"][0]
        tls_deployed = "tls-mitigation.yaml" in yaml.safe_load(_KUSTOMIZATION.read_text())["resources"]
        # A wait with no tls-mitigation behind it would keep every new node tainted.
        assert (MARKER in args) == tls_deployed
        if tls_deployed:
            assert args.index("/scripts/configure-mirrors.sh") < args.index(MARKER) < args.index("taint_remover.py")
            assert {"name": "tls-mitigation-marker", "mountPath": "/run/osdc-tls-mitigation", "readOnly": True} in (
                init["volumeMounts"]
            )
            assert {
                "name": "tls-mitigation-marker",
                "hostPath": {"path": "/run/osdc-tls-mitigation", "type": "DirectoryOrCreate"},
            } in _mirror_spec()["volumes"]

    def test_runs_on_the_same_nodes_as_tls_mitigation(self) -> None:
        mirror, tls = _mirror_spec(), _pod_spec()
        assert (mirror["nodeSelector"], mirror["tolerations"]) == (tls["nodeSelector"], tls["tolerations"])

    def _start(self, tmp_path: Path) -> subprocess.Popen[str]:
        remover = tmp_path / "remover"
        remover.write_text('#!/bin/bash\necho "$*" >removed\n')
        remover.chmod(0o755)
        command = (
            _mirror_spec()["initContainers"][0]["args"][0]
            .replace("/scripts/configure-mirrors.sh", "true")
            .replace(MARKER, "./verified")
            .replace("python3 /scripts/taint-remover/taint_remover.py", "./remover")
            .replace("sleep 2", "sleep 0.1")
        )
        return subprocess.Popen(["bash", "-c", command], cwd=tmp_path, stdout=subprocess.PIPE, text=True)

    def test_marker_present_removes_the_taint(self, tmp_path: Path) -> None:
        (tmp_path / "verified").touch()
        proc = self._start(tmp_path)
        assert proc.wait(timeout=10) == 0
        assert (tmp_path / "removed").read_text() == "node-init.osdc.io/registry-mirror\n"

    def test_taint_stays_until_the_marker_appears(self, tmp_path: Path) -> None:
        proc = self._start(tmp_path)
        try:
            time.sleep(1)
            assert proc.poll() is None
            assert not (tmp_path / "removed").exists()
            (tmp_path / "verified").touch()
            assert proc.wait(timeout=10) == 0
        finally:
            proc.kill()
        assert "Waiting 0s for tls-mitigation" in proc.stdout.read()
        assert (tmp_path / "removed").read_text() == "node-init.osdc.io/registry-mirror\n"


# ============================================================================
# disable-tls.sh
# ============================================================================

# --show-depends output follows kmod 31: a softdep on tls wins over its install
# rule, and `blacklist tls` empties alias lookups. STUB_DEPENDS_<name> replaces
# the output for one name (tcp-ulp-tls is spelled tcp_ulp_tls there);
# STUB_DEPENDS_FAIL names one that fails; STUB_LOAD_LATE loads tls mid-run.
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
    echo "blacklist floppy"
    ;;
  --show-depends)
    if [ "${{STUB_DEPENDS_FAIL:-}}" = "$2" ]; then exit 1; fi
    if [ -n "${{STUB_LOAD_LATE:-}}" ] && [ "$2" = tcp-ulp-tls ]; then echo "tls 155648 0" >>"$STUB_LSMOD"; fi
    override="STUB_DEPENDS_${{2//-/_}}"
    if [ -n "${{!override:-}}" ]; then
      printf '%b\\n' "${{!override}}"
    elif [ "$2" = tcp-ulp-tls ] && config | grep -qx 'blacklist tls'; then
      :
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
        self.marker = self.root / MARKER.lstrip("/")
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


def _assert_fails(node: Node, result: subprocess.CompletedProcess[str], message: str) -> None:
    assert result.returncode != 0, result.stdout
    assert message in result.stderr, result.stderr
    assert not node.marker.exists()


class TestScriptMitigates:
    def test_fresh_node(self, node: Node) -> None:
        result = node.run(NODE_NAME="ip-10-0-0-1.ec2.internal")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Node: ip-10-0-0-1.ec2.internal" in result.stdout
        assert OVERRIDE in node.conf.read_text().splitlines()
        assert stat.S_IMODE(node.conf.stat().st_mode) == 0o644
        assert node.leftovers() == []
        assert "modprobe refuses tls." in result.stdout
        assert "modprobe refuses tcp-ulp-tls." in result.stdout
        assert "tls mitigation verified" in result.stdout
        assert node.marker.is_file()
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
            "blacklist tl*",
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

    def test_blacklisted_alias_loads_nothing(self, node: Node) -> None:
        node.add_rule("blacklist tls")
        result = node.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "modprobe refuses tls." in result.stdout
        assert "modprobe loads nothing for tcp-ulp-tls (blacklist tls)." in result.stdout

    def test_dependency_loaded_before_the_refusal_allowed(self, node: Node) -> None:
        result = node.run(STUB_DEPENDS_tls=f"insmod /lib/modules/{KERNEL}/kernel/lib/crc16.ko \ninstall /bin/false ")
        assert result.returncode == 0, result.stdout + result.stderr


class TestScriptFailsClosed:
    @pytest.mark.parametrize("row", ["tls 155648 0", "tls 155648 3", "tls 155648 1 bonding", "tls 155648 1 mlx5_core"])
    def test_loaded_tls_is_never_unloaded(self, node: Node, row: str) -> None:
        node.lsmod.write_text(LSMOD_HEADER + row + "\n")
        node.marker.parent.mkdir(parents=True)
        node.marker.touch()
        result = node.run()
        _assert_fails(node, result, f"tls is already loaded (lsmod: '{row}')")
        assert "kubectl delete node" in result.stderr
        assert "terminate the EC2 instance in its ASG" in result.stderr
        assert OVERRIDE in node.conf.read_text().splitlines()
        _assert_never_unloads(node)

    def test_loaded_tls_reported_before_missing_modules_builtin(self, node: Node) -> None:
        node.lsmod.write_text(LSMOD_HEADER + "tls 155648 1 bonding\n")
        node.builtin.unlink()
        _assert_fails(node, node.run(), "tls is already loaded (lsmod: 'tls 155648 1 bonding')")

    def test_tls_loaded_during_verification(self, node: Node) -> None:
        result = node.run(STUB_LOAD_LATE="1")
        assert "modprobe refuses tcp-ulp-tls." in result.stdout
        _assert_fails(node, result, "tls is already loaded (lsmod: 'tls 155648 0')")
        assert "tls mitigation verified" not in result.stdout

    def test_sys_module_present_while_lsmod_omits_it(self, node: Node) -> None:
        node.sys_tls.mkdir(parents=True)
        _assert_fails(node, node.run(), "/sys/module/tls is present")

    # The last case has no newline after its final line.
    @pytest.mark.parametrize(
        "entry", ["kernel/net/tls/tls.ko\n", "kernel/net/tls/tls.ko.zst\n", "kernel/net/tls/tls.ko"]
    )
    def test_built_in(self, node: Node, entry: str) -> None:
        node.builtin.write_text(f"kernel/fs/ext4/ext4.ko\n{entry}")
        _assert_fails(node, node.run(), "built into kernel")

    def test_missing_modules_builtin(self, node: Node) -> None:
        node.builtin.unlink()
        _assert_fails(node, node.run(), "modules.builtin not found")

    def test_override_missing_from_showconfig(self, node: Node) -> None:
        node.bin.joinpath("modprobe").write_text('#!/bin/bash\necho "alias tcp-ulp-tls tls"\n')
        _assert_fails(node, node.run(), "does not hold 'install tls /bin/false'")

    @pytest.mark.parametrize(
        ("rule", "message"),
        [
            *[
                (rule, f"another tls install rule: '{rule}'")
                for rule in (
                    "install tls /bin/true",
                    "install tl[s] /sbin/modprobe --ignore-install tls",
                    "install tl* /bin/true",
                    "install tcp_ulp_tls /bin/true",
                    "install tcp-ulp-tls /bin/true",
                )
            ],
            *[
                (rule, f"tls softdep rule, which overrides the install block: '{rule}'")
                for rule in ("softdep tls pre: crc16", "softdep tl* post: crc16", "softdep tcp_ulp_tls post: crc16")
            ],
        ],
    )
    def test_rule_defeats_the_override(self, node: Node, rule: str, message: str) -> None:
        node.add_rule(rule)
        _assert_fails(node, node.run(), message)

    @pytest.mark.parametrize(
        ("env", "message"),
        [
            ({"STUB_DEPENDS_tls": f"insmod {TLS_KO} "}, f"--show-depends tls would load tls: 'insmod {TLS_KO} '"),
            ({"STUB_DEPENDS_tls": f"insmod {TLS_KO}.zst "}, f"would load tls: 'insmod {TLS_KO}.zst '"),
            ({"STUB_DEPENDS_tcp_ulp_tls": f"insmod {TLS_KO} "}, "--show-depends tcp-ulp-tls would load tls"),
            ({"STUB_DEPENDS_tcp_ulp_tls": "install /bin/true "}, "runs another install command: 'install /bin/true '"),
            (
                {"STUB_DEPENDS_tcp_ulp_tls": "install /bin/false x=1 "},
                "runs another install command: 'install /bin/false x=1 '",
            ),
            (
                {"STUB_DEPENDS_tcp_ulp_tls": f"insmod /lib/modules/{KERNEL}/kernel/drivers/net/dummy.ko "},
                "--show-depends tcp-ulp-tls does not run 'install /bin/false'",
            ),
            ({"STUB_DEPENDS_tcp_ulp_tls": " "}, "--show-depends tcp-ulp-tls does not run 'install /bin/false'"),
            ({"STUB_DEPENDS_FAIL": "tls"}, "modprobe --show-depends tls failed"),
            ({"STUB_DEPENDS_FAIL": "tcp-ulp-tls"}, "modprobe --show-depends tcp-ulp-tls failed"),
            ({"STUB_SHOWCONFIG_FAIL": "1"}, "modprobe --showconfig failed"),
        ],
    )
    def test_effective_resolution_not_refused(self, node: Node, env: dict[str, str], message: str) -> None:
        _assert_fails(node, node.run(**env), message)

    @pytest.mark.parametrize(
        ("rule", "env", "name"),
        [
            ("blacklist tls", {"STUB_DEPENDS_tls": " "}, "tls"),
            (
                "blacklist tls",
                {"STUB_DEPENDS_tcp_ulp_tls": f"insmod /lib/modules/{KERNEL}/kernel/drivers/net/dummy.ko "},
                "tcp-ulp-tls",
            ),
            ("blacklist tl*", {"STUB_DEPENDS_tcp_ulp_tls": " "}, "tcp-ulp-tls"),
            ("blacklist tls extra", {"STUB_DEPENDS_tcp_ulp_tls": " "}, "tcp-ulp-tls"),
        ],
    )
    def test_blacklist_excuses_only_an_empty_alias_lookup(
        self, node: Node, rule: str, env: dict[str, str], name: str
    ) -> None:
        node.add_rule(rule)
        _assert_fails(node, node.run(**env), f"--show-depends {name} does not run 'install /bin/false'")

    def test_lsmod_fails(self, node: Node) -> None:
        node.bin.joinpath("lsmod").write_text("#!/bin/bash\nexit 1\n")
        _assert_fails(node, node.run(), "lsmod failed")

    def test_override_path_is_directory(self, node: Node) -> None:
        node.conf.mkdir(parents=True)
        _assert_fails(node, node.run(), "is a directory")
