"""Tests for deploy.sh and the Kubernetes manifests of the git-object-cache module.

Each deploy runs the real script, with the real kubectl-apply.sh, harbor-image.sh and
goc_config.py, in a throwaway tree. One stand-in answers for kubectl, uv, crane, docker and
curl from a JSON state file, logs every call and keeps what was applied. The NetworkPolicies are
evaluated against the labels real arc-runners pods get.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from goc_config import NAMESPACE, ServiceConfig, replica_origins

MODULE = Path(__file__).resolve().parents[2]
OSDC = MODULE.parents[1]
MANIFESTS = MODULE / "kubernetes"
ARC_RUNNERS = OSDC / "modules" / "arc-runners"
NOT_IN_IMAGE = {"goc_fixtures.py", "goc_fixtures_store.py", "goc_bench.py", "goc_bench_load.py"}
IMAGE_RE = re.compile(r"harbor:30002/osdc/git-object-cache:([0-9a-f]{12})@sha256:[0-9a-f]{64}")
DIGEST = f"sha256:{7:064x}"

STAND_IN = r"""
import base64, json, os, shutil, sys, time
from pathlib import Path

root = Path(os.environ["STAND_IN"])
state = json.loads((root / "state.json").read_text())
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
line = " ".join(args)
with (root / "calls.log").open("a") as log:
    log.write(f"{tool} {line}\n")


def keep(kind, text):
    folder = root / kind
    folder.mkdir(exist_ok=True)
    (folder / f"{len(list(folder.iterdir())):03}.yaml").write_text(text)


def answer(text="", code=0):
    print(text, end="")
    sys.exit(code)


if tool == "uv":
    if args[1] == "python":
        os.execv(state["python"], [state["python"], *args[2:]])
    answer(state["configured"])
elif tool == "curl":
    answer("409" if "projects" in line else "")
elif tool == "crane":
    config = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    if args[:2] == ["auth", "login"]:
        config.mkdir(exist_ok=True)
        (config / "config.json").write_text(json.dumps({"password": sys.stdin.read()}))
    elif not (config / "config.json").exists():
        answer("not logged in", 1)
    if args[0] == "manifest" and state["manifest"] != "present":
        print(state["manifest"], file=sys.stderr)
        sys.exit(1)
    answer(state["digest"] if args[0] == "digest" else "")
elif tool == "docker":
    (root / "docker-config").write_text(os.environ.get("DOCKER_CONFIG", ""))
    if args[0] == "build":
        shutil.copytree(args[-1], root / "context")
    else:
        Path(args[-1]).write_text("")
    sys.exit(0)

manifest = args[args.index("-f") + 1] if "-f" in args else None
if args[0] == "get":
    if args[1] == "namespace":
        answer(code=0 if state["runner_namespace"] else 1)
    if args[1] == "statefulset":
        size = state["live_pvc_size"]
        answer(size and ("statefulset.apps/git-object-cache" if args[-1] == "name" else size))
    if args[1] == "secret" and args[2] == "harbor-admin-password":
        answer(base64.b64encode(state["password"].encode()).decode())
    if args[1] in {"Secret", "ConfigMap"}:
        answer(args[2] if args[2] in state["existing"] else "")
    answer(state[{"configmap": "controller", "pods": "agents", "svc": "api_ip", "service": "services"}[args[1]]])
elif args[:2] == ["create", "configmap"]:
    key, path = args[3].removeprefix("--from-file=").split("=", 1)
    meta = {"name": args[2], "namespace": args[args.index("-n") + 1]}
    answer(json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta, "data": {key: Path(path).read_text()}}))
elif args[0] == "label":
    doc = json.load(sys.stdin)
    key, value = args[4].split("=")
    doc["metadata"]["labels"] = {key: value}
    answer(json.dumps(doc))
elif args[0] == "diff":
    sys.exit(1)
elif args[0] == "apply":
    keep("applied", Path(manifest).read_text())
elif args[0] == "create" and manifest:
    keep("created", sys.stdin.read())
elif args[0] == "port-forward":
    print(state["forwarding"], flush=True)
    time.sleep(60 if state["forwarding"] else 0)
    sys.exit(1)
elif args[:2] == ["delete", "job"]:
    shutil.copytree(root / "applied", root / "applied_before_delete")
    sys.exit(state["delete_jobs"])
elif args[0] in {"wait", "rollout"}:
    sys.exit(state[args[0]])
