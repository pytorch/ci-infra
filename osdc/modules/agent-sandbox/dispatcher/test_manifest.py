"""The manifest loader, and the manifests actually checked in.

The checked-in manifests are loaded here with the same loader the dispatcher uses, so a
malformed one fails CI instead of crashlooping the dispatcher after a deploy.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import manifest
import pytest
import sizes
import yaml
from manifest import ManifestError

MODULE = Path(__file__).resolve().parent.parent
CAPABILITIES = MODULE / "kubernetes" / "base" / "capabilities"

GOOD = {
    "name": "example",
    "owner": "pytorch-dev-infra",
    "clients": {
        "repos": [{"repository": "pytorch/ciforge", "repository_id": "1", "repository_owner_id": "2"}],
        "triggers": ["push"],
    },
    "model": {"id": "us.anthropic.claude-opus-5-5"},
    "sandbox": {"repos": ["pytorch/pytorch"]},
}


def mutated(path: str, value):
    """GOOD with the dotted `path` set to `value` (or deleted, for value=DELETE)."""
    document = copy.deepcopy(GOOD)
    *parents, leaf = path.split(".")
    node = document
    for key in parents:
        node = node[int(key)] if key.isdigit() else node[key]
    if value is DELETE:
        del node[leaf]
    else:
        node[leaf] = value
    return document


DELETE = object()


def test_a_good_manifest_parses():
    m = manifest.parse(GOOD, "example")
    assert m.name == "example"
    assert m.clients[0].repository_id == "1"
    assert m.triggers == {"push"}
    assert m.workflows == frozenset()
    assert m.model == "us.anthropic.claude-opus-5-5"
    assert m.sandbox_repos == ("pytorch/pytorch",)


def test_the_size_defaults_to_the_default_size():
    assert manifest.parse(GOOD, "example").size == manifest.DEFAULT_SIZE == "l-x86iavx512-6-11"


def test_a_manifest_may_pick_a_size():
    """Any def name parses; whether it has a pool is the dispatcher's startup check."""
    assert manifest.parse(mutated("sandbox.size", "l-x86iavx512-46-85"), "example").size == "l-x86iavx512-46-85"


@pytest.mark.parametrize("value", ["", "Big", "l_x86", "../x", 7])
def test_a_size_must_be_a_dns_label(value):
    with pytest.raises(manifest.ManifestError, match=r"sandbox\.size"):
        manifest.parse(mutated("sandbox.size", value), "example")


def test_every_checked_in_manifest_names_a_defined_size():
    """Manifests and size defs ship together, so a size with no def is caught here, before
    the dispatcher would refuse to start on it."""
    defined = {p.stem for p in (MODULE / "defs").glob("*.yaml")}
    loaded = manifest.load_dir(CAPABILITIES)
    assert {m.size for m in loaded.values() if not isinstance(m, manifest.Delegation)} <= defined


def test_the_harness_defaults_to_builtin():
    assert manifest.parse(GOOD, "example").harness == "builtin"


def test_a_manifest_can_pick_claude_code():
    assert manifest.parse(mutated("sandbox.harness", "claude-code"), "example").harness == "claude-code"


def test_a_manifest_can_pick_pi():
    m = manifest.parse(mutated("sandbox.harness", "pi"), "example")
    assert (m.harness, m.harness_args) == ("pi", ())
    document = mutated("sandbox.harness", "pi")
    document["sandbox"]["harness_args"] = ["--exclude-tools", "bash"]
    assert manifest.parse(document, "example").harness_args == ("--exclude-tools", "bash")


def test_a_pi_manifest_is_held_to_pis_rules():
    document = mutated("sandbox.harness", "pi")
    document["sandbox"]["harness_args"] = ["--skill", "/workspace/repo/x"]
    with pytest.raises(ManifestError, match=r"sandbox\.harness_args"):
        manifest.parse(document, "example")


def test_an_unknown_harness_is_refused():
    with pytest.raises(ManifestError, match=r"sandbox\.harness"):
        manifest.parse(mutated("sandbox.harness", "codex"), "example")


