"""Unit tests for the OSDC integration test orchestrator (run.py + phases.py)."""

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from phases import (
    cleanup_stale_prs,
    clear_staging_pools,
    ensure_canary_repo,
    generate_workflow,
    prepare_pr,
    region_excluded_blocks,
)
from run import (
    CANARY_REPO,
    branch_name,
    derive_release_runner_group,
    format_duration,
    gh_api,
    has_module,
    is_prod_cluster,
    load_cluster_config,
    normalize_modules,
    parse_args,
    resolve,
    resolve_org_target,
    run_cmd_with_retry,
    safe_json_loads,
    verify_ecr_image_exists,
)

# ── Fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
def clusters_yaml(tmp_path):
    """Write a minimal clusters.yaml and return its path."""
    content = {
        "defaults": {
            "harbor": {"core_replicas": 2},
            "monitoring": {"grafana_cloud_url": "https://default.example.com"},
            "logging": {"namespace": "logging"},
        },
        "clusters": {
            "meta-staging-aws-ue1": {
                "cluster_name": "meta-staging-aws-ue1",
                "aws_region": "us-west-2",
                "modules": ["eks", "karpenter", "nodepools", "arc", "arc-runners"],
                "harbor": {"core_replicas": 1},
                "monitoring": {"grafana_cloud_url": "https://staging.example.com"},
                "arc-runners": {
                    "github_config_url": "https://github.com/pytorch",
                    "runner_group": "meta-prod-rg",
                    "additional_orgs": [
                        {
                            "github_config_url": "https://github.com/meta-pytorch",
                            "canary_repo": "meta-pytorch/test-infra",
                            "runner_group": "mp-rg",
                        },
                    ],
                },
            },
            "meta-prod-aws-ue2": {
                "cluster_name": "meta-prod-aws-ue2",
                "aws_region": "us-east-2",
                "modules": [
                    "eks",
                    "karpenter",
                    "nodepools",
                    "arc",
                    "arc-runners",
                    "nodepools-b200",
                    "arc-runners-b200",
                ],
            },
        },
    }
    p = tmp_path / "clusters.yaml"
    import yaml

    p.write_text(yaml.dump(content))
    return p


@pytest.fixture
def cfg_staging(clusters_yaml):
    """Return loaded config for meta-staging-aws-ue1."""
    return load_cluster_config(clusters_yaml, "meta-staging-aws-ue1")


@pytest.fixture
def cfg_production(clusters_yaml):
    """Return loaded config for meta-prod-aws-ue2."""
    return load_cluster_config(clusters_yaml, "meta-prod-aws-ue2")


@pytest.fixture
def workflow_template(tmp_path):
    """Create a minimal workflow template covering all TAG_REQUIREMENTS tags."""
    upstream = tmp_path / "upstream"
    wf_dir = upstream / "integration-tests" / "workflows"
    wf_dir.mkdir(parents=True)

    template = (
        "name: {{PREFIX}} integration test\n"
        "on: push\n"
        "jobs:\n"
        "  # BEGIN_ARC_RUNNERS\n"
        "  arc-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{CLUSTER_NAME}}"] }\n'
        "    steps:\n"
        "      - run: echo {{CLUSTER_ID}}\n"
        "  # END_ARC_RUNNERS\n"
        "  # BEGIN_ARC_RUNNERS\n"
        "  ecr-pull-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}l-x86iamx-8-32"] }\n'
        "    container:\n"
        "      image: 308535385114.dkr.ecr.us-east-1.amazonaws.com/pytorch/trusted/ci-image:{{ECR_PULL_RESOLVED_TAG}}\n"
        "    steps:\n"
        "      - name: Show resolved image info\n"
        "        run: echo SHA={{ECR_PULL_SHA}}\n"
        "      - name: Verify container is running\n"
        "        run: echo PASS\n"
        "  # END_ARC_RUNNERS\n"
        "  # BEGIN_GPU_T4\n"
        "  gpu-t4-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}t4-runner"] }\n'
        "    steps:\n"
        "      - run: echo t4\n"
        "  # END_GPU_T4\n"
        "  # BEGIN_OOM_KILL\n"
        "  oom-kill-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}l-x86iamx-8-32"] }\n'
        "    steps:\n"
        "      - run: echo oom\n"
        "  # BEGIN_OOM_KILL_GPU\n"
        "  oom-kill-gpu-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}l-x86aavx2-11-41-a10g"] }\n'
        "    steps:\n"
        "      - run: echo gpu-oom\n"
        "  # END_OOM_KILL_GPU\n"
        "  # END_OOM_KILL\n"
        "  # BEGIN_BUILDKIT\n"
        "  buildkit-job:\n"
        "    uses: ./.github/workflows/build-image.yaml\n"
        "  # END_BUILDKIT\n"
        "  # BEGIN_RELEASE\n"
        "  release-job:\n"
        '    runs-on: { group: "{{RELEASE_RUNNER_GROUP}}", labels: ["{{PREFIX}}rel-runner"] }\n'
        "    steps:\n"
        "      - run: echo release\n"
        "  # END_RELEASE\n"
    )
    (wf_dir / "integration-test.yaml.tpl").write_text(template)

    (wf_dir / "build-image.yaml").write_text("name: build-image\n")
    docker_dir = upstream / "integration-tests" / "docker" / "test-buildkit"
    docker_dir.mkdir(parents=True)
    (docker_dir / "Dockerfile").write_text("FROM alpine\n")

    return upstream


ALL_MODULES = [
    "arc-runners",
    "nodepools",
    "buildkit",
    "arc-runners-b200",
    "nodepools-b200",
]


# ── load_cluster_config ───────────────────────────────────────────────────


class TestLoadClusterConfig:
    def test_valid_cluster(self, clusters_yaml):
        cfg = load_cluster_config(clusters_yaml, "meta-staging-aws-ue1")
        assert cfg["cluster"]["cluster_name"] == "meta-staging-aws-ue1"
        assert cfg["cluster"]["aws_region"] == "us-west-2"
        assert "defaults" in cfg

    def test_missing_cluster(self, clusters_yaml):
        with pytest.raises(SystemExit):
            load_cluster_config(clusters_yaml, "nonexistent")


# ── resolve ───────────────────────────────────────────────────────────────


class TestResolve:
    def test_cluster_override(self, cfg_staging):
        # Cluster has core_replicas=1, defaults has 2
        assert resolve(cfg_staging, "harbor.core_replicas") == 1

    def test_defaults_fallback(self, cfg_staging):
        # logging.namespace only exists in defaults
        assert resolve(cfg_staging, "logging.namespace") == "logging"

    def test_nested_path(self, cfg_staging):
        assert resolve(cfg_staging, "monitoring.grafana_cloud_url") == "https://staging.example.com"

    def test_missing_with_default(self, cfg_staging):
        assert resolve(cfg_staging, "nonexistent.path", "fallback") == "fallback"

    def test_missing_without_default(self, cfg_staging):
        assert resolve(cfg_staging, "nonexistent.path") is None

    def test_top_level_key(self, cfg_staging):
        assert resolve(cfg_staging, "cluster_name") == "meta-staging-aws-ue1"


# ── normalize_modules ─────────────────────────────────────────────────────


class TestNormalizeModules:
    def test_opt_variant_adds_base_name(self):
        assert normalize_modules(["arc-runners-opt"]) == {"arc-runners-opt", "arc-runners"}

    def test_nodepools_opt_adds_base_name(self):
        assert normalize_modules(["nodepools-opt"]) == {"nodepools-opt", "nodepools"}

    def test_h100_variant_not_stripped(self):
        assert normalize_modules(["arc-runners-h100"]) == {"arc-runners-h100"}

    def test_b200_variant_not_stripped(self):
        assert normalize_modules(["arc-runners-b200"]) == {"arc-runners-b200"}

    def test_plain_module_unchanged(self):
        assert normalize_modules(["arc-runners"]) == {"arc-runners"}

    def test_empty_list(self):
        assert normalize_modules([]) == set()

    def test_ue1_module_set(self):
        assert normalize_modules(["arc-runners-opt", "nodepools-opt", "hf-cache", "buildkit"]) == {
            "arc-runners-opt",
            "arc-runners",
            "nodepools-opt",
            "nodepools",
            "hf-cache",
            "buildkit",
        }


# ── has_module ────────────────────────────────────────────────────────────


class TestHasModule:
    def test_present(self, cfg_staging):
        assert has_module(cfg_staging, "karpenter") is True

    def test_absent(self, cfg_staging):
        assert has_module(cfg_staging, "nodepools-b200") is False

    def test_b200_present(self, cfg_production):
        assert has_module(cfg_production, "nodepools-b200") is True
        assert has_module(cfg_production, "arc-runners-b200") is True

    def test_opt_variant_satisfies_base_arc_runners(self):
        cfg = {"cluster": {"modules": ["arc-runners-opt"]}, "defaults": {}}
        assert has_module(cfg, "arc-runners") is True

    def test_opt_variant_satisfies_base_nodepools(self):
        cfg = {"cluster": {"modules": ["nodepools-opt"]}, "defaults": {}}
        assert has_module(cfg, "nodepools") is True

    def test_opt_variant_still_matches_itself(self):
        cfg = {"cluster": {"modules": ["arc-runners-opt"]}, "defaults": {}}
        assert has_module(cfg, "arc-runners-opt") is True

    def test_h100_variant_not_aliased_to_base(self):
        cfg = {"cluster": {"modules": ["arc-runners-h100"]}, "defaults": {}}
        assert has_module(cfg, "arc-runners") is False

    def test_b200_variant_not_aliased_to_base(self):
        cfg = {"cluster": {"modules": ["arc-runners-b200"]}, "defaults": {}}
        assert has_module(cfg, "arc-runners") is False


