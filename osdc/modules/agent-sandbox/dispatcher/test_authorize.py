"""The authorization policy, as a table, against the manifests actually checked in."""

from __future__ import annotations

import copy
import dataclasses
from pathlib import Path

import authorize
import manifest
import pytest
import yaml
from authorize import Denied
from authorize import authorize as authorize_fn

MODULE = Path(__file__).resolve().parent.parent
MANIFESTS = manifest.load_dir(MODULE / "kubernetes" / "base" / "capabilities")

# A token the ciforge-experiments manifest admits, with every claim the policy reads.
# Shaped after the real one minted by a ciforge job on the ue1 runners (2026-09-22).
GOOD_CLAIMS = {
    "repository": "pytorch/ciforge",
    "repository_id": "1133856973",
    "repository_owner_id": "21003710",
    "workflow_ref": "pytorch/ciforge/.github/workflows/agent-sandbox-oidc-probe.yml@refs/heads/iz2/oidc-probe",
    "job_workflow_ref": "pytorch/ciforge/.github/workflows/agent-sandbox-oidc-probe.yml@refs/heads/iz2/oidc-probe",
    "event_name": "workflow_dispatch",
    "runner_environment": "self-hosted",
    "ref_protected": "false",
}
GOOD_REQUEST = {"manifest": "ciforge-experiments", "task": "summarise the diff"}


def claims(**overrides):
    return {**GOOD_CLAIMS, **overrides}


def request(**overrides):
    return {**GOOD_REQUEST, **overrides}


def test_an_admitted_caller_gets_a_grant_from_its_manifest():
    grant = authorize_fn(claims(), request(), MANIFESTS)
    assert grant.caller == "pytorch/ciforge"
    assert grant.manifest == "ciforge-experiments"
    assert grant.clone_repo == "pytorch/ciforge", "a manifest's first repository is the default"
    assert grant.model == MANIFESTS["ciforge-experiments"].model
    assert grant.task == "summarise the diff"


def test_an_unprotected_ref_is_not_a_reason_to_deny():
    """The manifest is pinned on the default branch, so the client can be untrusted
    (framework RFC). v1's ref_protected rule stood in for a manifest and is gone."""
    assert authorize_fn(claims(ref_protected="false"), request(), MANIFESTS).caller == "pytorch/ciforge"


def test_a_pr_triggered_client_is_admitted_where_its_manifest_allows_it():
    grant = authorize_fn(claims(event_name="pull_request"), request(manifest="ciforge-pr-review"), MANIFESTS)
    assert grant.model == "us.anthropic.claude-opus-5-5"


# pytorch's review_sandbox job: hardened-pr-review-run.yml on the default branch, started
# by workflow_run. Each stage's arguments are representative of the job's (the same flags,
# shorter values), not a copy: these tests check the manifest, not the caller.
PYTORCH_REVIEW = claims(
    repository="pytorch/pytorch",
    repository_id="65600975",
    workflow_ref="pytorch/pytorch/.github/workflows/hardened-pr-review-run.yml@refs/heads/main",
    job_workflow_ref="pytorch/pytorch/.github/workflows/hardened-pr-review-run.yml@refs/heads/main",
    event_name="workflow_run",
)
PYTORCH_REVIEW_STAGES = {
    "a": (
        "--effort", "high",
        "--allowedTools", "Skill,Read(~/.claude/skills/pr-review/**),Glob(//home/sandbox/trusted/**),"
        "Read(//home/sandbox/trusted/**/REVIEW.md),Read(//workspace/repo/**),Agent",
        "--disallowedTools", "Bash,Write,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch,ScheduleWakeup",
        "--max-turns", "60",
        "--append-system-prompt", "## Offline\nThis review has no Bash, gh, git or network.",
    ),
    "b": (
        "--effort", "medium",
        "--allowedTools", "Read(//workspace/repo/**),Read(//workspace/inputs/stage-a-review.md)",
        "--disallowedTools", "Bash,Agent,Write,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch,ScheduleWakeup",
        "--max-turns", "30",
        "--json-schema", '{"type":"object"}',
    ),
}  # fmt: skip


