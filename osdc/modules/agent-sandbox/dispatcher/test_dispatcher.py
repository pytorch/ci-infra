"""Tests for the sandbox dispatcher.

Stdlib-only, so nothing needs stubbing: the dispatcher runs against a fake Kubernetes
API on a real socket, and its HTTP surface is driven over a real socket too. The fake
API records the claims created, and sandboxd is replaced by a recorder of the calls made
to it. The task pod itself is asserted from the default size's rendered template — it is the security
boundary for every task pod (gVisor, no token, capped disk).

One file for four modules, deliberately: these are the same assertions the single-file
dispatcher carried, against the same behaviour, which is what makes the split reviewable
as a move rather than a rewrite.
"""

import dataclasses
import datetime
import importlib.util
import json
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import authorize
import effects
import http_api
import jwt
import kube
import manifest
import mcp_gateway
import oidc
import pytest
import sandboxd
import sandboxd_files
import tasks
import test_authorize
import test_oidc
import test_sizes
import yaml

GIT_PROXY_MANIFEST = Path(__file__).resolve().parent.parent / "kubernetes" / "base" / "git-proxy.yaml"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import generate_sizes  # noqa: E402


def _manifests():
    """The default size's template and pool, as generate_sizes renders them for deploy.sh."""
    defs = [d for d in generate_sizes.load_defs() if d.name == manifest.DEFAULT_SIZE]
    objects, _sizes_json = generate_sizes.render(defs)
    return {d["kind"]: d for d in yaml.safe_load_all(objects)}


def _template_pod():
    return _manifests()["SandboxTemplate"]["spec"]["podTemplate"]


def _load_entrypoint():
    """__main__.py by path, under another name.

    A plain `import __main__` resolves to whatever is running the process — pytest — so
    the entry point is the one module here that cannot be imported the normal way. It is
    still worth a test: it decides the listen address, and binding IPv4 on this
    IPv6-only cluster is a silent, total outage.
    """
    spec = importlib.util.spec_from_file_location("dispatcher_entrypoint", Path(__file__).parent / "__main__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


entrypoint = _load_entrypoint()


def a_grant(task="", ref="", model="", caller="unauthenticated", pr=0):
    """The Grant an unauthenticated caller gets today. task_env takes one of these
    rather than a request body, which is the layering rule made unavoidable.

    `pr` defaults to 0, the not-a-review case, so the review tests have to ask for it."""
    return authorize.Grant(
        caller=caller,
        manifest="",
        workflow_ref="",
        clone_repo="org/repo",
        model=model,
        task=task,
        ref=ref,
        pr=pr,
    )


@pytest.fixture(autouse=True)
def checked_in_manifests(monkeypatch):
    """The dispatcher loads manifests from its mount; tests use the checked-in ones."""
    monkeypatch.setattr(http_api, "_MANIFESTS", test_authorize.MANIFESTS)


@pytest.fixture
def signed(tmp_path, monkeypatch):
    """Signing keys the verifier trusts, for tests that send real tokens."""
    keys = {test_oidc.KID: test_oidc._keypair()}
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps(test_oidc._jwks_document(keys)))
    monkeypatch.setattr(oidc, "JWKS_PATH", path)
    oidc._CACHE.update(keyset=None, loaded_at=0.0, fetched_at=None)
    return keys


@pytest.fixture
def fake_k8s(monkeypatch, tmp_path):
    """Stand in for the API server and the task pod's sandboxd.

    The API server records claims and answers polls with a claim that is Ready on a pod
    IP; sandboxd.execute is replaced by a recorder returning `state["log"]` as the task's
    stdout. The real gRPC call is tested
    in test_sandboxd.py.
    """
    state = {
        "claims": [],
        "deleted": [],
        "executions": [],
        "claim_status": {
            "conditions": [{"type": "Ready", "status": "True", "reason": "DependenciesReady"}],
            "sandbox": {"name": "sandbox-task-x", "podIPs": ["fd00::42"]},
        },
        "log": '{"cloned": true, "report": "ok"}\n',
        "exit_code": 0,
        "stderr": b"",
        "timed_out": False,
        # What the task left in /workspace/outputs: name -> bytes, or None for no directory.
        "outputs": None,
    }

    class Handler(BaseHTTPRequestHandler):
        def _json(self, payload, code=200):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["claims"].append(body)
            self._json({"metadata": {"name": body["metadata"]["name"]}}, code=201)

        def do_DELETE(self):
            state["deleted"].append(self.path)
            self._json({"status": "Success"})

        def do_GET(self):
            if "/sandboxclaims/" in self.path:
                self._json({"status": state["claim_status"]})
            else:
                self._json({}, code=404)

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=httpd.serve_forever, daemon=True).start()
    host, port = httpd.server_address

    # The dispatcher builds the API URL from the in-cluster env vars and reads the
    # projected token off disk; point both at the fake.
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", host)
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", str(port))
    token = tmp_path / "token"
    token.write_text("fake-token")
    monkeypatch.setattr(kube, "TOKEN_PATH", token)
    monkeypatch.setattr(kube, "CA_PATH", tmp_path / "absent-ca.crt")
    monkeypatch.setattr(kube, "_k8s_api", lambda: f"http://{host}:{port}")
    monkeypatch.setattr(tasks, "POLL_INTERVAL_S", 0)

    def fake_execute(pod_ip, **kwargs):
        state["executions"].append({"pod_ip": pod_ip, **kwargs})
        return sandboxd.Execution(
            exit_code=state["exit_code"],
            stdout=state["log"].encode(),
            stderr=state["stderr"],
            timed_out=state["timed_out"],
            stdout_truncated=False,
            stderr_truncated=False,
        )

    monkeypatch.setattr(sandboxd, "execute", fake_execute)

    def fake_list(pod_ip, path):
        if state["outputs"] is None:
            return None
        return [sandboxd_files.Entry(name, len(data), False) for name, data in state["outputs"].items()]

    def fake_read(pod_ip, path, max_bytes):
        data = state["outputs"][path.removeprefix("outputs/")]
        if len(data) > max_bytes:
            raise sandboxd_files.TooLarge(f"reading {path}: larger than {max_bytes} bytes")
        return data

    monkeypatch.setattr(sandboxd_files, "list_files", fake_list)
    monkeypatch.setattr(sandboxd_files, "read_file", fake_read)
    kube._ssl_context.cache_clear()  # cached across calls; don't leak one between tests
    tasks._TASKS.clear()
    yield state
    httpd.shutdown()
    httpd.server_close()