# ── is_prod_cluster ───────────────────────────────────────────────────────


class TestIsProdCluster:
    @pytest.mark.parametrize(
        "cluster_id",
        ["meta-prod-aws-uw1", "meta-prod-aws-ue1", "meta-prod-aws-ue2", "lf-prod-aws-ue1", "lf-prod-aws-ue2"],
    )
    def test_prod_clusters(self, cluster_id):
        assert is_prod_cluster(cluster_id) is True

    @pytest.mark.parametrize(
        "cluster_id",
        ["meta-staging-aws-ue1", "meta-staging-aws-ue2"],
    )
    def test_staging_clusters(self, cluster_id):
        assert is_prod_cluster(cluster_id) is False

    def test_env_segment_not_substring(self):
        # "prod" must be the environment segment, not merely present elsewhere.
        assert is_prod_cluster("meta-staging-prodlike-uw1") is False

    def test_single_segment_id(self):
        assert is_prod_cluster("x") is False


# ── generate_workflow ─────────────────────────────────────────────────────


class TestGenerateWorkflow:
    def test_template_substitution(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=ALL_MODULES,
            runner_group="my-rg",
        )
        assert "name: cbr integration test" in result
        assert 'labels: ["meta-prod-aws-ue2"]' in result
        assert "echo meta-prod-aws-ue2" in result
        assert 'group: "my-rg"' in result
        assert "{{RUNNER_GROUP}}" not in result
        assert "{{PREFIX}}" not in result
        assert "{{CLUSTER_ID}}" not in result
        assert "{{CLUSTER_NAME}}" not in result

    def test_all_tags_kept_with_full_modules(self, workflow_template):
        # Staging cluster: the RELEASE block is only kept off prod (see
        # PROD_EXCLUDED_BLOCKS), so "all tags kept" is a non-prod assertion.
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=ALL_MODULES,
        )
        for job in (
            "arc-job",
            "gpu-t4-job",
            "buildkit-job",
            "release-job",
        ):
            assert job in result, f"missing {job}"
        assert "BEGIN_" not in result
        assert "END_" not in result

    def test_buildkit_stripped_when_module_missing(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=[
                "arc-runners",
                "nodepools",
                "arc-runners-b200",
                "nodepools-b200",
            ],
        )
        assert "buildkit-job" not in result
        assert "BEGIN_BUILDKIT" not in result
        assert "END_BUILDKIT" not in result
        assert "arc-job" in result

    def test_opt_variants_keep_arc_runner_jobs(self, workflow_template):
        # meta-prod-aws-ue1 runs the -opt shim modules. arc-runners-opt / nodepools-opt
        # must satisfy the base arc-runners / nodepools gates so the runner jobs survive
        # instead of degrading to a no-op. RELEASE is stripped too — this is
        # a prod cluster, and prod never runs the release-runner builds.
        result = generate_workflow(
            workflow_template,
            "mt",
            "meta-prod-aws-ue1",
            "meta-prod-aws-ue1",
            cluster_modules=["arc-runners-opt", "nodepools-opt", "hf-cache", "buildkit"],
        )
        assert "arc-job" in result
        assert "gpu-t4-job" in result
        assert "buildkit-job" in result
        assert "release-job" not in result
        assert "BEGIN_ARC_RUNNERS" not in result
        assert "BEGIN_GPU_T4" not in result
        assert "BEGIN_BUILDKIT" not in result
        assert "BEGIN_RELEASE" not in result

    def test_gpu_t4_requires_arc_runners_and_nodepools(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["arc-runners"],
        )
        assert "gpu-t4-job" not in result
        assert "BEGIN_GPU_T4" not in result
        assert "arc-job" in result
        # meta-prod-aws-ue2 is prod → release-runner tests stripped.
        assert "release-job" not in result

    def test_release_kept_with_arc_runners(self, workflow_template):
        # Non-prod cluster with arc-runners keeps the release-runner tests.
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=["arc-runners"],
        )
        assert "release-job" in result
        assert "BEGIN_RELEASE" not in result
        assert "END_RELEASE" not in result

    def test_release_stripped_without_arc_runners(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=["nodepools"],
        )
        assert "release-job" not in result
        assert "BEGIN_RELEASE" not in result

    def test_release_stripped_on_prod_cluster(self, workflow_template):
        # Prod cluster with arc-runners: module gating would keep RELEASE, but the
        # prod environment gate strips it so long release builds stay off prod.
        result = generate_workflow(
            workflow_template,
            "mt",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["arc-runners"],
        )
        assert "release-job" not in result
        assert "BEGIN_RELEASE" not in result
        assert "END_RELEASE" not in result
        # Other arc-runners jobs are unaffected by the prod gate.
        assert "arc-job" in result

    def test_release_kept_on_staging_cluster(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "c-mt",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=["arc-runners"],
        )
        assert "release-job" in result
        assert "BEGIN_RELEASE" not in result

    def test_runner_group_default_substituted(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=ALL_MODULES,
        )
        assert 'group: "default"' in result

    @pytest.mark.parametrize("group", ["my-rg", "team-x", "release-runners"])
    def test_runner_group_override(self, workflow_template, group):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=ALL_MODULES,
            runner_group=group,
        )
        assert f'group: "{group}"' in result
        assert "{{RUNNER_GROUP}}" not in result

    def test_release_runner_group_substituted(self, workflow_template):
        # Staging cluster: the release-runner job (which carries RELEASE_RUNNER_GROUP)
        # is only kept off prod.
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=ALL_MODULES,
            runner_group="default",
            release_runner_group="rel-rg",
        )
        assert 'group: "rel-rg", labels: ["cbrrel-runner"]' in result
        assert "{{RELEASE_RUNNER_GROUP}}" not in result

    def test_ecr_pull_resolved_tag_substituted(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=ALL_MODULES,
            ecr_pull_resolved_tag="my-tag",
            ecr_pull_sha="my-sha",
        )
        assert "image: 308535385114.dkr.ecr.us-east-1.amazonaws.com/pytorch/trusted/ci-image:my-tag" in result
        assert "{{ECR_PULL_RESOLVED_TAG}}" not in result
        assert "SHA=my-sha" in result
        assert "{{ECR_PULL_SHA}}" not in result

    def test_ecr_pull_sha_substituted(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=ALL_MODULES,
            ecr_pull_resolved_tag="some-tag",
            ecr_pull_sha="abc123",
        )
        assert "abc123" in result
        assert "{{ECR_PULL_SHA}}" not in result

    def test_unsubstituted_placeholder_raises(self, tmp_path):
        """Any leftover {{...}} after substitution is a template/code-drift bug."""
        upstream = tmp_path / "upstream"
        wf_dir = upstream / "integration-tests" / "workflows"
        wf_dir.mkdir(parents=True)
        # Synthetic template with a placeholder generate_workflow never replaces.
        template = (
            "name: {{PREFIX}} test\n"
            "on: push\n"
            "jobs:\n"
            "  # BEGIN_ARC_RUNNERS\n"
            "  job:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo {{NEVER_REPLACED}}\n"
            "  # END_ARC_RUNNERS\n"
        )
        (wf_dir / "integration-test.yaml.tpl").write_text(template)
        with pytest.raises(RuntimeError, match=r"Unsubstituted template placeholders"):
            generate_workflow(
                upstream,
                "cbr",
                "meta-prod-aws-ue2",
                "meta-prod-aws-ue2",
                cluster_modules=["arc-runners"],
            )

    def test_real_template_yaml_round_trip(self, tmp_path):
        """generate_workflow against the real template must produce valid YAML."""
        upstream = Path(__file__).resolve().parents[3]
        result = generate_workflow(
            upstream,
            prefix="mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=["arc-runners", "nodepools", "buildkit"],
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
        )
        parsed = yaml.safe_load(result)
        assert "jobs" in parsed
        assert "test-ecr-pull" in parsed["jobs"]

    def test_real_template_ecr_pull_stripped_without_arc_runners(self, tmp_path):
        """test-ecr-pull must be gated on arc-runners — clusters without it can't satisfy the runner label."""
        upstream = Path(__file__).resolve().parents[3]
        result = generate_workflow(
            upstream,
            prefix="mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=[],
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
        )
        assert "test-ecr-pull" not in result

    @pytest.mark.parametrize("network_policy", [True, False])
    def test_real_template_harbor_probe_follows_network_policy(self, network_policy):
        """The runner-to-Harbor-internals probe only holds where NetworkPolicy is enforced."""
        upstream = Path(__file__).resolve().parents[3]
        result = generate_workflow(
            upstream,
            prefix="mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=["arc-runners"],
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
            network_policy=network_policy,
        )
        steps = [s["name"] for s in yaml.safe_load(result)["jobs"]["test-harbor"]["steps"]]
        assert ("Verify runner pods cannot reach Harbor internals" in steps) is network_policy
        assert "NETWORK_POLICY" not in result

    AGENT_SANDBOX_JOBS = {
        "test-agent-sandbox",
        "test-agent-sandbox-claude",
        "test-agent-sandbox-pi",
        "test-agent-sandbox-mcp",
    }

    @staticmethod
    def _real_template(cluster_modules):
        return generate_workflow(
            Path(__file__).resolve().parents[3],
            prefix="mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=cluster_modules,
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
        )

    def test_real_template_agent_sandbox_runs_as_parallel_jobs(self):
        """The sandbox suite runs as jobs side by side, each able to authenticate to the dispatcher."""
        jobs = yaml.safe_load(self._real_template(["arc-runners", "agent-sandbox"]))["jobs"]
        assert {name for name in jobs if name.startswith("test-agent-sandbox")} == self.AGENT_SANDBOX_JOBS
        for name in self.AGENT_SANDBOX_JOBS:
            job = jobs[name]
            assert job["permissions"]["id-token"] == "write", name
            assert job["runs-on"]["labels"] == ["mt-l-x86iamx-8-32"], name
            assert "needs" not in job, name

    def test_real_template_agent_sandbox_stripped_without_module(self):
        result = self._real_template(["arc-runners"])
        assert "test-agent-sandbox" not in result
        assert not any(name.startswith("test-agent-sandbox") for name in yaml.safe_load(result)["jobs"])

    def test_real_template_agent_sandbox_token_helpers_match(self):
        """Two jobs mint OIDC tokens with their own copy of the helper: the copies must not drift."""
        jobs = yaml.safe_load(self._real_template(["arc-runners", "agent-sandbox"]))["jobs"]
        helpers = [
            [s for s in jobs[name]["steps"] if s["name"] == "Token helper"]
            for name in ("test-agent-sandbox", "test-agent-sandbox-pi")
        ]
        assert all(len(h) == 1 for h in helpers), helpers
        assert helpers[0] == helpers[1]

    @pytest.mark.parametrize(
        ("modules", "kept"),
        [
            (["arc-runners", "actions-cache"], True),
            (["arc-runners"], False),
            (["actions-cache"], False),
        ],
    )
    def test_real_template_actions_cache_gating(self, modules, kept):
        """test-actions-cache needs both a runner and the cache; the rendered workflow stays valid YAML."""
        from actions_cache_check import canary_items

        result = generate_workflow(
            Path(__file__).resolve().parents[3],
            prefix="mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=modules,
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
            actions_cache_release_branch="release/2.16",
        )
        jobs = yaml.safe_load(result)["jobs"]
        assert ("test-actions-cache" in jobs) is kept
        assert "ACTIONS_CACHE" not in result
        if kept:
            steps = jobs["test-actions-cache"]["steps"]
            uses = [s["uses"] for s in steps if "uses" in s]
            paths, refs = zip(*(u.split("@") for u in uses), strict=True)
            repos = ["/".join(path.split("/")[:2]) for path in paths]
            assert tuple(zip(repos, refs, strict=True)) == canary_items("release/2.16")
            assert all(s["if"] is False for s in steps if "uses" in s)
            assert steps[-1]["name"] == "Verify actions-cache job running"

    def test_real_template_actions_cache_needs_a_release_branch(self):
        with pytest.raises(ValueError, match="actions_cache_release_branch"):
            self._real_template(["arc-runners", "actions-cache"])

    @pytest.mark.parametrize(
        ("modules", "kept"),
        [
            (["arc-runners", "actions-cache", "arc-runners-cache-test"], True),
            (["arc-runners", "actions-cache"], False),
            (["arc-runners", "arc-runners-cache-test"], False),
        ],
    )
    def test_real_template_actions_cache_live_gating(self, modules, kept):
        """The jobs on the test-only runner types exist only where those are deployed, and match their checks."""
        from actions_cache_live_checks import COLD_JOBS, DOWN_JOB, DOWN_JOB_REPO_KEY, MODULE, STEP_NAME

        upstream = Path(__file__).resolve().parents[3]
        result = generate_workflow(
            upstream,
            prefix="c-mt-",
            cluster_id="x",
            cluster_name="x",
            cluster_modules=modules,
            ecr_pull_resolved_tag="testtag",
            ecr_pull_sha="testsha",
            actions_cache_release_branch="release/2.16",
        )
        jobs = yaml.safe_load(result)["jobs"]
        live = {"test-actions-cache-down", "test-actions-cache-cold"}
        assert live & jobs.keys() == (live if kept else set())
        assert "ACTIONS_CACHE" not in result
        if not kept:
            return
        down, cold = jobs["test-actions-cache-down"], jobs["test-actions-cache-cold"]
        names = [cold["name"].replace("${{ matrix.runner }}", str(i)) for i in cold["strategy"]["matrix"]["runner"]]
        assert ("test-actions-cache-down", tuple(names)) == (DOWN_JOB, COLD_JOBS)
        assert [job["steps"][-1]["name"] for job in (down, cold)] == [STEP_NAME] * 2
        action = down["steps"][0]
        assert action["if"] is False
        assert action["uses"].startswith("pytorch/test-infra/")
        assert DOWN_JOB_REPO_KEY == "pytorch_test-infra"
        defs_dir = upstream / "modules" / MODULE / "defs"
        defs = {p.stem: yaml.safe_load(p.read_text())["runner"] for p in defs_dir.glob("*.yaml")}
        assert {job["runs-on"]["labels"][0] for job in (down, cold)} == {f"c-mt-{name}" for name in defs}
        assert defs["l-x86iamx-2-4-cache-cold"]["max_runners"] == len(COLD_JOBS)


