"""Tests of goc_config, goc_git and goc_state, and of the v1 schema and fixtures."""

import copy
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import goc_git
import pytest
import yaml
from goc_config import (
    MAX_STALE_MAIN_S,
    PROFILE_MAIN,
    PROFILE_PIN,
    PROFILE_TAGS,
    ConfigError,
    Limits,
    Resources,
    Root,
    ServiceConfig,
    cluster_settings,
    cpu_millis,
    dependency_repo_id,
    main,
    memory_bytes,
    normalize_name,
    replica_origins,
)
from goc_git import GitError, config_env, exec_path, git_env, git_version, kill_group, run_git
from goc_state import Dependency, Generation, MainObservation, Pin, ReplicaState, RepoState, atomic_write
from goc_visibility import RepoRecord, VisibilityRecord
from jsonschema import Draft202012Validator

MODULE = Path(__file__).resolve().parents[2]
FIXTURES = MODULE / "fixtures" / "v1"
ROOTS_YAML = MODULE / "roots.yaml"
CLUSTERS_YAML = MODULE.parents[1] / "clusters.yaml"
OID = "676ce37b43b870616f429fa51961dc1957d452b0"
ORIGIN = "https://git-a.git-object-cache.svc"
PT = Root("pt", "pytorch/pytorch")


def service(**changes) -> ServiceConfig:
    return ServiceConfig(**{"roots": (PT,), "replicas": (ORIGIN,), **changes})


# names


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("pytorch/pytorch", "pytorch/pytorch"),
        ("PyTorch/PyTorch.git", "pytorch/pytorch"),
        ("NVIDIA/cutlass.GIT", "nvidia/cutlass"),
        ("a/b.git.git", "a/b.git"),
        ("a/.github", "a/.github"),
        ("a" * 39 + "/x", "a" * 39 + "/x"),
        ("a/" + "b" * 100 + ".git", "a/" + "b" * 100),
    ],
)
def test_normalize_name(raw, canonical):
    assert normalize_name(raw) == canonical


BAD_NAMES = [
    "",
    "pytorch",
    "/x",
    "a/",
    "a/.git",
    "a/.",
    "a/..",
    "a/..git",
    "a/...git",
    "a/b/c",
    "https://github.com/a/b",
    "-a/b",
    "a_b/c",
    "a" * 40 + "/x",
    "a/" + "b" * 101,
    "a/b c",
    "a/b%2e",
    "é/b",
]


@pytest.mark.parametrize("raw", [*BAD_NAMES, "a/b\n"])
def test_normalize_name_refuses(raw):
    with pytest.raises(ConfigError, match="not an owner/repo name"):
        normalize_name(raw)


def test_dependency_repo_id_depends_on_the_name_alone():
    assert dependency_repo_id("pybind/pybind11") == "dep-pybind-pybind11-6e158865c5ee"
    long = dependency_repo_id("a/" + "b" * 100)
    assert len(long) == len("dep-") + 40 + 1 + 12
    # The same slug, told apart by the hash.
    assert dependency_repo_id("a/b.c") != dependency_repo_id("a/b-c")


# roots, limits, service config


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("p t", "a/b"), "want letters"),
        (("", "a/b"), "want letters"),
        ((7, "a/b"), "want letters"),
        (("dep-x", "a/b"), "kept for discovered dependencies"),
        (("pt", "a/b", (), "yes"), "complete_tags"),
    ],
)
def test_root_refuses(args, message):
    with pytest.raises(ConfigError, match=message):
        Root(*args)