class TestTaskTemplate:
    """The SandboxTemplate is the security boundary for every task pod, so assert it
    rather than trusting that a manifest reviewed once stays that way."""

    def _container(self):
        return _template_pod()["spec"]["containers"][0]

    def test_runs_under_gvisor_on_the_sandbox_fleet(self):
        assert _template_pod()["spec"]["runtimeClassName"] == "gvisor"

    def test_pods_are_never_disrupted(self):
        """Karpenter drift (an AMI rebuild, a NodePool edit) or expiry would otherwise
        drain a node under a running task; runner pods carry the same annotation."""
        annotations = _template_pod()["metadata"]["annotations"]
        assert annotations["karpenter.sh/do-not-disrupt"] == "true"

    def test_pods_use_bin_pack_scheduler(self):
        """Fill the fullest node first, as runner pods do: the fleet only removes empty
        nodes, and the default scheduler spreads pods so nodes rarely empty."""
        assert _template_pod()["spec"]["schedulerName"] == "bin-pack-scheduler"

    def test_pod_picks_its_fleet(self):
        """The gvisor RuntimeClass only keeps a pod on gVisor nodes; the pod names its own
        fleet, as a runner pod does, and must tolerate that fleet's taint to land there."""
        spec = _template_pod()["spec"]
        assert spec["nodeSelector"] == {"node-fleet": "ai-sandbox"}
        assert {"key": "node-fleet", "operator": "Equal", "value": "ai-sandbox", "effect": "NoSchedule"} in spec[
            "tolerations"
        ]

    def test_task_pod_gets_no_kubernetes_identity(self):
        """The dispatcher holds the RBAC; a task pod that could reach the API server
        would hand the untrusted side the ability to create its own pods."""
        spec = _template_pod()["spec"]
        assert spec["serviceAccountName"] == "sandbox-agent"
        assert spec["automountServiceAccountToken"] is False
        assert "volumes" not in spec

    def test_no_restart(self):
        """A restarted container is a fresh sandboxd mid-task; the task fails instead."""
        assert _template_pod()["spec"]["restartPolicy"] == "Never"

    def test_runs_as_non_root_without_escalation(self):
        context = self._container()["securityContext"]
        assert context["runAsNonRoot"] is True
        assert context["allowPrivilegeEscalation"] is False

    def test_requests_equal_limits_and_disk_is_capped(self):
        resources = self._container()["resources"]
        assert resources["requests"] == resources["limits"]
        assert resources["requests"]["ephemeral-storage"]

    def test_carries_the_task_image_deploy_sh_substitutes(self):
        assert self._container()["image"] == "__AGENT_IMAGE__"

    def test_label_matches_the_network_policy_selector(self):
        """sandbox-task-egress selects app=sandbox-task; a label drift here silently
        leaves task pods with no egress allow-list at all."""
        assert _template_pod()["metadata"]["labels"]["app"] == "sandbox-task"

    def test_runs_sandboxd_behind_the_token_digest(self):
        """Only the digest belongs in the pod: anything in its spec is readable from
        inside it, and the token would let task code drive other sandboxes."""
        container = self._container()
        assert container["command"] == ["/usr/local/bin/sandboxd"]
        assert "--auth-token-sha256=__SANDBOXD_TOKEN_SHA256__" in container["args"]
        assert not any("auth-token-file" in a for a in container["args"])

    def test_sandboxd_ceilings_match_the_dispatcher(self):
        args = dict(a.lstrip("-").split("=", 1) for a in self._container()["args"])
        assert args["execute-max-time-limit"] == f"{kube.TASK_DEADLINE_S}s"
        assert int(args["execute-max-stdout-limit-bytes"]) == kube.MAX_RESULT_BYTES

    def test_no_credential_reaches_the_task_pod(self):
        """An EXACT set, for the reason TestGitProxy's is: a new variable must be added
        here deliberately. Every process sandboxd starts inherits these."""
        container = self._container()
        assert {e["name"] for e in container["env"]} == {
            "PYTHONUNBUFFERED",
            "AWS_REGION",
            "SIGV4_PROXY",
            "BEDROCK_DEFAULT_MODEL_ID",
            "SANDBOX_SIZE",
        }
        assert all("valueFrom" not in e for e in container["env"])
        assert "envFrom" not in container

    def test_claims_cannot_inject_env_or_volumes(self):
        """The task's inputs reach the pod only through the sandboxd call, so nothing
        per-task is baked into a pod that might be replaced and run again."""
        tmpl = _manifests()["SandboxTemplate"]["spec"]
        assert tmpl["envVarsInjectionPolicy"] == "Disallowed"
        assert tmpl["volumeClaimTemplatesPolicy"] == "Disallowed"

    def test_the_pool_serves_the_template(self):
        pool = _manifests()["SandboxWarmPool"]
        assert pool["spec"]["sandboxTemplateRef"]["name"] == _manifests()["SandboxTemplate"]["metadata"]["name"]


class TestTaskEnv:
    def test_the_task_spec_comes_from_the_grant(self):
        env = kube.task_env(a_grant(ref="v1", model="us.x"), 1_000_900)
        assert env["SANDBOX_REPO"] == "org/repo"
        assert env["SANDBOX_REF"] == "v1"
        assert env["SANDBOX_BASE"] == ""
        assert env["SANDBOX_EFFECTS"] == "[]"
        assert env["SANDBOX_MODEL"] == "us.x"
        assert env["SANDBOX_TASK"] == "", "an omitted task must arrive empty so run_task applies its default"
        assert env["SANDBOX_DEADLINE"] == "1000900"

    def test_task_env_carries_every_input_task_py_reads(self):
        """task_env() is the one list of task inputs, so it must name every variable
        task.py's SPEC_ENV reads. Read out of task.py rather than restated."""
        source = (Path(__file__).parent.parent / "agent" / "task.py").read_text()
        reads = set(re.findall(r'^\s+"(SANDBOX_[A-Z_]+)":', source.split("SPEC_ENV = {", 1)[1].split("}", 1)[0], re.M))
        assert reads, "parsed nothing out of task.py's SPEC_ENV — its shape changed"
        assert set(kube.task_env(a_grant(), 0)) - {"GIT_PROXY"} == reads


class TestHarnessEnv:
    def test_a_claude_code_grant_passes_the_harness_and_its_args(self):
        grant = dataclasses.replace(a_grant(), harness="claude-code", harness_args=("--effort", "high"))
        env = kube.task_env(grant, 0)
        assert env["SANDBOX_HARNESS"] == "claude-code"
        assert json.loads(env["SANDBOX_HARNESS_ARGS"]) == ["--effort", "high"]

    def test_a_builtin_grant_passes_neither(self):
        env = kube.task_env(a_grant(), 0)
        assert env["SANDBOX_HARNESS"] == ""
        assert env["SANDBOX_HARNESS_ARGS"] == ""


class TestTrustedFilesEnv:
    def test_a_grant_without_trusted_files_sends_none(self):
        assert kube.task_env(a_grant(), 0)["SANDBOX_TRUSTED_FILES"] == ""

    def test_the_manifests_trusted_files_reach_the_task(self):
        grant = dataclasses.replace(a_grant(), trusted_files=(manifest.TrustedFile("a/b", ".claude/b"),))
        assert json.loads(kube.task_env(grant, 0)["SANDBOX_TRUSTED_FILES"]) == [{"path": "a/b", "to": ".claude/b"}]


class TestDeadline:
    def test_a_task_runs_under_its_manifests_deadline(self, fake_k8s):
        grant = dataclasses.replace(a_grant(), deadline_s=1200)
        tasks._run_to_completion("abc123abc123", grant)
        (run,) = fake_k8s["executions"]
        assert 1200 - tasks.OUTPUT_RESERVE_S - 5 < run["time_limit_s"] <= 1200 - tasks.OUTPUT_RESERVE_S
        (claim,) = fake_k8s["claims"]
        created = datetime.datetime.now(datetime.UTC)
        shutdown = datetime.datetime.strptime(claim["spec"]["lifecycle"]["shutdownTime"], "%Y-%m-%dT%H:%M:%SZ")
        lifetime = (shutdown.replace(tzinfo=datetime.UTC) - created).total_seconds()
        assert 1200 + kube.CLAIM_GRACE_S - 5 < lifetime <= 1200 + kube.CLAIM_GRACE_S

    def test_the_dispatchers_ceiling_caps_any_manifest(self, fake_k8s, monkeypatch):
        monkeypatch.setattr(kube, "TASK_DEADLINE_S", 600)
        tasks._run_to_completion("abc123abc123", dataclasses.replace(a_grant(), deadline_s=2100))
        assert fake_k8s["executions"][0]["time_limit_s"] <= 600 - tasks.OUTPUT_RESERVE_S

    def test_the_ceiling_admits_the_longest_deadline_a_manifest_may_set(self):
        assert manifest.MAX_DEADLINE_S <= kube.TASK_DEADLINE_S

    def test_an_unauthenticated_grant_gets_the_default(self):
        assert a_grant().deadline_s == manifest.DEFAULT_DEADLINE_S


class TestWorkspaceLayout:
    def test_the_task_starts_in_a_directory_the_agent_image_makes(self):
        """sandboxd needs the cwd to exist; the image makes it, empty, beside the checkout."""
        dockerfile = (Path(__file__).resolve().parent.parent / "agent" / "Dockerfile").read_text()
        assert tasks.TASK_CWD == "/workspace/run"
        made = re.search(r"RUN mkdir -p ([^\\\n]+)", dockerfile).group(1).split()
        for directory in (tasks.TASK_CWD, "/workspace/repo", "/workspace/inputs", "/workspace/outputs"):
            assert directory in made
        assert "ENV HOME=/home/sandbox" in dockerfile