class TestGenerateWorkflowNoopFallback:
    def test_noop_when_cluster_modules_empty(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["monitoring"],
        )
        assert "no-op:" in result
        assert "ubuntu-latest" in result
        assert "No integration test suites match this cluster's modules" in result
        assert "name: cbr integration test" in result
        assert "on: push" in result

    def test_noop_when_only_unmatched_module(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["arc-runners-h100", "monitoring"],
        )
        assert "no-op:" in result
        assert "arc-job" not in result

    def test_noop_when_only_arc_runners_b200_without_base_arc_runners(self, workflow_template):
        # arc-runners-b200 does not alias to the base arc-runners module, so a cluster
        # running only the B200 runner fleet still degrades to a no-op integration test.
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["arc-runners-b200", "monitoring"],
        )
        assert "no-op:" in result
        assert "arc-job" not in result

    def test_noop_preserves_top_level_keys(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["monitoring"],
        )
        assert "name: cbr integration test" in result
        assert "on: push" in result

    def test_noop_jobs_section_format(self, workflow_template):
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-prod-aws-ue2",
            "meta-prod-aws-ue2",
            cluster_modules=["monitoring"],
        )
        lines = result.split("\n")
        jobs_idx = next(i for i, line in enumerate(lines) if line.rstrip() == "jobs:")
        jobs_section = lines[jobs_idx:]
        job_keys = [
            line
            for line in jobs_section
            if line.startswith("  ") and not line.startswith("   ") and ":" in line and not line.strip().startswith("#")
        ]
        assert len(job_keys) == 1
        assert job_keys[0].strip() == "no-op:"
        assert any("runs-on: ubuntu-latest" in line for line in jobs_section)
        assert any("echo" in line and "No integration test suites" in line for line in jobs_section)


# ── Release runner group precedence (run.py logic) ────────────────────────


class TestReleaseRunnerGroupResolution:
    def test_cluster_with_override(self, cfg_staging):
        cluster_runner_group = resolve(cfg_staging, "arc-runners.runner_group")
        assert cluster_runner_group == "meta-prod-rg"
        assert derive_release_runner_group(cluster_runner_group) == "meta-prod-rg-release-runners"

    def test_cluster_without_override(self, cfg_production):
        cluster_runner_group = resolve(cfg_production, "arc-runners.runner_group")
        assert cluster_runner_group is None
        assert derive_release_runner_group(cluster_runner_group) == "default"

    def test_literal_default_group_keeps_suffix(self):
        # A cluster that names "default" outright still gets a dedicated release
        # group — only an absent group collapses to plain "default".
        assert derive_release_runner_group("default") == "default-release-runners"

    @pytest.mark.parametrize(
        ("org", "arc_runners"),
        [
            (None, {"github_config_url": "https://github.com/pytorch"}),
            (
                "meta-pytorch",
                {
                    "github_config_url": "https://github.com/pytorch",
                    "runner_group": "primary-rg",
                    "additional_orgs": [
                        {
                            "github_config_url": "https://github.com/meta-pytorch",
                            "canary_repo": "meta-pytorch/test-infra",
                        },
                    ],
                },
            ),
        ],
        ids=["primary-org", "additional-org"],
    )
    def test_agrees_with_generator_when_group_unset(self, org, arc_runners):
        # The shared helper is only a single source of truth if the harness and
        # generate_runners.py feed it the same raw value. A group-less config is
        # where they can silently diverge: coalescing to "default" before the
        # helper yields "default-release-runners", a group no generated runner
        # ever registers in, so release jobs would queue forever.
        cfg = {"cluster": {"arc-runners": arc_runners}, "defaults": {}}
        _, harness_group = resolve_org_target(cfg, org)
        generator_source = arc_runners["additional_orgs"][0] if org else arc_runners
        generator_group = generator_source.get("runner_group")
        assert derive_release_runner_group(harness_group) == derive_release_runner_group(generator_group)


# ── resolve_org_target ────────────────────────────────────────────────────