@pytest.mark.parametrize("stage", sorted(PYTORCH_REVIEW_STAGES))
def test_pytorchs_review_gets_its_skills_guides_and_denies(stage):
    body = request(
        manifest="pytorch-pr-review",
        repo="pytorch/pytorch",
        ref="8f93c6b1562c9190ae646141a03d7074a5c48361",
        harness_args=PYTORCH_REVIEW_STAGES[stage],
    )
    grant = authorize_fn(PYTORCH_REVIEW, body, MANIFESTS)
    assert grant.harness == "claude-code"
    assert grant.model == "us.anthropic.claude-opus-5-5", "the caller passes no --model"
    assert grant.trusted_checkout is True
    assert {(f.path, f.to) for f in grant.trusted_files} == {
        (".agents/skills/pr-review", ".claude/skills/pr-review"),
        (".agents/skills/cuda-streams", ".claude/skills/cuda-streams"),
    }
    assert grant.harness_args[:2] == (
        "--disallowedTools",
        "Bash,Write,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch,ScheduleWakeup,Read(//proc/**),Read(~/.aws/**)",
    )
    assert grant.harness_args[2:] == PYTORCH_REVIEW_STAGES[stage]
    assert grant.deadline_s == 2100
    # The job publishes the review itself; the run only reads.
    assert grant.effects == ()
    assert grant.mcp_services == ()


def test_pytorchs_review_manifest_admits_one_repo_trigger_workflow_and_runner_kind():
    m = MANIFESTS["pytorch-pr-review"]
    assert [(c.repository, c.repository_id, c.repository_owner_id) for c in m.clients] == [
        ("pytorch/pytorch", "65600975", "21003710")
    ]
    assert m.triggers == {"workflow_run"}
    assert m.workflows == {".github/workflows/hardened-pr-review-run.yml"}
    assert m.runner_environments == {"self-hosted"}
    assert m.sandbox_repos == ("pytorch/pytorch",)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"event_name": "pull_request"}, "not a trigger"),
        ({"event_name": "pull_request_target"}, "not a trigger"),
        ({"workflow_ref": "pytorch/pytorch/.github/workflows/lint.yml@refs/heads/main"}, "workflow is not listed"),
        ({"repository": "pytorch/test-infra", "repository_id": "1"}, "not a client"),
        # The workflow's other jobs with an OIDC token run on GitHub's runners.
        ({"runner_environment": "github-hosted"}, "runner"),
    ],
)
def test_pytorchs_review_manifest_admits_only_the_review_workflow_run(overrides, reason):
    assert authorize_fn(PYTORCH_REVIEW, request(manifest="pytorch-pr-review"), MANIFESTS).caller == "pytorch/pytorch"
    with pytest.raises(Denied, match=reason):
        authorize_fn({**PYTORCH_REVIEW, **overrides}, request(manifest="pytorch-pr-review"), MANIFESTS)


def test_the_grant_is_frozen():
    grant = authorize_fn(claims(), request(), MANIFESTS)
    with pytest.raises(dataclasses.FrozenInstanceError):
        grant.clone_repo = "attacker/repo"


@pytest.mark.parametrize("name", [None, "", 5])
def test_a_request_without_a_manifest_is_denied(name):
    body = request()
    if name is None:
        del body["manifest"]
    else:
        body["manifest"] = name
    with pytest.raises(Denied, match="must name a capability manifest"):
        authorize_fn(claims(), body, MANIFESTS)


def test_an_unknown_manifest_is_denied():
    with pytest.raises(Denied, match="unknown capability manifest"):
        authorize_fn(claims(), request(manifest="nope"), MANIFESTS)