class TestGitProxy:
    def _env(self, grant):
        return kube.task_env(grant, 0)

    def test_a_private_repo_is_told_where_the_proxy_is(self, monkeypatch):
        """The credential lives in the proxy, so the pod needs its address and nothing
        else — there is no token here to pass down."""
        monkeypatch.setattr(kube, "GIT_PROXY", "git-proxy.ai-sandbox.svc:8080")
        monkeypatch.setattr(kube, "PRIVATE_REPOS", frozenset({"org/repo"}))
        assert self._env(a_grant())["GIT_PROXY"] == "git-proxy.ai-sandbox.svc:8080"

    def test_a_public_repo_goes_straight_to_github(self, monkeypatch):
        """The proxy is opt-in per repo. Routing everything through it would make a
        missing Secret break every task, including the public clones that worked before
        it existed — and push a 250 MB pytorch/pytorch clone through nginx for nothing."""
        monkeypatch.setattr(kube, "GIT_PROXY", "git-proxy.ai-sandbox.svc:8080")
        monkeypatch.setattr(kube, "PRIVATE_REPOS", frozenset({"some/other-private-repo"}))
        assert self._env(a_grant())["GIT_PROXY"] == ""

    def test_the_default_policy_repo_is_not_proxied(self):
        """The shipped pairing has to be self-consistent: v1 clones V1_CLONE_REPO, and
        routing that through a proxy whose allowlist does not name it 403s every task."""
        assert authorize.V1_CLONE_REPO not in kube.PRIVATE_REPOS

    def test_no_credential_reaches_the_task_pod(self, monkeypatch):
        """An EXACT set, not a scan for names containing TOKEN or SECRET.

        The scan this replaces was the wrong shape for the property: it passed for every
        variable that did not happen to be spelled that way, so adding
        `GITHUB_APP_PRIVATE_KEY` — or `GH_PAT`, or the proxy's own credential under any
        name at all — would have gone green. Pinning the set means a new variable of any
        kind fails here and has to be added deliberately, which is exactly the review
        this file exists to force.
        """
        monkeypatch.setattr(kube, "GIT_PROXY", "git-proxy.ai-sandbox.svc:8080")
        monkeypatch.setattr(kube, "PRIVATE_REPOS", frozenset({"org/repo"}))
        # What a task process sees: the pod's env, which sandboxd passes on, plus the
        # per-task env the dispatcher sends with the call.
        container = _template_pod()["spec"]["containers"][0]
        env = {e["name"] for e in container["env"]} | set(kube.task_env(a_grant(), 0))
        assert env == {
            "PYTHONUNBUFFERED",
            "AWS_REGION",
            "SIGV4_PROXY",
            "GIT_PROXY",  # an ADDRESS. The credential stays in the proxy.
            "BEDROCK_DEFAULT_MODEL_ID",
            "SANDBOX_SIZE",  # the size's name, from its template
            "SANDBOX_TRUSTED_FILES",  # repository paths from the manifest, no content
            "SANDBOX_HARNESS",  # the manifest's harness name
            "SANDBOX_HARNESS_ARGS",  # the caller's harness arguments, checked by harness.py
            "SANDBOX_REPO",
            "SANDBOX_REF",
            "SANDBOX_TASK",
            "SANDBOX_TASK_FILE",  # an input file's name, chosen by the caller
            "SANDBOX_MODEL",
            "SANDBOX_PR",
            "SANDBOX_BASE",
            "SANDBOX_DEADLINE",
            "SANDBOX_EFFECTS",
            "SANDBOX_MCP_SERVICES",  # granted MCP service NAMES; the gateway holds the credentials
        }
        # Nothing mounts a credential either — a Secret volume or envFrom would carry one
        # in without ever naming it above.
        assert "envFrom" not in container
        assert not _template_pod()["spec"].get("volumes")

    def test_the_proxy_allowlist_and_private_repos_name_the_same_repos(self):
        """Two copies of one list, in two languages. A repo in PRIVATE_REPOS but not in
        nginx's `map` is routed to a proxy that answers 403 — every task for that caller
        fails — and one in nginx but not here is fetched anonymously from a private repo
        and 404s. Neither failure is visible until a real task runs, so compare them
        here.

        Read out of the nginx template rather than restated: a copy of the copy would
        agree with itself while both drifted from the deployed config.
        """
        config = yaml.safe_load(GIT_PROXY_MANIFEST.read_text().split("\n---\n")[0])
        template = config["data"]["default.conf.template"]
        block = template.split("map $uri $repo_allowed {", 1)[1].split("}", 1)[0]
        # `"~^/pytorch/ciforge\.git/"    1;` -> pytorch/ciforge
        allowed = {m.group(1).replace("\\", "") for m in re.finditer(r'"~\^/(\S+?)\\?\.git/"\s+1;', block)}
        assert allowed, "parsed no repos out of the nginx allowlist — the map's shape changed"
        assert allowed == set(kube.PRIVATE_REPOS)


class TestPullRequestReview:
    """The PR number's journey from request body to task pod."""

    def _env(self, grant):
        return kube.task_env(grant, 0)

    def test_the_pull_request_number_reaches_the_pod(self):
        assert self._env(a_grant(pr=42))["SANDBOX_PR"] == "42"

    def test_no_review_sends_an_empty_value(self):
        """Empty rather than "0": task.py drops empty env vars, so the agent sees no
        `pr` key at all and takes exactly the pre-review code path."""
        assert self._env(a_grant())["SANDBOX_PR"] == ""

    def test_a_non_integer_pr_is_400(self, server):
        """A type error is the request's fault, so it answers 400 here rather than
        reaching authorize() and coming back as 403 "you may not have that"."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"pr": "42"})
        assert exc.value.code == 400
        assert "pr" in json.loads(exc.value.read())["error"]

    def test_a_boolean_pr_is_400_not_pull_request_one(self, server):
        """isinstance(True, int) is True, so without an explicit bool guard {"pr": true}
        is admitted and becomes a real review of pull request #1."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"pr": True})
        assert exc.value.code == 400
        assert "pr" in json.loads(exc.value.read())["error"]

    def test_a_negative_pr_is_400_on_the_unauthenticated_path_too(self, server):
        """authorize() rejects pr < 0, but the migration window builds its Grant inline
        without calling it. Checked only there, an unauthenticated {"pr": -1} became
        SANDBOX_PR="-1", failed isdecimal() in the agent, fell back to 0, and quietly
        reviewed the default branch — while the same body from an authenticated caller
        was a 403."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"pr": -1})
        assert exc.value.code == 400

    def test_a_reviewed_pull_request_reaches_the_task(self, server, fake_k8s):
        """End to end over the real socket: request body to the env sandboxd starts the
        task with, which is the only path production uses."""
        _post(f"{server}/run", {"pr": 42})
        assert fake_k8s["executions"][-1]["env"]["SANDBOX_PR"] == "42"


GITHUB_GRANT = (manifest.McpService("github", ("pytorch/pytorch",), ("issues",)),)


@pytest.fixture
def gateway_calls(monkeypatch, fake_k8s):
    """Records register/keep_registered/unregister and sandboxd.execute, in order."""
    calls = []
    real_execute = sandboxd.execute

    def execute(pod_ip, **kwargs):
        calls.append(("execute", pod_ip))
        return real_execute(pod_ip, **kwargs)

    def keep(task_id, pod_ip, services, expires_at, stop):
        calls.append(("keep", task_id, stop))
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread

    monkeypatch.setattr(sandboxd, "execute", execute)
    monkeypatch.setattr(mcp_gateway, "register", lambda *a: calls.append(("register", *a)))
    monkeypatch.setattr(mcp_gateway, "keep_registered", keep)
    monkeypatch.setattr(mcp_gateway, "unregister", lambda task_id: calls.append(("unregister", task_id)))
    return calls


class TestMcpRegistration:
    def test_a_granted_task_is_registered_before_it_runs_and_removed_after(self, gateway_calls):
        grant = dataclasses.replace(a_grant(), mcp_services=GITHUB_GRANT, deadline_s=600)
        started = time.time()
        _, errors, _ = tasks._run_to_completion("abc123abc123", grant)
        assert errors == {}
        assert [c[0] for c in gateway_calls] == ["register", "keep", "execute", "unregister"]
        _, task_id, pod_ip, services, expires_at = gateway_calls[0]
        assert (task_id, pod_ip, services) == ("abc123abc123", "fd00::42", GITHUB_GRANT)
        assert abs(expires_at - (started + 600 + kube.CLAIM_GRACE_S)) <= 3
        assert gateway_calls[1][2].is_set(), "re-sending stops when the task returns"

    def test_a_failed_registration_fails_the_task(self, gateway_calls, monkeypatch, fake_k8s):
        def refuse(*a):
            raise mcp_gateway.GatewayError("github: the GitHub App is not installed on a/b")

        monkeypatch.setattr(mcp_gateway, "register", refuse)
        grant = dataclasses.replace(a_grant(), mcp_services=GITHUB_GRANT)
        result, errors, _ = tasks._run_to_completion("abc123abc123", grant)
        assert result == {}
        assert "not installed on a/b" in errors["dispatch"]
        assert fake_k8s["executions"] == []
        assert [c[0] for c in gateway_calls] == ["unregister"], "a partial registration is cleaned up"

    def test_the_registration_is_removed_when_the_run_fails(self, gateway_calls, monkeypatch):
        def broken(pod_ip, **kwargs):
            raise sandboxd.SandboxdError("sandboxd went away")

        monkeypatch.setattr(sandboxd, "execute", broken)
        grant = dataclasses.replace(a_grant(), mcp_services=GITHUB_GRANT)
        _, errors, _ = tasks._run_to_completion("abc123abc123", grant)
        assert "sandboxd went away" in errors["dispatch"]
        assert [c[0] for c in gateway_calls] == ["register", "keep", "unregister"]

    def test_no_grant_no_registration(self, gateway_calls):
        tasks._run_to_completion("abc123abc123", a_grant())
        assert [c[0] for c in gateway_calls] == ["execute"]

    def test_the_pod_learns_its_granted_services(self, gateway_calls, fake_k8s):
        grant = dataclasses.replace(a_grant(), mcp_services=GITHUB_GRANT)
        tasks._run_to_completion("abc123abc123", grant)
        assert fake_k8s["executions"][0]["env"]["SANDBOX_MCP_SERVICES"] == "github"


class TestRunToCompletion:
    def test_claims_a_sandbox_and_runs_the_task_in_it(self, fake_k8s):
        result, errors, files = tasks._run_to_completion("abc123abc123", a_grant(ref="v1"))
        assert (result, errors, files) == ({"cloned": True, "report": "ok"}, {}, [])
        assert [c["metadata"]["name"] for c in fake_k8s["claims"]] == ["sandbox-task-abc123abc123"]
        (run,) = fake_k8s["executions"]
        assert run["pod_ip"] == "fd00::42"
        assert run["command"] == tasks.TASK_COMMAND
        assert run["cwd"] == tasks.TASK_CWD
        deadline = int(run["env"].pop("SANDBOX_DEADLINE"))
        assert run["env"] == {k: v for k, v in kube.task_env(a_grant(ref="v1"), 0).items() if k != "SANDBOX_DEADLINE"}
        assert time.time() < deadline <= time.time() + kube.TASK_DEADLINE_S - tasks.OUTPUT_RESERVE_S
        assert 0 < run["time_limit_s"] <= kube.TASK_DEADLINE_S - tasks.OUTPUT_RESERVE_S
        assert run["stdout_limit"] == kube.MAX_RESULT_BYTES

    def test_deletes_the_claim_after_the_task_returns(self, fake_k8s):
        """Or finished pods pile up against the quota until shutdownTime."""
        tasks._run_to_completion("abc123abc123", a_grant())
        assert any(p.endswith("/sandboxclaims/sandbox-task-abc123abc123") for p in fake_k8s["deleted"])

    def test_last_json_line_wins(self, fake_k8s):
        fake_k8s["log"] = 'warning: detached HEAD\n{"cloned": true, "file_count": 3}\n'
        assert tasks._run_to_completion("abc123abc123", a_grant())[0]["file_count"] == 3

    def test_an_exit_without_a_result_reports_its_code_and_stderr(self, fake_k8s):
        """The detail a pod-level "Pod failed" never carried: the task's own exit status
        and what it wrote to stderr."""
        fake_k8s["log"] = ""
        fake_k8s["exit_code"] = 2
        fake_k8s["stderr"] = b"Traceback ...\nKeyError: SANDBOX_REPO is required\n"
        result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert result == {}
        assert "exited 2" in errors["task"]
        assert "SANDBOX_REPO is required" in errors["task"]

    def test_a_failed_run_proposes_nothing_whatever_it_printed(self, fake_k8s):
        """The failure is the dispatcher's fact, recorded over whatever the task printed."""
        fake_k8s["timed_out"] = True
        fake_k8s["log"] = (
            json.dumps({"head_sha": "e" * 40, "errors": {}, "effects": [{"effect": "pr_comment", "body": "x"}]}) + "\n"
        )
        result, errors, _files = tasks._run_to_completion("abc123456789", a_grant())
        assert "effects" not in result
        assert errors["dispatch"] == f"task did not finish within {manifest.DEFAULT_DEADLINE_S}s"

    def test_a_failed_run_that_did_print_a_result_keeps_it(self, fake_k8s):
        """A task whose clone failed still printed the errors object — that is the
        answer, and it must not be replaced by a generic failure."""
        fake_k8s["log"] = '{"cloned": false, "errors": {"clone": "could not read Username"}}\n'
        fake_k8s["exit_code"] = 1
        result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert result["errors"] == {"clone": "could not read Username"}, "the task's own errors stay its own"
        assert errors == {"dispatch": "task exited 1"}

    def test_a_task_past_its_time_limit_is_reported_as_such(self, fake_k8s):
        fake_k8s["timed_out"] = True
        fake_k8s["exit_code"] = 137
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "did not finish" in errors["dispatch"]

    def test_an_unreachable_sandboxd_is_reported_not_raised(self, fake_k8s, monkeypatch):
        def boom(pod_ip, **kw):
            raise sandboxd.SandboxdError("sandboxd at [fd00::42]:9090: UNAVAILABLE: connection refused")

        monkeypatch.setattr(sandboxd, "execute", boom)
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "UNAVAILABLE" in errors["dispatch"]
        assert any(p.endswith("/sandboxclaims/sandbox-task-abc123abc123") for p in fake_k8s["deleted"])

    def test_api_failure_is_reported_not_raised(self, monkeypatch, fake_k8s):
        def boom(*a, **kw):
            raise kube.ApiError("sandboxclaims.extensions.agents.x-k8s.io is forbidden")

        monkeypatch.setattr(kube, "create_claim", boom)
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "forbidden" in errors["dispatch"]
        assert fake_k8s["executions"] == []