"""


class Deploy:
    def __init__(self, tmp: Path):
        self.root = tmp / "stand-in"
        self.tree = tmp / "osdc"
        self.module = self.tree / "modules" / "git-object-cache"
        self.python = self.module / "scripts" / "python"
        self.settings: dict = {}
        self.state = {
            "python": sys.executable,
            "configured": "true",
            "controller": "true",
            "agents": 'aws-node-1 ["--enable-ipv6=true","--enable-network-policy=true"]\n',
            "runner_namespace": True,
            "live_pvc_size": "",
            "manifest": "MANIFEST_UNKNOWN: manifest unknown",
            "digest": DIGEST,
            "existing": [],
            "api_ip": "fd00:ec2::1",
            "services": "",
            "password": "harbor-admin-s3cret",
            "forwarding": "Forwarding from 127.0.0.1:8081 -> 8080",
            "delete_jobs": 0,
            "wait": 0,
            "rollout": 0,
        }
        skip = shutil.ignore_patterns("__pycache__", "tests", "fixtures", "test_*", "README.md")
        shutil.copytree(MODULE, self.module, ignore=skip)
        scripts = self.tree / "scripts"
        scripts.mkdir()
        for name in ("harbor-image.sh", "kubectl-apply.sh"):
            shutil.copy(OSDC / "scripts" / name, scripts / name)
        (scripts / "mise-activate.sh").write_text("")
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for tool in ("kubectl", "uv", "crane", "docker", "curl"):
            path = bin_dir / tool
            path.write_text(f"#!{sys.executable} -IS\n{STAND_IN}")
            path.chmod(0o755)
        (bin_dir / "sleep").write_text("#!/bin/sh\nexec /usr/bin/sleep 0.1\n")
        (bin_dir / "sleep").chmod(0o755)
        (tmp / "tmp").mkdir()
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp),
            "TMPDIR": str(tmp / "tmp"),
            "OSDC_ROOT": str(self.tree),
            "OSDC_UPSTREAM": str(self.tree),
            "CLUSTERS_YAML": str(self.tree / "clusters.yaml"),
            "STAND_IN": str(self.root),
            "HARBOR_IMAGE_RETRY_SLEEP": "0",
        }

    def run(self, **state) -> subprocess.CompletedProcess:
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir()
        (self.root / "state.json").write_text(json.dumps(self.state | state))
        clusters = {"clusters": {"test": {"git_object_cache": self.settings}}}
        (self.tree / "clusters.yaml").write_text(yaml.safe_dump(clusters))
        return subprocess.run(
            ["bash", str(self.module / "deploy.sh"), "test", "test-name", "us-east-1"],
            env=self.env,
            cwd=self.tree,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def ok(self, **state) -> str:
        result = self.run(**state)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout + result.stderr

    def refused(self, **state) -> str:
        result = self.run(**state)
        assert result.returncode != 0, result.stdout
        return result.stderr

    @property
    def calls(self) -> list[str]:
        return (self.root / "calls.log").read_text().splitlines()

    def called(self, prefix: str) -> list[str]:
        return [call for call in self.calls if call.startswith(prefix)]

    def text(self, kind: str) -> str:
        return "\n---\n".join(path.read_text() for path in sorted((self.root / kind).glob("*.yaml")))

    def objects(self, kind: str = "applied") -> dict[tuple[str, str], dict]:
        docs = [doc for doc in yaml.safe_load_all(self.text(kind)) if doc]
        return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}

    @property
    def tag(self) -> str:
        return IMAGE_RE.search(self.text("applied")).group(1)


@pytest.fixture
def deploy(tmp_path):
    return Deploy(tmp_path)


def static_objects() -> list[dict]:
    """What the kustomize phase applies, and the static file deploy.sh applies."""
    names = yaml.safe_load((MANIFESTS / "kustomization.yaml").read_text())["resources"]
    paths = [MANIFESTS / name for name in [*names, "arc-runners-rbac.yaml"]]
    return [doc for path in paths for doc in yaml.safe_load_all(path.read_text())]


# --- Preflight ---

UNENFORCED = {
    "configured off": {"configured": "false"},
    "controller off": {"controller": "false"},
    "controller setting absent": {"controller": ""},
    "one node agent off": {
        "agents": 'aws-node-1 ["--enable-network-policy=true"]\naws-node-2 ["--enable-network-policy=false"]\n'
    },
    "node agent without args": {"agents": "aws-node-2 \n"},
    "no node agent": {"agents": ""},
}


@pytest.mark.parametrize("state", UNENFORCED.values(), ids=UNENFORCED)
def test_without_enforcement_the_cache_is_scaled_to_zero_and_refused(deploy, state):
    error = deploy.refused(**state, live_pvc_size="50Gi")
    assert "NetworkPolicies are not enforced" in error
    assert "docs/operations.md" in error
    assert "modules/git-object-cache/README.md" in error
    assert deploy.called("kubectl scale") == [
        "kubectl scale statefulset/git-object-cache -n git-object-cache --replicas=0"
    ]
    assert not deploy.called("kubectl apply")
    assert not deploy.called("crane")


def test_without_enforcement_a_first_deploy_has_nothing_to_scale(deploy):
    deploy.refused(configured="false")
    assert not deploy.called("kubectl scale")
    assert not deploy.called("kubectl apply")


def test_needs_the_runner_namespace(deploy):
    assert "deploy arc first" in deploy.refused(runner_namespace=False)
    assert len(deploy.calls) == 1


def test_a_changed_volume_size_is_refused_before_anything_changes(deploy):
    deploy.settings = {"pvc_size": "80Gi"}
    error = deploy.refused(live_pvc_size="50Gi")
    assert "80Gi" in error
    assert "50Gi" in error
    assert "README.md" in error
    assert not [call for call in deploy.calls if not call.startswith(("kubectl get", "uv "))]


def test_bad_settings_are_refused(deploy):
    deploy.settings = {"replicas": 0}
    assert "replicas" in deploy.refused()
    deploy.settings = {"resources": {"requests": {"cpu": "9"}}}
    assert "over the limit" in deploy.refused()
    assert not deploy.called("kubectl apply")


# --- Image ---


def test_an_existing_tag_is_not_rebuilt(deploy):
    deploy.ok(manifest="present")
    assert not deploy.called("docker")
    assert not deploy.called("crane push")


def test_an_unreachable_registry_does_not_trigger_a_rebuild(deploy):
    assert "could not check" in deploy.refused(manifest="connection refused")
    assert not deploy.called("docker")
    assert not deploy.called("kubectl apply")


def test_the_image_holds_exactly_the_runtime_files(deploy):
    for name in (*NOT_IN_IMAGE, "test_goc_x.py", "other.py"):
        (deploy.python / name).write_text("")
    (deploy.python / "goc_config.py").chmod(0o600)
    deploy.ok()
    context = deploy.root / "context"
    runtime = {path.name for path in deploy.python.glob("goc_*.py")} - NOT_IN_IMAGE
    assert {path.name for path in context.iterdir()} == {"Dockerfile"} | runtime
    assert {(context / name).stat().st_mode & 0o777 for name in runtime} == {0o755}
    assert deploy.called("crane push")[0].endswith(f"127.0.0.1:8081/osdc/git-object-cache:{deploy.tag} --insecure")


def test_the_tag_follows_the_image_inputs_only(deploy):
    deploy.ok()
    tag = deploy.tag
    for name in (*NOT_IN_IMAGE, "test_goc_x.py", "other.py"):
        (deploy.python / name).write_text("# changed\n")
    deploy.ok()
    assert deploy.tag == tag
    tags = {tag}
    for path in (deploy.module / "docker" / "Dockerfile", deploy.python / "goc_state.py", deploy.python / "goc_new.py"):
        with path.open("a") as file:
            file.write("# changed\n")
        deploy.ok()
        tags.add(deploy.tag)
    assert len(tags) == 4


def test_an_unexpected_digest_stops_the_deploy(deploy):
    assert "unexpected digest" in deploy.refused(digest="")
    assert not deploy.called("kubectl apply")


def test_the_harbor_login_stays_out_of_arguments_and_the_callers_configuration(deploy, tmp_path):
    mine = tmp_path / "docker-config"
    mine.mkdir()
    (mine / "config.json").write_text('{"auths": {}}')
    deploy.env["DOCKER_CONFIG"] = str(mine)
    output = deploy.ok()
    assert deploy.called("crane auth login")
    assert deploy.called("crane push")
    assert deploy.state["password"] not in output + "".join(deploy.calls)
    assert {path.name: path.read_text() for path in mine.iterdir()} == {"config.json": '{"auths": {}}'}
    assert not (tmp_path / ".docker").exists()
    assert (deploy.root / "docker-config").read_text() == str(mine)
    assert not list((tmp_path / "tmp").iterdir())


@pytest.mark.parametrize(
    "forwarding", ["", "Forwarding from [::1]:8081 -> 8080"], ids=["kubectl exits", "kubectl has ::1 only"]
)
def test_nothing_is_sent_to_another_listener_on_the_harbor_port(deploy, forwarding):
    assert "port 8081" in deploy.refused(forwarding=forwarding)
    assert not deploy.called("curl")
    assert not deploy.called("crane")


# --- What is applied ---


def test_everything_is_rendered_and_labelled(deploy):
    deploy.ok()
    assert not re.findall(r"__[A-Z0-9_]+__", deploy.text("applied"))
    objects = deploy.objects()
    assert set(objects) == {
        ("ConfigMap", "git-object-cache-config"),
        ("NetworkPolicy", "kubernetes-api-egress"),
        ("Role", "git-object-cache-cert-rotator"),
        ("RoleBinding", "git-object-cache-cert-rotator"),
        ("CronJob", "git-object-cache-cert-rotator"),
        ("StatefulSet", "git-object-cache"),
        ("Service", "git-object-cache-headless"),
        ("Service", "git-object-cache-metrics"),
        ("Service", "git-a"),
        ("Service", "git-b"),
        ("PodDisruptionBudget", "git-object-cache"),
    }
    claim = objects["StatefulSet", "git-object-cache"]["spec"]["volumeClaimTemplates"][0]
    for obj in [*objects.values(), *deploy.objects("created").values(), *static_objects(), claim]:
        assert obj["metadata"]["labels"]["osdc.io/module"] == "git-object-cache", obj["metadata"]["name"]


def test_the_servers_run_the_configured_cluster_settings(deploy):
    deploy.settings = {"replicas": 3, "pvc_size": "80Gi", "limits": {"max_concurrent_git": 5}}
    deploy.ok(live_pvc_size="80Gi")
    objects = deploy.objects()
    spec = objects["StatefulSet", "git-object-cache"]["spec"]
    assert spec["replicas"] == 3
    assert spec["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"] == "80Gi"
    config = ServiceConfig.from_json(objects["ConfigMap", "git-object-cache-config"]["data"]["service.json"])
    assert config.limits.max_concurrent_git == 5
    services = {
        f"https://{name}.{NAMESPACE}.svc": obj["spec"]["selector"]["statefulset.kubernetes.io/pod-name"]
        for (kind, name), obj in objects.items()
        if kind == "Service" and name.startswith("git-") and not name.startswith("git-object-cache")
    }
    assert services == {origin: f"git-object-cache-{i}" for i, origin in enumerate(replica_origins(3))}
    assert set(config.replicas) == set(services)


def test_the_server_gets_the_configured_resources(deploy):
    def resources() -> dict:
        [server] = deploy.objects()["StatefulSet", "git-object-cache"]["spec"]["template"]["spec"]["containers"]
        return server["resources"]

    deploy.ok()
    assert resources() == {"requests": {"cpu": "2", "memory": "4Gi"}, "limits": {"cpu": "8", "memory": "12Gi"}}
    deploy.settings = {"resources": {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": 4}}}
    deploy.ok()
    assert resources() == {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "4", "memory": "12Gi"}}


def test_service_ports_name_container_ports(deploy):
    deploy.ok()
    objects = deploy.objects()
    server = objects["StatefulSet", "git-object-cache"]["spec"]["template"]["spec"]["containers"][0]
    ports = {port["name"]: port["containerPort"] for port in server["ports"]}
    assert ports == {"https": 8443, "peer": 8444, "ops": 9090}
    routes = {(p["port"], ports[p["targetPort"]]) for p in objects["Service", "git-a"]["spec"]["ports"]}
    assert routes == {(443, 8443), (8444, 8444)}


def test_the_server_is_not_pid_1(deploy):
    deploy.ok()
    pod = deploy.objects()["StatefulSet", "git-object-cache"]["spec"]["template"]["spec"]
    assert pod["shareProcessNamespace"] is True


def test_a_configuration_change_rolls_the_pods(deploy):
    def template() -> dict:
        return deploy.objects()["StatefulSet", "git-object-cache"]["spec"]["template"]

    deploy.ok()
    before = template()
    deploy.ok()
    assert template() == before
    deploy.settings = {"max_stale_main_seconds": 60}
    deploy.ok()
    assert template() != before


@pytest.mark.parametrize(("address", "cidr"), [("fd00:ec2::1", "fd00:ec2::1/128"), ("10.100.0.1", "10.100.0.1/32")])
def test_api_egress_names_the_cluster_address(deploy, address, cidr):
    deploy.ok(api_ip=address)
    rule = deploy.objects()["NetworkPolicy", "kubernetes-api-egress"]["spec"]["egress"]
    assert rule == [{"to": [{"ipBlock": {"cidr": cidr}}], "ports": [{"protocol": "TCP", "port": 443}]}]


LIVE_OBJECTS = {
    ("Secret", "git-object-cache-peer"): NAMESPACE,
    ("Secret", "git-object-cache-ca"): NAMESPACE,
    ("Secret", "git-object-cache-tls"): NAMESPACE,
    ("ConfigMap", "osdc-git-cache-v1"): "arc-runners",
}


def test_a_first_deploy_creates_the_live_objects(deploy):
    output = deploy.ok()
    created = deploy.objects("created")
    assert {key: obj["metadata"]["namespace"] for key, obj in created.items()} == LIVE_OBJECTS
    token = created.pop(("Secret", "git-object-cache-peer"))["stringData"]["token"]
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    assert token not in output + "".join(deploy.calls) + deploy.text("applied")
    for obj in created.values():
        assert set(obj) == {"apiVersion", "kind", "metadata"}, "the rotator writes the content"
    last_create = deploy.calls.index(deploy.called("kubectl create -f -")[-1])
    assert last_create < deploy.calls.index(deploy.called("kubectl create job")[0])


def test_a_later_deploy_leaves_the_live_objects_untouched(deploy):
    deploy.ok(existing=[name for _, name in LIVE_OBJECTS])
    assert not deploy.called("kubectl create -f")
    assert not [key for key in LIVE_OBJECTS if key in deploy.objects()]
    changes = [
        c for c in deploy.calls if c.startswith("kubectl") and not c.startswith(("kubectl get", "kubectl create job"))
    ]
    assert not [c for c in changes for _, name in LIVE_OBJECTS if name in c.split()]


def test_only_the_missing_live_object_is_created(deploy):
    deploy.ok(existing=[name for _, name in LIVE_OBJECTS if name != "git-object-cache-tls"])
    assert set(deploy.objects("created")) == {("Secret", "git-object-cache-tls")}


def test_certificates_come_before_the_servers(deploy):
    deploy.ok()
    order = ["kubectl delete job", "kubectl create job", "kubectl wait", "kubectl rollout status"]
    positions = [deploy.calls.index(deploy.called(prefix)[0]) for prefix in order]
    assert positions == sorted(positions)

    assert "job/git-object-cache-cert-bootstrap" in deploy.refused(wait=1)
    assert ("CronJob", "git-object-cache-cert-rotator") in deploy.objects()
    assert ("StatefulSet", "git-object-cache") not in deploy.objects()


def test_jobs_with_the_previous_configuration_end_before_certificates_are_issued(deploy):
    deploy.ok()
    [delete] = deploy.called("kubectl delete job")
    assert {"--cascade=foreground", "--wait"} <= set(delete.split())
    assert "--timeout=" in delete
    assert deploy.calls.index(delete) < deploy.calls.index(deploy.called("kubectl create job")[0])
    applied = deploy.objects("applied_before_delete")
    assert ("ConfigMap", "git-object-cache-config") in applied
    template = applied["CronJob", "git-object-cache-cert-rotator"]["spec"]["jobTemplate"]
    key, value = delete.split(" -l ")[1].split()[0].split("=")
    assert template["metadata"]["labels"][key] == value

    assert "could not stop the certificate Jobs" in deploy.refused(delete_jobs=1)
    assert not deploy.called("kubectl create job")


def test_a_failed_rollout_fails_the_deploy(deploy):
    assert "did not become ready" in deploy.refused(rollout=1)


def test_lowering_replicas_removes_their_services_and_the_budget(deploy):
    deploy.settings = {"replicas": 1}
    deploy.ok(services="service/git-a\nservice/git-b\n")
    assert deploy.called("kubectl delete service/") == ["kubectl delete service/git-b -n git-object-cache"]
    assert deploy.called("kubectl delete pdb")
    assert not [name for kind, name in deploy.objects() if kind == "PodDisruptionBudget"]


def test_apply_never_names_live_data():
    """A three-way apply leaves live data alone only while the manifest has none."""
    objects = {(doc["kind"], doc["metadata"]["name"]): doc for doc in static_objects()}
    assert not {kind for kind, _ in objects if kind == "Secret"}
    [record] = [doc for (kind, _), doc in objects.items() if kind == "ConfigMap"]
    assert record["metadata"]["name"] == "git-object-cache-visibility"
    assert not {"data", "binaryData"} & set(record)


def test_roles_reach_named_objects_only():
    rules = [rule for doc in static_objects() if doc["kind"] == "Role" for rule in doc["rules"]]
    assert len(rules) == 3
    for rule in rules:
        assert rule["resourceNames"]
        assert rule["verbs"] == ["get", "update"]


# --- NetworkPolicies ---

SERVER = {"app.kubernetes.io/name": "git-object-cache"}
ROTATOR = {"app.kubernetes.io/name": "git-object-cache-cert-rotator"}
CLIENT = {"osdc.io/git-object-cache": "client"}
STANDARD = {"osdc.io/workflow-class": "standard"}


def matches(selector: dict, labels: dict[str, str]) -> bool:
    """A Kubernetes label selector against a set of labels."""
    operators = {
        "In": lambda e: labels.get(e["key"]) in e["values"],
        "NotIn": lambda e: labels.get(e["key"]) not in e["values"],
        "Exists": lambda e: e["key"] in labels,
        "DoesNotExist": lambda e: e["key"] not in labels,
    }
    wanted = selector.get("matchLabels", {})
    return wanted.items() <= labels.items() and all(
        operators[e["operator"]](e) for e in selector.get("matchExpressions", [])
    )


def admits(target: dict[str, str], port: int, namespace: str, source: dict[str, str]) -> bool:
    """Whether the namespace's policies let a pod of `namespace` with `source` labels reach a cache pod."""
    policies = [doc["spec"] for doc in static_objects() if doc["kind"] == "NetworkPolicy"]
    selecting = [p for p in policies if "Ingress" in p["policyTypes"] and matches(p["podSelector"], target)]
    assert selecting, "no ingress policy selects the pod, so everything may reach it"

    def peer_matches(peer: dict) -> bool:
        assert set(peer) <= {"namespaceSelector", "podSelector"}
        if "namespaceSelector" in peer:
            in_namespace = matches(peer["namespaceSelector"], {"kubernetes.io/metadata.name": namespace})
        else:
            in_namespace = namespace == NAMESPACE
        return in_namespace and matches(peer.get("podSelector", {}), source)

    return any(
        any(peer_matches(peer) for peer in rule["from"]) and {"protocol": "TCP", "port": port} in rule["ports"]
        for policy in selecting
        for rule in policy.get("ingress", [])
    )


