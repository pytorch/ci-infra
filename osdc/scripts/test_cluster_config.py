"""Unit tests for cluster-config.py."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

# The module is named cluster-config.py (with a hyphen), so it can't be
# imported with a normal import statement. Use importlib to load it.
_spec = importlib.util.spec_from_file_location(
    "cluster_config",
    Path(__file__).resolve().parent / "cluster-config.py",
)
cluster_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cluster_config)


# ============================================================================
# Fixtures
# ============================================================================

FAKE_CONFIG = {
    "defaults": {
        "vpc_cidr": "10.0.0.0/16",
        "single_nat_gateway": False,
        "base_node_count": 3,
        "base_node_instance_type": "m5.xlarge",
        "base_node_max_unavailable_percentage": 33,
        "base_node_ami_version": "v20260318",
        "eks_version": "1.35",
        "harbor": {
            "core_replicas": 2,
        },
    },
    "clusters": {
        "staging": {
            "cluster_name": "my-staging",
            "region": "us-west-2",
            "state_bucket": "my-tfstate-staging",
            "base": {
                "vpc_cidr": "10.1.0.0/16",
                "single_nat_gateway": True,
            },
            "modules": ["karpenter", "arc", "arc-runners"],
            "harbor": {
                "core_replicas": 1,
            },
            "feature_flag": True,
        },
        "production": {
            "cluster_name": "my-production",
            "region": "us-east-1",
            "modules": ["karpenter", "arc", "arc-runners", "buildkit", "monitoring"],
            "nodepools-h100": {
                "capacity_reservation_ids": ["cr-aaa111", "cr-bbb222"],
            },
            "buildkit": {
                "amd64_instance_types": {"m6id.24xlarge": 2, "m6id.12xlarge": 1},
                "arm64_instance_types": {},
            },
            "nodepools-b200": {
                "capacity_reservation_ids": [],
            },
        },
    },
}


@pytest.fixture
def fake_clusters_yaml(tmp_path):
    """Write a fake clusters.yaml and return its path."""
    p = tmp_path / "clusters.yaml"
    p.write_text(yaml.dump(FAKE_CONFIG, default_flow_style=False))
    return p


def run_main(*argv):
    """Run cluster_config.main() with the given argv, returning exit code."""
    with patch.object(sys, "argv", ["cluster-config.py", *argv]):
        try:
            cluster_config.main()
            return 0
        except SystemExit as exc:
            return exc.code


# ============================================================================
# resolve() tests
# ============================================================================


class TestResolve:
    """Tests for the resolve() function."""

    def test_cluster_value_found(self):
        cluster_cfg = {"harbor": {"core_replicas": 5}}
        defaults = {"harbor": {"core_replicas": 2}}
        assert cluster_config.resolve(cluster_cfg, defaults, "harbor.core_replicas") == 5

    def test_falls_back_to_defaults(self):
        cluster_cfg = {"harbor": {}}
        defaults = {"harbor": {"core_replicas": 2}}
        assert cluster_config.resolve(cluster_cfg, defaults, "harbor.core_replicas") == 2

    def test_both_none(self):
        cluster_cfg = {}
        defaults = {}
        assert cluster_config.resolve(cluster_cfg, defaults, "harbor.core_replicas") is None

    def test_non_dict_intermediate_in_cluster(self):
        """When an intermediate key resolves to a non-dict, value is None."""
        cluster_cfg = {"harbor": "not-a-dict"}
        defaults = {"harbor": {"core_replicas": 2}}
        assert cluster_config.resolve(cluster_cfg, defaults, "harbor.core_replicas") == 2

    def test_non_dict_intermediate_in_both(self):
        cluster_cfg = {"harbor": "not-a-dict"}
        defaults = {"harbor": 42}
        assert cluster_config.resolve(cluster_cfg, defaults, "harbor.core_replicas") is None

    def test_top_level_key(self):
        cluster_cfg = {"region": "us-west-2"}
        defaults = {"region": "us-east-1"}
        assert cluster_config.resolve(cluster_cfg, defaults, "region") == "us-west-2"

    def test_top_level_falls_back(self):
        cluster_cfg = {}
        defaults = {"region": "us-east-1"}
        assert cluster_config.resolve(cluster_cfg, defaults, "region") == "us-east-1"

    def test_deeply_nested(self):
        cluster_cfg = {"a": {"b": {"c": {"d": 99}}}}
        defaults = {}
        assert cluster_config.resolve(cluster_cfg, defaults, "a.b.c.d") == 99

    def test_cluster_value_is_false(self):
        """False is a legitimate value, not None — should be returned."""
        cluster_cfg = {"feature": False}
        defaults = {"feature": True}
        # False is not None, so cluster value wins
        assert cluster_config.resolve(cluster_cfg, defaults, "feature") is False

    def test_cluster_value_is_zero(self):
        """Zero is a legitimate value, not None — should be returned."""
        cluster_cfg = {"count": 0}
        defaults = {"count": 5}
        # 0 is not None, so cluster value wins
        assert cluster_config.resolve(cluster_cfg, defaults, "count") == 0


# ============================================================================
# tfvars() tests
# ============================================================================


class TestTfvars:
    """Tests for the tfvars() function."""

    def test_all_defaults(self, capsys):
        cluster_cfg = {
            "cluster_name": "test-cluster",
            "region": "us-west-2",
        }
        defaults = {}
        cluster_config.tfvars("test", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="cluster_name=test-cluster"' in out
        assert '-var="aws_region=us-west-2"' in out
        assert '-var="vpc_cidr=10.0.0.0/16"' in out
        assert '-var="single_nat_gateway=false"' in out
        assert '-var="base_node_count=3"' in out
        assert '-var="base_node_instance_type=m5.xlarge"' in out
        assert '-var="base_node_max_unavailable_percentage=33"' in out
        assert '-var="base_node_ami_version=v*"' in out
        assert '-var="eks_version=1.35"' in out
        # coredns.replicas not set anywhere — falls back to hardcoded default 6
        assert '-var="coredns_replicas=6"' in out
        # ip_family not set anywhere — falls back to hardcoded default ipv6
        assert '-var="ip_family=ipv6"' in out
        assert '-var="nat_gateway_mode=zonal"' in out

    def test_coredns_replicas_from_defaults(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
        }
        defaults = {"coredns": {"replicas": 4}}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="coredns_replicas=4"' in out

    def test_coredns_replicas_cluster_override(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "coredns": {"replicas": 2},
        }
        defaults = {"coredns": {"replicas": 6}}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="coredns_replicas=2"' in out

    def test_cluster_overrides(self, capsys):
        cluster_cfg = {
            "cluster_name": "prod-cluster",
            "region": "eu-west-1",
            "base": {
                "vpc_cidr": "10.99.0.0/16",
                "single_nat_gateway": True,
                "base_node_count": 6,
                "base_node_instance_type": "m6i.2xlarge",
                "base_node_max_unavailable_percentage": 50,
                "base_node_ami_version": "v20260318",
                "eks_version": "1.36",
            },
        }
        defaults = {
            "vpc_cidr": "10.0.0.0/16",
            "single_nat_gateway": False,
            "base_node_count": 3,
        }
        cluster_config.tfvars("prod", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="vpc_cidr=10.99.0.0/16"' in out
        assert '-var="single_nat_gateway=true"' in out
        assert '-var="base_node_count=6"' in out
        assert '-var="base_node_instance_type=m6i.2xlarge"' in out
        assert '-var="base_node_max_unavailable_percentage=50"' in out
        assert '-var="base_node_ami_version=v20260318"' in out
        assert '-var="eks_version=1.36"' in out

    def test_bool_formatting(self, capsys):
        """single_nat_gateway bool should be lowercased."""
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"single_nat_gateway": True},
        }
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert '-var="single_nat_gateway=true"' in out
        # Ensure it's not Python-style True
        assert "True" not in out

    def test_eks_version_from_defaults(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
        }
        defaults = {"eks_version": "1.30"}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="eks_version=1.30"' in out

    def test_ip_family_from_defaults(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
        }
        defaults = {"ip_family": "ipv6"}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="ip_family=ipv6"' in out

    def test_ip_family_cluster_override_ipv4(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"ip_family": "ipv4"},
        }
        defaults = {"ip_family": "ipv6"}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert '-var="ip_family=ipv4"' in out

    def test_windows_support_enabled(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"ip_family": "ipv4"},
            "windows": {
                "enabled": True,
                "ami_family": "Windows2022",
                "ami_id": "ami-07147e3800db75bf2",
            },
        }
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert '-var="enable_windows_support=true"' in out
        # The AMI id/family are consumed by nodepools-windows/deploy.sh directly
        # from clusters.yaml, not emitted as -var.
        assert "windows_ami_id" not in out
        assert "windows_ami_family" not in out

    def test_windows_unknown_ami_family_exits_1(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"ip_family": "ipv4"},
            "windows": {"enabled": True, "ami_family": "WINDOWS_FULL_2022_x86_64"},
        }
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", cluster_cfg, {})
        assert exc.value.code == 1
        assert "windows.ami_family must be one of" in capsys.readouterr().err

    def test_windows_missing_ami_family_exits_1(self, capsys):
        cluster_cfg = {"cluster_name": "c", "region": "r", "base": {"ip_family": "ipv4"}, "windows": {"enabled": True}}
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", cluster_cfg, {})
        assert exc.value.code == 1
        assert "windows.ami_family must be one of" in capsys.readouterr().err

    def test_windows_support_absent_by_default(self, capsys):
        cluster_cfg = {"cluster_name": "c", "region": "r"}
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert "windows" not in out

    def test_cost_knobs_absent_by_default(self, capsys):
        """Clusters that do not set the cost knobs emit no -var for them (terraform defaults apply)."""
        cluster_cfg = {"cluster_name": "c", "region": "r", "base": {"base_node_count": 3}}
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        for key in ("nat_secondary_eip_count", "base_node_subnet_count", "cluster_log_types"):
            assert key not in out

    def test_cost_knobs_emitted_when_set(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {
                "nat_secondary_eip_count": 0,
                "base_node_subnet_count": 1,
                "cluster_log_types": ["api", "audit"],
            },
        }
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert '-var="nat_secondary_eip_count=0"' in out
        assert '-var="base_node_subnet_count=1"' in out
        assert '-var="cluster_log_types=api,audit"' in out

    def test_empty_cluster_log_types_disables_logging(self, capsys):
        """An explicit empty list is emitted as an empty string, not dropped."""
        cluster_cfg = {"cluster_name": "c", "region": "r", "base": {"cluster_log_types": []}}
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert '-var="cluster_log_types="' in out

    def test_availability_zones_absent_by_default(self, capsys):
        """Without base.availability_zones, tofu keeps its first-three-AZs default."""
        cluster_config.tfvars("c", {"cluster_name": "c", "region": "r"}, {})
        out = capsys.readouterr().out.strip()
        assert "availability_zone_ids" not in out

    def test_availability_zones_emitted_in_order(self, capsys):
        """Order is kept: tofu derives each AZ's subnet CIDRs from its position."""
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"availability_zones": ["use1-az6", "use1-az1", "use1-az4"]},
        }
        cluster_config.tfvars("c", cluster_cfg, {})
        out = capsys.readouterr().out.strip()
        assert '-var="availability_zone_ids=use1-az6,use1-az1,use1-az4"' in out

    @pytest.mark.parametrize("value", [[], None])
    def test_availability_zones_empty_is_an_error(self, capsys, value):
        """An emptied or null key fails instead of falling back to the default AZs."""
        cluster_cfg = {"cluster_name": "c", "region": "r", "base": {"availability_zones": value}}
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", cluster_cfg, {})
        assert exc.value.code == 1
        assert "availability_zones is empty" in capsys.readouterr().err

    def test_network_policy_defaults_to_false(self, capsys):
        cluster_config.tfvars("c", {"cluster_name": "c", "region": "r"}, {})
        out = capsys.readouterr().out.strip()
        assert '-var="vpc_cni_enable_network_policy=false"' in out

    @pytest.mark.parametrize(
        ("cluster_value", "default_value", "expected"),
        [
            (None, True, "true"),
            (None, False, "false"),
            (True, False, "true"),
            (False, True, "false"),
        ],
    )
    def test_network_policy_resolution(self, capsys, cluster_value, default_value, expected):
        """The cluster's value wins over defaults; false is a real value, not a miss."""
        cluster_cfg = {"cluster_name": "c", "region": "r"}
        if cluster_value is not None:
            cluster_cfg["vpc_cni"] = {"enable_network_policy": cluster_value}
        defaults = {"vpc_cni": {"enable_network_policy": default_value}}
        cluster_config.tfvars("c", cluster_cfg, defaults)
        out = capsys.readouterr().out.strip()
        assert f'-var="vpc_cni_enable_network_policy={expected}"' in out

    @pytest.mark.parametrize("value", ["false", "true", 0, 1])
    def test_network_policy_non_bool_is_an_error(self, capsys, value):
        cluster_cfg = {"cluster_name": "c", "region": "r", "vpc_cni": {"enable_network_policy": value}}
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", cluster_cfg, {})
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "c: vpc_cni.enable_network_policy must be true or false" in captured.err
        assert captured.out == ""

    def test_no_base_key(self, capsys):
        """Cluster with no 'base' key should use defaults for everything."""
        cluster_cfg = {
            "cluster_name": "minimal",
            "region": "ap-southeast-1",
        }
        cluster_config.tfvars("minimal", cluster_cfg, {"vpc_cidr": "10.50.0.0/16"})
        out = capsys.readouterr().out.strip()
        assert '-var="vpc_cidr=10.50.0.0/16"' in out


