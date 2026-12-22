"""Shared fixtures for the tests of the sourced deploy helpers in scripts/.

The helpers are sourced in a bash subprocess under set -euo pipefail, like
the deploy scripts run them, with mock executables first on PATH. Every mock
appends its arguments to <name>.calls. A mock built with `responder` answers
from a scripted list of (rc, stdout, stderr) responses, the last repeating.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent

RESPONDER = """
R="{resp}"
cnt="$R/$key.count"
n=$(( $(cat "$cnt" 2>/dev/null || echo 0) + 1 ))
echo "$n" >"$cnt"
max=$(cat "$R/$key.max")
(( n > max )) && n=$max
cat "$R/$key.$n.out"
cat "$R/$key.$n.err" >&2
exit "$(cat "$R/$key.$n.rc")"
"""


class BashEnv:
    def __init__(self, tmp_path: Path, source: Path):
        self.tmp = tmp_path
        self.source = source
        self.bin = tmp_path / "bin"
        self.resp = tmp_path / "resp"
        self.scratch = tmp_path / "tmp"
        for d in (self.bin, self.resp, self.scratch):
            d.mkdir()
        self.env = {}

    def write_mock(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f'#!/usr/bin/env bash\necho "$*" >>"$0.calls"\n{body}')
        path.chmod(0o755)

    def responder(self, key: str) -> str:
        """Mock body tail that answers from the responses set for key."""
        return f"key={key}\n" + RESPONDER.format(resp=self.resp)

    def set(self, key: str, responses: list[tuple[int, str, str]]) -> None:
        for i, (rc, out, err) in enumerate(responses, start=1):
            (self.resp / f"{key}.{i}.rc").write_text(str(rc))
            (self.resp / f"{key}.{i}.out").write_text(out)
            (self.resp / f"{key}.{i}.err").write_text(err)
        (self.resp / f"{key}.max").write_text(str(len(responses)))

    def calls(self, name: str, sub: str | None = None) -> list[str]:
        log = self.bin / f"{name}.calls"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if sub is None or line.split()[0] == sub]

    def scratch_left(self) -> list[Path]:
        return list(self.scratch.iterdir())

    def run(self, script: str, extra_env=None, stdin=None) -> subprocess.CompletedProcess:
        env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "TMPDIR": str(self.scratch),
            **self.env,
            **(extra_env or {}),
        }
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", f'source "{self.source}"\n{script}'],
            capture_output=True,
            text=True,
            env=env,
            input=stdin,
            timeout=60,
            check=False,
        )


class HelmEnv(BashEnv):
    """helm / kubectl / uv mocks for scripts/helm-upgrade.sh.

    The mock uv runs the real yaml-diff.py with the test interpreter, so its
    exit-code contract is exercised for real.
    """

    DEPLOYED = (0, json.dumps({"name": "rel", "info": {"status": "deployed"}}), "")
    NOT_FOUND = (1, "", "Error: release: not found\n")
    CM_NOT_FOUND = (1, "", 'Error from server (NotFound): configmaps "osdc-helm-hash-rel" not found\n')
    API_ERROR = (1, "", "Unable to connect to the server: net/http: TLS handshake timeout\n")
    MANIFEST = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\ndata:\n  k: v\n"
    MANIFEST_CHANGED = MANIFEST.replace("k: v", "k: changed")
    DEFAULT_ARGS = "--wait --timeout 5m -f values.yaml repo/chart --version 1.0.0"

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path, SCRIPTS_DIR / "helm-upgrade.sh")
        self.env = {"HELM_READ_RETRY_SLEEP": "0"}
        self.write_mock(
            "helm",
            'case "$1" in\n  status | template | upgrade) k="$1" ;;\n  get) k=manifest ;;\n  *) exit 98 ;;\nesac\n'
            + self.responder("$k"),
        )
        self.write_mock(
            "kubectl",
            """if [[ "$1" == "create" && "$2" == "configmap" ]]; then
  for a in "$@"; do
    [[ "$a" == --from-literal=hash=* ]] && echo "hash: ${a#--from-literal=hash=}"
  done
  exit 0
fi
if [[ "$1" == "apply" ]]; then
  cat >"$0.stored"
  exit 0
fi
[[ "$1" == "get" && "$2" == "configmap" ]] || exit 98
"""
            + self.responder("cm"),
        )
        self.write_mock("uv", f'shift\nexec "{sys.executable}" "$@"\n')
        self.set("status", [self.DEPLOYED])
        self.set("upgrade", [(0, "Release upgraded\n", "")])
        self.set("cm", [self.CM_NOT_FOUND])
        self.set("template", [(0, self.MANIFEST, "")])
        self.set("manifest", [(0, self.MANIFEST, "")])

    def stored_hash(self) -> str | None:
        stored = self.bin / "kubectl.stored"
        if not stored.exists():
            return None
        return stored.read_text().split("hash: ", 1)[1].strip()

    def call(self, helper: str, extra_env=None, args: str = DEFAULT_ARGS) -> subprocess.CompletedProcess:
        return self.run(f'rc=0; {helper} rel ns {args} || rc=$?; echo "rc=$rc"', extra_env)

    def compute_hash(self, args: str, lc_all: str = "C") -> str:
        result = self.run(f"_compute_input_hash {args}", {"LC_ALL": lc_all})
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()


@pytest.fixture
def helm_env(tmp_path):
    return HelmEnv(tmp_path)


@pytest.fixture
def kubectl_apply_env(tmp_path):
    return BashEnv(tmp_path, SCRIPTS_DIR / "kubectl-apply.sh")


@pytest.fixture
def harbor_image_env(tmp_path):
    env = BashEnv(tmp_path, SCRIPTS_DIR / "harbor-image.sh")
    env.env = {"HARBOR_IMAGE_RETRY_SLEEP": "0"}
    return env


@pytest.fixture
def utf8_locale():
    """A UTF-8 locale whose collation differs from C, or None if none is installed."""
    try:
        out = subprocess.run(["locale", "-a"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    names = {line.strip().lower() for line in out.splitlines()}
    for candidate in ("en_US.UTF-8", "en_GB.UTF-8"):
        lower = candidate.lower()
        if lower in names or lower.replace("utf-8", "utf8") in names:
            return candidate
    return None