class TestClaim:
    def test_names_the_pool_and_expires_shortly_after_the_deadline(self):
        """Nothing about the task is in it, and a forgotten claim lasts the deadline plus
        a minute — a pending pod has no deadline of its own, so this bounds its quota."""
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        claim = kube.claim_manifest("abc123abc123", "l-x86iavx512-6-11", now=now)
        assert claim["metadata"]["name"] == "sandbox-task-abc123abc123"
        assert claim["metadata"]["labels"]["osdc.io/sandbox-size"] == "l-x86iavx512-6-11"
        shutdown = now + datetime.timedelta(seconds=kube.TASK_DEADLINE_S + kube.CLAIM_GRACE_S)
        assert claim["spec"] == {
            "warmPoolRef": {"name": "sandbox-l-x86iavx512-6-11"},
            "lifecycle": {"shutdownTime": shutdown.strftime("%Y-%m-%dT%H:%M:%SZ"), "shutdownPolicy": "Delete"},
        }
        assert kube.CLAIM_GRACE_S <= 120

    def test_the_pool_is_the_one_deployed(self):
        claim = kube.claim_manifest("abc123abc123", manifest.DEFAULT_SIZE)
        assert _manifests()["SandboxWarmPool"]["metadata"]["name"] == claim["spec"]["warmPoolRef"]["name"]

    def test_a_ready_claim_without_a_pod_ip_is_still_pending(self, fake_k8s):
        fake_k8s["claim_status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
        assert kube.claim_state("abc123abc123") == ("pending", "")

    def test_an_unreconciled_claim_is_pending(self, fake_k8s):
        fake_k8s["claim_status"] = {}
        assert kube.claim_state("abc123abc123") == ("pending", "")

    @pytest.mark.parametrize("reason", sorted(kube.PERMANENT_CLAIM_FAILURES))
    def test_a_permanent_failure_fails_now_not_at_the_deadline(self, fake_k8s, reason):
        """Otherwise each such request holds a slot for the whole deadline, and six of
        them turn every later call on the replica into a 429."""
        fake_k8s["claim_status"] = {
            "conditions": [{"type": "Ready", "status": "False", "reason": reason, "message": "not found"}]
        }
        state, detail = kube.claim_state("abc123abc123")
        assert state == "failed"
        assert reason in detail
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert reason in errors["dispatch"]
        assert fake_k8s["executions"] == []

    def test_a_transient_failure_keeps_waiting(self, fake_k8s):
        fake_k8s["claim_status"] = {"conditions": [{"type": "Ready", "status": "False", "reason": "SandboxNotReady"}]}
        assert kube.claim_state("abc123abc123") == ("pending", "")

    def test_a_pod_that_exited_before_the_task_fails_the_task(self, fake_k8s):
        fake_k8s["claim_status"] = {
            "conditions": [{"type": "Finished", "status": "True", "reason": "PodFailed", "message": "Pod failed"}]
        }
        assert kube.claim_state("abc123abc123")[0] == "failed"

    def test_delete_failure_is_logged_not_raised(self, fake_k8s, monkeypatch, capsys):
        def boom(*a, **kw):
            raise kube.ApiError("sandboxclaims.extensions.agents.x-k8s.io is forbidden")

        monkeypatch.setattr(kube, "api_request", boom)
        kube.delete_claim("abc123abc123")
        assert "shutdownTime will collect it" in capsys.readouterr().out


@pytest.fixture
def server(fake_k8s, monkeypatch):
    """The real dispatcher HTTP surface on an ephemeral port (IPv6, as in-cluster).

    With REQUIRE_AUTH rolled back to false, so most tests can call without minting a
    token; the auth tests below turn it on or present one explicitly."""
    monkeypatch.setattr(http_api, "REQUIRE_AUTH", False)
    httpd = http_api.HTTPServerV6(("::1", 0), http_api.Handler)
    Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://[::1]:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


# Ignore any ambient HTTP(S)_PROXY — these requests go to a loopback socket.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url):
    return json.loads(_opener.open(url, timeout=10).read())


def _post(url, payload):
    req = urllib.request.Request(  # noqa: S310  (loopback http:// built in-test)
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    return json.loads(_opener.open(req, timeout=30).read())


class TestHTTPSurface:
    def test_healthz_reports_capacity(self, server):
        """A 429 is otherwise indistinguishable from a wedged dispatcher."""
        body = _get(f"{server}/healthz")
        assert body["status"] == "ok"
        assert body["in_flight"] == 0
        assert body["capacity"] == tasks.MAX_CONCURRENT_TASKS

    def test_healthz_counts_a_running_task(self, server):
        tasks._TASKS.clear()
        tasks.start_task("unauthenticated")
        assert _get(f"{server}/healthz")["in_flight"] == 1

    def test_unknown_path_is_404(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(f"{server}/nope")
        assert exc.value.code == 404

    def test_post_to_unknown_path_is_404(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/nope", {"task": "hello"})
        assert exc.value.code == 404

    def test_run_waits_and_returns_the_result(self, server):
        body = _post(f"{server}/run", {"task": "hello"})
        assert body == {
            "task_id": body["task_id"],
            "state": "done",
            "errors": {},
            "inputs": [],
            "outputs": [],
            "result": {"cloned": True, "report": "ok"},
        }
        assert re.fullmatch(r"[0-9a-f]{12}", body["task_id"])

    @pytest.mark.parametrize("path", ["run", "status"])
    def test_a_task_cannot_overwrite_the_fields_the_dispatcher_owns(self, server, fake_k8s, path):
        """What the task prints sits under `result`, so fields of the same names in it
        cannot change the id or the state the dispatcher reports."""
        fake_k8s["log"] = '{"task_id": "000000000000", "state": "running", "errors": {"x": 1}, "outputs": [1]}\n'
        body = _post(f"{server}/run", {"task": "hello"})
        if path == "status":
            body = _get(f"{server}/status/{body['task_id']}")
        assert body["task_id"] != "000000000000"
        assert (body["state"], body["errors"], body["outputs"]) == ("done", {}, [])
        assert body["result"]["task_id"] == "000000000000"

    def test_the_unauthenticated_caller_cannot_choose_the_repository(self, server):
        """Without a manifest the repository is pinned. A caller naming a different one
        is refused outright rather than quietly given the policy's."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"repo": "attacker/evil"})
        assert exc.value.code == 403
        assert "set by policy" in json.loads(exc.value.read())["error"]

    def test_the_caller_cannot_choose_the_model(self, server):
        """`repo` was refused and `model` was accepted-then-dropped, so a caller could ask
        for a cheap model, be charged for the policy's, and never be told."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"model": "us.anthropic.something-expensive"})
        assert exc.value.code == 403
        assert "set by policy" in json.loads(exc.value.read())["error"]

    def test_naming_a_manifest_without_a_token_is_401(self, server):
        """The unauthenticated Grant is not any manifest's. Serving the request under it
        would run a different repository and model than the caller asked for and say
        nothing; `"manifest": ""` is refused too, since it is usually an empty input."""
        for name in ("ciforge-pr-review", ""):
            with pytest.raises(urllib.error.HTTPError) as exc:
                _post(f"{server}/run", {"manifest": name, "task": "hello"})
            assert exc.value.code == 401
            assert "manifest" in json.loads(exc.value.read())["error"]

    @pytest.mark.parametrize("query", ["manifest=ciforge-experiments", "manifest="], ids=["named", "blank"])
    def test_status_under_a_manifest_without_a_token_is_401(self, server, query):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(f"{server}/status/0123456789ab?{query}", timeout=30)
        assert exc.value.code == 401

    def test_naming_the_policy_repository_is_still_accepted(self, server):
        """The existing caller sends repo explicitly; it keeps working as long as it
        agrees with policy."""
        assert _post(f"{server}/run", {"repo": authorize.V1_CLONE_REPO})["result"]["report"] == "ok"

    @pytest.mark.parametrize(
        "body",
        [
            {"ref": "--upload-pack=x"},
            {"ref": "a b"},
            {"ref": "a..b"},
            {"ref": "main\n"},
            {"ref": "refs/heads/*:refs/heads/*"},
            {"ref": "+main"},
            {"base": "main"},
            {"base": "0" * 39},
            {"base": "0" * 40 + "\n"},
            {"base": "A" * 40},
        ],
        ids=[
            "ref-option",
            "ref-space",
            "ref-dotdot",
            "ref-newline",
            "ref-refspec",
            "ref-force",
            "base-branch",
            "base-short",
            "base-newline",
            "base-uppercase",
        ],
    )
    def test_a_malformed_ref_or_base_is_400(self, server, body):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", body)
        assert exc.value.code == 400

    def test_allowed_effects_reach_the_task_and_proposals_are_screened(self, server, fake_k8s, signed):
        fake_k8s["log"] = (
            json.dumps(
                {
                    "head_sha": "d" * 40,
                    "report": "r",
                    "errors": {},
                    "effects": [{"effect": "pr_comment", "body": "hi"}, {"effect": "merge", "body": "x"}],
                }
            )
            + "\n"
        )
        token = test_oidc.a_token(signed, **{**test_authorize.GOOD_CLAIMS, "event_name": "pull_request"})
        req = urllib.request.Request(  # noqa: S310
            f"{server}/run",
            data=json.dumps({"manifest": "ciforge-pr-review", "task": "review", "ref": "d" * 40}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        body = json.loads(_opener.open(req, timeout=30).read())
        env = fake_k8s["executions"][-1]["env"]
        offered = json.loads(env["SANDBOX_EFFECTS"])
        assert {e["effect"] for e in offered} == {"pr_comment", "check_run"}
        # The tool is offered the room screening leaves after the provenance line, so a
        # proposal it accepts is not dropped for size afterwards.
        room = {e["effect"]: e["max_bytes"] for e in offered}
        head = len(effects.attribution("d" * 40, "ciforge-pr-review").encode())
        assert room["pr_comment"] == http_api.manifest.MAX_EFFECT_BYTES - head
        assert [e["effect"] for e in body["effects"]] == ["pr_comment"]
        assert "merge" in body["errors"]["effects"]

    def test_real_refs_are_accepted(self, server, fake_k8s):
        """The shapes callers send, including the pull request head a review needs."""
        for ref in ("main", "release/2.9", "v2.1.0", "refs/pull/7/head", "a" * 40):
            _post(f"{server}/run", {"ref": ref})

    def test_ref_rules_match_the_task_pod(self):
        """The dispatcher and the task pod validate the same way; a name one accepts and
        the other refuses fails late, inside the pod."""

        def source(path):
            text = path.read_text()
            start = text.index("REF_ALLOWED = ")
            rule = text[start : text.index("\n", start)]
            start = text.index("def plain_ref(")
            return rule, text[start : text.index("\n\n\n", start)]

        here = Path(__file__).parent
        assert source(here / "http_api.py") == source(here.parent / "agent" / "sandbox.py")

    def test_a_sha_ref_and_base_reach_the_task(self, server, fake_k8s):
        _post(f"{server}/run", {"ref": "b" * 40, "base": "a" * 40})
        env = fake_k8s["executions"][-1]["env"]
        assert env["SANDBOX_REF"] == "b" * 40
        assert env["SANDBOX_BASE"] == "a" * 40

    @pytest.mark.parametrize("body", [[], None, 3, "text"], ids=["list", "null", "number", "string"])
    def test_non_object_body_is_400(self, server, body):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", body)
        assert exc.value.code == 400

    @pytest.mark.parametrize(
        ("field", "value"),
        [("ref", None), ("task", []), ("model", {}), ("wait", "yes")],
        ids=["ref-null", "task-list", "model-object", "wait-string"],
    )
    def test_wrong_field_type_is_400(self, server, field, value):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {field: value})
        assert exc.value.code == 400

    def test_text_with_no_utf8_form_is_400_before_taking_a_slot(self, server, fake_k8s):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"task": "\ud800"})
        assert exc.value.code == 400
        assert not fake_k8s["claims"]
        assert tasks.slots_in_use() == 0

    def test_harness_args_without_a_manifest_are_403(self, server, fake_k8s):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"task": "hi", "harness_args": ["--effort", "high"]})
        assert exc.value.code == 403
        assert not fake_k8s["claims"]

    def test_malformed_harness_args_are_400_before_taking_a_slot(self, server, fake_k8s):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"task": "hi", "harness_args": "--effort high"})
        assert exc.value.code == 400
        assert not fake_k8s["claims"]
        assert tasks.slots_in_use() == 0

    def test_async_run_returns_a_task_id_then_a_result(self, server):
        req = urllib.request.Request(  # noqa: S310
            f"{server}/run",
            data=json.dumps({"task": "hello", "wait": False}).encode(),
            headers={"Content-Type": "application/json"},
        )
        resp = _opener.open(req, timeout=10)
        assert resp.status == 202
        task_id = json.loads(resp.read())["task_id"]

        for _ in range(100):
            status = _get(f"{server}/status/{task_id}")
            if status["state"] == "done":
                assert status["result"]["report"] == "ok"
                return
        pytest.fail("async task never reported done")

    def test_status_rejects_a_malformed_id(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(f"{server}/status/../../etc/passwd")
        assert exc.value.code in (400, 404)

    def test_status_of_an_unknown_id_is_404(self, server):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(f"{server}/status/0123456789ab")
        assert exc.value.code == 404


class TestCapacity:
    def test_tasks_run_in_parallel(self, server, fake_k8s, monkeypatch):
        """The point of the design: concurrent requests must each get their own pod
        instead of queueing behind one slot."""
        gate = threading.Event()
        real_state = kube.claim_state

        def slow_state(task_id):
            gate.wait(10)
            return real_state(task_id)

        monkeypatch.setattr(kube, "claim_state", slow_state)
        results = []
        threads = [
            Thread(target=lambda: results.append(_post(f"{server}/run", {"task": "hello"})), daemon=True)
            for _ in range(3)
        ]
        for t in threads:
            t.start()
        # All three claims exist before any of them is allowed to finish.
        for _ in range(200):
            if len(fake_k8s["claims"]) == 3:
                break
            threading.Event().wait(0.05)
        assert len(fake_k8s["claims"]) == 3, f"expected 3 claims in flight, got {len(fake_k8s['claims'])}"
        gate.set()
        for t in threads:
            t.join(20)
        assert len(results) == 3
        assert {r["result"]["report"] for r in results} == {"ok"}

    def test_over_capacity_is_429(self, server, monkeypatch):
        """/run is unauthenticated, so the cap is what stops a caller loop turning into
        unbounded pods and, through Karpenter, unbounded nodes."""
        monkeypatch.setattr(tasks, "MAX_CONCURRENT_TASKS", 1)
        tasks._TASKS.clear()
        assert tasks.start_task("unauthenticated") is not None  # occupy the only slot
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"task": "hello"})
        assert exc.value.code == 429
        assert "at capacity" in json.loads(exc.value.read())["error"]

    def test_finished_results_are_pruned(self, monkeypatch):
        """Results live in memory so /status can answer after the pod is gone — the one
        thing in a long-running dispatcher that would otherwise grow forever."""
        monkeypatch.setattr(tasks, "RESULT_RETENTION_S", 0)
        tasks._TASKS.clear()
        task_id = tasks.start_task("unauthenticated")
        tasks._finish(task_id, {"report": "ok"})
        tasks.start_task("unauthenticated")
        assert task_id not in tasks._TASKS