def test_a_root_is_found_by_id_name_and_alias():
    config = service(roots=(Root("pt", "PyTorch/PyTorch.git", ("Old/Name",)), Root("et", "pytorch/executorch")))
    assert config.root_by_id("pt").canonical == "pytorch/pytorch"
    assert config.root_by_name("pytorch/pytorch") is config.root_by_name("old/name") is config.root_by_id("pt")
    assert config.root_by_id("zz") is None
    assert config.root_by_name("a/b") is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_stale_main_s": -1}, "max_stale_main_seconds"),
        ({"max_stale_main_s": MAX_STALE_MAIN_S + 1}, "max_stale_main_seconds"),
        ({"max_stale_main_s": True}, "max_stale_main_seconds"),
        ({"max_stale_main_s": 1.0}, "max_stale_main_seconds"),
        ({"replicas": ()}, "at least one origin"),
        ({"replicas": (ORIGIN, ORIGIN)}, "listed once"),
        ({"replicas": ("http://a",)}, "https origin"),
        ({"replicas": ("https://a/",)}, "https origin"),
        ({"replicas": ("https://u@a",)}, "https origin"),
        ({"replicas": (1,)}, "https origin"),
        ({"roots": ()}, "at least one"),
        ({"roots": (PT, Root("pt", "a/b"))}, "repo_id listed twice: pt"),
        ({"roots": (PT, Root("et", "PyTorch/pytorch.git"))}, "name or alias listed twice: pytorch/pytorch"),
        ({"roots": (PT, Root("et", "a/b", ("pytorch/PYTORCH",)))}, "name or alias listed twice"),
        ({"roots": (Root("pt", "not-a-name"),)}, "not an owner/repo name"),
    ],
)
def test_service_config_refuses(changes, message):
    with pytest.raises(ConfigError, match=message):
        service(**changes)


@pytest.mark.parametrize("stale", [0, MAX_STALE_MAIN_S])
def test_the_stale_window_bounds_are_allowed(stale):
    assert service(max_stale_main_s=stale).public_config()["maxStaleMainSeconds"] == stale


def test_limits_from_mapping():
    limits = Limits.from_mapping({"max_pending_fills": 3, "min_free_ratio": 0.5, "visibility_poll_interval_s": 2})
    assert (limits.max_pending_fills, limits.min_free_ratio, limits.visibility_poll_interval_s) == (3, 0.5, 2)
    assert limits.max_concurrent_fills == Limits().max_concurrent_fills


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"nope": 1}, "unknown limit 'nope'"),
        ({"max_pending_fills": 0}, "positive integer"),
        ({"max_pending_fills": 1.5}, "positive integer"),
        ({"max_pending_fills": True}, "positive integer"),
        ({"max_pending_fills": "3"}, "positive integer"),
        ({"visibility_poll_interval_s": -1}, "positive number"),
        ({"min_free_ratio": 1}, "ratio under 1"),
    ],
)
def test_limits_refuse(raw, message):
    with pytest.raises(ConfigError, match=message):
        Limits.from_mapping(raw)


def test_service_json_round_trip():
    config = service(
        roots=(Root("pt", "pytorch/pytorch", ("a/b",), complete_tags=True), Root("et", "pytorch/executorch")),
        max_stale_main_s=0,
        limits=Limits(max_pending_fills=3, min_free_ratio=0.5),
    )
    assert ServiceConfig.from_json(config.to_json()) == config
    assert "completeTags" not in json.dumps(config.public_config())
    assert "limits" not in config.public_config()


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda doc: doc.update(version=2), "version 2: want 1"),
        (lambda doc: doc.pop("version"), "malformed service config: KeyError"),
        (lambda doc: doc.pop("limits"), "malformed service config: KeyError"),
        (lambda doc: doc.update(roots=[7]), "malformed service config: TypeError"),
        (lambda doc: doc["roots"][0].update(name=None), "malformed service config: AttributeError"),
        (lambda doc: doc.update(maxStaleMainSeconds="1"), "max_stale_main_seconds"),
    ],
)
def test_from_json_refuses(mutate, message):
    doc = json.loads(service().to_json())
    mutate(doc)
    with pytest.raises(ConfigError, match=message):
        ServiceConfig.from_json(json.dumps(doc))


def test_from_json_refuses_what_is_not_json():
    with pytest.raises(ConfigError, match="malformed service config: JSONDecodeError"):
        ServiceConfig.from_json("{")


# cluster settings and the command line


def settings(own=None, defaults=None, roots=None):
    clusters = {"defaults": {"git_object_cache": defaults}, "clusters": {"c": {"git_object_cache": own}}}
    return cluster_settings(clusters, "c", {"roots": roots or [{"repo_id": "pt", "name": "pytorch/pytorch"}]})