def _claude_code_with_args(args):
    document = mutated("sandbox.harness", "claude-code")
    document["sandbox"]["harness_args"] = args
    return document


def test_a_manifest_sets_harness_args():
    m = manifest.parse(_claude_code_with_args(["--disallowedTools", "Bash"]), "example")
    assert m.harness_args == ("--disallowedTools", "Bash")


def test_harness_args_default_to_none():
    assert manifest.parse(mutated("sandbox.harness", "claude-code"), "example").harness_args == ()


def test_harness_args_for_the_builtin_agent_are_refused():
    with pytest.raises(ManifestError, match="built-in"):
        manifest.parse(mutated("sandbox.harness_args", ["--effort", "high"]), "example")


@pytest.mark.parametrize("args", [["--permission-mode", "auto"], ["--agents", "{}"], "--disallowedTools Bash"])
def test_harness_args_are_held_to_the_callers_rules(args):
    with pytest.raises(ManifestError, match=r"sandbox\.harness_args"):
        manifest.parse(_claude_code_with_args(args), "example")


def test_model_is_optional_and_empty_means_the_default():
    assert manifest.parse(mutated("model", DELETE), "example").model == ""
    assert manifest.parse(mutated("model", {"id": ""}), "example").model == ""


def test_runner_environments_default_to_self_hosted():
    assert manifest.parse(GOOD, "example").runner_environments == {"self-hosted"}
    m = manifest.parse(mutated("clients.runner_environments", ["self-hosted", "github-hosted"]), "example")
    assert m.runner_environments == {"self-hosted", "github-hosted"}


def test_workflows_are_parsed_when_present():
    m = manifest.parse(mutated("clients.workflows", [".github/workflows/review.yml"]), "example")
    assert m.workflows == {".github/workflows/review.yml"}


@pytest.mark.parametrize(
    ("path", "value", "why"),
    [
        ("surprise", "x", "unknown top-level key"),
        ("clients.surprise", "x", "unknown key in a region"),
        ("clients.repos.0.surprise", "x", "unknown key in a client repo"),
        ("model.surprise", "x", "unknown key in model"),
        ("sandbox.surprise", "x", "unknown key in sandbox"),
        ("name", "Example", "name not lowercase"),
        ("name", "other", "name does not match the file"),
        ("owner", "", "empty owner"),
        ("owner", DELETE, "missing owner"),
        ("clients", DELETE, "missing clients"),
        ("clients", [], "clients not a mapping"),
        ("clients.repos", [], "no client repos"),
        ("clients.repos", "pytorch/ciforge", "client repos not a list"),
        ("clients.repos.0.repository_id", 1, "integer id"),
        ("clients.repos.0.repository_id", "abc", "non-numeric id"),
        ("clients.repos.0.repository", "ciforge", "repository without an owner"),
        ("clients.repos.0.repository_owner_id", DELETE, "missing owner id"),
        ("clients.triggers", [], "no triggers"),
        ("clients.triggers", "push", "triggers not a list"),
        ("clients.triggers", ["push", "push"], "duplicate trigger"),
        ("clients.triggers", [1], "non-string trigger"),
        ("clients.workflows", ["review.yml"], "workflow outside .github/workflows"),
        ("clients.runner_environments", [], "no runner environments"),
        ("clients.runner_environments", ["laptop"], "unknown runner environment"),
        ("clients.runner_environments", "self-hosted", "runner environments not a list"),
        ("model", {"id": 5}, "non-string model"),
        ("model", {}, "model without id"),
        ("sandbox", DELETE, "missing sandbox"),
        ("sandbox.repos", [], "no sandbox repos"),
        ("sandbox.repos", ["not a repo"], "malformed sandbox repo"),
    ],
)
def test_a_malformed_manifest_is_refused(path, value, why):
    with pytest.raises(ManifestError):
        manifest.parse(mutated(path, value), "example")