class TestInClusterConfig:
    """How the dispatcher finds the API server and authenticates to it."""

    def test_api_url_brackets_an_ipv6_host(self, monkeypatch):
        """OSDC EKS is IPv6-only, so KUBERNETES_SERVICE_HOST is a bare IPv6 address and
        an unbracketed URL is unparseable."""
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "fdba:9e82:4cac::1")
        monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
        assert kube._k8s_api() == "https://[fdba:9e82:4cac::1]:443"

    def test_api_url_leaves_ipv4_alone(self, monkeypatch):
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.100.0.1")
        monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
        assert kube._k8s_api() == "https://10.100.0.1:443"

    def test_api_url_outside_a_pod_raises(self, monkeypatch):
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
        with pytest.raises(RuntimeError, match="KUBERNETES_SERVICE_HOST"):
            kube._k8s_api()

    def test_missing_token_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr(kube, "TOKEN_PATH", tmp_path / "absent")
        with pytest.raises(RuntimeError, match="token not found"):
            kube._read_token()

    def test_ssl_context_loads_the_projected_ca(self, monkeypatch, tmp_path):
        """Without the projected CA the API server's cert doesn't verify, and every
        call would fail closed."""
        monkeypatch.setattr(kube, "CA_PATH", tmp_path / "absent")
        assert isinstance(kube._ssl_context(), ssl.SSLContext)

    def test_api_error_carries_the_status_and_body(self, fake_k8s):
        """A 403 here means the Role is wrong — the message has to say so rather than
        surfacing as a bare failure."""
        with pytest.raises(kube.ApiError, match="404"):
            kube.api_request("GET", "/api/v1/namespaces/ai-sandbox/nope")