class TestResolveOrgTarget:
    def test_none_returns_primary_path(self, cfg_staging):
        repo, group = resolve_org_target(cfg_staging, None)
        assert repo == CANARY_REPO
        assert group == "meta-prod-rg"

    def test_primary_org_key_returns_primary_path(self, cfg_staging):
        # Explicitly naming the primary org resolves to the same unchanged path.
        repo, group = resolve_org_target(cfg_staging, "pytorch")
        assert repo == CANARY_REPO
        assert group == "meta-prod-rg"

    def test_additional_org_returns_its_repo_and_group(self, cfg_staging):
        repo, group = resolve_org_target(cfg_staging, "meta-pytorch")
        assert repo == "meta-pytorch/test-infra"
        assert group == "mp-rg"

    def test_malformed_non_dict_entry_is_skipped(self):
        # A non-dict additional_orgs entry (malformed clusters.yaml) is skipped,
        # not crashed on; the valid entry after it still resolves.
        cfg = {
            "cluster": {
                "arc-runners": {
                    "github_config_url": "https://github.com/pytorch",
                    "runner_group": "primary-rg",
                    "additional_orgs": [
                        "not-a-dict",
                        {
                            "github_config_url": "https://github.com/meta-pytorch",
                            "canary_repo": "meta-pytorch/test-infra",
                            "runner_group": "mp-rg",
                        },
                    ],
                }
            },
            "defaults": {},
        }
        repo, group = resolve_org_target(cfg, "meta-pytorch")
        assert repo == "meta-pytorch/test-infra"
        assert group == "mp-rg"

    def test_primary_without_runner_group_returns_none(self):
        cfg = {"cluster": {"arc-runners": {"github_config_url": "https://github.com/pytorch"}}, "defaults": {}}
        repo, group = resolve_org_target(cfg, None)
        assert repo == CANARY_REPO
        assert group is None
        # Coalescing is the caller's job, and only for the CI group.
        assert (group or "default") == "default"
        assert derive_release_runner_group(group) == "default"

    def test_additional_org_without_runner_group_returns_none(self):
        cfg = {
            "cluster": {
                "arc-runners": {
                    "github_config_url": "https://github.com/pytorch",
                    "runner_group": "primary-rg",
                    "additional_orgs": [
                        {
                            "github_config_url": "https://github.com/meta-pytorch",
                            "canary_repo": "meta-pytorch/test-infra",
                        },
                    ],
                }
            },
            "defaults": {},
        }
        repo, group = resolve_org_target(cfg, "meta-pytorch")
        assert repo == "meta-pytorch/test-infra"
        assert group is None
        # The entry's own absent group wins over the cluster's "primary-rg", and
        # coalescing is the caller's job, only for the CI group.
        assert (group or "default") == "default"
        assert derive_release_runner_group(group) == "default"

    def test_additional_org_missing_canary_repo_exits(self):
        cfg = {
            "cluster": {
                "arc-runners": {
                    "github_config_url": "https://github.com/pytorch",
                    "runner_group": "primary-rg",
                    "additional_orgs": [
                        {"github_config_url": "https://github.com/meta-pytorch", "runner_group": "mp-rg"},
                    ],
                }
            },
            "defaults": {},
        }
        with pytest.raises(SystemExit):
            resolve_org_target(cfg, "meta-pytorch")

    def test_unknown_org_exits(self, cfg_staging):
        with pytest.raises(SystemExit):
            resolve_org_target(cfg_staging, "totally-unknown-org")

    def test_workflow_runner_group_reflects_additional_org(self, cfg_staging, workflow_template):
        # End-to-end: the group resolve_org_target picks for a secondary org must
        # land in the rendered workflow's {{RUNNER_GROUP}} placeholder.
        _, group = resolve_org_target(cfg_staging, "meta-pytorch")
        result = generate_workflow(
            workflow_template,
            "cbr",
            "meta-staging-aws-ue1",
            "meta-staging-aws-ue1",
            cluster_modules=["arc-runners"],
            runner_group=group,
        )
        assert 'group: "mp-rg"' in result
        assert "{{RUNNER_GROUP}}" not in result


# ── format_duration ───────────────────────────────────────────────────────


class TestFormatDuration:
    def test_seconds_only(self):
        assert format_duration(45) == "45s"
        assert format_duration(0) == "0s"
        assert format_duration(59.9) == "1m00s"

    def test_minutes_and_seconds(self):
        assert format_duration(60) == "1m00s"
        assert format_duration(90) == "1m30s"
        assert format_duration(3661) == "61m01s"

    def test_fractional_seconds(self):
        assert format_duration(5.7) == "6s"


# ── cleanup_stale_prs ────────────────────────────────────────────────────


class TestCleanupStalePrs:
    @patch("phases.run_cmd")
    def test_closes_matching_prs_and_cancels_runs(self, mock_run):
        pr_list_stdout = json.dumps(
            [
                {"number": 10, "title": "[NO REVIEW][NO MERGE] ARC smoke tests 2026-03-18"},
                {"number": 11, "title": "Unrelated PR"},
            ]
        )
        queued_runs = json.dumps([{"databaseId": 100}])
        in_progress_runs = json.dumps([{"databaseId": 200}])

        mock_run.side_effect = [
            # 1: gh pr list
            MagicMock(returncode=0, stdout=pr_list_stdout),
            # 2: gh pr close #10 (only the matching PR)
            MagicMock(returncode=0),
            # 3: gh run list --status queued
            MagicMock(returncode=0, stdout=queued_runs),
            # 4: gh run cancel 100
            MagicMock(returncode=0),
            # 5: gh run list --status in_progress
            MagicMock(returncode=0, stdout=in_progress_runs),
            # 6: gh run cancel 200
            MagicMock(returncode=0),
        ]

        cleanup_stale_prs("osdc-integration-test-meta-staging-aws-ue1")

        assert mock_run.call_count == 6

        # Verify PR #10 was closed
        close_call = mock_run.call_args_list[1]
        assert "10" in close_call[0][0]
        assert "close" in close_call[0][0]

        # Verify run 100 was cancelled
        cancel_call_1 = mock_run.call_args_list[3]
        assert "100" in cancel_call_1[0][0]

        # Verify run 200 was cancelled
        cancel_call_2 = mock_run.call_args_list[5]
        assert "200" in cancel_call_2[0][0]

    @patch("phases.run_cmd")
    def test_handles_pr_list_failure(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stderr="auth required", stdout="")
        cleanup_stale_prs("osdc-integration-test-meta-staging-aws-ue1")
        # Should not raise, just log and return
        assert mock_run.call_count == 1

    @patch("phases.run_cmd")
    def test_no_matching_prs(self, mock_run):
        pr_list = json.dumps([{"number": 99, "title": "Something else"}])
        empty_runs = json.dumps([])

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=pr_list),  # pr list
            MagicMock(returncode=0, stdout=empty_runs),  # queued runs
            MagicMock(returncode=0, stdout=empty_runs),  # in_progress runs
        ]

        cleanup_stale_prs("osdc-integration-test-meta-staging-aws-ue1")
        # pr list + 2 run list calls, no close/cancel calls
        assert mock_run.call_count == 3

    @patch("phases.run_cmd")
    def test_threads_custom_canary_repo(self, mock_run):
        empty = json.dumps([])
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=empty),  # pr list
            MagicMock(returncode=0, stdout=empty),  # queued runs
            MagicMock(returncode=0, stdout=empty),  # in_progress runs
        ]
        cleanup_stale_prs("branch", canary_repo="meta-pytorch/test-infra")
        # Every gh call must target the org's canary repo, never the default.
        for call in mock_run.call_args_list:
            argv = call[0][0]
            assert "meta-pytorch/test-infra" in argv
            assert "pytorch/pytorch-canary" not in argv


# ── prepare_pr ────────────────────────────────────────────────────────────


class TestPreparePr:
    @patch("phases.run_cmd")
    def test_dry_run_no_push(self, mock_run, workflow_template, tmp_path):
        canary = tmp_path / "canary"
        canary.mkdir()

        # Simulate: git fetch, git checkout, git add, git diff --cached (has changes), git commit
        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached --quiet → changes exist
            MagicMock(returncode=0),  # git commit
        ]

        result = prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=True,
        )

        assert result is None  # No PR number in dry run

        # git push should NOT have been called
        for c in mock_run.call_args_list:
            cmd_list = c[0][0]
            assert "push" not in cmd_list

    @patch("phases.run_cmd")
    def test_writes_workflow_files(self, mock_run, workflow_template, tmp_path):
        canary = tmp_path / "canary"
        canary.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached --quiet → changes
            MagicMock(returncode=0),  # git commit
        ]

        prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test workflow\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=True,
        )

        # Verify files were written
        wf_file = canary / ".github" / "workflows" / "integration-test.yaml"
        assert wf_file.exists()
        assert wf_file.read_text() == "name: test workflow\n"

        build_wf = canary / ".github" / "workflows" / "build-image.yaml"
        assert build_wf.exists()

        dockerfile = canary / "docker" / "test-buildkit" / "Dockerfile"
        assert dockerfile.exists()
        assert dockerfile.read_text() == "FROM alpine\n"

    @patch("phases.run_cmd")
    def test_pr_url_parse_failure(self, mock_run, workflow_template, tmp_path):
        canary = tmp_path / "canary"
        canary.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached --quiet → changes
            MagicMock(returncode=0),  # git commit
            MagicMock(returncode=0),  # git push
            MagicMock(returncode=0, stdout="not-a-url\n", stderr=""),  # gh pr create → garbage
        ]

        result = prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=False,
        )

        assert result is None

    @patch("phases.run_cmd")
    def test_pr_create_uses_custom_canary_repo(self, mock_run, workflow_template, tmp_path):
        canary = tmp_path / "canary"
        canary.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached → changes
            MagicMock(returncode=0),  # git commit
            MagicMock(returncode=0),  # git push
            MagicMock(
                returncode=0,
                stdout="https://github.com/meta-pytorch/test-infra/pull/7\n",
                stderr="",
            ),
        ]

        result = prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test\n",
            branch="osdc-integration-test-meta-prod-aws-uw1",
            dry_run=False,
            canary_repo="meta-pytorch/test-infra",
        )

        assert result == 7
        create_call = mock_run.call_args_list[6][0][0]
        assert "meta-pytorch/test-infra" in create_call
        assert "pytorch/pytorch-canary" not in create_call


# ── ensure_canary_repo ───────────────────────────────────────────────────