def test_effects_parse():
    document = copy.deepcopy(GOOD)
    document["capabilities"] = {
        "effects": [
            {"effect": "pr_comment", "max_bytes": 1000},
            {"effect": "check_run", "name": "ai-review", "conclusions": ["neutral", "success"]},
        ]
    }
    m = manifest.parse(document, "example")
    assert [e.kind for e in m.effects] == ["pr_comment", "check_run"]
    assert m.effects[0].max_bytes == 1000
    assert m.effects[1].conclusions == {"neutral", "success"}


def test_no_capabilities_means_read_only():
    assert manifest.parse(GOOD, "example").effects == ()


@pytest.mark.parametrize(
    "effects",
    [
        "pr_comment",
        [{"effect": "merge"}],
        [{"effect": "pr_comment", "name": "x"}],
        [{"effect": "pr_comment", "max_bytes": 0}],
        [{"effect": "pr_comment", "max_bytes": True}],
        [{"effect": "pr_comment", "max_bytes": 10**9}],
        [{"effect": "check_run", "name": "ai-review"}],
        [{"effect": "check_run", "conclusions": ["neutral"]}],
        [{"effect": "check_run", "name": "ai-review", "conclusions": ["action_required"]}],
        [{"effect": "check_run", "name": "bad\nname", "conclusions": ["neutral"]}],
        [{"effect": "pr_comment"}, {"effect": "pr_comment"}],
        [{"effect": "pr_comment", "surprise": 1}],
    ],
)
def test_malformed_effects_are_refused(effects):
    document = copy.deepcopy(GOOD)
    document["capabilities"] = {"effects": effects}
    with pytest.raises(ManifestError):
        manifest.parse(document, "example")


def test_a_trailing_newline_does_not_slip_past_a_pattern():
    with pytest.raises(ManifestError):
        manifest.parse(mutated("clients.repos.0.repository_id", "1\n"), "example")


def test_the_same_client_repo_twice_is_refused():
    document = copy.deepcopy(GOOD)
    document["clients"]["repos"].append(dict(document["clients"]["repos"][0]))
    with pytest.raises(ManifestError, match="listed twice"):
        manifest.parse(document, "example")


def test_a_non_mapping_document_is_refused():
    with pytest.raises(ManifestError, match="expected a mapping"):
        manifest.parse(["not", "a", "mapping"], "example")


def test_load_dir_keys_manifests_by_name(tmp_path):
    (tmp_path / "example.yaml").write_text(yaml.safe_dump(GOOD))
    (tmp_path / "notes.txt").write_text("ignored")
    assert list(manifest.load_dir(tmp_path)) == ["example"]


def test_an_empty_or_missing_directory_is_an_error_not_an_empty_policy(tmp_path):
    with pytest.raises(ManifestError, match="no capability manifests"):
        manifest.load_dir(tmp_path)
    with pytest.raises(ManifestError, match="no capability manifests"):
        manifest.load_dir(tmp_path / "absent")


def test_invalid_yaml_is_reported_with_the_file_name(tmp_path):
    (tmp_path / "broken.yaml").write_text("name: [unclosed")
    with pytest.raises(ManifestError, match=r"broken\.yaml"):
        manifest.load_dir(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        # The case that matters: a later key erasing an earlier restriction.
        "clients:\n  workflows: [.github/workflows/a.yaml]\n  workflows: []\n",
        "name: example\nname: other\n",
        # A merge from an inline mapping: through an alias, the alias is refused first.
        "clients:\n  <<: {triggers: [push]}\n",
        'owner: !!str {=: "a", =: "b"}\n',
        'owner: !!str {=: "a", <<: {=: "b"}}\n',
    ],
    ids=["nested-restriction-erased", "top-level", "merge-key", "scalar-tagged-duplicate", "scalar-tagged-merge"],
)
def test_a_repeated_or_merged_key_is_refused_before_parsing(tmp_path, text):
    (tmp_path / "example.yaml").write_text(text)
    with pytest.raises(
        ManifestError, match=r"example\.yaml: not valid YAML.*(duplicate key|merge keys|stand in for a scalar)"
    ):
        manifest.load_dir(tmp_path)