def test_cluster_settings_defaults():
    got = settings()
    assert (got.replicas, got.pvc_size) == (2, "50Gi")
    assert got.service.replicas == (
        "https://git-a.git-object-cache.svc",
        "https://git-b.git-object-cache.svc",
    )
    assert got.service.roots == (PT,)
    assert got.service.limits == Limits()


def test_a_cluster_overrides_the_defaults_key_by_key():
    got = settings(
        own={"replicas": 3, "limits": {"max_pending_fills": 5}, "roots": [{"repo_id": "x", "name": "a/b"}]},
        defaults={"replicas": 1, "pvc_size": "9Gi", "limits": {"max_pending_fills": 4, "gc_interval_s": 7}},
    )
    assert (got.replicas, got.pvc_size, got.service.replicas) == (3, "9Gi", replica_origins(3))
    assert (got.service.limits.max_pending_fills, got.service.limits.gc_interval_s) == (5, 7)
    assert [root.repo_id for root in got.service.roots] == ["x"]


@pytest.mark.parametrize(
    ("own", "message"),
    [
        ({"replica": 2}, "unknown keys replica"),
        ({"replicas": 0}, "from 1 to 5"),
        ({"replicas": 6}, "from 1 to 5"),
        ({"replicas": True}, "from 1 to 5"),
        ({"replicas": "2"}, "from 1 to 5"),
        ({"pvc_size": 50}, "a size such as 50Gi"),
        ({"pvc_size": "0Gi"}, "a size such as 50Gi"),
        ({"pvc_size": "50G"}, "a size such as 50Gi"),
        ({"roots": "pt"}, "want a list"),
        ({"roots": []}, "want at least one"),
        ({"roots": ["pt"]}, "want a mapping"),
        ({"roots": [{"repo_id": "pt"}]}, "want a mapping with repo_id and name"),
        ({"roots": [{"repo_id": "pt", "name": "a/b", "url": "x"}]}, "root pt: unknown keys url"),
        ({"roots": [{"repo_id": "pt", "name": 1}]}, "name must be a string"),
        ({"roots": [{"repo_id": "pt", "name": "a/b", "aliases": "c/d"}]}, "aliases a list of strings"),
        ({"roots": [{"repo_id": "pt", "name": "a/b", "aliases": [1]}]}, "aliases a list of strings"),
        ({"max_stale_main_seconds": 50000}, "max_stale_main_seconds"),
        ({"limits": {"nope": 1}}, "unknown limit"),
        ({"resources": 4}, "want requests and limits"),
        ({"resources": {"requests": "2"}}, "want requests and limits"),
        ({"resources": {"requests": None}}, "want requests and limits"),
        ({"resources": {"request": {}}}, "unknown keys request$"),
        ({"resources": {"limits": {"gpu": 1}}}, r"unknown keys limits\.gpu"),
        ({"resources": {"requests": {"cpu": 0}}}, "cpu '0'"),
        ({"resources": {"requests": {"cpu": True}}}, "cpu 'True'"),
        ({"resources": {"requests": {"cpu": 1.5}}}, "cpu '1.5'"),
        ({"resources": {"requests": {"cpu": "1|x"}}}, "cpu '1|x'"),
        ({"resources": {"requests": {"memory": 4}}}, "memory '4'"),
        ({"resources": {"requests": {"memory": "4GB"}}}, "memory '4GB'"),
        ({"resources": {"requests": {"cpu": "8001m"}}}, "cpu request 8001m is over the limit 8"),
        ({"resources": {"limits": {"memory": "4G"}}}, "memory request 4Gi is over the limit 4G"),
    ],
)
def test_cluster_settings_refuse(own, message):
    with pytest.raises(ConfigError, match=message):
        settings(own)