@pytest.mark.parametrize(
    "override",
    [{"repository_id": "999"}, {"repository_owner_id": "999"}, {"repository_id": None}],
    ids=["other-repo", "other-owner", "no-repo"],
)
def test_a_caller_the_manifest_does_not_list_is_denied(override):
    """Ids, not names: a repository can be renamed and its old name re-registered."""
    with pytest.raises(Denied, match="not a client"):
        authorize_fn(claims(**override), request(), MANIFESTS)


def test_the_right_repo_under_the_wrong_manifest_is_denied():
    with pytest.raises(Denied, match="not a client"):
        authorize_fn(claims(), request(manifest="osdc-integration-test"), MANIFESTS)


def test_an_event_the_manifest_does_not_list_is_denied():
    with pytest.raises(Denied, match="not a trigger"):
        authorize_fn(claims(event_name="pull_request"), request(), MANIFESTS)


def test_a_missing_event_is_denied_rather_than_ignored():
    with pytest.raises(Denied, match="no event_name"):
        authorize_fn(claims(event_name=None), request(), MANIFESTS)


def test_a_workflow_outside_the_client_repo_is_denied():
    with pytest.raises(Denied, match="workflow is not in the client repository"):
        authorize_fn(claims(workflow_ref="attacker/repo/.github/workflows/x.yml@refs/heads/main"), request(), MANIFESTS)


def test_a_reusable_workflow_from_elsewhere_is_denied():
    """Checking only workflow_ref lets an allowed repo delegate its identity to a
    workflow living anywhere."""
    with pytest.raises(Denied, match="job workflow"):
        authorize_fn(
            claims(job_workflow_ref="attacker/repo/.github/workflows/reusable.yml@refs/heads/main"),
            request(),
            MANIFESTS,
        )


def test_an_absent_job_workflow_ref_is_denied():
    without = {k: v for k, v in GOOD_CLAIMS.items() if k != "job_workflow_ref"}
    with pytest.raises(Denied, match="job workflow"):
        authorize_fn(without, request(), MANIFESTS)


def test_a_workflow_ref_without_a_ref_part_is_denied():
    with pytest.raises(Denied, match="workflow is not in the client repository"):
        authorize_fn(claims(workflow_ref="pytorch/ciforge/.github/workflows/x.yml"), request(), MANIFESTS)


def _canary_claims(workflow: str, job_workflow: str | None = None) -> dict:
    return claims(
        repository_id="398371105",
        workflow_ref=f"pytorch/pytorch-canary/{workflow}@refs/pull/1/merge",
        job_workflow_ref=f"pytorch/pytorch-canary/{job_workflow or workflow}@refs/pull/1/merge",
        event_name="pull_request",
    )


def test_a_listed_workflow_is_admitted():
    canary = _canary_claims(".github/workflows/integration-test.yaml")
    assert authorize_fn(canary, request(manifest="osdc-integration-test"), MANIFESTS).caller == "pytorch/pytorch-canary"


def test_an_unlisted_workflow_is_denied_when_the_manifest_lists_workflows():
    with pytest.raises(Denied, match="not listed"):
        authorize_fn(
            _canary_claims(".github/workflows/other.yml"), request(manifest="osdc-integration-test"), MANIFESTS
        )


def test_an_unlisted_reusable_workflow_is_denied_even_from_a_listed_entry():
    canary = _canary_claims(".github/workflows/integration-test.yaml", ".github/workflows/other.yml")
    with pytest.raises(Denied, match="not listed"):
        authorize_fn(canary, request(manifest="osdc-integration-test"), MANIFESTS)


def test_an_unexpected_runner_environment_is_denied():
    for value in ("github-hosted", None):
        with pytest.raises(Denied, match="runner environment"):
            authorize_fn(claims(runner_environment=value), request(), MANIFESTS)