class TestEnsureCanaryRepo:
    @patch("phases.run_cmd")
    def test_clones_when_missing(self, mock_run, tmp_path):
        upstream = tmp_path / "upstream"
        upstream.mkdir()

        mock_run.return_value = MagicMock(returncode=0)

        result = ensure_canary_repo(upstream)

        assert result == upstream / ".scratch" / "pytorch-canary"
        assert (upstream / ".scratch").is_dir()

        # Call order: gh auth setup-git, gh repo clone, git config user.name, git config user.email
        assert mock_run.call_count == 4

        setup_call = mock_run.call_args_list[0]
        assert setup_call[0][0] == ["gh", "auth", "setup-git"]

        clone_call = mock_run.call_args_list[1]
        cmd = clone_call[0][0]
        assert "clone" in cmd
        assert "pytorch/pytorch-canary" in cmd

        # git config calls after clone
        name_call = mock_run.call_args_list[2]
        assert name_call[0][0] == ["git", "config", "user.name", "OSDC Integration Test"]
        email_call = mock_run.call_args_list[3]
        assert email_call[0][0] == ["git", "config", "user.email", "osdc-integration-test@pytorch.org"]

    @patch("phases.run_cmd")
    def test_fetches_when_exists(self, mock_run, tmp_path):
        upstream = tmp_path / "upstream"
        canary = upstream / ".scratch" / "pytorch-canary"
        canary.mkdir(parents=True)

        mock_run.return_value = MagicMock(returncode=0)

        result = ensure_canary_repo(upstream)

        assert result == canary

        # Call order: gh auth, rev-parse, fetch, git config x2
        assert mock_run.call_count == 5

        setup_call = mock_run.call_args_list[0]
        assert setup_call[0][0] == ["gh", "auth", "setup-git"]

        # rev-parse to verify integrity
        revparse_call = mock_run.call_args_list[1]
        assert revparse_call[0][0] == ["git", "rev-parse", "--git-dir"]

        # fetch
        fetch_call = mock_run.call_args_list[2]
        cmd = fetch_call[0][0]
        assert "fetch" in cmd
        assert "clone" not in cmd

        # git config calls after fetch
        name_call = mock_run.call_args_list[3]
        assert name_call[0][0] == ["git", "config", "user.name", "OSDC Integration Test"]

    @patch("phases.run_cmd")
    def test_reclones_when_corrupt(self, mock_run, tmp_path):
        upstream = tmp_path / "upstream"
        canary = upstream / ".scratch" / "pytorch-canary"
        canary.mkdir(parents=True)

        mock_run.side_effect = [
            MagicMock(returncode=0),  # gh auth setup-git
            MagicMock(returncode=128),  # rev-parse fails (corrupt)
            MagicMock(returncode=0),  # gh repo clone
            MagicMock(returncode=0),  # git config user.name
            MagicMock(returncode=0),  # git config user.email
        ]

        # shutil.rmtree will actually remove the directory (not mocked),
        # so the "if not canary_path.exists()" branch triggers the clone.
        result = ensure_canary_repo(upstream)

        assert result == canary

        # After real rmtree, should clone fresh
        clone_call = mock_run.call_args_list[2]
        cmd = clone_call[0][0]
        assert "clone" in cmd

    @patch("phases.run_cmd")
    def test_removes_stale_lock(self, mock_run, tmp_path):
        upstream = tmp_path / "upstream"
        canary = upstream / ".scratch" / "pytorch-canary"
        git_dir = canary / ".git"
        git_dir.mkdir(parents=True)
        lock_file = git_dir / "index.lock"
        lock_file.touch()

        mock_run.return_value = MagicMock(returncode=0)

        ensure_canary_repo(upstream)

        # Lock file should have been removed
        assert not lock_file.exists()

    @patch("phases.run_cmd")
    def test_auth_setup_failure_logs_warning(self, mock_run, tmp_path, caplog):
        upstream = tmp_path / "upstream"
        upstream.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=1, stderr="not logged in"),  # gh auth fails
            MagicMock(returncode=0),  # clone
            MagicMock(returncode=0),  # git config user.name
            MagicMock(returncode=0),  # git config user.email
        ]

        import logging

        with caplog.at_level(logging.WARNING):
            ensure_canary_repo(upstream)

        assert "gh auth setup-git failed" in caplog.text

    @patch("phases.run_cmd")
    def test_clones_custom_repo_with_custom_email(self, mock_run, tmp_path):
        upstream = tmp_path / "upstream"
        upstream.mkdir()

        mock_run.return_value = MagicMock(returncode=0)

        result = ensure_canary_repo(
            upstream,
            canary_repo="meta-pytorch/test-infra",
            commit_email="osdc-integration-test@users.noreply.github.com",
        )

        # A second org gets its own scratch dir (repo name), never the shared pytorch-canary one.
        assert result == upstream / ".scratch" / "test-infra"

        clone_call = mock_run.call_args_list[1][0][0]
        assert "meta-pytorch/test-infra" in clone_call
        assert "pytorch/pytorch-canary" not in clone_call
        assert str(result) in clone_call

        email_call = mock_run.call_args_list[3][0][0]
        assert email_call == [
            "git",
            "config",
            "user.email",
            "osdc-integration-test@users.noreply.github.com",
        ]


# ── branch_name ──────────────────────────────────────────────────────────


def test_branch_name():
    assert branch_name("meta-staging-aws-ue1") == "osdc-integration-test-meta-staging-aws-ue1"
    assert branch_name("meta-prod-aws-ue2") == "osdc-integration-test-meta-prod-aws-ue2"


# ── run_cmd_with_retry ───────────────────────────────────────────────────


class TestRunCmdWithRetry:
    @patch("run.run_cmd")
    def test_succeeds_first_try(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
        result = run_cmd_with_retry(["echo", "hi"], max_retries=3)
        assert result.returncode == 0
        assert mock_run.call_count == 1

    @patch("run.time.sleep")
    @patch("run.run_cmd")
    def test_retries_on_failure(self, mock_run, mock_sleep):
        mock_run.side_effect = [
            MagicMock(returncode=1, stdout="", stderr="err1"),
            MagicMock(returncode=1, stdout="", stderr="err2"),
            MagicMock(returncode=1, stdout="", stderr="err3"),
        ]
        result = run_cmd_with_retry(["gh", "api"], max_retries=3, base_delay=5.0)
        assert result.returncode == 1
        assert mock_run.call_count == 3
        assert mock_sleep.call_count == 2  # no sleep after last attempt

    @patch("run.time.sleep")
    @patch("run.run_cmd")
    def test_exponential_backoff(self, mock_run, mock_sleep):
        mock_run.side_effect = [
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="ok", stderr=""),
        ]
        result = run_cmd_with_retry(["cmd"], max_retries=3, base_delay=5.0)
        assert result.returncode == 0
        assert mock_sleep.call_count == 2
        # First delay: 5.0 * 2^0 = 5.0, second: 5.0 * 2^1 = 10.0
        mock_sleep.assert_any_call(5.0)
        mock_sleep.assert_any_call(10.0)


# ── safe_json_loads ──────────────────────────────────────────────────────


class TestSafeJsonLoads:
    def test_valid_json(self):
        assert safe_json_loads('{"key": "value"}') == {"key": "value"}
        assert safe_json_loads("[1, 2, 3]") == [1, 2, 3]

    def test_invalid_json(self):
        result = safe_json_loads("not json at all", context="test")
        assert result is None

    def test_empty_string(self):
        assert safe_json_loads("") is None
        assert safe_json_loads("   ") is None

    def test_none_input(self):
        assert safe_json_loads(None) is None


# ── gh_api ────────────────────────────────────────────────────────────────


class TestGhApi:
    @patch("run.run_cmd")
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"id": 1}',
            stderr="",
        )
        result = gh_api("/repos/test")
        assert result == {"id": 1}
        cmd = mock_run.call_args[0][0]
        assert "gh" in cmd
        assert "api" in cmd
        assert "/repos/test" in cmd

    @patch("run.run_cmd")
    def test_with_method_and_fields(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"ok": true}',
            stderr="",
        )
        result = gh_api("/repos/test", method="POST", title="hello")
        assert result == {"ok": True}
        cmd = mock_run.call_args[0][0]
        assert "--method" in cmd
        assert "POST" in cmd
        assert "-f" in cmd
        assert "title=hello" in cmd

    @patch("run.run_cmd")
    def test_failure_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Not Found",
        )
        result = gh_api("/repos/nonexistent")
        assert result is None

    @patch("run.run_cmd")
    def test_invalid_json_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="not-json",
            stderr="",
        )
        result = gh_api("/repos/test")
        assert result is None


# ── parse_args ────────────────────────────────────────────────────────────