def test_the_strict_loader_still_reads_a_normal_manifest(tmp_path):
    (tmp_path / "example.yaml").write_text(yaml.safe_dump(GOOD))
    assert manifest.load_dir(tmp_path)["example"] == manifest.parse(copy.deepcopy(GOOD), "example")


def test_every_checked_in_manifest_loads():
    loaded = manifest.load_dir(CAPABILITIES)
    assert loaded, "no manifests are checked in"


def test_every_checked_in_manifest_is_in_the_configmap():
    """kustomize's configMapGenerator takes an explicit file list. A manifest missing
    from it passes review, never reaches the cluster, and the caller it was written for
    is denied with no hint why."""
    kustomization = yaml.safe_load((MODULE / "kubernetes" / "base" / "kustomization.yaml").read_text())
    generators = {g["name"]: g for g in kustomization["configMapGenerator"]}
    listed = {Path(f).name for f in generators["agent-capabilities"]["files"]}
    on_disk = {p.name for p in CAPABILITIES.glob("*.yaml")}
    assert listed == on_disk


def test_the_dispatcher_ships_with_auth_required():
    """Stated explicitly rather than left to the code default, so a reader of the
    Deployment sees the posture and the rollback switch in one place."""
    documents = yaml.safe_load_all((MODULE / "kubernetes" / "base" / "dispatcher.yaml").read_text())
    deployment = next(d for d in documents if d and d["kind"] == "Deployment")
    env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["REQUIRE_AUTH"] == "true"