@pytest.fixture(scope="module")
def arc_pods(tmp_path_factory) -> dict[str, tuple[dict, dict]]:
    """(labels, spec) of the pods arc-runners really makes: standard and release job pods, runner pod."""
    sys.path.insert(0, str(ARC_RUNNERS / "scripts" / "python"))
    from generate_runners import generate_runner

    out = tmp_path_factory.mktemp("runners")
    template = (ARC_RUNNERS / "templates" / "runner.yaml.tpl").read_text()
    cluster = {"github_config_url": "url", "github_secret_name": "secret", "runner_name_prefix": ""}
    release = "rel-l-x86iavx512-44-340"
    assert yaml.safe_load((ARC_RUNNERS / "defs" / f"{release}.yaml").read_text())["runner"]["runner_class"] == "release"
    standard = next(
        p.stem for p in sorted((ARC_RUNNERS / "defs").glob("l-*.yaml")) if "runner_class" not in p.read_text()
    )
    pods = {}
    for kind, name in (("release", release), ("standard", standard)):
        generate_runner(ARC_RUNNERS / "defs" / f"{name}.yaml", template, cluster, out, "arc-runners")
        docs = [doc for doc in yaml.safe_load_all((out / f"{name}.yaml").read_text()) if doc]
        hook = next(doc for doc in docs if "job-pod.yaml" in doc.get("data", {}))
        job = yaml.safe_load(hook["data"]["job-pod.yaml"])
        # The container hooks add runner-pod to the template's own labels.
        pods[kind] = ({**job["metadata"].get("labels", {}), "runner-pod": "x"}, job["spec"])
        runner = docs[0]["template"]
        pods["runner"] = (
            {**runner.get("metadata", {}).get("labels", {}), "actions-ephemeral-runner": "True"},
            runner["spec"],
        )
    return pods