class TestPolling:
    def test_waits_while_the_sandbox_is_pending(self, fake_k8s, monkeypatch):
        states = iter([("pending", ""), ("pending", ""), ("ready", "fd00::7")])
        monkeypatch.setattr(kube, "claim_state", lambda task_id: next(states))
        assert tasks._run_to_completion("abc123abc123", a_grant())[0]["report"] == "ok"
        assert fake_k8s["executions"][0]["pod_ip"] == "fd00::7"

    def test_gives_up_when_no_sandbox_is_ready_by_the_deadline(self, fake_k8s, monkeypatch):
        monkeypatch.setattr(kube, "TASK_DEADLINE_S", -1)
        monkeypatch.setattr(kube, "claim_state", lambda task_id: ("pending", ""))
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "no sandbox became ready" in errors["dispatch"]

    def test_no_time_left_to_run_is_reported(self, fake_k8s, monkeypatch):
        """Ready, but with under a second of the deadline left: not worth starting."""
        monkeypatch.setattr(kube, "TASK_DEADLINE_S", 1)

        def ready_late(task_id):
            time.sleep(0.2)
            return "ready", "fd00::42"

        monkeypatch.setattr(kube, "claim_state", ready_late)
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "did not finish" in errors["dispatch"]
        assert fake_k8s["executions"] == []

    def test_output_without_json_is_no_result(self):
        assert tasks._last_json_object("Traceback (most recent call last):\n  ImportError\n") is None

    def test_a_brace_line_that_is_not_json_is_skipped(self):
        """Anything the task or git writes to stdout lands in the same stream, so a line
        that merely starts with { must not shadow the real result."""
        # Scanned last line first, so the trailing junk is what has to be skipped.
        stdout = '{"cloned": true, "report": "the real one"}\n{not json at all\n'
        assert tasks._last_json_object(stdout)["report"] == "the real one"

    def test_api_failure_while_polling_is_reported(self, fake_k8s, monkeypatch):
        def boom(task_id):
            raise kube.ApiError("etcdserver: request timed out")

        monkeypatch.setattr(kube, "claim_state", boom)
        _result, errors, _files = tasks._run_to_completion("abc123abc123", a_grant())
        assert "timed out" in errors["dispatch"]

    def test_ssl_context_loads_a_present_ca(self, monkeypatch, tmp_path):
        """Without the projected CA loaded, the API server's certificate does not
        verify and every call fails closed."""
        ca = tmp_path / "ca.crt"
        ca.write_text("-----BEGIN CERTIFICATE-----\n")
        loaded = {}

        class FakeCtx:
            def load_verify_locations(self, cafile):
                loaded["cafile"] = cafile

        monkeypatch.setattr(kube, "CA_PATH", ca)
        monkeypatch.setattr(kube.ssl, "create_default_context", lambda: FakeCtx())
        kube._ssl_context.cache_clear()
        kube._ssl_context()
        assert loaded["cafile"] == str(ca)

        # Built once, not per API call: each in-flight task polls every POLL_INTERVAL_S,
        # and re-parsing the CA bundle every time is pure overhead.
        loaded.clear()
        kube._ssl_context()
        assert loaded == {}, "the context must be cached, not rebuilt on every call"
        kube._ssl_context.cache_clear()


class TestRequestBodyLimits:
    """The body is read before any claim is created, on a thread ThreadingHTTPServer does
    not cap, from a declared length the caller controls. /run is unauthenticated."""

    @staticmethod
    def _raw_post(server, headers, body=b""):
        port = int(server.rsplit(":", 1)[1])
        request = f"POST /run HTTP/1.1\r\nHost: [::1]:{port}\r\n"
        request += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        with socket.create_connection(("::1", port), timeout=10) as sock:
            sock.sendall(request.encode() + b"\r\n" + body)
            received = b""
            while chunk := sock.recv(8192):
                received += chunk
        return received.decode(errors="replace")

    def test_non_numeric_content_length_is_400(self, server):
        response = self._raw_post(server, {"Content-Length": "abc"})
        assert "400" in response.splitlines()[0]
        assert "invalid Content-Length" in response

    def test_negative_content_length_is_400(self, server):
        """int() accepts -1 and read(-1) reads to end of file, which would park a
        handler thread for as long as the caller stays connected."""
        response = self._raw_post(server, {"Content-Length": "-1"})
        assert "400" in response.splitlines()[0]

    def test_oversized_content_length_is_refused_before_reading(self, server):
        response = self._raw_post(server, {"Content-Length": str(http_api.MAX_BODY_BYTES + 1)})
        assert "400" in response.splitlines()[0]