def test_the_dispatcher_mounts_the_manifests_where_the_loader_looks():
    documents = yaml.safe_load_all((MODULE / "kubernetes" / "base" / "dispatcher.yaml").read_text())
    deployment = next(d for d in documents if d and d["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    volume = next(v for v in pod["volumes"] if v.get("configMap", {}).get("name") == "agent-capabilities")
    mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume["name"])
    assert Path(mount["mountPath"]) == manifest.MANIFEST_DIR


def test_the_dispatcher_mounts_the_sizes_where_the_loader_looks():
    documents = yaml.safe_load_all((MODULE / "kubernetes" / "base" / "dispatcher.yaml").read_text())
    deployment = next(d for d in documents if d and d["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    volume = next(v for v in pod["volumes"] if v.get("configMap", {}).get("name") == "sandbox-sizes")
    mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume["name"])
    assert Path(mount["mountPath"]) / "sizes.json" == sizes.SIZES_FILE


def test_the_dispatcher_restarts_when_the_sizes_change():
    """It reads the sizes once at startup; deploy.sh substitutes the digest of sizes.json
    into this annotation, so a changed size rolls the Deployment."""
    documents = yaml.safe_load_all((MODULE / "kubernetes" / "base" / "dispatcher.yaml").read_text())
    deployment = next(d for d in documents if d and d["kind"] == "Deployment")
    annotations = deployment["spec"]["template"]["metadata"]["annotations"]
    assert annotations["osdc.io/sizes-sha256"] == "__SIZES_SHA256__"
    assert "__SIZES_SHA256__" in (MODULE / "deploy.sh").read_text()


def test_input_files_default_to_the_documented_limits():
    assert manifest.parse(GOOD, "example").input_limits == manifest.InputLimits(32, 1024 * 1024, 4 * 1024 * 1024)


def test_input_files_may_be_set_in_part_and_up_to_the_ceiling():
    region = {"max_count": manifest.MAX_INPUT_FILES_CEILING, "max_total_bytes": manifest.MAX_INPUT_BYTES_CEILING}
    limits = manifest.parse(mutated("sandbox.input_files", region), "example").input_limits
    assert limits == manifest.InputLimits(
        max_count=manifest.MAX_INPUT_FILES_CEILING,
        max_bytes=manifest.InputLimits().max_bytes,
        max_total_bytes=manifest.MAX_INPUT_BYTES_CEILING,
    )


@pytest.mark.parametrize(
    ("region", "match"),
    [
        ({"max_count": 0}, "max_count: must be an integer"),
        ({"max_count": manifest.MAX_INPUT_FILES_CEILING + 1}, "max_count: must be an integer"),
        ({"max_count": True}, "max_count: must be an integer"),
        ({"max_bytes": "1"}, "max_bytes: must be an integer"),
        ({"max_total_bytes": manifest.MAX_INPUT_BYTES_CEILING + 1}, "max_total_bytes: must be an integer"),
        ({"max_bytes": 2048, "max_total_bytes": 1024}, "max_bytes is larger than max_total_bytes"),
        ({"max_files": 3}, "unknown key"),
        ([], "expected a mapping"),
    ],
)
def test_input_files_out_of_range_or_misspelled_are_errors(region, match):
    """The ceilings exist because the dispatcher holds a task's inputs in memory."""
    with pytest.raises(ManifestError, match=match):
        manifest.parse(mutated("sandbox.input_files", region), "example")


def test_output_files_default_to_16_mib_and_may_rise_to_the_ceiling():
    assert manifest.parse(GOOD, "example").output_limits == manifest.OutputLimits(16 * 1024 * 1024)
    region = {"max_total_bytes": manifest.MAX_OUTPUT_BYTES_CEILING}
    assert manifest.parse(mutated("sandbox.output_files", region), "example").output_limits.max_total_bytes == (
        manifest.MAX_OUTPUT_BYTES_CEILING
    )


@pytest.mark.parametrize(
    ("region", "match"),
    [
        ({"max_total_bytes": manifest.MAX_OUTPUT_BYTES_CEILING + 1}, "must be an integer"),
        ({"max_total_bytes": 0}, "must be an integer"),
        ({"max_count": 1}, "unknown key"),
    ],
)
def test_output_files_out_of_range_or_misspelled_are_errors(region, match):
    with pytest.raises(ManifestError, match=match):
        manifest.parse(mutated("sandbox.output_files", region), "example")


def test_sha_override_requires_manual_dispatch_and_separate_destinations():
    entry = {"path": "skill", "to": "skills", "allow_sha_override": True}
    doc = mutated("sandbox.trusted_files", [entry])
    with pytest.raises(ManifestError, match="workflow_dispatch"):
        manifest.parse(doc, "example")
    doc["clients"]["triggers"] = ["workflow_dispatch"]
    assert manifest.parse(doc, "example").trusted_files[0].allow_sha_override
    with pytest.raises(ManifestError, match="boolean"):
        manifest.parse(mutated("sandbox.trusted_files", [dict(entry, allow_sha_override="false")]), "example")
    doc["sandbox"]["trusted_files"].append({"path": "other", "to": "skills/other"})
    with pytest.raises(ManifestError, match="overlap"):
        manifest.parse(doc, "example")


def test_trusted_files_map_a_repository_path_to_a_place_under_home():
    region = [{"path": ".agents/skills/pr-review", "to": ".claude/skills/pr-review"}]
    m = manifest.parse(mutated("sandbox.trusted_files", region), "example")
    assert m.trusted_files == (manifest.TrustedFile(".agents/skills/pr-review", ".claude/skills/pr-review"),)
    assert manifest.parse(GOOD, "example").trusted_files == ()


@pytest.mark.parametrize(
    ("region", "match"),
    [
        ([{"path": "../x", "to": "a"}], "path"),
        ([{"path": "a", "to": "/etc/a"}], "to"),
        ([{"path": "a/./b", "to": "a"}], "path"),
        ([{"path": "a", "to": "b/.."}], "to"),
        ([{"path": "a b", "to": "a"}], "path"),
        ([{"path": "", "to": "a"}], "path"),
        ([{"path": "a"}], "missing key"),
        ([{"path": "a", "to": "b", "mode": 1}], "unknown key"),
        ([{"path": "a", "to": "b"}, {"path": "c", "to": "b"}], "same place"),
        ([{"path": f"p{i}", "to": f"t{i}"} for i in range(17)], "at most 16"),
        ({"path": "a", "to": "b"}, "expected a list"),
    ],
)
def test_trusted_files_must_be_plain_paths(region, match):
    with pytest.raises(ManifestError, match=match):
        manifest.parse(mutated("sandbox.trusted_files", region), "example")


def _with_checkout(checkout=True, trusted_files=None, harness_name="claude-code", harness_args=None):
    doc = mutated("sandbox.harness", harness_name)
    doc["sandbox"]["trusted_checkout"] = checkout
    if trusted_files is not None:
        doc["sandbox"]["trusted_files"] = trusted_files
    if harness_args is not None:
        doc["sandbox"]["harness_args"] = harness_args
    return doc


def test_a_trusted_checkout_is_on_or_off():
    assert manifest.parse(_with_checkout(), "example").trusted_checkout is True
    assert manifest.parse(_with_checkout(harness_name="pi"), "example").trusted_checkout is True
    assert manifest.parse(_with_checkout(False, harness_name="builtin"), "example").trusted_checkout is False
    assert manifest.parse(GOOD, "example").trusted_checkout is False


def test_a_trusted_checkout_needs_a_harness_that_can_read_it():
    with pytest.raises(ManifestError, match="built-in agent cannot read it"):
        manifest.parse(mutated("sandbox.trusted_checkout", True), "example")


@pytest.mark.parametrize("value", ["trusted", "true", 1, None, ["trusted"]])
def test_a_trusted_checkout_must_be_a_boolean(value):
    with pytest.raises(ManifestError, match="expected true or false"):
        manifest.parse(_with_checkout(value), "example")


@pytest.mark.parametrize("to", ["trusted", "trusted/x.md", "trusted/a/b"])
def test_no_trusted_file_may_land_in_the_checkout(to):
    with pytest.raises(ManifestError, match="would land in ~/trusted"):
        manifest.parse(_with_checkout(trusted_files=[{"path": "a", "to": to}]), "example")
    # Without the checkout the same destination is allowed.
    doc = mutated("sandbox.trusted_files", [{"path": "a", "to": to}])
    assert manifest.parse(doc, "example").trusted_files == (manifest.TrustedFile("a", to),)


def test_a_trusted_checkout_beside_trusted_files_is_fine():
    m = manifest.parse(_with_checkout(trusted_files=[{"path": "a", "to": "trusted-skills"}]), "example")
    assert m.trusted_checkout is True
    assert m.trusted_files == (manifest.TrustedFile("a", "trusted-skills"),)


def test_the_manifests_harness_args_may_not_load_from_the_trusted_checkout():
    args = ["--append-system-prompt-file", "/home/sandbox/trusted/prompt.md"]
    with pytest.raises(ManifestError, match="may not load from the trusted checkout"):
        manifest.parse(_with_checkout(harness_args=args), "example")
    args = ["--append-system-prompt-file", "/home/sandbox/skills/prompt.md"]
    assert manifest.parse(_with_checkout(harness_args=args), "example").harness_args == tuple(args)


def test_the_deadline_defaults_to_900_seconds_and_may_rise_to_35_minutes():
    assert manifest.parse(GOOD, "example").deadline_s == manifest.DEFAULT_DEADLINE_S == 900
    m = manifest.parse(mutated("sandbox.deadline_seconds", manifest.MAX_DEADLINE_S), "example")
    assert m.deadline_s == 2100


@pytest.mark.parametrize("value", [299, 2101, True, "900", 900.0])
def test_a_deadline_out_of_range_is_an_error(value):
    with pytest.raises(ManifestError, match="deadline_seconds"):
        manifest.parse(mutated("sandbox.deadline_seconds", value), "example")


def test_the_pr_review_manifest_allows_the_review_its_35_minutes():
    assert manifest.load_dir(CAPABILITIES)["ciforge-pr-review"].deadline_s == 2100


# --- MCP services --------------------------------------------------------------------------


def _with_mcp(services, harness="claude-code"):
    document = mutated("sandbox.harness", harness)
    document["sandbox"]["mcp_services"] = services
    return document


GITHUB_GRANT = {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues", "repos"]}}


def test_mcp_services_loads(monkeypatch):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    m = manifest.parse(_with_mcp(GITHUB_GRANT), "example")
    assert m.mcp_services == (manifest.McpService("github", ("pytorch/pytorch",), ("issues", "repos")),)


def test_mcp_access_defaults_to_read(monkeypatch):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    assert manifest.parse(_with_mcp(GITHUB_GRANT), "example").mcp_services[0].access == "read"
    explicit = {"github": {**GITHUB_GRANT["github"], "access": "read"}}
    assert manifest.parse(_with_mcp(explicit), "example").mcp_services[0].access == "read"


def test_mcp_exclude_tools_loads(monkeypatch):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    grant = {"github": {**GITHUB_GRANT["github"], "exclude_tools": ["search_issues", "list_issues"]}}
    service = manifest.parse(_with_mcp(grant), "example").mcp_services[0]
    assert service.exclude_tools == ("search_issues", "list_issues")
    assert manifest.parse(_with_mcp(GITHUB_GRANT), "example").mcp_services[0].exclude_tools == ()


def test_mcp_access_is_read_only_for_now():
    assert frozenset({"read"}) == manifest.MCP_ACCESS


def test_mcp_services_default_to_none():
    assert manifest.parse(GOOD, "example").mcp_services == ()


def test_the_github_ceiling():
    assert manifest.MCP_SERVICES["github"] == frozenset({"issues", "pull_requests", "repos"})


@pytest.mark.parametrize(
    ("services", "message"),
    [
        ({"gitlab": {"repos": ["a/b"], "toolsets": ["issues"]}}, "unknown MCP service"),
        ({"github": {"repos": ["a/b"], "toolsets": ["actions"]}}, "outside"),
        ({"github": {"repos": ["a/b"], "toolsets": []}}, "toolsets"),
        ({"github": {"repos": [], "toolsets": ["issues"]}}, "repos"),
        ({"github": {"repos": ["not-a-repo"], "toolsets": ["issues"]}}, "repos"),
        ({"github": {"repos": [f"a/r{i}" for i in range(17)], "toolsets": ["issues"]}}, "16"),
        ({"github": {"repos": ["a/b", "c/d"], "toolsets": ["issues"]}}, "one owner"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "extra": 1}}, "unknown key"),
        ({"github": {"toolsets": ["issues"]}}, "repos"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "access": "write"}}, "access"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "access": ["read"]}}, "access"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "exclude_tools": []}}, "exclude_tools"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "exclude_tools": "x"}}, "exclude_tools"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "exclude_tools": ["a,b"]}}, "exclude_tools"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "exclude_tools": ["Issue Read"]}}, "exclude_tools"),
        ({"github": {"repos": ["a/b"], "toolsets": ["issues"], "exclude_tools": [f"t{i}" for i in range(65)]}}, "64"),
        ({}, "mcp_services"),
        (["github"], "mcp_services"),
    ],
)
def test_mcp_services_refusals(monkeypatch, services, message):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    with pytest.raises(ManifestError, match=message):
        manifest.parse(_with_mcp(services), "example")