def test_a_labelled_standard_job_reaches_the_client_port_only(arc_pods):
    source = arc_pods["standard"][0] | CLIENT | STANDARD
    assert admits(SERVER, 8443, "arc-runners", source)
    assert not admits(SERVER, 8444, "arc-runners", source)
    assert not admits(SERVER, 9090, "arc-runners", source)


def test_a_real_release_job_with_the_client_label_is_denied(arc_pods):
    labels, spec = arc_pods["release"]
    required = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert "release" in json.dumps(required)
    assert "osdc.io/runner-class" not in labels
    assert not admits(SERVER, 8443, "arc-runners", labels | CLIENT)


def test_a_pod_that_says_release_is_denied_whatever_else_it_says(arc_pods):
    labels = arc_pods["release"][0] | CLIENT
    assert not admits(SERVER, 8443, "arc-runners", labels | STANDARD | {"osdc.io/runner-class": "release"})
    assert not admits(SERVER, 8443, "arc-runners", labels | {"osdc.io/workflow-class": "release"})


def test_other_pods_are_denied(arc_pods):
    labelled = arc_pods["standard"][0] | CLIENT | STANDARD
    assert not admits(SERVER, 8443, "arc-runners", {})
    assert not admits(SERVER, 8443, "arc-runners", arc_pods["standard"][0])
    assert not admits(SERVER, 8443, "arc-runners", arc_pods["runner"][0])
    assert not admits(SERVER, 8443, "buildkit", labelled)
    assert not admits(SERVER, 8443, NAMESPACE, labelled)