class TestParseArgs:
    def test_required_args(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "meta-staging-aws-ue1",
                "--clusters-yaml",
                "/tmp/c.yaml",
                "--upstream-dir",
                "/tmp/upstream",
                "--root-dir",
                "/tmp/root",
            ],
        ):
            args = parse_args()
        assert args.cluster_id == "meta-staging-aws-ue1"
        assert str(args.clusters_yaml) == "/tmp/c.yaml"
        assert str(args.upstream_dir) == "/tmp/upstream"
        assert str(args.root_dir) == "/tmp/root"
        assert args.run_smoke is False
        assert args.run_compactor is False
        assert args.skip_smoke is False
        assert args.skip_compactor is False
        assert args.dry_run is False
        assert args.keep_pr is False
        assert args.force is False
        assert args.skip_drain is False
        assert args.org is None

    def test_all_flags(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "prod",
                "--clusters-yaml",
                "/c.yaml",
                "--upstream-dir",
                "/u",
                "--root-dir",
                "/r",
                "--run-smoke",
                "--run-compactor",
                "--skip-smoke",
                "--skip-compactor",
                "--dry-run",
                "--keep-pr",
                "--force",
                "--skip-drain",
            ],
        ):
            args = parse_args()
        assert args.run_smoke is True
        assert args.run_compactor is True
        assert args.skip_smoke is True
        assert args.skip_compactor is True
        assert args.dry_run is True
        assert args.keep_pr is True
        assert args.force is True
        assert args.skip_drain is True

    def test_missing_required_exits(self):
        with patch("sys.argv", ["run.py"]), pytest.raises(SystemExit):
            parse_args()

    def test_ecr_pull_image_name_default(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "meta-staging-aws-ue1",
                "--clusters-yaml",
                "/tmp/c.yaml",
                "--upstream-dir",
                "/tmp/upstream",
                "--root-dir",
                "/tmp/root",
            ],
        ):
            args = parse_args()
        assert args.ecr_pull_image_name == "pytorch-linux-jammy-linter"

    def test_ecr_pull_image_name_override(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "meta-staging-aws-ue1",
                "--clusters-yaml",
                "/tmp/c.yaml",
                "--upstream-dir",
                "/tmp/upstream",
                "--root-dir",
                "/tmp/root",
                "--ecr-pull-image-name",
                "foo",
            ],
        ):
            args = parse_args()
        assert args.ecr_pull_image_name == "foo"

    def test_org_default_none(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "meta-staging-aws-ue1",
                "--clusters-yaml",
                "/tmp/c.yaml",
                "--upstream-dir",
                "/tmp/upstream",
                "--root-dir",
                "/tmp/root",
            ],
        ):
            args = parse_args()
        assert args.org is None

    def test_org_override(self):
        with patch(
            "sys.argv",
            [
                "run.py",
                "--cluster-id",
                "meta-prod-aws-uw1",
                "--clusters-yaml",
                "/tmp/c.yaml",
                "--upstream-dir",
                "/tmp/upstream",
                "--root-dir",
                "/tmp/root",
                "--org",
                "meta-pytorch",
            ],
        ):
            args = parse_args()
        assert args.org == "meta-pytorch"


# ── clear_staging_pools ──────────────────────────────────────────────────