def test_a_manifest_can_admit_github_hosted_runners():
    name = GOOD_REQUEST["manifest"]
    opted_in = {name: dataclasses.replace(MANIFESTS[name], runner_environments=frozenset({"github-hosted"}))}
    grant = authorize_fn(claims(runner_environment="github-hosted"), request(), opted_in)
    assert grant.manifest == name
    with pytest.raises(Denied, match="runner environment"):
        authorize_fn(claims(runner_environment="self-hosted"), request(), opted_in)


def test_the_request_chooses_only_among_the_manifests_repositories():
    pr = claims(event_name="pull_request")
    grant = authorize_fn(pr, request(manifest="ciforge-pr-review", repo="pytorch/test-infra"), MANIFESTS)
    assert grant.clone_repo == "pytorch/test-infra"
    with pytest.raises(Denied, match="does not allow cloning"):
        authorize_fn(pr, request(manifest="ciforge-pr-review", repo="attacker/evil"), MANIFESTS)


def test_the_request_never_chooses_the_model():
    """authorize() never reads `model`; http_api refuses one that disagrees."""
    grant = authorize_fn(claims(), request(model="some.expensive.model"), MANIFESTS)
    assert grant.model == MANIFESTS["ciforge-experiments"].model


def test_a_base_reaches_the_grant():
    assert authorize_fn(claims(), request(base="a" * 40), MANIFESTS).base == "a" * 40


@pytest.mark.parametrize("field", ["task", "ref", "base", "repo"])
def test_a_non_string_field_is_denied(field):
    with pytest.raises(Denied, match="must be strings"):
        authorize_fn(claims(), request(**{field: {"$ref": "x"}}), MANIFESTS)


class TestPullRequestSelector:
    """`pr` is a SELECTOR, like `ref`: it picks what to look at inside a repository the
    manifest allows, so it comes from the request and is bounded by the fact that the
    repository list does not."""

    def test_a_pull_request_number_reaches_the_grant(self):
        assert authorize_fn(claims(), request(pr=42), MANIFESTS).pr == 42

    def test_no_pull_request_is_zero_not_none(self):
        """Zero rather than None so the task env has one thing to stringify."""
        assert authorize_fn(claims(), request(), MANIFESTS).pr == 0

    def test_a_boolean_is_refused_rather_than_read_as_pull_request_one(self):
        """isinstance(True, int) is True, so an unguarded check turns a caller that
        sent {"pr": true} into a real review of a real pull request it never named."""
        with pytest.raises(Denied, match="pr"):
            authorize_fn(claims(), request(pr=True), MANIFESTS)

    @pytest.mark.parametrize("value", [-1, "7", 1.5, [7]], ids=["negative", "string", "float", "list"])
    def test_a_non_integer_is_refused(self, value):
        with pytest.raises(Denied, match="pr"):
            authorize_fn(claims(), request(pr=value), MANIFESTS)

    def test_the_repository_is_still_the_manifests_choice(self):
        """The selector does not widen what it selects from: a PR number names a pull
        request of a repository the manifest allows, never another one's."""
        with pytest.raises(Denied, match="does not allow cloning"):
            authorize_fn(claims(), request(pr=42, repo="attacker/evil"), MANIFESTS)


# The repositories the checked-in manifests may name that are PUBLIC, so the task pod
# fetches them anonymously. Everything else a manifest grants is private and has to be
# routed through git-proxy. A new repository in any manifest fails the test below until
# it is put in one list or the other on purpose.
PUBLIC_REPOS = frozenset({"pytorch/pytorch", "pytorch/test-infra", "pytorch/ci-infra"})