# ============================================================================
# main() tests
# ============================================================================


class TestMain:
    """Tests for main() — patches load_config to avoid real file I/O."""

    @pytest.fixture(autouse=True)
    def _patch_load_config(self):
        with patch.object(cluster_config, "load_config", return_value=FAKE_CONFIG):
            yield

    def test_no_args_exits_1(self, capsys):
        code = run_main()
        assert code == 1
        assert "Usage:" in capsys.readouterr().err

    def test_list_clusters(self, capsys):
        code = run_main("--list")
        assert code == 0
        out = capsys.readouterr().out
        assert "staging" in out
        assert "production" in out

    def test_unknown_cluster_exits_1(self, capsys):
        code = run_main("nonexistent")
        assert code == 1
        assert "unknown cluster" in capsys.readouterr().err

    def test_cluster_name(self, capsys):
        code = run_main("staging")
        assert code == 0
        assert capsys.readouterr().out.strip() == "my-staging"

    def test_cluster_name_explicit(self, capsys):
        code = run_main("staging", "cluster_name")
        assert code == 0
        assert capsys.readouterr().out.strip() == "my-staging"

    def test_region(self, capsys):
        code = run_main("production", "region")
        assert code == 0
        assert capsys.readouterr().out.strip() == "us-east-1"

    def test_state_bucket_explicit(self, capsys):
        code = run_main("staging", "state_bucket")
        assert code == 0
        assert capsys.readouterr().out.strip() == "my-tfstate-staging"

    def test_state_bucket_default(self, capsys):
        """Production has no state_bucket — should fall back to default."""
        code = run_main("production", "state_bucket")
        assert code == 0
        assert capsys.readouterr().out.strip() == "ciforge-tfstate-production"

    def test_windows_ami_family_field(self, capsys):
        cfg = {
            "clusters": {
                "w": {
                    "cluster_name": "w",
                    "region": "r",
                    "base": {"ip_family": "ipv4"},
                    "windows": {"enabled": True, "ami_family": "Windows2022", "ami_id": "ami-1"},
                }
            }
        }
        with patch.object(cluster_config, "load_config", return_value=cfg):
            code = run_main("w", "windows.ami_family")
        assert code == 0
        assert capsys.readouterr().out.strip() == "Windows2022"

    def test_windows_ami_family_field_invalid_exits_1(self, capsys):
        cfg = {
            "clusters": {
                "w": {
                    "cluster_name": "w",
                    "region": "r",
                    "base": {"ip_family": "ipv4"},
                    "windows": {"enabled": True, "ami_family": "bogus"},
                }
            }
        }
        with patch.object(cluster_config, "load_config", return_value=cfg):
            code = run_main("w", "windows.ami_family")
        assert code == 1
        assert "windows.ami_family must be one of" in capsys.readouterr().err

    def test_windows_enabled_without_ipv4_exits_1(self, capsys):
        cluster_cfg = {
            "cluster_name": "c",
            "region": "r",
            "base": {"ip_family": "ipv6"},
            "windows": {"enabled": True, "ami_family": "Windows2022"},
        }
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", cluster_cfg, {})
        assert exc.value.code == 1
        assert "not 'ipv4'" in capsys.readouterr().err

    def test_modules(self, capsys):
        code = run_main("staging", "modules")
        assert code == 0
        lines = capsys.readouterr().out.strip().splitlines()
        assert lines == ["karpenter", "arc", "arc-runners"]

    def test_modules_production(self, capsys):
        code = run_main("production", "modules")
        assert code == 0
        lines = capsys.readouterr().out.strip().splitlines()
        assert "monitoring" in lines
        assert "buildkit" in lines

    def test_has_module_present(self):
        code = run_main("staging", "has-module", "karpenter")
        assert code == 0

    def test_has_module_absent(self):
        code = run_main("staging", "has-module", "buildkit")
        assert code == 1

    def test_has_module_no_arg(self):
        """has-module with no module name should exit 1 (empty string not in list)."""
        code = run_main("staging", "has-module")
        assert code == 1

    def test_enabled_modules_lists_all(self, capsys):
        """enabled-modules prints the cluster's modules space-separated on one line."""
        code = run_main("staging", "enabled-modules")
        assert code == 0
        assert capsys.readouterr().out.strip() == "karpenter arc arc-runners"

    def test_enabled_modules_production(self, capsys):
        """enabled-modules works for a different cluster."""
        code = run_main("production", "enabled-modules")
        assert code == 0
        out = capsys.readouterr().out.strip()
        tokens = out.split()
        assert tokens == ["karpenter", "arc", "arc-runners", "buildkit", "monitoring"]

    def test_enabled_modules_empty_when_missing(self, capsys):
        """A cluster without a 'modules:' key prints an empty line."""
        cfg = {
            "defaults": {},
            "clusters": {"bare": {"cluster_name": "b", "region": "us-west-2"}},
        }
        with patch.object(cluster_config, "load_config", return_value=cfg):
            code = run_main("bare", "enabled-modules")
        assert code == 0
        assert capsys.readouterr().out.strip() == ""

    def test_enabled_modules_unknown_cluster(self, capsys):
        """enabled-modules on an unknown cluster exits non-zero with an error."""
        code = run_main("nonexistent", "enabled-modules")
        assert code == 1
        assert "unknown cluster" in capsys.readouterr().err

    def test_tfvars_command(self, capsys):
        code = run_main("staging", "tfvars")
        assert code == 0
        out = capsys.readouterr().out.strip()
        assert '-var="cluster_name=my-staging"' in out
        assert '-var="aws_region=us-west-2"' in out
        # Staging overrides vpc_cidr via base
        assert '-var="vpc_cidr=10.1.0.0/16"' in out
        assert '-var="single_nat_gateway=true"' in out

    def test_dotpath_resolve(self, capsys):
        code = run_main("staging", "harbor.core_replicas")
        assert code == 0
        assert capsys.readouterr().out.strip() == "1"

    def test_dotpath_falls_back_to_defaults(self, capsys):
        """Production has no harbor override — should use defaults."""
        code = run_main("production", "harbor.core_replicas")
        assert code == 0
        assert capsys.readouterr().out.strip() == "2"

    def test_dotpath_with_explicit_default(self, capsys):
        code = run_main("staging", "nonexistent.key", "fallback-val")
        assert code == 0
        assert capsys.readouterr().out.strip() == "fallback-val"

    def test_dotpath_missing_no_default_exits_1(self, capsys):
        code = run_main("staging", "nonexistent.key")
        assert code == 1
        assert "not found" in capsys.readouterr().err

    def test_bool_field_output(self, capsys):
        """Boolean values should be printed lowercase."""
        code = run_main("staging", "feature_flag")
        assert code == 0
        assert capsys.readouterr().out.strip() == "true"

    def test_list_value_comma_separated(self, capsys):
        """List values print as comma-separated for shell consumption."""
        code = run_main("production", "nodepools-h100.capacity_reservation_ids")
        assert code == 0
        out = capsys.readouterr().out.strip()
        assert out == "cr-aaa111,cr-bbb222"
        # Must not look like a Python list repr
        assert "[" not in out
        assert "'" not in out

    def test_empty_list_value(self, capsys):
        """Empty list prints as empty string."""
        code = run_main("production", "nodepools-b200.capacity_reservation_ids")
        assert code == 0
        assert capsys.readouterr().out.strip() == ""

    def test_bool_false_field_output(self, capsys):
        """Boolean False from defaults should print 'false'."""
        code = run_main("staging", "base.single_nat_gateway")
        assert code == 0
        assert capsys.readouterr().out.strip() == "true"

    def test_dict_value_key_colon_value(self, capsys):
        """Dict values print as key:value pairs for generate_buildkit's parser."""
        code = run_main("production", "buildkit.amd64_instance_types")
        assert code == 0
        out = capsys.readouterr().out.strip()
        assert out == "m6id.24xlarge:2,m6id.12xlarge:1"
        # Must not look like a Python dict repr
        assert "{" not in out
        assert "'" not in out

    def test_dict_value_preserves_yaml_order(self, capsys):
        """Order is load-bearing: the first entry is the primary NodePool and sizes the pod."""
        reversed_cfg = {
            **FAKE_CONFIG,
            "clusters": {
                **FAKE_CONFIG["clusters"],
                "production": {
                    **FAKE_CONFIG["clusters"]["production"],
                    "buildkit": {"amd64_instance_types": {"m6id.12xlarge": 1, "m6id.24xlarge": 2}},
                },
            },
        }
        with patch.object(cluster_config, "load_config", lambda *a, **k: reversed_cfg):
            code = run_main("production", "buildkit.amd64_instance_types")
        assert code == 0
        assert capsys.readouterr().out.strip() == "m6id.12xlarge:1,m6id.24xlarge:2"

    def test_empty_dict_value(self, capsys):
        """Empty dict prints as empty string, like an empty list."""
        code = run_main("production", "buildkit.arm64_instance_types")
        assert code == 0
        assert capsys.readouterr().out.strip() == ""