@pytest.mark.parametrize(
    "grant", [{"tables": ["default.*", "ci.*"]}, {"access": "read", "tables": ["default.*", "ci.*"]}]
)
def test_a_clickhouse_grant_names_the_databases_it_reads(monkeypatch, grant):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    m = manifest.parse(_with_mcp({"clickhouse": grant}), "example")
    assert m.mcp_services == (manifest.McpService("clickhouse", tables=("default.*", "ci.*")),)


@pytest.mark.parametrize(
    ("grant", "message"),
    [
        ({}, "tables"),
        ({"access": "read"}, "tables"),
        ({"tables": []}, "empty"),
        ({"tables": "default.*"}, "list"),
        ({"tables": ["default"]}, "tables"),
        ({"tables": ["default.workflow_job"]}, "tables"),
        ({"tables": ["*.*"]}, "tables"),
        ({"tables": ["Default.*"]}, "tables"),
        ({"tables": ["misc.*"]}, "misc"),
        ({"tables": ["ci.*", "ci.*"]}, "duplicate"),
        ({"tables": ["ci.*"], "repos": ["pytorch/pytorch"]}, "unknown key"),
        ({"tables": ["ci.*"], "toolsets": ["issues"]}, "unknown key"),
        ({"tables": ["ci.*"], "exclude_tools": ["run_query"]}, "unknown key"),
        ({"tables": ["ci.*"], "access": "write"}, "access"),
    ],
)
def test_a_clickhouse_grant_without_valid_tables_is_refused(monkeypatch, grant, message):
    """Deny by default: a clickhouse grant reads nothing until it names whole databases of
    clickhouse/grants.sql."""
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    with pytest.raises(ManifestError, match=message):
        manifest.parse(_with_mcp({"clickhouse": grant}), "example")