def test_every_private_repo_a_manifest_grants_is_routed_through_the_proxy():
    """The load-bearing pairing. A private repository that kube does not route is fetched
    anonymously and 404s; one kube routes but nginx does not allowlist gets a 403
    (test_dispatcher compares kube with nginx)."""
    import kube

    # A delegation grants no repositories; a pinned manifest's are not known until it is read.
    granted = {repo for m in MANIFESTS.values() if isinstance(m, manifest.Manifest) for repo in m.sandbox_repos}
    for repo in granted - PUBLIC_REPOS:
        assert repo in kube.PRIVATE_REPOS, f"{repo} is granted but not routed through git-proxy"
    assert granted >= kube.PRIVATE_REPOS, "a repository is routed through git-proxy that no manifest grants"
    assert not PUBLIC_REPOS & kube.PRIVATE_REPOS


def test_the_owner_key_carries_the_manifest():
    """Two manifests listing one repository must not share results through /status."""
    experiments = authorize_fn(claims(), request(), MANIFESTS)
    review = authorize_fn(claims(event_name="pull_request"), request(manifest="ciforge-pr-review"), MANIFESTS)
    assert experiments.caller == review.caller
    assert experiments.owner != review.owner


def test_a_branch_name_containing_an_at_sign_is_admitted():
    ref = "pytorch/ciforge/.github/workflows/probe.yml@refs/heads/feature@v2"
    assert authorize_fn(claims(workflow_ref=ref, job_workflow_ref=ref), request(), MANIFESTS).caller


def test_a_reusable_workflow_pinned_by_sha_is_admitted():
    job = "pytorch/ciforge/.github/workflows/reusable.yml@" + "a" * 40
    assert authorize_fn(claims(job_workflow_ref=job), request(), MANIFESTS).caller


def test_a_workflow_path_hiding_a_second_at_sign_is_denied():
    """Split at the first `@` and `listed.yaml@unlisted.yaml@refs/...` reads as listed."""
    sneaky = _canary_claims(".github/workflows/integration-test.yaml@unlisted.yaml")
    with pytest.raises(Denied, match="workflow is not in the client repository"):
        authorize_fn(sneaky, request(manifest="osdc-integration-test"), MANIFESTS)


def test_the_policy_is_data_in_git_not_process_configuration():
    """Manifests move the policy out of code, not out of review: authorize.py itself
    reads nothing from its environment or the filesystem. The one exception to judging
    only the checked-in manifests it is given, a delegating manifest, reads the caller's
    file through pinned.py, which owns that IO; this grep does not see past the import."""
    source = Path(authorize.__file__).read_text()
    for reader in ("os.environ", "os.getenv", "getenv", "import os", "from os import", "open(", "read_text"):
        assert reader not in source, f"authorize.py references {reader!r}"


def test_caller_keys_do_not_collide_across_repositories():
    """Grant.caller is half of the /status ownership key. Two client entries naming the
    same repository with different ids would share results."""
    by_name: dict[str, str] = {}
    for m in MANIFESTS.values():
        for client in m.clients:
            assert by_name.setdefault(client.repository, client.repository_id) == client.repository_id


def _ingress_namespaces() -> list[str]:
    document = MODULE / "kubernetes" / "base" / "networkpolicy.yaml"
    ingress = next(
        d
        for d in yaml.safe_load_all(document.read_text())
        if d and d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "sandbox-agent-ingress"
    )
    return [
        peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for rule in ingress["spec"]["ingress"]
        for peer in rule["from"]
        if "namespaceSelector" in peer
    ]


def test_an_admissible_caller_can_actually_reach_run():
    """The policy and the NetworkPolicy must describe an overlapping set of callers:
    /run is reachable only from in-cluster namespaces, whose runners mint self-hosted
    tokens."""
    assert _ingress_namespaces(), "sandbox-agent-ingress admits no namespace this test can read"
    for m in MANIFESTS.values():
        assert "self-hosted" in m.runner_environments, f"{m.name}: no caller of it could reach /run"