class TestClearStagingPools:
    @patch("phases.run_cmd")
    def test_skips_non_staging(self, mock_run):
        """Should return immediately for non-staging clusters."""
        clear_staging_pools("meta-prod-aws-ue2")
        mock_run.assert_not_called()

    @patch("phases.run_cmd")
    def test_no_active_pods_skips(self, mock_run):
        """When no runner pods are found, skip pool clear."""
        mock_run.return_value = MagicMock(returncode=0, stdout="\n", stderr="")
        clear_staging_pools("meta-staging-aws-ue1")
        # Only the initial kubectl get pods call
        assert mock_run.call_count == 1

    @patch("phases.run_cmd")
    def test_kubectl_failure_returns(self, mock_run):
        """If kubectl get pods fails, log warning and return."""
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="connection refused",
        )
        clear_staging_pools("meta-staging-aws-ue1")
        assert mock_run.call_count == 1

    @patch("phases.time.sleep")
    @patch("phases.run_cmd")
    def test_force_drains_and_redeploys(self, mock_run, mock_sleep):
        """With force=True, delete pods, nodepools, wait for drain, redeploy."""
        mock_run.side_effect = [
            # kubectl get pods (has active pods)
            MagicMock(returncode=0, stdout="pod1 Running\npod2 Running\n", stderr=""),
            # kubectl delete pods
            MagicMock(returncode=0, stdout="", stderr=""),
            # kubectl delete nodepools
            MagicMock(returncode=0, stdout="", stderr=""),
            # kubectl get nodes (first check — nodes still exist)
            MagicMock(returncode=0, stdout="node1 Ready\n", stderr=""),
            # kubectl get nodes (second check — drained)
            MagicMock(returncode=0, stdout="", stderr=""),
            # just deploy-module
            MagicMock(returncode=0, stdout="", stderr=""),
        ]

        clear_staging_pools("meta-staging-aws-ue1", force=True)

        assert mock_run.call_count == 6
        # Verify delete pods call
        delete_pods = mock_run.call_args_list[1][0][0]
        assert "delete" in delete_pods
        assert "pods" in delete_pods
        # Verify delete nodepools call
        delete_np = mock_run.call_args_list[2][0][0]
        assert "delete" in delete_np
        assert "nodepools" in delete_np
        # Verify redeploy call
        deploy_call = mock_run.call_args_list[5][0][0]
        assert "deploy-module" in deploy_call
        # Sleep called once while waiting for drain
        assert mock_sleep.call_count == 1
        mock_sleep.assert_called_with(10)

    @patch("builtins.input", return_value="n")
    @patch("phases.run_cmd")
    def test_interactive_decline_skips(self, mock_run, mock_input):
        """Without force, declining the prompt skips pool clear."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="pod1 Running\n",
            stderr="",
        )
        clear_staging_pools("meta-staging-aws-ue1", force=False)
        # Only the get-pods call, no delete/drain/redeploy
        assert mock_run.call_count == 1

    @patch("builtins.input", return_value="y")
    @patch("phases.time.sleep")
    @patch("phases.run_cmd")
    def test_interactive_accept_proceeds(self, mock_run, mock_sleep, mock_input):
        """Answering 'y' to the prompt proceeds with drain."""
        mock_run.side_effect = [
            # kubectl get pods (active)
            MagicMock(returncode=0, stdout="pod1 Running\n", stderr=""),
            # kubectl delete pods
            MagicMock(returncode=0, stdout="", stderr=""),
            # kubectl delete nodepools
            MagicMock(returncode=0, stdout="", stderr=""),
            # kubectl get nodes (empty = drained)
            MagicMock(returncode=0, stdout="", stderr=""),
            # just deploy-module
            MagicMock(returncode=0, stdout="", stderr=""),
        ]

        clear_staging_pools("meta-staging-aws-ue1", force=False)

        assert mock_run.call_count == 5
        # Verify the drain and redeploy happened
        deploy_call = mock_run.call_args_list[4][0][0]
        assert "deploy-module" in deploy_call


# ── prepare_pr (additional edge cases) ────────────────────────────────────


class TestPreparePrAdditional:
    @patch("phases.run_cmd")
    def test_no_changes_skips_commit(self, mock_run, workflow_template, tmp_path):
        """When git diff --cached --quiet returns 0, skip commit."""
        canary = tmp_path / "canary"
        canary.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=0),  # git diff --cached --quiet → no changes
            # No commit call expected; next is dry-run exit
        ]

        result = prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=True,
        )

        assert result is None
        # Only 4 calls: fetch, checkout, add, diff (no commit)
        assert mock_run.call_count == 4

    @patch("phases.run_cmd")
    def test_existing_workflows_dir_removed(self, mock_run, workflow_template, tmp_path):
        """When .github/workflows already exists, it gets removed before writing."""
        canary = tmp_path / "canary"
        canary.mkdir()
        old_wf_dir = canary / ".github" / "workflows"
        old_wf_dir.mkdir(parents=True)
        (old_wf_dir / "stale-workflow.yaml").write_text("old content")

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached --quiet → changes exist
            MagicMock(returncode=0),  # git commit
        ]

        prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: new test\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=True,
        )

        # Stale file should be gone
        assert not (old_wf_dir / "stale-workflow.yaml").exists()
        # New workflow should be written
        assert (old_wf_dir / "integration-test.yaml").read_text() == "name: new test\n"

    @patch("phases.run_cmd")
    def test_successful_pr_returns_number(self, mock_run, workflow_template, tmp_path):
        """Full non-dry-run flow returns parsed PR number."""
        canary = tmp_path / "canary"
        canary.mkdir()

        mock_run.side_effect = [
            MagicMock(returncode=0),  # git fetch
            MagicMock(returncode=0),  # git checkout
            MagicMock(returncode=0),  # git add
            MagicMock(returncode=1),  # git diff --cached → changes
            MagicMock(returncode=0),  # git commit
            MagicMock(returncode=0),  # git push
            MagicMock(returncode=0, stdout="https://github.com/pytorch/pytorch-canary/pull/42\n", stderr=""),
        ]

        result = prepare_pr(
            canary_path=canary,
            upstream_dir=workflow_template,
            workflow_content="name: test\n",
            branch="osdc-integration-test-meta-staging-aws-ue1",
            dry_run=False,
        )

        assert result == 42


# ── main() ───────────────────────────────────────────────────────────────


class TestMain:
    @patch("sys.exit")
    @patch("run.main")
    def test_main_dry_run(self, mock_main, mock_exit):
        """Verify main() is callable (import-level sanity check)."""
        # main() relies on imports of phases and phases_validation inside the
        # function body, so we just verify it's importable and callable.
        from run import main as main_fn

        assert callable(main_fn)

    @patch("run.parse_args")
    def test_main_called_process_error(self, mock_parse_args, clusters_yaml, tmp_path):
        """main() catches CalledProcessError and exits 1."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=False,
            keep_pr=False,
            force=True,
            skip_drain=True,
        )

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo"),
            patch("phases.generate_workflow", return_value="wf content"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch(
                "phases.prepare_pr",
                side_effect=subprocess.CalledProcessError(
                    1,
                    ["git", "push"],
                    stderr="auth fail",
                ),
            ),
            patch("phases_validation.print_report"),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1

    @patch("run.parse_args")
    def test_main_keyboard_interrupt(self, mock_parse_args, clusters_yaml, tmp_path):
        """main() catches KeyboardInterrupt, prints partial report, and exits."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=False,
            keep_pr=False,
            force=True,
            skip_drain=True,
        )

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=99),
            patch("phases_validation.run_parallel_validation", side_effect=KeyboardInterrupt),
            patch("phases_validation._fetch_latest_runs", return_value=[]),
            patch("phases_validation._collect_run_details", return_value=[]),
            patch("phases_validation.print_report", return_value=False) as mock_report,
            patch("phases_validation.close_pr") as mock_close,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_report.assert_called_once()
        # interrupted flag should be set
        assert mock_report.call_args[1].get("interrupted") is True or mock_report.call_args[0][-1] is True  # positional
        mock_close.assert_called_once()

    @patch("run.parse_args")
    def test_main_keep_pr_flag(self, mock_parse_args, clusters_yaml, tmp_path):
        """With --keep-pr, main() does not close the PR."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=False,
            keep_pr=True,
            force=True,
            skip_drain=True,
        )

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=99),
            patch("phases_validation.run_parallel_validation", return_value={}),
            patch("phases_validation.wait_for_workflows", return_value=[]),
            patch("phases_validation.print_report", return_value=True),
            patch("phases_validation.close_pr") as mock_close,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        mock_close.assert_not_called()

    @patch("run.parse_args")
    def test_main_dry_run_exits_early(self, mock_parse_args, clusters_yaml, tmp_path):
        """With --dry-run, main() exits after prepare_pr without polling."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=False,
        )

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.clear_staging_pools") as mock_clear,
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=None),
            patch("phases_validation.run_parallel_validation") as mock_validation,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        # dry_run skips drain and validation
        mock_clear.assert_not_called()
        mock_validation.assert_not_called()

    @patch("run.parse_args")
    def test_main_resolver_success(self, mock_parse_args, clusters_yaml, tmp_path, caplog):
        """When resolver returns a SHA, generate_workflow gets both SHA and composed tag."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=True,
            ecr_pull_image_name="pytorch-linux-jammy-linter",
        )

        import logging

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc123") as mock_resolve,
            patch("phases.generate_workflow", return_value="wf") as mock_gen,
            patch("phases.prepare_pr", return_value=None),
            caplog.at_level(logging.INFO),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        mock_resolve.assert_called_once_with()
        kwargs = mock_gen.call_args.kwargs
        assert kwargs["ecr_pull_sha"] == "abc123"
        assert kwargs["ecr_pull_resolved_tag"] == "pytorch-linux-jammy-linter-abc123"
        assert "tree-SHA: abc123" in caplog.text
        assert (
            "image URL: 308535385114.dkr.ecr.us-east-1.amazonaws.com/pytorch/trusted/ci-image:pytorch-linux-jammy-linter-abc123"
        ) in caplog.text

    @patch("run.parse_args")
    @pytest.mark.parametrize(
        ("defaults", "network_policy"),
        [({}, False), ({"vpc_cni": {"enable_network_policy": True}}, True)],
    )
    def test_main_resolver_skipped_without_arc_runners(
        self, mock_parse_args, tmp_path, caplog, defaults, network_policy
    ):
        """Clusters without arc-runners must NOT hit the GitHub API resolver."""
        from run import main

        clusters_content = {
            "defaults": defaults,
            "clusters": {
                "no-arc-cluster": {
                    "cluster_name": "no-arc-cluster",
                    "aws_region": "us-west-2",
                    "modules": ["eks", "karpenter"],
                },
            },
        }
        clusters_yaml = tmp_path / "clusters.yaml"
        clusters_yaml.write_text(yaml.dump(clusters_content))

        mock_parse_args.return_value = MagicMock(
            cluster_id="no-arc-cluster",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=True,
            ecr_pull_image_name="pytorch-linux-jammy-linter",
        )

        import logging

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("run.resolve_ci_docker_hash") as mock_resolve,
            patch("phases.generate_workflow", return_value="wf") as mock_gen,
            patch("phases.prepare_pr", return_value=None),
            caplog.at_level(logging.INFO),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        mock_resolve.assert_not_called()
        kwargs = mock_gen.call_args.kwargs
        assert kwargs["ecr_pull_sha"] == ""
        assert kwargs["ecr_pull_resolved_tag"] == ""
        assert kwargs["network_policy"] is network_policy
        assert "skipped (cluster has no arc-runners module)" in caplog.text

    @patch("run.parse_args")
    def test_main_resolver_hard_fails(self, mock_parse_args, clusters_yaml, tmp_path):
        """When resolver raises RuntimeError, orchestrator exits 1."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=True,
            ecr_pull_image_name="pytorch-linux-jammy-linter",
        )

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("run.resolve_ci_docker_hash", side_effect=RuntimeError("no tag")),
            patch("phases.generate_workflow") as mock_gen,
            patch("phases_validation.print_report"),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_gen.assert_not_called()

    @patch("run.parse_args")
    def test_main_org_targets_additional_org(self, mock_parse_args, clusters_yaml, tmp_path):
        """--org routes cleanup/clone/PR to the additional org's canary repo + group."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org="meta-pytorch",
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=True,
            ecr_pull_image_name="pytorch-linux-jammy-py3.10-clang18",
        )

        with (
            patch("phases.cleanup_stale_prs") as mock_cleanup,
            patch("phases.ensure_canary_repo", return_value=tmp_path) as mock_ensure,
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.generate_workflow", return_value="wf") as mock_gen,
            patch("phases.prepare_pr", return_value=None) as mock_prepare,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        assert mock_cleanup.call_args.kwargs["canary_repo"] == "meta-pytorch/test-infra"
        assert mock_ensure.call_args.kwargs["canary_repo"] == "meta-pytorch/test-infra"
        assert mock_ensure.call_args.kwargs["commit_email"] == "osdc-integration-test@users.noreply.github.com"
        assert mock_gen.call_args.kwargs["runner_group"] == "mp-rg"
        assert mock_prepare.call_args.kwargs["canary_repo"] == "meta-pytorch/test-infra"

    @patch("run.parse_args")
    def test_main_default_org_keeps_pytorch_identity(self, mock_parse_args, clusters_yaml, tmp_path):
        """No --org keeps the pytorch canary repo and omits the no-reply email override."""
        from run import main

        mock_parse_args.return_value = MagicMock(
            cluster_id="meta-staging-aws-ue1",
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=True,
            keep_pr=False,
            force=True,
            skip_drain=True,
            ecr_pull_image_name="pytorch-linux-jammy-py3.10-clang18",
        )

        with (
            patch("phases.cleanup_stale_prs") as mock_cleanup,
            patch("phases.ensure_canary_repo", return_value=tmp_path) as mock_ensure,
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.generate_workflow", return_value="wf") as mock_gen,
            patch("phases.prepare_pr", return_value=None) as mock_prepare,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        assert mock_cleanup.call_args.kwargs["canary_repo"] == CANARY_REPO
        assert mock_ensure.call_args.kwargs["canary_repo"] == CANARY_REPO
        # Primary path relies on ensure_canary_repo's default author — no override passed.
        assert "commit_email" not in mock_ensure.call_args.kwargs
        assert mock_gen.call_args.kwargs["runner_group"] == "meta-prod-rg"
        assert mock_prepare.call_args.kwargs["canary_repo"] == CANARY_REPO

    @staticmethod
    def _wired_args(clusters_yaml, tmp_path, cluster_id="meta-staging-aws-ue1"):
        return MagicMock(
            cluster_id=cluster_id,
            org=None,
            clusters_yaml=clusters_yaml,
            upstream_dir=tmp_path,
            root_dir=tmp_path,
            run_smoke=False,
            run_compactor=False,
            skip_smoke=True,
            skip_compactor=True,
            dry_run=False,
            keep_pr=True,
            force=True,
            skip_drain=True,
        )

    @patch("run.parse_args")
    def test_main_actions_cache_checks_feed_report(self, mock_parse_args, tmp_path):
        """With actions-cache on the cluster the checks start after the PR, reach the report and are stopped."""
        from run import main

        clusters_yaml = tmp_path / "clusters.yaml"
        clusters_yaml.write_text(
            yaml.dump(
                {
                    "defaults": {"actions_cache": {"repos": "pytorch/pytorch:main"}},
                    "clusters": {
                        "meta-staging-aws-ue1": {
                            "cluster_name": "meta-staging-aws-ue1",
                            "modules": ["eks", "arc", "actions-cache", "arc-runners"],
                        }
                    },
                }
            )
        )
        mock_parse_args.return_value = self._wired_args(clusters_yaml, tmp_path)
        checks = MagicMock()
        checks.results.return_value = {"actions_cache": {"status": "failed", "reason": "no cache hit"}}

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf") as mock_gen,
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=99),
            patch("phases_validation.run_parallel_validation", return_value={"smoke": {"status": "skipped"}}),
            patch("phases_validation.wait_for_workflows", return_value=[]),
            patch("actions_cache_checks.ActionsCacheChecks", return_value=checks),
            patch("actions_cache_checks.resolve_release_branch", return_value="release/2.16") as mock_resolve,
            patch("phases_validation.print_report", return_value=False) as mock_report,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        mock_resolve.assert_called_once_with("pytorch/pytorch:main", False)
        assert mock_gen.call_args.kwargs["actions_cache_release_branch"] == "release/2.16"
        cfg, cluster_id, upstream_dir, branch, _, repo, release_branch = checks.start.call_args.args
        assert release_branch == "release/2.16"
        assert cfg["defaults"]["actions_cache"]["repos"] == "pytorch/pytorch:main"
        assert (cluster_id, upstream_dir) == ("meta-staging-aws-ue1", tmp_path)
        assert branch == "osdc-integration-test-meta-staging-aws-ue1"
        assert repo == CANARY_REPO
        assert mock_report.call_args.args[3] == {"smoke": {"status": "skipped"}, **checks.results.return_value}
        checks.stop.assert_called_once_with()

    @patch("run.parse_args")
    def test_main_unresolved_release_branch_stops_before_any_change(self, mock_parse_args, tmp_path):
        """Without a release branch for the canary the run fails while the cluster and the canary repo are untouched."""
        from run import main

        clusters_yaml = tmp_path / "clusters.yaml"
        cluster = {"cluster_name": "c", "modules": ["actions-cache", "arc-runners"]}
        clusters_yaml.write_text(yaml.dump({"clusters": {"meta-staging-aws-ue1": cluster}}))
        args = self._wired_args(clusters_yaml, tmp_path)
        args.skip_drain = False
        mock_parse_args.return_value = args

        with (
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("actions_cache_checks.resolve_release_branch", side_effect=RuntimeError("no release branch")),
            patch("phases.cleanup_stale_prs") as mock_cleanup,
            patch("phases.clear_staging_pools") as mock_clear,
            patch("phases.ensure_canary_repo") as mock_ensure,
            pytest.raises(RuntimeError, match="no release branch"),
        ):
            main()

        mock_cleanup.assert_not_called()
        mock_clear.assert_not_called()
        mock_ensure.assert_not_called()

    @patch("run.parse_args")
    def test_main_without_actions_cache_reports_no_row(self, mock_parse_args, clusters_yaml, tmp_path):
        """Clusters without actions-cache start no check and add nothing to the report."""
        from run import main

        mock_parse_args.return_value = self._wired_args(clusters_yaml, tmp_path)

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=99),
            patch("phases_validation.run_parallel_validation", return_value={}),
            patch("phases_validation.wait_for_workflows", return_value=[]),
            patch("actions_cache_check.ActionsCacheObserver") as mock_observer,
            patch("actions_cache_checks.start_pod_checks") as mock_pod_checks,
            patch("phases_validation.print_report", return_value=True) as mock_report,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        mock_observer.assert_not_called()
        mock_pod_checks.assert_not_called()
        assert "actions_cache" not in mock_report.call_args.args[3]

    @pytest.mark.parametrize("fails", [False, True])
    @patch("run.parse_args")
    def test_main_git_object_cache_checks_feed_report(self, mock_parse_args, clusters_yaml, tmp_path, fails):
        """The checks start after the PR, judge the finished runs, and are stopped whatever happens."""
        from run import main

        mock_parse_args.return_value = self._wired_args(clusters_yaml, tmp_path)
        checks = MagicMock()
        checks.results.return_value = {"git_object_cache_pytorch": {"status": "failed"}}
        runs = [{"jobs": []}]
        waiting = {"side_effect": subprocess.CalledProcessError(1, ["gh"])} if fails else {"return_value": runs}

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=99),
            patch("phases_validation.run_parallel_validation", return_value={}),
            patch("phases_validation.wait_for_workflows", **waiting),
            patch("git_object_cache_checks.GitObjectCacheChecks", return_value=checks),
            patch("phases_validation.print_report", return_value=False) as mock_report,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        cfg, upstream_dir = checks.start.call_args.args
        assert "cluster" in cfg
        assert upstream_dir == tmp_path
        if fails:
            checks.results.assert_not_called()
        else:
            checks.results.assert_called_once_with(runs, CANARY_REPO)
            assert mock_report.call_args.args[3] == checks.results.return_value
        checks.stop.assert_called_once_with()

    @patch("run.parse_args")
    def test_main_dry_run_starts_no_git_object_cache_check(self, mock_parse_args, tmp_path):
        """A dry run contacts no cluster, on one with the cache too."""
        from run import main

        clusters_yaml = tmp_path / "clusters.yaml"
        cluster = {"cluster_name": "c", "modules": ["git-object-cache", "arc-runners"]}
        clusters_yaml.write_text(yaml.dump({"clusters": {"meta-staging-aws-ue1": cluster}}))
        args = self._wired_args(clusters_yaml, tmp_path)
        args.dry_run = True
        mock_parse_args.return_value = args

        with (
            patch("phases.cleanup_stale_prs"),
            patch("phases.ensure_canary_repo", return_value=tmp_path),
            patch("phases.generate_workflow", return_value="wf"),
            patch("run.verify_ecr_image_exists"),
            patch("run.resolve_ci_docker_hash", return_value="abc"),
            patch("phases.prepare_pr", return_value=None),
            patch("git_object_cache_checks.start_probe_checks") as mock_pods,
            patch("git_object_cache_checks.stop_pod_checks") as mock_stop,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 0
        mock_pods.assert_not_called()
        mock_stop.assert_not_called()


# ── region-gated GPU blocks (hf-cache large-read on L4/g6) ─────────────────


@pytest.fixture
def hf_cache_template(tmp_path):
    """Template with an HF_CACHE block whose large-read job is nested in a
    region-gated HF_CACHE_GPU block, plus a g6 fleet def excluded in us-west-1."""
    upstream = tmp_path / "upstream"
    wf_dir = upstream / "integration-tests" / "workflows"
    wf_dir.mkdir(parents=True)
    template = (
        "name: {{PREFIX}} integration test\n"
        "on: push\n"
        "jobs:\n"
        "  # BEGIN_HF_CACHE\n"
        "  hf-cache-cpu-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}l-x86iamx-8-32"] }\n'
        "    steps:\n"
        "      - run: echo cpu\n"
        "  # BEGIN_HF_CACHE_GPU\n"
        "  hf-cache-gpu-job:\n"
        '    runs-on: { group: "{{RUNNER_GROUP}}", labels: ["{{PREFIX}}l-x86aavx2-29-113-l4"] }\n'
        "    steps:\n"
        "      - run: echo gpu\n"
        "  # END_HF_CACHE_GPU\n"
        "  # END_HF_CACHE\n"
    )
    (wf_dir / "integration-test.yaml.tpl").write_text(template)
    defs_dir = upstream / "modules" / "nodepools" / "defs"
    defs_dir.mkdir(parents=True)
    (defs_dir / "g6.yaml").write_text("fleet:\n  name: g6\n  exclude_regions:\n    - us-west-1\n")
    return upstream