def test_the_clickhouse_databases_are_grants_sqls():
    text = (MODULE / "clickhouse" / "grants.sql").read_text()
    assert set(re.findall(r"^GRANT SELECT ON ([a-z_]+)\.", text, re.MULTILINE)) == manifest.CLICKHOUSE_DATABASES


def test_a_service_reads_only_the_fields_it_defines(monkeypatch):
    """Each service's grant is checked against its own fields; one it does not
    define is refused and stays empty."""
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    monkeypatch.setitem(manifest.MCP_SERVICES, "demo", frozenset())
    monkeypatch.setitem(manifest.MCP_GRANT_FIELDS, "demo", (frozenset({"access"}), frozenset()))
    m = manifest.parse(_with_mcp({"demo": {"access": "read"}}), "example")
    assert m.mcp_services == (manifest.McpService("demo"),)
    assert manifest.parse(_with_mcp({"demo": {}}), "example").mcp_services == (manifest.McpService("demo"),)
    with pytest.raises(ManifestError, match="unknown key"):
        manifest.parse(_with_mcp({"demo": {"repos": ["a/b"]}}), "example")


@pytest.mark.parametrize("harness", ["pi", "builtin"])
def test_mcp_services_need_a_harness_with_mcp(monkeypatch, harness):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    with pytest.raises(ManifestError, match="has no MCP support"):
        manifest.parse(_with_mcp(GITHUB_GRANT, harness=harness), "example")


