from __future__ import annotations

import fnmatch
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import localstate

from . import config

if TYPE_CHECKING:
    from mypy_boto3_ec2.client import EC2Client
    from mypy_boto3_ec2.type_defs import BlockDeviceMappingTypeDef, InstanceTypeDef


CAPACITY_ERROR_CODES = {
    "InsufficientInstanceCapacity",
    "InsufficientHostCapacity",
    "InsufficientCapacity",
}
# The account's limit for the candidate's region and family of types.
# Another candidate may be under another limit, so the loop moves on.
QUOTA_ERROR_CODES = {
    "VcpuLimitExceeded",
    "InstanceLimitExceeded",
    "MaxSpotInstanceCountExceeded",
}


def list_regions(globs: list[str] | None = None) -> list[str]:
    patterns = globs or ["*"]
    ec2 = client_for(config.PRICING_REGION)
    names = [r["RegionName"] for r in ec2.describe_regions()["Regions"]]
    return sorted(name for name in names if any(fnmatch.fnmatch(name, pattern) for pattern in patterns))


def client_for(region: str) -> EC2Client:
    return boto3.client("ec2", region_name=region)


def find_stock_ami(ec2: EC2Client, owner: str, name: str) -> tuple[str, str]:
    """The newest available x86_64 image of this owner whose name matches
    the pattern: the stock image an AMI definition's build starts from."""
    images = ec2.describe_images(
        Owners=[owner],
        Filters=[
            {"Name": "name", "Values": [name]},
            {"Name": "architecture", "Values": ["x86_64"]},
            {"Name": "state", "Values": ["available"]},
        ],
    )["Images"]
    if not images:
        raise RuntimeError(f"could not find a stock AMI named '{name}' owned by {owner}")
    newest = max(images, key=lambda image: image["CreationDate"])
    return newest["ImageId"], newest["RootDeviceName"]


def key_pair_name() -> str:
    """Each key has a key pair of its own name, so two clients with
    different keys never share one."""
    return f"{config.KEY_PAIR_PREFIX}{localstate.key_fingerprint()}"


def ensure_key_pair(ec2: EC2Client, region: str, name: str, public_key: str) -> None:
    try:
        ec2.describe_key_pairs(KeyNames=[name])
        return
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "InvalidKeyPair.NotFound":
            raise
    print(f"[{region}] key pair '{name}' not found, importing...")
    ec2.import_key_pair(KeyName=name, PublicKeyMaterial=public_key.encode())


