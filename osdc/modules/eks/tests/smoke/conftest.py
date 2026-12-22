import pytest
from helpers import run_aws
from smoke_conftest import *  # noqa: F403


@pytest.fixture(scope="session")
def eks_cluster_info(cluster_config):
    """Fetch EKS cluster description once for all tests."""
    cluster_name = cluster_config["cluster"]["cluster_name"]
    region = cluster_config["cluster"].get("region", "us-west-2")
    return run_aws(["eks", "describe-cluster", "--name", cluster_name, "--region", region])


@pytest.fixture(scope="session")
def private_subnets(eks_cluster_info, cluster_config):
    region = cluster_config["cluster"].get("region", "us-west-2")
    vpc_id = eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"]
    result = run_aws(
        [
            "ec2",
            "describe-subnets",
            "--region",
            region,
            "--filters",
            f"Name=vpc-id,Values={vpc_id}",
            "Name=tag:Name,Values=*-private-*",
        ]
    )
    subnets = result.get("Subnets", [])
    assert subnets, f"No private subnets found in {vpc_id}"
    return subnets