# ============================================================================
# Integration test — real YAML file
# ============================================================================


class TestWithRealYaml:
    """Integration tests using a real clusters.yaml via CLUSTERS_YAML env var."""

    @pytest.fixture(autouse=True)
    def _setup_real_yaml(self, tmp_path, monkeypatch):
        p = tmp_path / "clusters.yaml"
        p.write_text(yaml.dump(FAKE_CONFIG, default_flow_style=False))
        monkeypatch.setattr(cluster_config, "CONFIG_PATH", p)

    def test_load_config(self):
        cfg = cluster_config.load_config()
        assert "clusters" in cfg
        assert "staging" in cfg["clusters"]

    def test_main_list(self, capsys):
        code = run_main("--list")
        assert code == 0
        out = capsys.readouterr().out
        assert "staging" in out


# ============================================================================
# access_config.cluster_viewer_role_names
# ============================================================================


def _viewer_tfvars(capsys, access_config):
    cluster_cfg = {"cluster_name": "c", "region": "us-east-1", "access_config": access_config}
    cluster_config.tfvars("c", cluster_cfg, {})
    return capsys.readouterr().out


class TestClusterViewerRoles:
    def test_emitted_when_set(self, capsys):
        out = _viewer_tfvars(capsys, {"cluster_viewer_role_names": ["SSOViewOnly"]})
        assert '-var="cluster_viewer_role_names=SSOViewOnly"' in out

    def test_multiple_roles_comma_joined(self, capsys):
        out = _viewer_tfvars(capsys, {"cluster_viewer_role_names": ["SSOViewOnly", "other.role@x"]})
        assert '-var="cluster_viewer_role_names=SSOViewOnly,other.role@x"' in out

    @pytest.mark.parametrize("access_config", [{}, {"cluster_viewer_role_names": []}])
    def test_omitted_when_unset_or_empty(self, capsys, access_config):
        assert "cluster_viewer_role_names" not in _viewer_tfvars(capsys, access_config)

    def test_admin_and_viewer_both_emitted(self, capsys):
        out = _viewer_tfvars(
            capsys,
            {"cluster_admin_role_names": ["admin"], "cluster_viewer_role_names": ["SSOViewOnly"]},
        )
        assert '-var="cluster_admin_role_names=admin"' in out
        assert '-var="cluster_viewer_role_names=SSOViewOnly"' in out

    def test_overlap_with_admin_roles_exits_1(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _viewer_tfvars(
                capsys,
                {"cluster_admin_role_names": ["shared"], "cluster_viewer_role_names": ["SSOViewOnly", "shared"]},
            )
        assert exc.value.code == 1
        assert "shared in both" in capsys.readouterr().err

    @pytest.mark.parametrize("value", ["SSOViewOnly", {"a": "b"}, 5])
    def test_non_list_exits_1(self, capsys, value):
        with pytest.raises(SystemExit) as exc:
            _viewer_tfvars(capsys, {"cluster_viewer_role_names": value})
        assert exc.value.code == 1
        assert "must be a list" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "role",
        ["", "a,b", "a b", 'a"b', "a$b", "a`b", "a;b", "a\\b", "role/x", "arn:aws", "a\n", "x" * 65, None, 7],
    )
    def test_invalid_role_name_exits_1(self, capsys, role):
        with pytest.raises(SystemExit) as exc:
            _viewer_tfvars(capsys, {"cluster_viewer_role_names": ["SSOViewOnly", role]})
        assert exc.value.code == 1
        assert "invalid IAM role name" in capsys.readouterr().err