def test_resources_merge_value_by_value():
    assert settings().resources == Resources("2", "4Gi", "8", "12Gi")
    got = settings(
        own={"resources": {"requests": {"cpu": 1}, "limits": {"memory": "6Gi"}}},
        defaults={"resources": {"requests": {"cpu": "3", "memory": "2Gi"}}},
    )
    assert got.resources == Resources("1", "2Gi", "8", "6Gi")


def test_quantities_are_compared_as_amounts():
    assert (cpu_millis("2"), cpu_millis("500m")) == (2000, 500)
    assert (memory_bytes("1Gi"), memory_bytes("1024Mi"), memory_bytes("1G")) == (1024**3, 1024**3, 10**9)
    same = {"requests": {"cpu": "8000m", "memory": "12288Mi"}}
    assert settings(own={"resources": same}).resources.cpu_request == "8000m"


# the clusters of clusters.yaml

CLUSTERS = yaml.safe_load(CLUSTERS_YAML.read_text())
LARGE = ("100Gi", Resources("2", "4Gi", "8", "12Gi"), Limits())
SMALL_LIMITS = Limits(
    max_concurrent_pack_builds=2, max_concurrent_fills=4, max_background_fills=2, max_concurrent_git=32
)
STAGING = ("50Gi", Resources("1", "2Gi", "4", "6Gi"), SMALL_LIMITS)
ENABLED = {
    "meta-staging-aws-ue1": STAGING,
    "meta-staging-aws-ue2": STAGING,
    "meta-prod-aws-ue1": LARGE,
    "meta-prod-aws-ue2": LARGE,
    "meta-prod-aws-uw2": LARGE,
    "lf-prod-aws-ue1": ("80Gi", Resources("1", "2Gi", "4", "8Gi"), SMALL_LIMITS),
}


def test_the_clusters_with_the_module():
    enabled = {name for name, cluster in CLUSTERS["clusters"].items() if "git-object-cache" in cluster["modules"]}
    assert enabled == set(ENABLED)


@pytest.mark.parametrize("cluster", ENABLED)
def test_the_settings_of_an_enabled_cluster(cluster):
    got = cluster_settings(CLUSTERS, cluster, yaml.safe_load(ROOTS_YAML.read_text()))
    assert (got.pvc_size, got.resources, got.service.limits) == ENABLED[cluster]
    assert got.service.replicas == replica_origins(2)
    assert got.service.max_stale_main_s == 43200
    assert [root.canonical for root in got.service.roots] == ["pytorch/pytorch", "pytorch/executorch"]


@pytest.mark.parametrize("cluster", ENABLED)
def test_background_fills_leave_room_for_the_commits_jobs_wait_for(cluster):
    limits = cluster_settings(CLUSTERS, cluster, yaml.safe_load(ROOTS_YAML.read_text())).service.limits
    assert limits.max_background_fills < limits.max_concurrent_fills


@pytest.mark.parametrize("cluster", ENABLED)
def test_the_module_deploys_after_arc_and_before_its_clients(cluster):
    modules = CLUSTERS["clusters"][cluster]["modules"]
    runners = [module for module in modules if module.startswith("arc-runners")]
    assert runners
    assert modules.count("git-object-cache") == 1
    position = modules.index("git-object-cache")
    assert modules.index("arc") < position < min(modules.index(name) for name in ["nodepools", *runners])


def test_an_unknown_cluster_is_refused():
    with pytest.raises(ConfigError, match="unknown cluster 'zz'"):
        cluster_settings({"clusters": {}}, "zz", {})
    with pytest.raises(ConfigError, match="unknown cluster 'zz'"):
        cluster_settings({}, "zz", {})


def test_a_cluster_without_settings_gets_the_defaults():
    roots = {"roots": [{"repo_id": "pt", "name": "a/b"}]}
    assert cluster_settings({"clusters": {"c": None}}, "c", roots) == cluster_settings(
        {"clusters": {"c": {}}}, "c", roots
    )


def test_missing_roots_are_refused():
    with pytest.raises(ConfigError, match="roots: want a list, got None"):
        cluster_settings({"clusters": {"c": {}}}, "c", {})