class TestServerShape:
    def test_main_serves_on_every_ipv6_interface(self, monkeypatch):
        bound = {}

        class FakeServer:
            def __init__(self, address, handler):
                bound["address"] = address
                bound["handler"] = handler

            def serve_forever(self):
                bound["served"] = True

        monkeypatch.setattr(http_api, "HTTPServerV6", FakeServer)
        entrypoint.main()
        assert bound["address"] == ("::", entrypoint.PORT)
        assert bound["handler"] is http_api.Handler
        assert bound["served"] is True

    def test_main_refuses_to_start_without_manifests(self, monkeypatch, tmp_path):
        """A dispatcher with no policy would deny every authenticated call and look
        healthy doing it; crashlooping says why."""
        monkeypatch.setattr(http_api, "_MANIFESTS", None)
        monkeypatch.setattr(http_api.manifest, "MANIFEST_DIR", tmp_path)
        with pytest.raises(http_api.manifest.ManifestError):
            entrypoint.main()

    def test_startup_fails_without_sizes_file(self, monkeypatch, tmp_path):
        """No sizes means no pool to claim from; crashlooping says why."""
        monkeypatch.setattr(http_api, "_MANIFESTS", None)
        monkeypatch.setattr(http_api.sizes, "SIZES_FILE", tmp_path / "sizes.json")
        monkeypatch.setattr(
            http_api.manifest, "MANIFEST_DIR", test_authorize.MODULE / "kubernetes" / "base" / "capabilities"
        )
        with pytest.raises(http_api.sizes.SizesError):
            http_api.manifests()

    def test_startup_fails_when_a_manifest_names_an_unknown_size(self, monkeypatch, tmp_path):
        """A size with no pool would fail every one of that manifest's tasks."""
        path = tmp_path / "sizes.json"
        path.write_text('{"l-other-1-2": {"pool": "sandbox-l-other-1-2", "vcpu": 1, "memory": "2Gi", "gpu": 0}}')
        monkeypatch.setattr(http_api, "_MANIFESTS", None)
        monkeypatch.setattr(http_api.sizes, "SIZES_FILE", path)
        monkeypatch.setattr(
            http_api.manifest, "MANIFEST_DIR", test_authorize.MODULE / "kubernetes" / "base" / "capabilities"
        )
        with pytest.raises(http_api.manifest.ManifestError, match=manifest.DEFAULT_SIZE):
            http_api.manifests()

    def test_manifests_are_loaded_once(self, monkeypatch, tmp_path):
        monkeypatch.setattr(http_api, "_MANIFESTS", None)
        monkeypatch.setattr(http_api.sizes, "SIZES_FILE", test_sizes.write_generated(tmp_path / "sizes.json"))
        monkeypatch.setattr(
            http_api.manifest, "MANIFEST_DIR", test_authorize.MODULE / "kubernetes" / "base" / "capabilities"
        )
        first = http_api.manifests()
        assert http_api.manifests() is first
        assert "ciforge-experiments" in first
        # A delegating manifest has no size of its own and must not stop startup; the
        # size of the file it delegates to is checked per request (authorize._pinned).
        assert isinstance(first["ciforge-pinned"], http_api.manifest.Delegation)

    def test_binds_ipv6(self):
        """A default AF_INET listener binds 0.0.0.0 and is unreachable on the IPv6-only
        cluster — the readiness probe and the Service both target the pod's IPv6."""
        assert http_api.HTTPServerV6.address_family == socket.AF_INET6

    def test_handler_has_a_socket_timeout(self):
        assert 0 < http_api.Handler.timeout <= 60


RUNTIME_DIR = "/usr/local/lib/sandbox-dispatcher/"


class TestImageContents:
    """The module set is written down twice and nothing used to compare the two copies.

    deploy.sh derives the image tag from the contents of this directory, so editing or
    adding a module rolls the tag and a new image is built and pushed. The Dockerfile
    names the files to copy by hand, so a module reaches that image only if someone also
    edits the COPY line. Nothing before this test compared the two, and the cheapest way
    to find out was a pod that cannot import what it needs.

    The hand-written list is deliberate — it is what keeps a test file out of the image
    and makes an addition visible in review. This is the check that makes it safe, and it
    is strict about the form on purpose: one build stage, exact filenames, copied into
    RUNTIME_DIR, and nothing else. A Dockerfile that switches to a glob source or a
    pruned build context (the modules/zombie-cleanup pattern) is a different design and
    should replace this test rather than be made to satisfy it.
    """

    @staticmethod
    def _dockerfile() -> str:
        text = (Path(__file__).parent / "Dockerfile").read_text().replace("\\\n", " ")
        assert len(re.findall(r"(?m)^FROM ", text)) == 1, (
            "the Dockerfile has more than one build stage; this test reads every COPY as landing "
            "in the final image, which is no longer true"
        )
        assert not re.findall(r"(?im)^\s*(?!COPY )copy\s", text), "a lowercase `copy` instruction would be missed here"
        return text

    @classmethod
    def _copied_into_runtime_dir(cls) -> set[str]:
        """Exactly what the Dockerfile places in RUNTIME_DIR, as written."""
        copied = set()
        for line in cls._dockerfile().splitlines():
            if not line.startswith("COPY "):
                continue
            args = line.split()[1:]
            assert not any(a.startswith("--from") for a in args), (
                "a --from= COPY brings files out of another build stage, which this test cannot resolve"
            )
            args = [a for a in args if not a.startswith("--")]
            if args[-1] != RUNTIME_DIR:
                continue
            copied.update(args[:-1])
        return copied

    @staticmethod
    def _hashed_modules() -> set[str]:
        """The same selection deploy.sh's _hash_dir() makes: every *.py under this
        directory, recursively, that is not a test file."""
        root = Path(__file__).parent
        return {
            p.relative_to(root).as_posix()
            for p in root.rglob("*.py")
            if not p.name.startswith("test_") and p.name != "conftest.py"
        }

    def test_the_image_holds_exactly_the_modules_deploy_sh_hashes(self):
        copied, hashed = self._copied_into_runtime_dir(), self._hashed_modules()
        assert copied == hashed, {
            "hashed into the image tag but never copied into it (the pod cannot import these)": sorted(hashed - copied),
            "copied into the image but not a module (a test file, a glob, or a stale name)": sorted(copied - hashed),
            "fix": f"the COPY into {RUNTIME_DIR} in dispatcher/Dockerfile must name exactly these modules",
        }