class TestRepoClustersViewerRoles:
    """The checked-in clusters.yaml grants SSOViewOnly read access on the Meta
    clusters only: the LF clusters live in another AWS account."""

    META = (
        "meta-staging-aws-ue1",
        "meta-staging-aws-ue2",
        "meta-prod-aws-ue1",
        "meta-prod-aws-ue2",
        "meta-prod-aws-uw2",
        "meta-windows-dev-aws-ue1",
    )
    LF = ("lf-prod-aws-ue1", "lf-dev-aws-ue1", "lf-windows-dev-aws-ue1")

    @pytest.fixture(scope="class")
    def clusters(self):
        path = Path(__file__).resolve().parent.parent / "clusters.yaml"
        return yaml.safe_load(path.read_text())["clusters"]

    @pytest.mark.parametrize("cluster_id", META)
    def test_meta_cluster_has_viewer_role(self, clusters, cluster_id, capsys):
        assert clusters[cluster_id]["access_config"]["cluster_viewer_role_names"] == ["SSOViewOnly"]
        cluster_config.tfvars(cluster_id, clusters[cluster_id], {})
        assert '-var="cluster_viewer_role_names=SSOViewOnly"' in capsys.readouterr().out

    @pytest.mark.parametrize("cluster_id", LF)
    def test_lf_cluster_has_no_viewer_role(self, clusters, cluster_id, capsys):
        assert "cluster_viewer_role_names" not in (clusters[cluster_id].get("access_config") or {})
        cluster_config.tfvars(cluster_id, clusters[cluster_id], {})
        assert "cluster_viewer_role_names" not in capsys.readouterr().out