def _ingress(ports: list[int]) -> list[dict[str, Any]]:
    """All traffic within the default VPC; from any address, ssh and the
    profile's ports."""
    rules: list[dict[str, Any]] = [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": config.VPC_CIDR}]}]
    for port in sorted({22, *ports}):
        rules.append({"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]})
    return rules


def create_security_group(ec2: EC2Client, alias: str, ports: list[int]) -> str:
    """The group of one instance: created for its launch, deleted by
    garbage collection once the instance is gone."""
    now = int(time.time())
    group_id = ec2.create_security_group(
        GroupName=f"{config.SECURITY_GROUP_PREFIX}{alias}-{now}",
        Description=config.SECURITY_GROUP_DESCRIPTION,
        TagSpecifications=[
            {
                "ResourceType": "security-group",
                "Tags": [
                    {"Key": "Project", "Value": config.PROJECT_TAG},
                    {"Key": "ssh-alias", "Value": alias},
                    {"Key": "created", "Value": str(now)},
                ],
            }
        ],
    )["GroupId"]
    ec2.authorize_security_group_ingress(GroupId=group_id, IpPermissions=_ingress(ports))  # type: ignore[arg-type]
    return group_id


def _managed_groups(ec2: EC2Client) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = ec2.describe_security_groups(  # type: ignore[assignment]
        Filters=[{"Name": "tag:Project", "Values": [config.PROJECT_TAG]}]
    )["SecurityGroups"]
    return [group for group in groups if group["GroupName"].startswith(config.SECURITY_GROUP_PREFIX)]


def set_instance_ports(ec2: EC2Client, instance: InstanceTypeDef, ports: list[int]) -> None:
    """Replaces the rules of a reused instance's own group by those for the
    reusing profile's ports."""
    attached = {group["GroupId"] for group in instance.get("SecurityGroups", [])}
    for group in _managed_groups(ec2):
        if group["GroupId"] not in attached:
            continue
        if group.get("IpPermissions"):
            ec2.revoke_security_group_ingress(GroupId=group["GroupId"], IpPermissions=group["IpPermissions"])
        ec2.authorize_security_group_ingress(
            GroupId=group["GroupId"], IpPermissions=_ingress(ports)  # type: ignore[arg-type]
        )


def delete_security_group(ec2: EC2Client, group_id: str) -> bool:
    try:
        ec2.delete_security_group(GroupId=group_id)
        return True
    except ClientError:
        # Still attached to an instance that is shutting down, or already
        # gone: a later garbage collection settles it.
        return False


def collect_security_groups(ec2: EC2Client, region: str, live: list[InstanceTypeDef]) -> None:
    """Deletes the groups of instances that no longer exist."""
    attached = {group["GroupId"] for instance in live for group in instance.get("SecurityGroups", [])}
    now = time.time()
    for group in _managed_groups(ec2):
        if group["GroupId"] in attached:
            continue
        created = next((tag["Value"] for tag in group.get("Tags", []) if tag["Key"] == "created"), "0")
        if now - float(created or 0) < config.SECURITY_GROUP_MIN_AGE_SECONDS:
            continue
        if delete_security_group(ec2, group["GroupId"]):
            print(f"[{region}] deleted the security group {group['GroupName']}, whose instance is gone")


def try_run_instance(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    region: str,
    ami_id: str,
    instance_type: str,
    group_id: str,
    ssh_alias: str,
    tag_name: str,
    block_device_mappings: list[BlockDeviceMappingTypeDef],
    build_id: str,
    key_name: str,
) -> "str | None":
    """Returns None (not raising) on a capacity or quota error; any other
    ClientError/RuntimeError propagates."""
    no_retry_ec2 = boto3.client("ec2", region_name=region, config=Config(retries={"max_attempts": 1}))
    try:
        instance_id = no_retry_ec2.run_instances(
            ImageId=ami_id,
            InstanceType=instance_type,  # type: ignore[arg-type]
            KeyName=key_name,
            SecurityGroupIds=[group_id],
            BlockDeviceMappings=block_device_mappings,
            # The idle hook runs `shutdown -h now`: terminate rather than
            # stop. Packages and venvs are cheap to rebuild on a fresh
            # instance; only the (warm) AMI is worth keeping between jobs.
            InstanceInitiatedShutdownBehavior="terminate",
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Name", "Value": tag_name},
                        {"Key": "Project", "Value": config.PROJECT_TAG},
                        {"Key": "ssh-alias", "Value": ssh_alias},
                        {"Key": config.BUILD_ID_TAG, "Value": build_id},
                    ],
                }
            ],
            MinCount=1,
            MaxCount=1,
        )["Instances"][0]["InstanceId"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in CAPACITY_ERROR_CODES | QUOTA_ERROR_CODES:
            return None
        raise
    print(f"[{region} {instance_type}] launched {instance_id}")
    return instance_id


def terminate_instance(region: str, instance_id: str) -> None:
    client_for(region).terminate_instances(InstanceIds=[instance_id])


def wait_for_running(region: str, instance_id: str) -> tuple[str, str, str]:
    ec2 = client_for(region)
    print("Waiting for instance to reach running state...")
    ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id])

    instance = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
    public_ip = instance.get("PublicIpAddress")
    if not public_ip:
        raise RuntimeError("instance has no public IP")

    return instance_id, public_ip, region


# "shutting-down" is included: such an instance still holds its security group.
LIVE_STATES = ["running", "stopped", "pending", "stopping", "shutting-down"]


def managed_instances(region: str) -> list[InstanceTypeDef]:
    reservations = client_for(region).describe_instances(
        Filters=[
            {"Name": "tag:Project", "Values": [config.PROJECT_TAG]},
            {"Name": "instance-state-name", "Values": LIVE_STATES},
        ]
    )["Reservations"]
    return [instance for reservation in reservations for instance in reservation["Instances"]]


def all_managed_instances(regions: list[str]) -> list[tuple[str, InstanceTypeDef]]:
    results: list[tuple[str, InstanceTypeDef]] = []
    with ThreadPoolExecutor(max_workers=max(1, len(regions))) as pool:
        for region, batch in zip(regions, pool.map(managed_instances, regions)):
            results.extend((region, instance) for instance in batch)
    return results