def test_peers_and_metrics():
    alloy = {"app.kubernetes.io/name": "alloy"}
    assert admits(SERVER, 8444, NAMESPACE, SERVER)
    assert not admits(SERVER, 8444, NAMESPACE, ROTATOR)
    assert not admits(SERVER, 8444, "arc-runners", SERVER)
    assert admits(SERVER, 9090, "monitoring", alloy)
    assert not admits(SERVER, 9090, "monitoring", {})
    assert not admits(SERVER, 9090, "logging", alloy)


def test_nothing_reaches_the_rotator():
    for port in (443, 8443, 8444, 9090):
        assert not admits(ROTATOR, port, NAMESPACE, SERVER)


def test_egress(deploy):
    deploy.ok()
    policies = [doc for doc in static_objects() if doc["kind"] == "NetworkPolicy"]
    policies.append(deploy.objects()["NetworkPolicy", "kubernetes-api-egress"])

    def open_ports(labels: dict[str, str]) -> set[tuple[str, str, int]]:
        return {
            (json.dumps(peer), port["protocol"], port["port"])
            for doc in policies
            if "Egress" in doc["spec"]["policyTypes"] and matches(doc["spec"]["podSelector"], labels)
            for rule in doc["spec"].get("egress", [])
            for peer in rule["to"]
            for port in rule["ports"]
        }

    dns = json.dumps({"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}})
    api = json.dumps({"ipBlock": {"cidr": "fd00:ec2::1/128"}})
    shared = {(dns, "UDP", 53), (dns, "TCP", 53), (api, "TCP", 443)}
    assert open_ports(ROTATOR) == shared
    assert open_ports(SERVER) == shared | {
        (json.dumps({"ipBlock": {"cidr": "::/0"}}), "TCP", 443),
        (json.dumps({"ipBlock": {"cidr": "0.0.0.0/0"}}), "TCP", 443),
        (json.dumps({"podSelector": {"matchLabels": SERVER}}), "TCP", 8444),
    }


def test_replica_service_selectors_carry_the_labels_of_the_peer_egress_rule(deploy):
    """The policy controller opens a Service's ClusterIP only when its selector matches the rule's."""
    deploy.ok()
    policies = {doc["metadata"]["name"]: doc for doc in static_objects() if doc["kind"] == "NetworkPolicy"}
    peer = policies["git-object-cache-egress"]["spec"]["egress"][1]["to"][0]["podSelector"]
    for name in ("git-a", "git-b"):
        assert matches(peer, deploy.objects()["Service", name]["spec"]["selector"])