def test_the_integration_test_is_admitted_by_its_manifest():
    """`test-agent-sandbox` runs in pytorch-canary on pull_request. If its manifest does
    not admit it, enabling enforcement breaks the one job that proves the sandbox works."""
    template = MODULE.parent.parent / "integration-tests" / "workflows" / "integration-test.yaml.tpl"
    assert "test-agent-sandbox:" in template.read_text()
    m = MANIFESTS["osdc-integration-test"]
    assert "pull_request" in m.triggers
    assert ".github/workflows/integration-test.yaml" in m.workflows


def test_every_canary_call_to_run_carries_a_token():
    """With REQUIRE_AUTH on, a canary step that posts to /run without a token gets a 401
    and fails the job; the step asserting the 401 uses /status, so no /run call is exempt.
    Each call is read up to its body (`-d`, or `-F` for a multipart one), where its headers end."""
    template = MODULE.parent.parent / "integration-tests" / "workflows" / "integration-test.yaml.tpl"
    lines = template.read_text().split("\n")
    calls = [i for i, line in enumerate(lines) if '"$SANDBOX/run"' in line]
    assert calls, "found no /run call in the canary"
    for i in calls:
        end = next(j for j in range(i, len(lines)) if lines[j].strip().startswith(("-d ", "-F ")) or " -d " in lines[j])
        call = "\n".join(lines[i - 1 : end + 1])
        assert "Authorization: Bearer" in call, f"canary /run call at line {i + 1} sends no token"
        assert "$MANIFEST" in call, f"canary /run call at line {i + 1} names no manifest"


def test_manifests_are_not_shared_mutable_state():
    """authorize() must not edit what it is handed."""
    before = copy.deepcopy(MANIFESTS)
    authorize_fn(claims(), request(), MANIFESTS)
    assert before == MANIFESTS


def test_an_unparseable_require_auth_value_crashes_rather_than_disabling_auth(monkeypatch):
    import http_api

    monkeypatch.setenv("REQUIRE_AUTH", "tru")
    with pytest.raises(RuntimeError, match="REQUIRE_AUTH"):
        http_api._flag("REQUIRE_AUTH", "false")


def test_the_grant_carries_the_manifests_deadline():
    custom = {
        **MANIFESTS,
        "ciforge-experiments": dataclasses.replace(MANIFESTS["ciforge-experiments"], deadline_s=2100),
    }
    assert authorize_fn(claims(), request(), custom).deadline_s == 2100


def test_only_an_opted_in_manifest_accepts_a_trusted_files_sha():
    sha = "a" * 40
    with pytest.raises(Denied, match="does not allow trusted_files_sha"):
        authorize_fn(claims(), request(trusted_files_sha=sha), MANIFESTS)
    m = dataclasses.replace(
        MANIFESTS["ciforge-experiments"],
        triggers=frozenset({"workflow_dispatch"}),
        trusted_files=(manifest.TrustedFile("skill", "skill", True),),
    )
    custom = {m.name: m}
    assert authorize_fn(claims(), request(), custom).trusted_files_sha == ""
    assert authorize_fn(claims(), request(trusted_files_sha=sha), custom).trusted_files_sha == sha
    for bad in ["main", sha[:7], sha.upper(), None, True]:
        with pytest.raises(Denied, match="trusted_files_sha"):
            authorize_fn(claims(), request(trusted_files_sha=bad), custom)


def test_the_grant_carries_the_manifests_trusted_checkout():
    assert authorize_fn(claims(), request(), MANIFESTS).trusted_checkout is False
    custom = {
        **MANIFESTS,
        "ciforge-experiments": dataclasses.replace(
            MANIFESTS["ciforge-experiments"], harness="claude-code", trusted_checkout=True
        ),
    }
    assert authorize_fn(claims(), request(), custom).trusted_checkout is True


def _claude_code_manifests():
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="claude-code")
    return {**MANIFESTS, m.name: m}