class TestAuthenticatedSurface:
    """The auth path over the real HTTP surface, with real signed tokens.

    test_oidc.py proves the verifier; this proves the endpoints are wired to it — which
    is a different claim, and the one that would silently regress.
    """

    def _authed_post(self, server, token, payload):
        req = urllib.request.Request(  # noqa: S310  (loopback http:// built in-test)
            f"{server}/run",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        return json.loads(_opener.open(req, timeout=30).read())

    def _run(self, **fields):
        return {**test_authorize.GOOD_REQUEST, **fields}

    def _token(self, keys, **overrides):
        return test_oidc.a_token(keys, **{**test_authorize.GOOD_CLAIMS, **overrides})

    def test_a_real_token_from_the_allowed_caller_runs_a_task(self, server, signed):
        assert self._authed_post(server, self._token(signed), self._run(task="hello"))["result"]["report"] == "ok"

    def test_a_token_without_a_manifest_is_403(self, server, signed):
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._authed_post(server, self._token(signed), {"task": "hello"})
        assert exc.value.code == 403

    def test_an_authenticated_repo_outside_the_manifest_is_403(self, server, signed):
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._authed_post(server, self._token(signed), self._run(repo="attacker/evil"))
        assert exc.value.code == 403

    def test_a_token_from_another_repository_is_403(self, server, signed):
        """Authenticated but not authorized — a different code from a bad signature,
        because they are different problems for whoever is reading the log."""
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._authed_post(server, self._token(signed, repository_id="999"), self._run(task="hello"))
        assert exc.value.code == 403

    def test_a_forged_token_is_401_even_while_auth_is_optional(self, server, signed):
        """The migration flag governs the no-token case only. A token that IS presented
        is always verified, so turning enforcement on later cannot be the moment a
        forged token starts being rejected."""
        assert http_api.REQUIRE_AUTH is False  # the server fixture rolled it back
        stranger = test_oidc._keypair()
        forged = jwt.encode(
            {**test_authorize.GOOD_CLAIMS, "iss": oidc.ISSUER, "aud": oidc.AUDIENCE, "exp": int(time.time()) + 300},
            stranger,
            algorithm="RS256",
            headers={"kid": test_oidc.KID},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._authed_post(server, forged, self._run(task="hello"))
        assert exc.value.code == 401

    def test_auth_is_required_by_default(self, monkeypatch):
        """A Deployment that loses the variable must fail closed."""
        monkeypatch.delenv("REQUIRE_AUTH", raising=False)
        assert http_api._flag("REQUIRE_AUTH", http_api.REQUIRE_AUTH_DEFAULT) is True

    @pytest.mark.parametrize(("require", "code"), [(True, 401), (False, 404)])
    def test_a_tokenless_status_tells_whether_auth_is_on(self, server, monkeypatch, require, code):
        """The canary's discriminator: a tokenless /status naming no manifest is 401 with
        auth required and an unknown-task 404 without it, and starts nothing."""
        monkeypatch.setattr(http_api, "REQUIRE_AUTH", require)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(f"{server}/status/000000000000", timeout=30)
        assert exc.value.code == code

    def test_requiring_auth_refuses_a_request_with_no_token(self, server, monkeypatch):
        monkeypatch.setattr(http_api, "REQUIRE_AUTH", True)
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(f"{server}/run", {"task": "hello"})
        assert exc.value.code == 401

    def test_status_does_not_expose_another_callers_task(self, server, signed, monkeypatch):
        """/run and /status were both unauthenticated; fixing only /run would leave the
        results readable."""
        task_id = tasks.start_task("someone-else")
        tasks._finish(task_id, {"result": {"report": "secret"}})
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(f"{server}/status/{task_id}")
        assert exc.value.code == 404, "another caller's task must look absent, not forbidden"

    def test_a_caller_can_read_its_own_task(self, server):
        task_id = tasks.start_task("unauthenticated")
        tasks._finish(task_id, {"result": {"report": "mine"}})
        assert _get(f"{server}/status/{task_id}")["result"]["report"] == "mine"

    def test_an_authenticated_run_is_readable_back_through_status(self, server, signed):
        """The end-to-end ownership loop, which no other test closes.

        Every /status test above seeds the table by hand with a literal owner string, so
        all of them keep passing if the owner /run actually records stops matching the one
        /status derives. That string is authorize.Grant.caller on both sides; this is the
        test that fails if only one side changes.
        """
        token = self._token(signed)
        task_id = self._authed_post(server, token, self._run(task="hello", wait=False))["task_id"]
        request = urllib.request.Request(  # noqa: S310
            f"{server}/status/{task_id}?manifest=ciforge-experiments", headers={"Authorization": f"Bearer {token}"}
        )
        payload = json.loads(_opener.open(request, timeout=30).read())
        assert payload["task_id"] == task_id
        assert payload["state"] in ("running", "done")

        # ...and a task owned by somebody else stays invisible to this authenticated
        # caller, which is the half that would break if the two sides derived the owner
        # differently. Note what this does NOT prove: two client entries naming the same
        # repository would share results; test_caller_keys_do_not_collide_across_
        # repositories is what stands between us and that.
        tasks._finish(task_id, {"result": {"report": "mine"}})
        other = tasks.start_task("someone-else")
        tasks._finish(other, {"report": "theirs"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(
                urllib.request.Request(  # noqa: S310
                    f"{server}/status/{other}?manifest=ciforge-experiments",
                    headers={"Authorization": f"Bearer {token}"},
                ),
                timeout=30,
            )
        assert exc.value.code == 404

    def test_another_manifest_of_the_same_repo_cannot_read_the_task(self, server, signed):
        """A pull_request token that ciforge-pr-review admits must not read a result
        produced under ciforge-experiments, although both list pytorch/ciforge."""
        task_id = self._authed_post(server, self._token(signed), self._run(task="hello", wait=False))["task_id"]
        pr_token = self._token(signed, event_name="pull_request")
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(
                urllib.request.Request(  # noqa: S310
                    f"{server}/status/{task_id}?manifest=ciforge-pr-review",
                    headers={"Authorization": f"Bearer {pr_token}"},
                ),
                timeout=30,
            )
        assert exc.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(
                urllib.request.Request(  # noqa: S310
                    f"{server}/status/{task_id}?manifest=ciforge-experiments",
                    headers={"Authorization": f"Bearer {pr_token}"},
                ),
                timeout=30,
            )
        assert exc.value.code == 403, "ciforge-experiments does not admit pull_request"

    def test_status_applies_the_same_policy_as_run(self, server, signed):
        """An identity-only check on /status let a token that /run had denied read every
        task owned by that repository. issue_comment is a trigger no manifest lists."""
        denied = self._token(signed, event_name="issue_comment")
        request = urllib.request.Request(  # noqa: S310
            f"{server}/status/0123456789ab?manifest=ciforge-experiments", headers={"Authorization": f"Bearer {denied}"}
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            _opener.open(request, timeout=10)
        assert exc.value.code == 403, "a token /run would deny must not be an identity /status accepts"


class TestPinnedManifestSurface:
    """A pinned manifest (pinned.py) over the real HTTP surface: the full name reaches
    authorize(), the commit is logged, /status reads it back, and a fetch failure is 502."""

    SHA = "d" * 40

    @pytest.fixture(autouse=True)
    def ciforge(self, monkeypatch):
        import pinned

        pinned._CACHE.clear()
        files = {
            ("pytorch/ciforge", self.SHA, ".github/agent-sandbox/probe.yaml"): (
                b"name: probe\nowner: pytorch-dev-infra\nclients:\n  repos:\n"
                b'    - {repository: pytorch/ciforge, repository_id: "1133856973", repository_owner_id: "21003710"}\n'
                b"  triggers: [workflow_dispatch]\nsandbox:\n  repos: [pytorch/pytorch]\n"
            )
        }
        monkeypatch.setattr(pinned, "fetch_file", lambda repo, sha, path: files.get((repo, sha, path)))
        yield pinned
        pinned._CACHE.clear()

    def _token(self, keys, **overrides):
        return test_oidc.a_token(keys, **{**test_authorize.GOOD_CLAIMS, "job_workflow_sha": self.SHA, **overrides})

    def _open(self, url, token, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(  # noqa: S310  (loopback http:// built in-test)
            url, data=data, headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        )
        return json.loads(_opener.open(req, timeout=30).read())

    def test_a_pinned_run_is_granted_logged_and_readable_through_status(self, server, signed, capsys):
        token = self._token(signed)
        body = {"manifest": "ciforge-pinned/probe", "task": "hello", "wait": False}
        task_id = self._open(f"{server}/run", token, body)["task_id"]
        assert f"under ciforge-pinned/probe at {self.SHA}" in capsys.readouterr().out
        status = self._open(f"{server}/status/{task_id}?manifest=ciforge-pinned/probe", token)
        assert status["task_id"] == task_id

    def test_a_token_at_another_commit_cannot_read_the_task(self, server, signed, ciforge, monkeypatch):
        """Two branches can carry different files of one name: ownership includes the commit."""
        token = self._token(signed)
        body = {"manifest": "ciforge-pinned/probe", "task": "hello", "wait": False}
        task_id = self._open(f"{server}/run", token, body)["task_id"]
        other = "f" * 40
        real = ciforge.fetch_file
        monkeypatch.setattr(
            ciforge, "fetch_file", lambda repo, sha, path: real(repo, self.SHA if sha == other else sha, path)
        )
        other_token = self._token(signed, job_workflow_sha=other)
        # Admitted at its own commit, so the 404 below is ownership, not a refusal.
        assert self._open(f"{server}/run", other_token, body)["task_id"] != task_id
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._open(f"{server}/status/{task_id}?manifest=ciforge-pinned/probe", other_token)
        assert exc.value.code == 404

    def test_a_missing_pinned_file_is_403(self, server, signed):
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._open(f"{server}/run", self._token(signed), {"manifest": "ciforge-pinned/absent", "task": "x"})
        assert exc.value.code == 403
        assert "GitHub answered 404 for .github/agent-sandbox/absent.yaml" in json.loads(exc.value.read())["error"]

    def test_an_unreadable_pinned_file_is_502_on_run_and_status(self, server, signed, ciforge, monkeypatch):
        def down(repo, sha, path):
            raise ciforge.Unavailable("git-proxy answered HTTP 403")

        monkeypatch.setattr(ciforge, "fetch_file", down)
        token = self._token(signed)
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._open(f"{server}/run", token, {"manifest": "ciforge-pinned/probe", "task": "x"})
        assert exc.value.code == 502
        assert "git-proxy answered HTTP 403" in json.loads(exc.value.read())["error"]
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._open(f"{server}/status/0123456789ab?manifest=ciforge-pinned/probe", token)
        assert exc.value.code == 502


class TestMcpRemovalOrder:
    def test_resending_has_stopped_before_the_registration_is_removed(self, monkeypatch, fake_k8s):
        """A re-send still in flight after the removal would register the task again."""
        calls = []

        def keep(task_id, pod_ip, services, expires_at, stop):
            def loop():
                stop.wait()
                time.sleep(0.3)  # a re-send that was mid-flight when the task ended
                calls.append("resend-finished")

            thread = threading.Thread(target=loop, daemon=True)
            thread.start()
            return thread

        monkeypatch.setattr(mcp_gateway, "register", lambda *a: calls.append("register"))
        monkeypatch.setattr(mcp_gateway, "keep_registered", keep)
        monkeypatch.setattr(mcp_gateway, "unregister", lambda task_id: calls.append("unregister"))
        grant = dataclasses.replace(a_grant(), mcp_services=GITHUB_GRANT)
        tasks._run_to_completion("abc123abc123", grant)
        assert calls == ["register", "resend-finished", "unregister"]