@pytest.fixture
def run_main(tmp_path, capsys):
    clusters = tmp_path / "clusters.yaml"
    clusters.write_text("clusters:\n  c:\n    git_object_cache: {replicas: 3, pvc_size: 7Gi}\n")

    def run(what, cluster="c", roots=ROOTS_YAML):
        code = main([what, "--cluster", cluster, "--clusters-yaml", str(clusters), "--roots", str(roots)])
        return code, capsys.readouterr()

    return run


def test_main_prints_what_deploy_asks_for(run_main):
    code, out = run_main("service")
    assert code == 0
    assert ServiceConfig.from_json(out.out).replicas == replica_origins(3)
    assert run_main("replicas")[1].out == "3\n"
    assert run_main("pvc-size")[1].out == "7Gi\n"
    resources = [run_main(what)[1].out for what in ("cpu-request", "memory-request", "cpu-limit", "memory-limit")]
    assert resources == ["2\n", "4Gi\n", "8\n", "12Gi\n"]


def test_main_reports_a_bad_config(run_main, tmp_path):
    empty = tmp_path / "roots.yaml"
    empty.write_text("")
    broken = tmp_path / "broken.yaml"
    broken.write_text("roots: [")
    for kwargs in ({"cluster": "zz"}, {"roots": empty}, {"roots": broken}, {"roots": tmp_path / "missing"}):
        code, out = run_main("service", **kwargs)
        assert code == 1
        assert out.out == ""
        assert out.err.startswith("goc_config.py: ")


# the v1 schema and fixtures

LOOKUPS = [
    "lookup_hit_pin",
    "lookup_hit_pin_main_fresh",
    "lookup_hit_pin_main_transient",
    "lookup_hit_pin_main_backoff",
    "lookup_hit_pin_main_tags",
    "lookup_pending",
    "lookup_busy",
    "lookup_miss_root_with_deps",
    "lookup_miss_unknown",
]


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def errors(document, definition):
    schema = fixture("schema_v1")
    schema.pop("oneOf")
    return list(Draft202012Validator({**schema, "$ref": f"#/$defs/{definition}"}).iter_errors(document))


def test_the_schema_is_valid_and_covers_every_fixture():
    Draft202012Validator.check_schema(fixture("schema_v1"))
    assert {path.stem for path in FIXTURES.iterdir()} == {"schema_v1", "config", *LOOKUPS}
    whole = Draft202012Validator(fixture("schema_v1"))
    for name in ("config", *LOOKUPS):
        whole.validate(fixture(name))


def test_the_config_fixture_is_what_the_default_roots_render():
    clusters = {"clusters": {"c": {"git_object_cache": {"replicas": 2}}}}
    rendered = cluster_settings(clusters, "c", yaml.safe_load(ROOTS_YAML.read_text())).service.public_config()
    assert rendered == fixture("config")
    assert not errors(fixture("config"), "config")


@pytest.mark.parametrize("name", LOOKUPS)
def test_a_lookup_fixture_is_valid_and_says_what_its_name_says(name):
    doc = fixture(name)
    assert errors(doc, "lookup") == []
    status, _, rest = name.removeprefix("lookup_").partition("_")
    assert doc["status"] == status
    if status == "hit":
        profile = {"pin": PROFILE_PIN, "pin_main_tags": PROFILE_TAGS}.get(rest, PROFILE_MAIN)
        assert doc["profile"] == profile
        if profile == PROFILE_MAIN:
            assert doc["main"]["refresh"] == rest.removeprefix("pin_main_")
    for dependency in doc["dependencies"]:
        assert dependency["repoId"] == dependency_repo_id(normalize_name(dependency["name"]))
    assert bool(doc["dependencies"]) == (doc["repoId"] == "pt")


def test_the_pin_hit_is_of_a_dependency_the_root_lists():
    hit = fixture("lookup_hit_pin")
    listed = {entry["repoId"]: entry["pins"] for entry in fixture("lookup_miss_root_with_deps")["dependencies"]}
    assert hit["oid"] in listed[hit["repoId"]]


