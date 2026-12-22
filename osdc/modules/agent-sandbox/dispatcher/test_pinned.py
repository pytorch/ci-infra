"""Pinned manifests: the delegating schema, authorization through one, and the fetch."""

from __future__ import annotations

import copy
import dataclasses
import datetime
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import authorize
import kube
import manifest
import pinned
import pytest
import sizes
import yaml
from authorize import Denied
from authorize import authorize as authorize_fn
from test_authorize import GOOD_CLAIMS, MANIFESTS

MODULE = Path(__file__).resolve().parent.parent
SHA = "a" * 40
CIFORGE = {"repository": "pytorch/ciforge", "repository_id": "1133856973", "repository_owner_id": "21003710"}
# A token a ciforge-pinned request is admitted with: GOOD_CLAIMS plus the commit of the job's workflow.
PINNED_CLAIMS = {**GOOD_CLAIMS, "job_workflow_sha": SHA}
# A pinned manifest as ciforge would commit it.
PINNED = {
    "name": "pr-review-eval",
    "owner": "pytorch-dev-infra",
    "clients": {"repos": [dict(CIFORGE)], "triggers": ["workflow_dispatch"]},
    "model": {"id": "us.anthropic.claude-opus-5-5"},
    "sandbox": {"repos": ["pytorch/pytorch"], "deadline_seconds": 2100, "harness": "claude-code"},
}
DELEGATION = {
    "name": "example",
    "owner": "pytorch-dev-infra",
    "clients": {"repos": [dict(CIFORGE)], "triggers": ["workflow_dispatch"]},
    "delegate": {"path": ".github/agent-sandbox"},
}
# Real GitHub event names outside DELEGATION_TRIGGERS. Some run a commit someone without
# write access chose; others (release, repository_dispatch) are write-gated but left out
# on purpose, so the allowlist stays the events its callers use.
OUTSIDE_ALLOWLIST = [
    "pull_request",
    "pull_request_target",
    "workflow_run",
    "issues",
    "pull_request_review",
    "pull_request_review_comment",
    "merge_group",
    "release",
    "repository_dispatch",
    "workflow_call",
    "check_run",
    "discussion",
    "fork",
    "watch",
]


@pytest.fixture(autouse=True)
def empty_cache():
    pinned._CACHE.clear()
    yield
    pinned._CACHE.clear()