class TestRegionGatedHfCacheGpu:
    def test_gpu_kept_in_available_region(self, hf_cache_template):
        result = generate_workflow(
            hf_cache_template,
            "cbr",
            "c",
            "c",
            cluster_modules=["arc-runners", "hf-cache"],
            region="us-east-2",
        )
        assert "hf-cache-cpu-job" in result
        assert "hf-cache-gpu-job" in result
        assert "BEGIN_" not in result
        assert "END_" not in result

    def test_gpu_stripped_in_excluded_region(self, hf_cache_template):
        result = generate_workflow(
            hf_cache_template,
            "cbr",
            "c",
            "c",
            cluster_modules=["arc-runners", "hf-cache"],
            region="us-west-1",
        )
        # CPU job survives; the L4 job (and its runner label) is gone.
        assert "hf-cache-cpu-job" in result
        assert "hf-cache-gpu-job" not in result
        assert "l-x86aavx2-29-113-l4" not in result
        assert "BEGIN_" not in result
        assert "END_" not in result

    def test_gpu_kept_when_region_unset(self, hf_cache_template):
        result = generate_workflow(
            hf_cache_template,
            "cbr",
            "c",
            "c",
            cluster_modules=["arc-runners", "hf-cache"],
        )
        assert "hf-cache-gpu-job" in result
        assert "BEGIN_HF_CACHE_GPU" not in result

    def test_gpu_removed_with_parent_when_module_absent(self, hf_cache_template):
        result = generate_workflow(
            hf_cache_template,
            "cbr",
            "c",
            "c",
            cluster_modules=["arc-runners"],  # no hf-cache → whole block stripped
            region="us-west-1",
        )
        assert "hf-cache-cpu-job" not in result
        assert "hf-cache-gpu-job" not in result
        assert "BEGIN_HF_CACHE_GPU" not in result


class TestRegionExcludedBlocks:
    def test_excluded_region_returns_tag(self, hf_cache_template):
        assert region_excluded_blocks(hf_cache_template, "us-west-1") == {"HF_CACHE_GPU"}

    def test_available_region_returns_empty(self, hf_cache_template):
        assert region_excluded_blocks(hf_cache_template, "us-east-2") == set()

    def test_empty_region_returns_empty(self, hf_cache_template):
        assert region_excluded_blocks(hf_cache_template, "") == set()

    def test_missing_fleet_def_returns_empty(self, tmp_path):
        # No modules/nodepools/defs tree → FileNotFoundError handled → empty.
        assert region_excluded_blocks(tmp_path, "us-west-1") == set()


class TestVerifyEcrImageExists:
    """A missing tag must fail here, not two hours later as an unexplained job
    timeout — but an unavailable checker must not block the whole run."""

    @patch("run.subprocess.run")
    def test_present_tag_passes(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
        verify_ecr_image_exists("pytorch-linux-jammy-linter-abc123")
        assert "imageTag=pytorch-linux-jammy-linter-abc123" in mock_run.call_args[0][0]

    @patch("run.subprocess.run")
    def test_missing_tag_exits(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=254,
            stdout="",
            stderr="An error occurred (ImageNotFoundException) when calling the DescribeImages operation",
        )
        with pytest.raises(SystemExit) as exc:
            verify_ecr_image_exists("pytorch-linux-jammy-py3.10-clang18-abc123")
        assert exc.value.code == 1

    @patch("run.subprocess.run", side_effect=FileNotFoundError("aws not found"))
    def test_missing_aws_cli_warns_and_continues(self, _mock_run):
        verify_ecr_image_exists("any-tag")  # must not raise

    @patch("run.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="aws", timeout=60))
    def test_timeout_warns_and_continues(self, _mock_run):
        verify_ecr_image_exists("any-tag")  # must not raise

    @patch("run.subprocess.run")
    def test_other_aws_error_warns_and_continues(self, mock_run):
        """Credentials or throttling problems are not evidence the tag is absent."""
        mock_run.return_value = MagicMock(returncode=255, stdout="", stderr="ExpiredTokenException")
        verify_ecr_image_exists("any-tag")  # must not raise