def edited(name, path, value):
    """The fixture with the value at `path` replaced, or removed for `...`."""
    doc = copy.deepcopy(fixture(name))
    *parents, last = path
    target = doc
    for key in parents:
        target = target[key]
    if value is ...:
        del target[last]
    else:
        target[last] = value
    return doc


MAIN = {"oid": OID, "observedAt": 1798575660, "refresh": "fresh"}
HIT_PIN, HIT_MAIN, HIT_TAGS = "lookup_hit_pin", "lookup_hit_pin_main_fresh", "lookup_hit_pin_main_tags"
MISS, PENDING, BUSY = "lookup_miss_root_with_deps", "lookup_pending", "lookup_busy"

BAD_LOOKUPS = [
    *((HIT_MAIN, (key,), ...) for key in fixture(HIT_MAIN)),
    (HIT_PIN, ("extra",), 1),
    (HIT_PIN, ("version",), 2),
    (HIT_PIN, ("version",), "1"),
    (HIT_PIN, ("version",), True),
    (HIT_PIN, ("repoId",), "p/t"),
    (HIT_PIN, ("repoId",), ""),
    (HIT_PIN, ("oid",), OID.upper()),
    (HIT_PIN, ("oid",), OID[:-1]),
    (HIT_PIN, ("oid",), OID + "0"),
    (HIT_PIN, ("profile",), "main"),
    (HIT_PIN, ("status",), "stale"),
    (HIT_PIN, ("generation",), None),
    (HIT_PIN, ("generation",), ""),
    (HIT_PIN, ("generation",), "a b"),
    (HIT_PIN, ("main",), MAIN),
    (HIT_PIN, ("tagsComplete",), None),
    (HIT_PIN, ("dependencies",), None),
    (HIT_PIN, ("retryAfterMs",), 750),
    (HIT_MAIN, ("main",), None),
    (HIT_MAIN, ("main", "observedAt"), 0),
    (HIT_MAIN, ("main", "observedAt"), 1798575660.5),
    (HIT_MAIN, ("main", "observedAt"), "1798575660"),
    (HIT_MAIN, ("main", "observedAt"), ...),
    (HIT_MAIN, ("main", "refresh"), "stale"),
    (HIT_MAIN, ("main", "oid"), "main"),
    (HIT_MAIN, ("main", "extra"), 1),
    (HIT_TAGS, ("tagsComplete",), False),
    (HIT_TAGS, ("main", "refresh"), "transient"),
    (HIT_TAGS, ("main", "refresh"), "backoff"),
    (HIT_TAGS, ("main",), None),
    *(
        (name, (key,), value)
        for name in (MISS, PENDING, BUSY)
        for key, value in (("generation", "g1"), ("main", MAIN), ("tagsComplete", True))
    ),
    (MISS, ("retryAfterMs",), 750),
    (BUSY, ("retryAfterMs",), 750),
    (PENDING, ("retryAfterMs",), None),
    (PENDING, ("retryAfterMs",), 0),
    (PENDING, ("retryAfterMs",), 1.5),
    (MISS, ("dependencies", 0, "pins"), ...),
    (MISS, ("dependencies", 0, "pins", 0), "v1.0"),
    (MISS, ("dependencies", 0, "name"), "https://github.com/a/b"),
    (MISS, ("dependencies", 0, "url"), "https://github.com/a/b"),
]


@pytest.mark.parametrize(("name", "path", "value"), BAD_LOOKUPS)
def test_the_schema_refuses_a_wrong_lookup(name, path, value):
    assert errors(edited(name, path, value), "lookup")


@pytest.mark.parametrize(
    ("path", "value"),
    [
        *(((key,), ...) for key in fixture("config")),
        (("version",), 2),
        (("replicas",), []),
        (("replicas", 0), "http://git-a"),
        (("replicas", 0), "https://git-a/"),
        (("replicas", 0), "https://user@git-a"),
        (("replicas", 1), ORIGIN),
        (("roots",), []),
        (("roots", 0, "repoId"), "p t"),
        (("roots", 0, "aliases"), ...),
        (("roots", 0, "pins"), []),
        (("roots", 0, "aliases"), ["a/b", "a/b"]),
        (("maxStaleMainSeconds",), -1),
        (("maxStaleMainSeconds",), 43201),
        (("maxStaleMainSeconds",), 1.5),
        *((("roots", 0, "name"), name) for name in BAD_NAMES),
    ],
)
def test_the_schema_refuses_a_wrong_config(path, value):
    assert errors(edited("config", path, value), "config")