class Repo:
    """Stands in for git-proxy: files by (repository, sha, path), and a record of reads."""

    def __init__(self, files=None):
        self.files = (
            files
            if files is not None
            else {("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED}
        )
        self.reads = []

    def __call__(self, repo, sha, path):
        self.reads.append((repo, sha, path))
        document = self.files.get((repo, sha, path))
        if document is None:
            return None
        return document if isinstance(document, bytes) else yaml.safe_dump(document).encode()


def run(repo=None, claims=None, name="ciforge-pinned/pr-review-eval", **request):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pinned, "fetch_file", repo if repo is not None else Repo())
        return authorize_fn(
            claims if claims is not None else PINNED_CLAIMS,
            {"manifest": name, "task": "review", **request},
            MANIFESTS,
        )


def with_pinned(**changes):
    document = copy.deepcopy(PINNED)
    document.update(changes)
    return Repo({("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): document})


# --- the delegating schema -------------------------------------------------------------


def test_the_checked_in_delegation_parses():
    delegation = MANIFESTS["ciforge-pinned"]
    assert isinstance(delegation, manifest.Delegation)
    assert delegation.path == ".github/agent-sandbox"
    assert [c.repository for c in delegation.clients] == ["pytorch/ciforge"]
    assert delegation.triggers <= manifest.DELEGATION_TRIGGERS


def test_the_checked_in_pytorch_delegation_parses():
    delegation = MANIFESTS["pytorch-pinned"]
    assert isinstance(delegation, manifest.Delegation)
    assert [c.repository for c in delegation.clients] == ["pytorch/pytorch"]
    assert delegation.mcp_services == {"github"}
    assert delegation.triggers <= manifest.DELEGATION_TRIGGERS


@pytest.mark.parametrize("trigger", OUTSIDE_ALLOWLIST)
def test_a_delegation_admits_only_write_gated_triggers(trigger):
    document = copy.deepcopy(DELEGATION)
    document["clients"]["triggers"] = ["workflow_dispatch", trigger]
    with pytest.raises(manifest.ManifestError, match="delegating manifest admits only"):
        manifest.parse(document, "example")


@pytest.mark.parametrize("trigger", sorted(manifest.DELEGATION_TRIGGERS))
def test_each_write_gated_trigger_is_accepted(trigger):
    document = copy.deepcopy(DELEGATION)
    document["clients"]["triggers"] = [trigger]
    assert manifest.parse(document, "example").triggers == {trigger}


@pytest.mark.parametrize("region", ["sandbox", "model", "capabilities"])
def test_a_delegation_grants_nothing_itself(region):
    document = copy.deepcopy(DELEGATION)
    document[region] = copy.deepcopy(PINNED.get(region, {"effects": []}))
    with pytest.raises(manifest.ManifestError, match="unknown key"):
        manifest.parse(document, "example")


@pytest.mark.parametrize("path", ["", "../elsewhere", "/abs", ".github/../x", 5])
def test_a_delegation_path_is_a_plain_relative_path(path):
    document = copy.deepcopy(DELEGATION)
    document["delegate"]["path"] = path
    with pytest.raises(manifest.ManifestError):
        manifest.parse(document, "example")


def test_a_delegation_takes_only_a_path():
    document = copy.deepcopy(DELEGATION)
    document["delegate"]["ref"] = "main"
    with pytest.raises(manifest.ManifestError, match="unknown key"):
        manifest.parse(document, "example")


def test_a_delegation_may_deny_ref_prefixes():
    document = copy.deepcopy(DELEGATION)
    document["delegate"]["denied_ref_prefixes"] = ["refs/tags/ciflow/"]
    assert manifest.parse(document, "example").denied_ref_prefixes == ("refs/tags/ciflow/",)


def test_a_denied_ref_prefix_must_be_a_full_ref():
    document = copy.deepcopy(DELEGATION)
    document["delegate"]["denied_ref_prefixes"] = ["tags/ciflow/"]
    with pytest.raises(manifest.ManifestError, match="denied_ref_prefixes"):
        manifest.parse(document, "example")


def test_the_pytorch_delegation_denies_ciflow_tags():
    assert MANIFESTS["pytorch-pinned"].denied_ref_prefixes == ("refs/tags/ciflow/",)


# --- authorization through a delegation --------------------------------------------------


@pytest.fixture
def ciflow_denied(monkeypatch):
    delegation = dataclasses.replace(MANIFESTS["ciforge-pinned"], denied_ref_prefixes=("refs/tags/ciflow/",))
    monkeypatch.setitem(MANIFESTS, "ciforge-pinned", delegation)


@pytest.mark.parametrize("ref", ["refs/tags/ciflow/trunk/123", None])
def test_a_denied_ref_is_refused_before_any_read(ciflow_denied, ref):
    repo = Repo()
    claims = {**PINNED_CLAIMS, "ref": ref}
    if ref is None:
        del claims["ref"]
    with pytest.raises(Denied, match="does not read a pinned manifest from ref"):
        run(repo, claims=claims)
    assert repo.reads == []


def test_a_ref_outside_the_denied_prefixes_is_read(ciflow_denied):
    assert run(claims={**PINNED_CLAIMS, "ref": "refs/heads/main"}).manifest_sha == SHA


def test_a_pinned_manifest_grants_what_it_says():
    repo = Repo()
    grant = run(repo)
    assert repo.reads == [("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml")]
    assert grant.manifest == "ciforge-pinned/pr-review-eval"
    assert grant.manifest_sha == SHA
    assert grant.caller == "pytorch/ciforge"
    assert grant.clone_repo == "pytorch/pytorch"
    assert grant.model == "us.anthropic.claude-opus-5-5"
    assert grant.deadline_s == 2100
    assert grant.harness == "claude-code"


def test_a_pinned_manifest_without_a_size_runs_on_the_default(monkeypatch, tmp_path):
    """The default size's pool is checked at startup, so no size means no per-request read."""
    monkeypatch.setattr(sizes, "SIZES_FILE", tmp_path / "absent.json")
    assert run().size == manifest.DEFAULT_SIZE


def _sizes_file(tmp_path, *names):
    path = tmp_path / "sizes.json"
    path.write_text(json.dumps({n: {"pool": f"sandbox-{n}", "vcpu": 2, "memory": "4Gi", "gpu": 0} for n in names}))
    return path


def test_a_pinned_manifest_may_pick_a_size_that_has_a_pool(monkeypatch, tmp_path):
    other = "l-x86iavx512-46-85"
    monkeypatch.setattr(sizes, "SIZES_FILE", _sizes_file(tmp_path, manifest.DEFAULT_SIZE, other))
    sandbox = {**PINNED["sandbox"], "size": other}
    assert run(with_pinned(sandbox=sandbox)).size == other


def test_a_pinned_manifest_naming_a_size_with_no_pool_is_denied(monkeypatch, tmp_path):
    """A deployed manifest's size is checked at startup; a pinned one only arrives with
    the request, so a size with no pool is refused here rather than claimed and failed."""
    monkeypatch.setattr(sizes, "SIZES_FILE", _sizes_file(tmp_path, manifest.DEFAULT_SIZE))
    sandbox = {**PINNED["sandbox"], "size": "l-x86iavx512-9-99"}
    with pytest.raises(Denied, match=r"l-x86iavx512-9-99.*no pool"):
        run(with_pinned(sandbox=sandbox))


def test_the_owner_key_separates_pinned_manifests_from_each_other_and_from_deployed_ones():
    other = copy.deepcopy(PINNED) | {"name": "other"}
    repo = Repo(
        {
            ("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED,
            ("pytorch/ciforge", SHA, ".github/agent-sandbox/other.yaml"): other,
        }
    )
    owners = {
        run(repo).owner,
        run(repo, name="ciforge-pinned/other").owner,
        authorize_fn(GOOD_CLAIMS, {"manifest": "ciforge-experiments"}, MANIFESTS).owner,
    }
    assert len(owners) == 3


def test_the_owner_key_separates_commits_of_one_pinned_manifest():
    """Two branches can carry different files of one name; a token from one must not
    read results produced under the other."""
    other = "e" * 40
    repo = Repo(
        {
            ("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED,
            ("pytorch/ciforge", other, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED,
        }
    )
    assert run(repo).owner != run(repo, claims={**PINNED_CLAIMS, "job_workflow_sha": other}).owner
    assert run(repo).owner == f"pytorch/ciforge:ciforge-pinned/pr-review-eval@{SHA}"


def test_the_cache_keeps_names_and_repositories_apart():
    """One commit, two pinned files: each grant comes from its own file."""
    cheap = copy.deepcopy(PINNED) | {"name": "cheap", "model": {"id": "us.anthropic.claude-haiku-4-5"}}
    repo = Repo(
        {
            ("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED,
            ("pytorch/ciforge", SHA, ".github/agent-sandbox/cheap.yaml"): cheap,
        }
    )
    for _ in range(2):
        assert run(repo).model == "us.anthropic.claude-opus-5-5"
        assert run(repo, name="ciforge-pinned/cheap").model == "us.anthropic.claude-haiku-4-5"
    assert sorted(pinned._CACHE) == [
        ("pytorch/ciforge", SHA, ".github/agent-sandbox/cheap.yaml", "cheap"),
        ("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml", "pr-review-eval"),
    ]


def test_the_file_is_read_at_the_job_workflow_sha():
    sha = "b" * 40
    repo = Repo({("pytorch/ciforge", sha, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED})
    assert run(repo, claims={**PINNED_CLAIMS, "job_workflow_sha": sha}).manifest_sha == sha
    with pytest.raises(Denied, match="answered 404"):
        run(repo)  # the token's sha (SHA) has no such file


@pytest.mark.parametrize("sha", [None, "", "abc", "A" * 40, "a" * 39, "a" * 41, 40])
def test_no_usable_job_workflow_sha_is_denied_before_any_read(sha):
    repo = Repo()
    claims = {**PINNED_CLAIMS, "job_workflow_sha": sha}
    if sha is None:
        del claims["job_workflow_sha"]
    with pytest.raises(Denied, match="job_workflow_sha"):
        run(repo, claims=claims)
    assert repo.reads == []


@pytest.mark.parametrize(
    "claims",
    [
        {**PINNED_CLAIMS, "repository_id": "1"},
        {**PINNED_CLAIMS, "event_name": "pull_request"},
        {**PINNED_CLAIMS, "runner_environment": "github-hosted"},
        {**PINNED_CLAIMS, "job_workflow_ref": "evil/repo/.github/workflows/x.yml@refs/heads/main"},
    ],
    ids=["other-repo", "pr-event", "github-hosted", "foreign-job-workflow"],
)
def test_the_delegation_admits_first_so_a_stranger_causes_no_read(claims):
    repo = Repo()
    with pytest.raises(Denied):
        run(repo, claims=claims)
    assert repo.reads == []


@pytest.mark.parametrize(
    "name", ["ciforge-pinned/", "ciforge-pinned/../x", "ciforge-pinned/X", "ciforge-pinned/a/b", "ciforge-pinned/-a"]
)
def test_a_bad_pinned_name_is_denied_before_any_read(name):
    repo = Repo()
    with pytest.raises(Denied, match="pinned manifest name"):
        run(repo, name=name)
    assert repo.reads == []


def test_a_delegation_cannot_be_used_as_a_manifest():
    with pytest.raises(Denied, match="delegates"):
        run(name="ciforge-pinned")


def test_a_deployed_manifest_does_not_delegate():
    repo = Repo()
    with pytest.raises(Denied, match="does not delegate"):
        run(repo, name="ciforge-experiments/pr-review-eval")
    assert repo.reads == []


def test_an_unknown_delegation_is_denied():
    with pytest.raises(Denied, match="unknown capability manifest 'nope'"):
        run(name="nope/pr-review-eval")


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        (b"name: [unclosed", "not valid YAML"),
        (b"\xff\xfe", "UnicodeDecodeError"),
        (yaml.safe_dump({**PINNED, "name": "something-else"}).encode(), "must match its file name"),
        (yaml.safe_dump({**PINNED, "extra": 1}).encode(), "unknown key"),
        (
            yaml.safe_dump({**PINNED, "sandbox": {"repos": ["pytorch/pytorch"], "deadline_seconds": 99999}}).encode(),
            "deadline_seconds",
        ),
        (yaml.safe_dump({**DELEGATION, "name": "pr-review-eval"}).encode(), "delegates again"),
        (b"name: a\nname: b\n", "duplicate key"),
        (b"[" * 30000, "not a valid manifest"),
        (b"name: pr-review-eval\nowner: 2026-02-31\n", "not a valid manifest"),
        (b"name: pr-review-eval\nowner: 1" + b":00" * 200 + b".0\n", "not a valid manifest"),
        (b"name: pr-review-eval\nowner: !!bool maybe\n", "not a valid manifest|not valid YAML"),
        (b"name: pr-review-eval\nowner: !!timestamp nope\n", "not a valid manifest|not valid YAML"),
        (b'name: pr-review-eval\nowner: !!int ""\n', "not a valid manifest|not valid YAML"),
        (b"name: pr-review-eval\nowner: !!bool " + b"x" * 60000 + b"\n", r"^pinned manifest: .{0,400}$"),
        (b"a: &a [x, x]\nb: [*a, *a]\nname: pr-review-eval\n", "aliases"),
        (b"{1: a, b: c, name: pr-review-eval}", "keys must be strings"),
        (b"? 0x" + b"f" * 4000 + b"\n: a\nname: pr-review-eval\n", "keys must be strings"),
    ],
    ids=[
        "yaml",
        "utf8",
        "name",
        "unknown-key",
        "ceiling",
        "nested-delegation",
        "duplicate-key",
        "deep",
        "bad-date",
        "float-overflow",
        "bool-tag",
        "timestamp-tag",
        "int-tag",
        "huge-scalar-bounded",
        "alias",
        "mixed-key-types",
        "huge-int-key",
    ],
)
def test_a_bad_pinned_file_is_denied_with_its_reason(document, reason):
    repo = Repo({("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): document})
    with pytest.raises(Denied, match=reason):
        run(repo)


def _paths(node, prefix=()):
    """Every (path, value) in a nested dict/list document."""
    yield prefix
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _paths(v, (*prefix, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _paths(v, (*prefix, i))


def _substitute(document, path, value):
    document = copy.deepcopy(document)
    if not path:
        return value
    node = document
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = value
    return document


ODD_VALUES = [
    0,
    -1,
    1,
    1.5,
    True,
    None,
    [],
    [[1]],
    {},
    {1: 2},
    "",
    "x" * 300,
    float("inf"),
    float("nan"),
    datetime.date(2026, 2, 28),
    b"bytes",
]


def test_any_value_in_any_field_is_a_grant_or_a_403():
    """A pinned file is caller-written: whatever it holds, the answer is a Grant or a
    Denied naming the problem, never another exception."""
    full = copy.deepcopy(PINNED)
    full["clients"]["workflows"] = [".github/workflows/x.yml"]
    full["sandbox"]["trusted_files"] = [{"path": "a", "to": "b"}]
    full["capabilities"] = {"effects": [{"effect": "check_run", "name": "n", "conclusions": ["neutral"]}]}
    full["clients"]["workflows"] = [".github/workflows/agent-sandbox-oidc-probe.yml"]
    baseline = run(Repo({("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): full}))
    assert isinstance(baseline, authorize.Grant), "the unmodified document must grant, or nothing below is tested"
    granted = denied = 0
    for path in list(_paths(full)):
        for value in ODD_VALUES:
            pinned._CACHE.clear()
            repo = Repo(
                {("pytorch/ciforge", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): _substitute(full, path, value)}
            )
            try:
                assert isinstance(run(repo), authorize.Grant)
                granted += 1
            except Denied:
                denied += 1
    assert granted
    assert denied


@pytest.mark.parametrize(
    "repos",
    [
        [
            dict(CIFORGE),
            {"repository": "pytorch/pytorch", "repository_id": "65600975", "repository_owner_id": "21003710"},
        ],
        [{**CIFORGE, "repository_id": "1"}],
        [{**CIFORGE, "repository": "pytorch/other"}],
        [{"repository": "pytorch/pytorch", "repository_id": "65600975", "repository_owner_id": "21003710"}],
    ],
    ids=["extra-client", "wrong-id", "wrong-name", "other-repo"],
)
def test_a_pinned_manifest_admits_exactly_its_own_repository(repos):
    with pytest.raises(Denied, match="exactly one client"):
        run(with_pinned(clients={"repos": repos, "triggers": ["workflow_dispatch"]}))


@pytest.mark.parametrize("extra", ["pull_request", "workflow_run", "pull_request_target", "issue_comment"])
def test_a_pinned_manifest_cannot_widen_the_delegations_triggers(extra):
    with pytest.raises(Denied, match="does not admit"):
        run(with_pinned(clients={"repos": [dict(CIFORGE)], "triggers": ["workflow_dispatch", extra]}))


def test_a_pinned_manifest_may_clone_its_clients_own_private_repository():
    sandbox = {**PINNED["sandbox"], "repos": ["pytorch/ciforge"]}
    assert run(with_pinned(sandbox=sandbox)).clone_repo == "pytorch/ciforge"


@pytest.mark.parametrize(
    "sandbox",
    [
        {"repos": ["pytorch/pytorch", "pytorch/secret"]},
        {"repos": ["pytorch/pytorch", "PyTorch/Secret"]},
        {"mcp_services": {"github": {"repos": ["pytorch/secret"], "toolsets": ["issues"]}}},
    ],
    ids=["clone", "clone-other-case", "mcp"],
)
def test_a_pinned_manifest_reaches_no_other_private_repository(monkeypatch, sandbox):
    monkeypatch.setattr(kube, "PRIVATE_REPOS", kube.PRIVATE_REPOS | {"pytorch/secret"})
    with pytest.raises(Denied, match=r"names private repositories \['pytorch/secret'\]"):
        run(with_pinned(sandbox={**PINNED["sandbox"], **sandbox}))


def test_a_delegation_names_only_known_mcp_services():
    document = copy.deepcopy(DELEGATION)
    document["delegate"]["mcp_services"] = ["github", "nope"]
    with pytest.raises(manifest.ManifestError, match=r"unknown services \['nope'\]"):
        manifest.parse(document, "example")


def test_a_pinned_manifest_grants_only_the_mcp_services_its_delegation_allows():
    assert MANIFESTS["ciforge-pinned"].mcp_services == {"github", "clickhouse"}
    sandbox = {**PINNED["sandbox"], "mcp_services": {"grafana_metrics": {}}}
    with pytest.raises(Denied, match=r"grants MCP services \['grafana_metrics'\] that ciforge-pinned does not allow"):
        run(with_pinned(sandbox=sandbox))


def test_a_pytorch_pinned_manifest_cannot_reach_ciforge():
    pytorch = {"repository": "pytorch/pytorch", "repository_id": "65600975", "repository_owner_id": "21003710"}
    workflow = "pytorch/pytorch/.github/workflows/cherry-pick-review.yml@refs/heads/main"
    claims = {
        **PINNED_CLAIMS,
        **pytorch,
        "workflow_ref": workflow,
        "job_workflow_ref": workflow,
        "ref": "refs/heads/main",
    }
    document = {**PINNED, "clients": {"repos": [pytorch], "triggers": ["workflow_dispatch"]}}
    document["sandbox"] = {**PINNED["sandbox"], "repos": ["pytorch/ciforge"]}
    repo = Repo({("pytorch/pytorch", SHA, ".github/agent-sandbox/pr-review-eval.yaml"): document})
    with pytest.raises(Denied, match="names private repositories"):
        run(repo, claims=claims, name="pytorch-pinned/pr-review-eval")


def test_the_pinned_manifests_own_clients_region_also_applies():
    narrower = with_pinned(
        clients={"repos": [dict(CIFORGE)], "triggers": ["workflow_dispatch"], "workflows": [".github/workflows/x.yml"]}
    )
    with pytest.raises(Denied, match="not listed"):
        run(narrower)
    with pytest.raises(Denied, match="not a trigger"):
        run(Repo(), claims={**PINNED_CLAIMS, "event_name": "push"})  # the delegation admits push; the file does not


def test_an_unreachable_proxy_is_not_a_denial():
    def down(repo, sha, path):
        raise pinned.Unavailable("git-proxy is down")

    with pytest.raises(pinned.Unavailable):
        run(down)


def test_a_parsed_manifest_is_cached_by_commit_and_failures_are_not():
    repo = Repo()
    run(repo)
    run(repo)
    assert len(repo.reads) == 1
    other = "c" * 40
    with pytest.raises(Denied):
        run(repo, claims={**PINNED_CLAIMS, "job_workflow_sha": other})
    with pytest.raises(Denied):
        run(repo, claims={**PINNED_CLAIMS, "job_workflow_sha": other})
    assert repo.reads.count(("pytorch/ciforge", other, ".github/agent-sandbox/pr-review-eval.yaml")) == 2


def test_the_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(pinned, "CACHE_ENTRIES", 2)
    files = {("pytorch/ciforge", c * 40, ".github/agent-sandbox/pr-review-eval.yaml"): PINNED for c in "abc"}
    repo = Repo(files)
    for c in "abc":
        run(repo, claims={**PINNED_CLAIMS, "job_workflow_sha": c * 40})
    assert len(pinned._CACHE) == 2


# --- the fetch, against a stand-in git-proxy ---------------------------------------------


class _Proxy(BaseHTTPRequestHandler):
    answers: ClassVar[dict] = {}
    paths: ClassVar[list] = []

    def do_GET(self):
        self.paths.append(self.path)
        answer = self.answers.get(self.path, (404, b"Not Found", {}))
        if isinstance(answer, list):  # answered in turn, the last one repeated
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        code, body, headers = answer
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        if not {"Content-Length", "Transfer-Encoding", "X-Close-Delimited"} & set(headers):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(pinned, "RETRY_DELAYS_S", (0, 0))


@pytest.fixture
def proxy(monkeypatch):
    _Proxy.answers, _Proxy.paths = {}, []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(pinned, "GIT_PROXY_CONTENTS", f"127.0.0.1:{httpd.server_address[1]}")
    yield _Proxy
    httpd.shutdown()
    httpd.server_close()


PATH = ".github/agent-sandbox/pr-review-eval.yaml"
URL_PATH = f"/contents/pytorch/ciforge/{SHA}/{PATH}"


def test_fetch_asks_git_proxy_for_the_file_at_the_commit(proxy):
    proxy.answers[URL_PATH] = (200, b"name: x\n", {})
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) == b"name: x\n"
    assert proxy.paths == [URL_PATH]


def test_fetch_reads_a_404_as_no_such_file(proxy):
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) is None


@pytest.mark.parametrize("code", [401, 403, 500, 502])
def test_fetch_reads_any_other_error_as_unavailable_with_its_reason(proxy, code):
    proxy.answers[URL_PATH] = (code, b"repository is not on the git-proxy contents allowlist", {})
    with pytest.raises(pinned.Unavailable, match=f"HTTP {code}.*allowlist"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_fetch_retries_a_5xx(proxy, code):
    proxy.answers[URL_PATH] = [(code, b"upstream blip", {}), (200, b"name: x\n", {})]
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) == b"name: x\n"
    assert proxy.paths == [URL_PATH, URL_PATH]


def test_fetch_retries_a_truncated_body(proxy):
    proxy.answers[URL_PATH] = [(200, b"name: x\n", {"Content-Length": "100"}), (200, b"name: x\n", {})]
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) == b"name: x\n"
    assert len(proxy.paths) == 2


def test_fetch_gives_up_after_three_attempts(proxy):
    proxy.answers[URL_PATH] = (502, b"still down", {})
    with pytest.raises(pinned.Unavailable, match=r"HTTP 502.*still down"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)
    assert len(proxy.paths) == 1 + len(pinned.RETRY_DELAYS_S) == 3


@pytest.mark.parametrize("code", [401, 403, 429])
def test_fetch_does_not_retry_a_refusal(proxy, code):
    """A 4xx is git-proxy's or GitHub's decision; asking again gets the same answer."""
    proxy.answers[URL_PATH] = (code, b"no", {})
    with pytest.raises(pinned.Unavailable, match=f"HTTP {code}"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)
    assert proxy.paths == [URL_PATH]


def test_fetch_reads_an_error_with_a_broken_body_as_unavailable(proxy):
    proxy.answers[URL_PATH] = (500, b"40\r\nshort", {"Transfer-Encoding": "chunked"})
    with pytest.raises(pinned.Unavailable, match=r"HTTP 500 for .*: $"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_describe_survives_an_exception_that_cannot_be_printed():
    class Unprintable(Exception):
        def __str__(self):
            raise ValueError("too long to print")

    assert pinned._describe(Unprintable()) == "Unprintable: "


def test_fetch_does_not_follow_a_redirect(proxy):
    proxy.answers[URL_PATH] = (302, b"", {"Location": "http://203.0.113.1/elsewhere"})
    with pytest.raises(pinned.Unavailable, match="HTTP 302"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)
    assert proxy.paths == [URL_PATH]


def test_fetch_refuses_an_oversized_file(proxy):
    proxy.answers[URL_PATH] = (200, b"#" * (pinned.MAX_BYTES + 1), {})
    with pytest.raises(manifest.ManifestError, match="larger than"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_without_a_proxy_is_unavailable(monkeypatch):
    monkeypatch.setattr(pinned, "GIT_PROXY_CONTENTS", "")
    with pytest.raises(pinned.Unavailable, match="GIT_PROXY_CONTENTS"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_of_an_unreachable_proxy_is_unavailable(monkeypatch):
    monkeypatch.setattr(pinned, "GIT_PROXY_CONTENTS", "127.0.0.1:9")  # discard port: nothing listens
    with pytest.raises(pinned.Unavailable, match="could not read"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_refuses_a_truncated_body(proxy):
    """Fewer bytes than the Content-Length, then the connection closes: urllib returns
    what arrived without an error, and a truncated manifest can still parse."""
    proxy.answers[URL_PATH] = (200, b"name: x\n", {"Content-Length": "100"})
    with pytest.raises(pinned.Unavailable, match="8 bytes, Content-Length '100'"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_accepts_a_complete_chunked_body(proxy):
    proxy.answers[URL_PATH] = (200, b"8\r\nname: x\n\r\n0\r\n\r\n", {"Transfer-Encoding": "chunked"})
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) == b"name: x\n"


def test_fetch_refuses_a_body_with_no_length(proxy):
    """Delimited only by the connection closing, a truncation cannot be detected."""
    proxy.answers[URL_PATH] = (200, b"name: x\n", {"X-Close-Delimited": "1"})
    with pytest.raises(pinned.Unavailable, match="no length"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_reads_a_broken_chunked_body_as_unavailable(proxy):
    """A chunked body cut short raises http.client.IncompleteRead, not an OSError."""
    proxy.answers[URL_PATH] = (200, b"40\r\nname: x\n", {"Transfer-Encoding": "chunked"})
    with pytest.raises(pinned.Unavailable, match="IncompleteRead"):
        pinned.fetch_file("pytorch/ciforge", SHA, PATH)


def test_fetch_ignores_ambient_proxy_settings(proxy, monkeypatch):
    # NO_PROXY here would exempt the loopback stand-in and let the test pass without the
    # protection it is about.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    proxy.answers[URL_PATH] = (200, b"ok", {})
    assert pinned.fetch_file("pytorch/ciforge", SHA, PATH) == b"ok"


# --- the deployed pieces agree -----------------------------------------------------------

GIT_PROXY_MANIFEST = MODULE / "kubernetes" / "base" / "git-proxy.yaml"


def _nginx_template() -> str:
    return yaml.safe_load(GIT_PROXY_MANIFEST.read_text().split("\n---\n")[0])["data"]["default.conf.template"]


def _contents_location() -> re.Pattern:
    match = re.search(r'location ~ "(\^/contents/[^"]+)"', _nginx_template())
    assert match, "no contents location in the git-proxy template"
    return re.compile(match.group(1).replace("(?<", "(?P<"))


def test_git_proxy_serves_every_path_a_checked_in_delegation_reads():
    location = _contents_location()
    for d in MANIFESTS.values():
        if not isinstance(d, manifest.Delegation):
            continue
        for client in d.clients:
            path = f"/contents/{client.repository}/{SHA}/{d.path}/pr-review-eval.yaml"
            assert location.fullmatch(path), f"{d.name}: git-proxy has no location for {path}"


@pytest.mark.parametrize(
    "path",
    [
        f"/contents/pytorch/ciforge/main/{PATH}",
        f"/contents/pytorch/ciforge/{SHA[:39]}/{PATH}",
        f"/contents/pytorch/ciforge/{SHA}/.github/workflows/x.yaml",
        f"/contents/pytorch/ciforge/{SHA}/.github/agent-sandbox/sub/x.yaml",
        f"/contents/pytorch/ciforge/{SHA}/.github/agent-sandbox/../secrets.yaml",
        f"/contents/pytorch/ciforge/{SHA}/.github/agent-sandbox/x.yml",
        f"/contents/pytorch/ciforge/{SHA}/README.md",
    ],
)
def test_git_proxy_serves_nothing_else_of_the_repository(path):
    assert not _contents_location().fullmatch(path)


def test_the_contents_allowlist_names_exactly_the_delegating_clients():
    block = _nginx_template().split("map $uri $contents_allowed {", 1)[1].split("}", 1)[0]
    allowed = set(re.findall(r'"~\^/contents/(\S+?)/"\s+1;', block))
    delegating = {c.repository for d in MANIFESTS.values() if isinstance(d, manifest.Delegation) for c in d.clients}
    assert allowed
    assert allowed == delegating


def _servers() -> dict[str, str]:
    """Each server block of the template, by its listen port. The YAML block scalar's
    indentation is already gone, so a server closes with a `}` at column 0."""
    blocks = _nginx_template().split("\nserver {\n")[1:]
    return {re.search(r"listen \[::\]:(\d+);", b).group(1): b.split("\n}\n", 1)[0] for b in blocks}


def _directives(block: str) -> set[str]:
    return {line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("#")}


def test_the_contents_server_is_separate_and_verifies_the_rest_api():
    servers = _servers()
    assert set(servers) == {"8080", "8081"}
    assert "/contents/" not in servers["8080"], "task pods reach :8080; the contents location must not be there"
    contents = _directives(servers["8081"])
    for directive in (
        "proxy_ssl_verify on;",
        "proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;",
        "proxy_ssl_server_name on;",
        "proxy_ssl_name api.github.com;",
        "proxy_set_header Host api.github.com;",
        'proxy_set_header Authorization "Basic ${GIT_PROXY_BASIC_AUTH}";',
        "proxy_pass https://api.github.com/repos/$owner/$repo/contents/$file?ref=$sha;",
        # Read only: PUT and DELETE on this API path write and delete files.
        "limit_except GET {",
        "if ($contents_allowed = 0) {",
    ):
        assert directive in contents, directive
    assert sum(d.startswith("proxy_pass") for d in contents) == 1
    assert sum(d.startswith("location ~") for d in contents) == 1
    assert "proxy_http_version 1.1;" in contents
    # The blocks must deny, not merely exist.
    assert re.search(r"limit_except GET \{\s*deny all;\s*\}", servers["8081"])
    assert re.search(r"if \(\$contents_allowed = 0\) \{\s*return 403 ", servers["8081"])
    assert not any(d.startswith("proxy_pass") and "github.com/$owner/$repo.git" in d for d in contents)


def test_the_contents_location_takes_the_names_a_manifest_may_have():
    """A name NAME_RE accepts but nginx does not would read as a 502, not a 403."""
    name_class = manifest.NAME_RE.pattern.removeprefix("^").removesuffix("$")
    assert f"(?P<file>\\.github/agent-sandbox/{name_class}\\.yaml)$" in _contents_location().pattern


def test_the_dispatcher_is_pointed_at_the_contents_port():
    document = MODULE / "kubernetes" / "base" / "dispatcher.yaml"
    deployment = next(d for d in yaml.safe_load_all(document.read_text()) if d and d["kind"] == "Deployment")
    env = {e["name"]: e.get("value") for c in deployment["spec"]["template"]["spec"]["containers"] for e in c["env"]}
    assert env["GIT_PROXY_CONTENTS"].endswith(":8081")
    service = next(d for d in yaml.safe_load_all(GIT_PROXY_MANIFEST.read_text()) if d and d["kind"] == "Service")
    assert {"name": "contents", "port": 8081, "targetPort": "contents"} in service["spec"]["ports"]
    proxy = next(d for d in yaml.safe_load_all(GIT_PROXY_MANIFEST.read_text()) if d and d["kind"] == "Deployment")
    ports = proxy["spec"]["template"]["spec"]["containers"][0]["ports"]
    assert {"name": "contents", "containerPort": 8081} in ports


def _policies() -> dict:
    document = MODULE / "kubernetes" / "base" / "networkpolicy.yaml"
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(document.read_text()) if d}


def test_git_proxy_admits_task_pods_to_clone_and_the_dispatcher_to_contents_only():
    """The dispatcher's side, its exact egress, is test_sandboxd_files'."""
    ingress = _policies()["git-proxy-ingress"]["spec"]["ingress"]
    assert ingress == [
        {
            "from": [{"podSelector": {"matchLabels": {"app": "sandbox-task"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}],
        },
        {
            "from": [{"podSelector": {"matchLabels": {"app": "sandbox-dispatcher"}}}],
            "ports": [{"protocol": "TCP", "port": 8081}],
        },
    ]


def test_every_clone_location_needs_the_tasks_grant():
    clone = _servers()["8080"]
    fetches = re.findall(r"location ~ \^/\(\?<owner>.*?\n    \}", clone, re.S)
    assert len(fetches) == 2
    assert all("auth_request /_grant;" in f for f in fetches)
    check = re.search(r"location = /_grant \{.*?\n    \}", clone, re.S).group(0)
    assert "internal;" in check
    assert "proxy_pass http://$gateway:8080/git-grant;" in check
    assert "GIT_PROXY_BASIC_AUTH" not in check
    assert 'proxy_set_header X-Sandbox-Grant "";' in clone, "the grant must not be forwarded to GitHub"