def test_the_harnesses_with_mcp():
    assert frozenset({"claude-code", "pi"}) == manifest.MCP_HARNESSES


def test_pi_manifests_may_grant_mcp():
    m = manifest.parse(_with_mcp(GITHUB_GRANT, harness="pi"), "example")
    assert m.mcp_services[0].name == "github"


def test_claude_code_manifests_may_grant_mcp():
    m = manifest.parse(_with_mcp(GITHUB_GRANT), "example")
    assert m.mcp_services[0].name == "github"


def _grafana_services() -> list[str]:
    groups = yaml.safe_load((MODULE / "grafana" / "groups.yaml").read_text())["groups"]
    return ["grafana_" + g.replace("-", "_") for g in groups]


def test_each_grafana_group_is_a_service_granted_by_name():
    """A group's datasources are fixed by its Grafana account, so its grant carries only access."""
    for service in _grafana_services():
        assert manifest.MCP_SERVICES[service] == frozenset()
        assert manifest.MCP_GRANT_FIELDS[service] == (frozenset({"access"}), frozenset())


def test_a_manifest_grants_grafana_groups_one_at_a_time(monkeypatch):
    monkeypatch.setattr(manifest, "MCP_HARNESSES", frozenset({"claude-code"}))
    m = manifest.parse(_with_mcp({"grafana_metrics": {"access": "read"}, "grafana_osdc_logs": {}}), "example")
    assert [s.name for s in m.mcp_services] == ["grafana_metrics", "grafana_osdc_logs"]
    for grant, message in (
        ({"grafana": {}}, "unknown MCP service"),
        ({"grafana_metrics": {"tables": ["ci.*"]}}, "unknown key"),
    ):
        with pytest.raises(ManifestError, match=message):
            manifest.parse(_with_mcp(grant), "example")