def test_a_callers_harness_args_may_not_load_from_the_trusted_checkout():
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="claude-code", trusted_checkout=True)
    custom = {**MANIFESTS, m.name: m}
    bad = request(harness_args=("--append-system-prompt-file", "/home/sandbox/trusted/x.md"))
    with pytest.raises(authorize.Denied, match="may not load from the trusted checkout"):
        authorize_fn(claims(), bad, custom)
    ok = request(harness_args=("--append-system-prompt-file", "/home/sandbox/skills/x.md"))
    assert authorize_fn(claims(), ok, custom).trusted_checkout is True


def test_a_manifests_last_flag_cannot_take_a_callers_path_into_the_checkout():
    m = dataclasses.replace(
        MANIFESTS["ciforge-experiments"], harness="pi", harness_args=("--result-schema",), trusted_checkout=True
    )
    custom = {**MANIFESTS, m.name: m}
    bad = request(harness_args=("/home/sandbox/trusted/schema.json",))
    with pytest.raises(Denied, match="may not load from the trusted checkout"):
        authorize_fn(claims(), bad, custom)
    ok = request(harness_args=("/home/sandbox/schemas/schema.json",))
    assert authorize_fn(claims(), ok, custom).harness_args == ("--result-schema", "/home/sandbox/schemas/schema.json")


def test_a_claude_code_manifest_carries_the_harness_args():
    grant = authorize_fn(claims(), request(harness_args=("--effort", "high")), _claude_code_manifests())
    assert grant.harness == "claude-code"
    assert grant.harness_args == ("--effort", "high")


def test_the_manifests_harness_args_go_before_the_callers():
    m = dataclasses.replace(
        MANIFESTS["ciforge-experiments"], harness="claude-code", harness_args=("--disallowedTools", "Bash")
    )
    grant = authorize_fn(claims(), request(harness_args=("--effort", "high")), {**MANIFESTS, m.name: m})
    assert grant.harness_args == ("--disallowedTools", "Bash", "--effort", "high")


def test_a_pi_manifests_args_go_before_the_callers():
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="pi", harness_args=("--exclude-tools", "bash"))
    grant = authorize_fn(claims(), request(harness_args=("--thinking", "low")), {**MANIFESTS, m.name: m})
    assert grant.harness == "pi"
    assert grant.harness_args == ("--exclude-tools", "bash", "--thinking", "low")


def test_a_caller_flag_pi_refuses_is_denied():
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="pi")
    with pytest.raises(Denied, match="--approve"):
        authorize_fn(claims(), request(harness_args=("--approve",)), {**MANIFESTS, m.name: m})


def test_a_caller_cannot_override_a_flag_the_manifest_set():
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="pi", harness_args=("--tools", ""))
    with pytest.raises(Denied, match="--tools"):
        authorize_fn(claims(), request(harness_args=("--tools", "bash")), {**MANIFESTS, m.name: m})


def test_harness_args_for_a_builtin_manifest_are_denied():
    with pytest.raises(Denied, match="harness"):
        authorize_fn(claims(), request(harness_args=("--effort", "high")), MANIFESTS)


def test_a_builtin_manifest_without_harness_args_has_none():
    grant = authorize_fn(claims(), request(), MANIFESTS)
    assert grant.harness == "builtin"
    assert grant.harness_args == ()


def test_a_flag_the_harness_refuses_is_denied():
    with pytest.raises(Denied, match="--dangerously-skip-permissions"):
        authorize_fn(claims(), request(harness_args=("--dangerously-skip-permissions",)), _claude_code_manifests())


def test_the_grant_carries_mcp_services():
    services = (manifest.McpService("github", ("pytorch/pytorch",), ("issues",)),)
    m = dataclasses.replace(MANIFESTS["ciforge-experiments"], harness="claude-code", mcp_services=services)
    grant = authorize_fn(claims(), request(), {**MANIFESTS, m.name: m})
    assert grant.mcp_services == services


def test_a_grant_without_mcp_services_has_none():
    assert authorize_fn(claims(), request(), MANIFESTS).mcp_services == ()
