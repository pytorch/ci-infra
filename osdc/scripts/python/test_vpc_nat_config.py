"""Offline tests for the VPC NAT gateway configuration.

Covers the NAT settings cluster-config.py validates and passes to tofu, the
NAT values in clusters.yaml, the structure of the HCL in
modules/eks/terraform/ (read as text, as test_vpc_ipv6_config.py does), and the
route matcher of the NAT smoke test (modules/eks/tests/smoke/test_vpc_nat.py)
fed with describe-route-tables payloads.
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest
import yaml
from test_vpc_ipv6_config import _extract_block_body, _extract_module_block, _extract_resource_block

OSDC = Path(__file__).resolve().parents[2]
TERRAFORM_DIR = OSDC / "modules" / "eks" / "terraform"
VPC_MODULE_DIR = TERRAFORM_DIR / "modules" / "vpc"
for _path in (OSDC / "tests" / "smoke", OSDC / "modules" / "eks" / "tests" / "smoke"):
    sys.path.insert(0, str(_path))

import test_vpc_nat as smoke  # noqa: E402

_spec = importlib.util.spec_from_file_location("cluster_config_nat", OSDC / "scripts" / "cluster-config.py")
cluster_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cluster_config)

NAT_VARIABLES = ("nat_gateway_mode", "nat_eips_per_az", "nat_gateway_retain_previous")
REGIONAL_CLUSTERS = {"lf-prod-aws-ue1", "meta-prod-aws-ue1", "meta-prod-aws-ue2", "meta-prod-aws-uw2"}


def _nat_tfvars(capsys, base: dict, defaults: dict | None = None) -> dict[str, str]:
    cluster_config.tfvars("c", {"cluster_name": "c", "region": "r", "base": base}, defaults or {})
    flags = dict(re.findall(r'-var="([^=]+)=([^"]*)"', capsys.readouterr().out))
    return {k: v for k, v in flags.items() if k in NAT_VARIABLES}


# ============================================================================
# cluster-config.py: validation and -var emission
# ============================================================================


class TestNatTfvars:
    @pytest.mark.parametrize(
        ("base", "expected"),
        [
            ({}, {"nat_gateway_mode": "zonal"}),
            ({"nat_gateway_retain_previous": False}, {"nat_gateway_mode": "zonal"}),
            ({"nat_gateway_mode": "regional", "single_nat_gateway": False}, {"nat_gateway_mode": "regional"}),
            (
                {"nat_gateway_mode": "regional", "nat_eips_per_az": 8},
                {"nat_gateway_mode": "regional", "nat_eips_per_az": "8"},
            ),
            (
                {"nat_gateway_mode": "regional", "nat_gateway_retain_previous": True},
                {"nat_gateway_mode": "regional", "nat_gateway_retain_previous": "true"},
            ),
            (
                {
                    "nat_gateway_mode": "zonal",
                    "nat_gateway_retain_previous": True,
                    "nat_eips_per_az": 32,
                    "nat_secondary_eip_count": 7,
                },
                {"nat_gateway_mode": "zonal", "nat_eips_per_az": "32", "nat_gateway_retain_previous": "true"},
            ),
        ],
    )
    def test_nat_vars(self, capsys, base, expected):
        assert _nat_tfvars(capsys, base) == expected

    def test_mode_falls_back_to_flat_defaults(self, capsys):
        defaults = {"nat_gateway_mode": "regional"}
        assert _nat_tfvars(capsys, {}, defaults) == {"nat_gateway_mode": "regional"}
        assert _nat_tfvars(capsys, {"nat_gateway_mode": "zonal"}, defaults) == {"nat_gateway_mode": "zonal"}

    @pytest.mark.parametrize(
        ("base", "message"),
        [
            ({"nat_gateway_mode": "Regional"}, "base.nat_gateway_mode must be one of zonal, regional"),
            ({"nat_gateway_mode": None}, "base.nat_gateway_mode must be one of zonal, regional"),
            ({"nat_gateway_retain_previous": "true"}, "base.nat_gateway_retain_previous must be true or false"),
            ({"nat_gateway_retain_previous": None}, "base.nat_gateway_retain_previous must be true or false"),
            *[
                (
                    {"nat_gateway_mode": "regional", "nat_eips_per_az": v},
                    "base.nat_eips_per_az must be an integer from 1 to 32",
                )
                for v in (0, 33, -1, True, 8.0, "8")
            ],
            (
                {"nat_gateway_mode": "regional", "single_nat_gateway": True},
                "base.single_nat_gateway cannot be true with nat_gateway_mode: regional",
            ),
            (
                {"single_nat_gateway": True, "nat_gateway_retain_previous": True},
                "base.single_nat_gateway cannot be true with nat_gateway_mode: regional",
            ),
            (
                {"nat_gateway_mode": "regional", "nat_secondary_eip_count": 0},
                "base.nat_secondary_eip_count only applies to zonal NAT gateways",
            ),
            ({"nat_eips_per_az": 8}, "base.nat_eips_per_az only applies to a regional NAT gateway"),
        ],
    )
    def test_invalid_nat_config_exits_1(self, capsys, base, message):
        with pytest.raises(SystemExit) as exc:
            cluster_config.tfvars("c", {"cluster_name": "c", "region": "r", "base": base}, {})
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert f"Error: c: {message}" in captured.err
        assert captured.out == ""


# ============================================================================
# clusters.yaml
# ============================================================================


class TestClustersYamlNat:
    @pytest.fixture(scope="class")
    def config(self) -> dict:
        return yaml.safe_load((OSDC / "clusters.yaml").read_text())

    def test_default_mode_is_zonal(self, config):
        assert config["defaults"]["nat_gateway_mode"] == "zonal"

    def test_every_cluster_tfvars_validates(self, config, capsys):
        for cluster_id, cluster_cfg in config["clusters"].items():
            cluster_config.tfvars(cluster_id, cluster_cfg, config["defaults"])
            assert '-var="nat_gateway_mode=' in capsys.readouterr().out, cluster_id

    def test_only_expected_clusters_are_regional(self, config):
        regional = set()
        for cluster_id, cluster_cfg in config["clusters"].items():
            base = cluster_config.base_config(cluster_cfg, config["defaults"])
            nat = cluster_config.validate_nat_config(cluster_id, base)
            if nat["mode"] == "regional" or nat["retain_previous"]:
                assert base.get("single_nat_gateway") is False, (
                    f"{cluster_id} has a regional NAT and single_nat_gateway"
                )
            if nat["mode"] == "regional":
                regional.add(cluster_id)
        assert regional == REGIONAL_CLUSTERS


# ============================================================================
# HCL structure
# ============================================================================


def _read(path: Path) -> str:
    return path.read_text()


def _variable_block(text: str, name: str) -> str:
    return _extract_block_body(text, rf'variable\s+"{re.escape(name)}"\s*\{{', f"variable {name}")


def _local_expr(text: str, name: str) -> str:
    """The full expression of a locals entry, up to the next locals entry or the end of the block."""
    match = re.search(rf"^\s*{name}\s*=\s*(.*?)(?=^\s*\w+\s*=|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"local.{name} not found"
    return match.group(1)


def _default(block: str) -> str:
    match = re.search(r"^\s*default\s*=\s*(\S+)", block, re.MULTILINE)
    assert match, "variable has no default"
    return match.group(1)


@pytest.fixture(scope="module")
def vpc_main_tf() -> str:
    return _read(VPC_MODULE_DIR / "main.tf")


@pytest.fixture(scope="module")
def vpc_locals(vpc_main_tf) -> str:
    return _extract_block_body(vpc_main_tf, r"\blocals\s*\{", "locals")


class TestNatVariables:
    @pytest.mark.parametrize("path", [VPC_MODULE_DIR / "variables.tf", TERRAFORM_DIR / "variables.tf"])
    def test_variables_and_defaults(self, path):
        text = _read(path)
        mode = _variable_block(text, "nat_gateway_mode")
        assert _default(mode) == '"zonal"'
        assert all(f'"{m}"' in mode for m in cluster_config.NAT_GATEWAY_MODES)
        eips = _variable_block(text, "nat_eips_per_az")
        assert int(_default(eips)) == smoke.TERRAFORM_NAT_EIPS_PER_AZ_DEFAULT
        assert re.search(rf"\b{cluster_config.NAT_EIPS_PER_AZ_MAX}\b", eips.split("validation", 1)[1])
        assert _default(_variable_block(text, "nat_gateway_retain_previous")) == "false"
        secondary = _variable_block(text, "nat_secondary_eip_count")
        assert int(_default(secondary)) == smoke.TERRAFORM_NAT_SECONDARY_EIP_COUNT_DEFAULT

    def test_root_passes_nat_variables_to_vpc(self):
        block = _extract_module_block(_read(TERRAFORM_DIR / "main.tf"), "vpc")
        for name in NAT_VARIABLES:
            assert re.search(rf"^\s*{name}\s*=\s*var\.{name}\s*$", block, re.MULTILINE), name
        assert re.search(r'^\s*name\s*=\s*"\$\{var\.cluster_name\}-vpc"', block, re.MULTILINE)


class TestNatLocals:
    def test_routing_follows_mode_only(self, vpc_locals):
        expr = _local_expr(vpc_locals, "route_to_regional")
        assert 'var.nat_gateway_mode == "regional"' in expr
        assert "retain_previous" not in expr

    @pytest.mark.parametrize(("name", "mode"), [("create_regional", "regional"), ("create_zonal", "zonal")])
    def test_creation_follows_mode_or_retain(self, vpc_locals, name, mode):
        expr = _local_expr(vpc_locals, name)
        assert f'var.nat_gateway_mode == "{mode}"' in expr
        assert "var.nat_gateway_retain_previous" in expr

    def test_zonal_and_regional_eip_maps(self, vpc_locals):
        assert "local.create_zonal" in _local_expr(vpc_locals, "nat_gateway_count")
        assert "local.create_zonal" in _local_expr(vpc_locals, "nat_secondary_eips")
        regional = _local_expr(vpc_locals, "regional_nat_eips")
        assert "local.create_regional" in regional
        assert "var.nat_eips_per_az" in regional
        assert "var.azs" in regional


class TestNatResources:
    def test_regional_eips_use_for_each(self, vpc_main_tf):
        block = _extract_resource_block(vpc_main_tf, "aws_eip", "nat_regional")
        assert re.search(r"^\s*for_each\s*=\s*local\.regional_nat_eips\s*$", block, re.MULTILINE)
        assert re.search(r'^\s*domain\s*=\s*"vpc"', block, re.MULTILINE)

    def test_regional_nat_gateway(self, vpc_main_tf):
        block = _extract_resource_block(vpc_main_tf, "aws_nat_gateway", "regional")
        assert re.search(r"^\s*count\s*=\s*local\.create_regional\s*\?\s*1\s*:\s*0\s*$", block, re.MULTILINE)
        assert re.search(r'^\s*availability_mode\s*=\s*"regional"', block, re.MULTILINE)
        assert re.search(r"^\s*vpc_id\s*=\s*aws_vpc\.this\.id", block, re.MULTILINE)
        assert '"-nat-regional"' in block.replace("${var.name}", "")
        address = _extract_block_body(block, r'dynamic\s+"availability_zone_address"\s*\{', "availability_zone_address")
        assert re.search(r"^\s*availability_zone\s*=", address, re.MULTILINE)
        assert "aws_eip.nat_regional" in address
        assert "precondition" in block
        assert "var.single_nat_gateway" in block

    def test_regional_nat_never_sets_zone_id(self, vpc_main_tf):
        """Setting availability_zone_id beside availability_zone gives hashicorp/aws a perpetual diff."""
        block = _extract_resource_block(vpc_main_tf, "aws_nat_gateway", "regional")
        assert not re.search(r"^\s*availability_zone_id\s*=", block, re.MULTILINE)

    @pytest.mark.parametrize(("rtype", "name"), [("aws_eip", "nat"), ("aws_nat_gateway", "this")])
    def test_zonal_resources_keep_count_addresses(self, vpc_main_tf, rtype, name):
        block = _extract_resource_block(vpc_main_tf, rtype, name)
        assert re.search(r"^\s*count\s*=\s*local\.nat_gateway_count\s*$", block, re.MULTILINE)
        assert not re.search(r"^\s*for_each\s*=", block, re.MULTILINE)

    def test_zonal_secondary_eips_keep_their_keys(self, vpc_main_tf):
        block = _extract_resource_block(vpc_main_tf, "aws_eip", "nat_secondary")
        assert re.search(r"^\s*for_each\s*=\s*local\.nat_secondary_eips\s*$", block, re.MULTILINE)

    def test_private_routes_switch_on_route_to_regional(self, vpc_main_tf):
        block = _extract_resource_block(vpc_main_tf, "aws_route_table", "private")
        assert re.search(
            r"^\s*count\s*=\s*var\.enable_nat_gateway \? \(var\.single_nat_gateway \? 1 : length\(var\.azs\)\) "
            r": length\(var\.azs\)\s*$",
            block,
            re.MULTILINE,
        ), "aws_route_table.private count must stay unchanged so no route table is recreated"
        compact = re.sub(r"\s+", " ", block)
        assert "local.route_to_regional ? aws_nat_gateway.regional[0].id" in compact
        assert "aws_nat_gateway.this[count.index].id" in compact


class TestNatOutputs:
    @pytest.mark.parametrize("output", ["nat_gateway_ids", "nat_gateway_public_ips"])
    def test_vpc_outputs_follow_routing(self, output):
        block = _extract_block_body(_read(VPC_MODULE_DIR / "outputs.tf"), rf'output\s+"{output}"\s*\{{', output)
        assert "local.route_to_regional" in block
        assert re.search(r"aws_(nat_gateway\.regional|eip\.nat_regional)", block)

    @pytest.mark.parametrize("output", ["nat_gateway_ids", "nat_gateway_public_ips"])
    def test_root_reexports(self, output):
        block = _extract_block_body(_read(TERRAFORM_DIR / "outputs.tf"), rf'output\s+"{output}"\s*\{{', output)
        assert f"module.vpc.{output}" in block


# ============================================================================
# Smoke-test route matcher
# ============================================================================


def _subnet(subnet_id: str, az: str) -> dict:
    return {"SubnetId": subnet_id, "AvailabilityZone": az}


def _table(table_id: str, subnet_ids: list[str], nat_id: str | None, state: str = "active", **extra) -> dict:
    routes = [{"DestinationIpv6CidrBlock": "::/0", "EgressOnlyInternetGatewayId": "eigw-1", "State": "active"}]
    if nat_id:
        routes.append({"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": nat_id, "State": state})
    routes.extend(extra.get("routes", []))
    associations = [{"SubnetId": s, "AssociationState": {"State": "associated"}} for s in subnet_ids]
    associations.extend(extra.get("associations", []))
    return {"RouteTableId": table_id, "Associations": associations, "Routes": routes}


SUBNETS = [_subnet("subnet-a", "us-west-2a"), _subnet("subnet-b", "us-west-2b"), _subnet("subnet-c", "us-west-2c")]
ZONAL = {"us-west-2a": "nat-a", "us-west-2b": "nat-b", "us-west-2c": "nat-c"}
MAIN = {"RouteTableId": "rtb-main", "Associations": [{"Main": True}], "Routes": []}


class TestAssertPrivateSubnetNatRoutes:
    def test_zonal_each_subnet_to_its_own_az(self):
        tables = [MAIN, *(_table(f"rtb-{s[-1]}", [s], f"nat-{s[-1]}") for s in ("subnet-a", "subnet-b", "subnet-c"))]
        smoke.assert_private_subnet_nat_routes(SUBNETS, tables, ZONAL)

    def test_regional_shared_table(self):
        tables = [MAIN, _table("rtb-1", ["subnet-a", "subnet-b", "subnet-c"], "nat-r")]
        smoke.assert_private_subnet_nat_routes(SUBNETS, tables, dict.fromkeys(ZONAL, "nat-r"))

    def test_cross_az_zonal_route_fails(self):
        tables = [_table("rtb-a", ["subnet-a"], "nat-b"), _table("rtb-bc", ["subnet-b", "subnet-c"], "nat-b")]
        with pytest.raises(AssertionError) as exc:
            smoke.assert_private_subnet_nat_routes(SUBNETS, tables, ZONAL)
        assert "subnet-a (us-west-2a): 0.0.0.0/0 goes to nat-b, expected nat-a" in str(exc.value)
        assert "subnet-c (us-west-2c): 0.0.0.0/0 goes to nat-b, expected nat-c" in str(exc.value)
        assert "subnet-b" not in str(exc.value)

    def test_unassociated_subnet_falls_back_to_main_and_fails(self):
        disassociated = {"SubnetId": "subnet-c", "AssociationState": {"State": "disassociated"}}
        tables = [
            {**MAIN, "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-c", "State": "active"}]},
            _table("rtb-ab", ["subnet-a"], "nat-a"),
            _table("rtb-b", ["subnet-b"], "nat-b", associations=[disassociated]),
        ]
        with pytest.raises(AssertionError, match=r"subnet-c \(us-west-2c\) has no explicit route table association"):
            smoke.assert_private_subnet_nat_routes(SUBNETS, tables, ZONAL)

    def test_missing_default_route_fails(self):
        tables = [_table("rtb-1", ["subnet-a", "subnet-b"], "nat-r"), _table("rtb-2", ["subnet-c"], None)]
        with pytest.raises(AssertionError, match=re.escape("route table rtb-2 has no 0.0.0.0/0 route")):
            smoke.assert_private_subnet_nat_routes(SUBNETS, tables, dict.fromkeys(ZONAL, "nat-r"))

    def test_inactive_route_fails(self):
        tables = [_table("rtb-1", ["subnet-a", "subnet-b", "subnet-c"], "nat-r", state="blackhole")]
        with pytest.raises(AssertionError, match=re.escape("0.0.0.0/0 to nat-r is 'blackhole'")):
            smoke.assert_private_subnet_nat_routes(SUBNETS, tables, dict.fromkeys(ZONAL, "nat-r"))

    def test_route_to_internet_gateway_or_unexpected_az_fails(self):
        igw = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "active"}
        tables = [
            _table("rtb-a", ["subnet-a"], None, routes=[igw]),
            _table("rtb-bc", ["subnet-b", "subnet-c"], "nat-b"),
        ]
        expected = {"us-west-2a": "nat-a", "us-west-2b": "nat-b"}
        with pytest.raises(AssertionError) as exc:
            smoke.assert_private_subnet_nat_routes(SUBNETS, tables, expected)
        assert "0.0.0.0/0 goes to igw-1, expected nat-a" in str(exc.value)
        assert "subnet-c (us-west-2c): 0.0.0.0/0 goes to nat-b, expected None" in str(exc.value)


def test_succeeded_ips_by_az_ignores_unfinished_addresses():
    nat = {
        "NatGatewayAddresses": [
            {"AvailabilityZone": "us-west-2a", "PublicIp": "1.1.1.1", "Status": "succeeded"},
            {"AvailabilityZone": "us-west-2a", "PublicIp": "1.1.1.2", "Status": "associating"},
            {"AvailabilityZone": "us-west-2b", "PublicIp": "2.2.2.2", "Status": "succeeded"},
        ]
    }
    assert smoke._succeeded_ips_by_az(nat) == {"us-west-2a": ["1.1.1.1"], "us-west-2b": ["2.2.2.2"]}