@pytest.mark.parametrize("name", ["PyTorch/PyTorch.git", "a/.github", "a/b.git.git", "a/" + "b" * 100 + ".GIT"])
def test_the_schema_accepts_the_names_the_service_does(name):
    assert not errors(edited("config", ("roots", 0, "name"), name), "config")
    assert normalize_name(name)


# goc_git


def test_git_env_holds_no_inherited_git_or_proxy_setting(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    monkeypatch.setenv("https_proxy", "http://proxy")
    env = git_env(GIT_PROTOCOL="version=2")
    assert env["GIT_PROTOCOL"] == "version=2"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert not {"GIT_DIR", "https_proxy"} & set(env)


def test_run_git_passes_stdin_config_env_and_git_dir(tmp_path):
    git_dir = tmp_path / "r.git"
    run_git(None, "init", "--quiet", "--bare", str(git_dir))
    oid = run_git(git_dir, "hash-object", "-w", "--stdin", stdin=b"hi\n").decode().strip()
    assert run_git(git_dir, "cat-file", "blob", oid) == b"hi\n"
    assert run_git(git_dir, "config", "a.b", config={"a.b": "from -c"}) == b"from -c\n"
    assert run_git(git_dir, "config", "a.c", env=config_env({"a.b": "1", "a.c": "two words"})) == b"two words\n"


def test_a_failing_git_raises_with_its_stderr(tmp_path):
    with pytest.raises(GitError, match=r"git rev-parse HEAD exited 128: .*not a git repository") as caught:
        run_git(tmp_path / "missing", "rev-parse", "HEAD")
    assert caught.value.returncode == 128


HANG = {"alias.hang": "!echo stuck >&2; sleep 60"}


def test_a_git_that_outlives_its_timeout_is_ended():
    started = time.monotonic()
    with pytest.raises(GitError, match="git hang timed out: stuck") as caught:
        run_git(None, "hang", config=HANG, timeout=3)
    assert caught.value.returncode is None
    assert time.monotonic() - started < 20


def test_an_interrupted_run_git_leaves_no_process(monkeypatch):
    started = []

    class Interrupted(subprocess.Popen):
        def communicate(self, *args, **kwargs):
            started.append(self)
            raise KeyboardInterrupt

    monkeypatch.setattr(goc_git.subprocess, "Popen", Interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_git(None, "hang", config=HANG)
    assert started[0].returncode == -signal.SIGTERM


def test_kill_group_ends_what_ignores_sigterm_and_what_it_left_behind():
    script = "trap '' TERM; sleep 60 & echo ready; wait"
    proc = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True)
    assert proc.stdout.readline() == b"ready\n"
    kill_group(proc, grace_s=0.2)
    assert proc.returncode == -signal.SIGKILL
    # The pipe ends once no process holds it, the orphaned child included.
    assert proc.stdout.read() == b""
    proc.stdout.close()


def test_kill_group_of_a_process_that_already_ended():
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    kill_group(proc)
    assert proc.returncode == 0


def test_git_version_and_exec_path():
    assert git_version().startswith("git version ")
    assert (exec_path() / "git-http-backend").exists()


# goc_state


def full_state(path) -> ReplicaState:
    repo = RepoState(
        repo_id="pt",
        name="pytorch/pytorch",
        epoch=2,
        head="refs/heads/main",
        packs=["pack-1"],
        current="g1",
        generations={"g1": Generation("g1", 1.5, 2.5, 2, OID, ["pack-1"])},
        pins={OID: Pin(3.5, "g1")},
        main=MainObservation(OID, 1798575660),
        refresh="transient",
        tags_verified_at=4,
        tags_wanted_until=5.0,
        cooldown_until=6.0,
        failures=1,
        negatives={OID: 7.0},
    )
    empty = RepoState(repo_id="et", name="pytorch/executorch", epoch=0)
    registry = {"pt": {"google/xnnpack": Dependency("dep-x", "google/XNNPACK", 8.0)}}
    epochs, withdrawing = {"pytorch/pytorch": 2}, {"pytorch/executorch": "HTTP 404"}
    return ReplicaState(path, "inc", {"pt": repo, "et": empty}, registry, epochs, withdrawing)


def test_state_survives_a_restart(tmp_path):
    state = full_state(tmp_path / "state.json")
    state.save()
    assert ReplicaState.load(state.path) == state
    assert [path.name for path in tmp_path.iterdir()] == ["state.json"]


def test_a_missing_state_file_is_an_empty_state(tmp_path, caplog):
    assert ReplicaState.load(tmp_path / "none.json") == ReplicaState(tmp_path / "none.json")
    assert not caplog.records


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b"null",
        b"\xff",
        b'{"version":2}',
        b'{"version":1}',
        b'{"version":1,"incarnation":"","repos":7}',
    ],
)
def test_an_unusable_state_file_is_an_empty_state_and_logged(tmp_path, caplog, content):
    path = tmp_path / "state.json"
    path.write_bytes(content)
    assert ReplicaState.load(path) == ReplicaState(path)
    assert "unusable: starting empty" in caplog.text


def test_a_state_with_an_unknown_field_is_unusable(tmp_path):
    state = full_state(tmp_path / "state.json")
    state.save()
    doc = json.loads(state.path.read_text())
    doc["repos"]["pt"]["pins"][OID]["surprise"] = 1
    state.path.write_text(json.dumps(doc))
    assert ReplicaState.load(state.path).repos == {}


def test_atomic_write_keeps_the_old_content_when_it_fails(tmp_path, monkeypatch):
    path = tmp_path / "f"
    atomic_write(path, b"old", mode=0o600)
    assert path.stat().st_mode & 0o777 == 0o600

    def broken(fd):
        raise OSError("disk")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(OSError, match="disk"):
        atomic_write(path, b"new")
    assert path.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [path]


def test_concurrent_saves_never_leave_a_torn_file(tmp_path):
    state = full_state(tmp_path / "state.json")
    threads = [threading.Thread(target=state.save) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert ReplicaState.load(state.path) == state


def record(incarnation="inc", public=True, epoch=2) -> VisibilityRecord:
    entry = RepoRecord("pytorch/pytorch", public, epoch, None, 0, "git-a", "")
    return VisibilityRecord(incarnation, {entry.name: entry})


def test_data_filled_under_the_current_epoch_is_eligible(tmp_path):
    state = full_state(tmp_path / "s")
    assert state.eligible(record(), "pt") is state.repos["pt"]


@pytest.mark.parametrize(
    "seen",
    [
        record(incarnation="other"),
        record(public=False),
        record(public=False, epoch=3),
        record(epoch=1),
        record(epoch=3),
        VisibilityRecord("inc"),
    ],
    ids=["incarnation", "withdrawn", "withdrawn-later", "epoch-behind", "epoch-ahead", "no-entry"],
)
def test_data_the_record_does_not_cover_is_not_eligible(tmp_path, seen):
    assert full_state(tmp_path / "s").eligible(seen, "pt") is None


def test_data_under_a_record_that_was_rolled_back_is_not_eligible(tmp_path):
    state = full_state(tmp_path / "s")
    state.epochs["pytorch/pytorch"] = 3
    assert state.eligible(record(), "pt") is None


def test_a_withdrawal_the_record_does_not_hold_yet_is_honoured(tmp_path):
    state = full_state(tmp_path / "s")
    state.withdrawing["pytorch/pytorch"] = "HTTP 404"
    assert state.eligible(record(), "pt") is None


def test_a_repo_without_a_view_is_not_eligible(tmp_path):
    state = full_state(tmp_path / "s")
    assert state.eligible(record(), "zz") is None
    state.repos["pt"].current = None
    assert state.eligible(record(), "pt") is None
