"""Finds or launches the host of a job (spec §8, §9).

instanceFilters is a prioritized list of filter tiers -- each tier one
InstanceFilter or a list of them. "Permissiveness" starts at 0 (only the
first tier active) and increases by 1 every minute polled, widening which
tiers' candidates are tried. A candidate whose region is already warm (a
warm AMI with the image's build-id) is tried immediately regardless of
permissiveness, as long as it matches any tier at all -- only a cold-region
launch has to pay for building the image from its AMI definition.

An EC2 type without a GPU is a candidate only for a filter that names it in
instanceTypes: a filter that names no types means every GPU type. Which
devices an image needs is the recipe's concern (spec §8.4.5).

OpenShift pod types (openshift/pod_types.json) are candidates too, all in
one pseudo-region that every filter's regions match: a running pod is
reused like a running instance, the cluster is warm when the current pod
image exists, and an unschedulable pod counts as no capacity.

Every request begins with garbage collection. A host is handed back only
once `claim` has made it hold the job's record, so no other run takes it.
"""
from __future__ import annotations

import fnmatch
import time
from typing import TYPE_CHECKING, Any, Callable, Iterable


import localstate
from models import InstanceFilter
from openshift import config as ocp_config
from openshift import image as ocp_image
from openshift import pods as ocp_pods

from . import build, config, ec2, gpu_instance_types
from .definition import POD_COUNTERPART, Definition

if TYPE_CHECKING:
    from mypy_boto3_ec2.type_defs import BlockDeviceMappingTypeDef, ImageTypeDef, InstanceTypeDef


POLL_ROUND_INTERVAL = 5.0
PERMISSIVENESS_INTERVAL_SECONDS = 60.0

GpuTypes = dict[str, dict[str, Any]]
Claim = Callable[[str], bool]


def _normalize_tiers(instance_filters: list[Any]) -> list[list[InstanceFilter]]:
    return [tier if isinstance(tier, list) else [tier] for tier in instance_filters]


def _flatten(tiers: list[list[InstanceFilter]]) -> list[InstanceFilter]:
    return [f for tier in tiers for f in tier]


def _filter_regions(filt: InstanceFilter, all_regions: list[str]) -> list[str]:
    if filt.regions is None:
        return all_regions
    return [
        r
        for r in all_regions
        if r == ocp_config.REGION or any(fnmatch.fnmatch(r, pattern) for pattern in filt.regions)
    ]


def _price(spec: dict[str, Any], region: str) -> "float | None":
    """The type's price in the candidate's own region. A pod type has one
    price, which is 0."""
    if "prices" in spec:
        price: "float | None" = spec["prices"].get(region)
        return price
    return spec.get("cost_per_hour_usd")


def _matches_filter(
    filt: InstanceFilter, region: str, instance_type: str, gpu_types: GpuTypes, all_regions: list[str]
) -> bool:
    if filt.instance_types is not None and instance_type not in filt.instance_types:
        return False
    if filt.instance_types is None and not gpu_types.get(instance_type, {}).get("gpu_count"):
        return False
    if region not in _filter_regions(filt, all_regions):
        return False
    if filt.max_hourly_cost is not None:
        cost = _price(gpu_types.get(instance_type, {}), region)
        if cost is None or cost > filt.max_hourly_cost:
            return False
    return True


def _matches_any(
    filters: list[InstanceFilter], region: str, instance_type: str, gpu_types: GpuTypes, all_regions: list[str]
) -> bool:
    return any(_matches_filter(f, region, instance_type, gpu_types, all_regions) for f in filters)


def _candidates_for_filters(
    filters: list[InstanceFilter], gpu_types: GpuTypes, all_regions: list[str]
) -> set[tuple[str, str]]:
    candidates: set[tuple[str, str]] = set()
    for filt in filters:
        instance_types = filt.instance_types if filt.instance_types is not None else sorted(gpu_types)
        for instance_type in instance_types:
            offered_in = gpu_types.get(instance_type, {}).get("regions", [])
            for region in offered_in:
                if _matches_filter(filt, region, instance_type, gpu_types, all_regions):
                    candidates.add((region, instance_type))
    return candidates


def _tag(instance: InstanceTypeDef, key: str) -> "str | None":
    return next((t["Value"] for t in instance.get("Tags", []) if t["Key"] == key), None)


# --- garbage collection (spec §8.10) ---------------------------------------------


def _collect_aws_garbage(regions: list[str]) -> None:
    print(f"Collecting garbage in {len(regions)} region(s)...")
    for region in regions:
        client = ec2.client_for(region)
        live = ec2.managed_instances(region)
        ec2.collect_security_groups(client, region, live)
        build.collect_amis(client, region)
        live_aliases = {_tag(instance, "ssh-alias") for instance in live}
        for alias in localstate.aliases():
            if (
                localstate.INSTANCE_ALIAS_RE.match(alias)
                and localstate.alias_region(alias) == region
                and alias not in live_aliases
            ):
                localstate.remove_alias(alias)


def _collect_pod_garbage() -> None:
    ocp_pods.delete_finished()
    existing = ocp_pods.existing_aliases()
    for alias in localstate.aliases():
        if localstate.POD_ALIAS_RE.match(alias) and alias not in existing:
            localstate.remove_alias(alias)


# --- reuse (spec §8.5, §9.3) -------------------------------------------------------


def _write_pod_alias(alias: str, *, new_host: bool) -> None:
    proxy = ocp_config.proxy_command(alias, ocp_pods.current_context(), ocp_pods.current_namespace())
    localstate.write_pod_alias(alias, ocp_config.SSH_USER, proxy, new_host=new_host)


def _reuse_pod(
    filters: list[InstanceFilter], gpu_types: GpuTypes, all_regions: list[str], image_hash: str, claim: Claim
) -> "str | None":
    for pod in ocp_pods.running_pods():
        labels = pod["metadata"].get("labels", {})
        if labels.get("run-remote/image") != image_hash[:12]:
            continue
        alias, pod_type = labels.get("run-remote/alias"), labels.get("run-remote/type")
        if not (alias and pod_type and _matches_any(filters, ocp_config.REGION, pod_type, gpu_types, all_regions)):
            continue
        _write_pod_alias(str(alias), new_host=False)
        # False when the pod is busy: it holds another job's record.
        if claim(str(alias)):
            return str(alias)
    return None


def _root_volume_size(instance: InstanceTypeDef, client: Any) -> int:
    """The size in GB of a running instance's root volume."""
    root = instance.get("RootDeviceName")
    for mapping in instance.get("BlockDeviceMappings", []):
        if mapping.get("DeviceName") == root:
            volume_id = mapping.get("Ebs", {}).get("VolumeId")
            if volume_id:
                volumes = client.describe_volumes(VolumeIds=[volume_id])["Volumes"]
                if volumes:
                    return int(volumes[0]["Size"])
    return 0


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _reuse_instance(
    filters: list[InstanceFilter],
    gpu_types: GpuTypes,
    all_regions: list[str],
    definition: Definition,
    root_volume_size: int,
    ports: list[int],
    claim: Claim,
) -> "str | None":
    aws_regions = [r for r in all_regions if r != ocp_config.REGION]
    for region, instance in ec2.all_managed_instances(aws_regions):
        if instance["State"]["Name"] != "running":
            continue
        alias = _tag(instance, "ssh-alias")
        if not alias or not localstate.INSTANCE_ALIAS_RE.match(alias):
            continue
        if _tag(instance, config.BUILD_ID_TAG) != definition.build_id:
            continue
        public_ip = instance.get("PublicIpAddress")
        if not public_ip or not _matches_any(filters, region, instance["InstanceType"], gpu_types, all_regions):
            continue
        client = ec2.client_for(region)
        if _root_volume_size(instance, client) < root_volume_size:
            continue
        localstate.write_instance_alias(alias, public_ip, region, definition.user, new_host=False)
        # False when the instance is busy: it holds another job's record.
        if not claim(alias):
            continue
        print(f"Reusing existing instance aliased '{alias}'")
        ec2.set_instance_ports(client, instance, ports)
        # The region's warm AMI with the same build-id. A region without
        # one is passed over.
        warm = build.current_warm(client, definition.build_id)
        if warm is not None:
            build.touch_last_used(client, warm["ImageId"])
        return alias
    return None


# --- launch (spec §8.7, §8.8) -------------------------------------------------------


def _next_automanaged_alias(all_regions: list[str]) -> str:
    indices = [int(m.group(1)) for m in map(localstate.INSTANCE_ALIAS_RE.match, localstate.aliases()) if m]
    for _region, instance in ec2.all_managed_instances(all_regions):
        alias = _tag(instance, "ssh-alias")
        match = localstate.INSTANCE_ALIAS_RE.match(alias) if alias else None
        if match:
            indices.append(int(match.group(1)))
    return f"automanaged-{max(indices, default=-1) + 1}"


class _Launcher:
    """What every launch attempt of one request shares: the alias, the key
    pair, and the security group made for the instance in each region tried."""

    def __init__(self, alias: str, definition: Definition, root_volume_size: int, ports: list[int]):
        self.alias = alias
        self.definition = definition
        self.root_volume_size = root_volume_size
        self.ports = ports
        self.tag_name = f"run-remote-automanaged-{time.strftime('%Y%m%d')}-{alias}"
        self.key_name = ec2.key_pair_name()
        self.public_key = localstate.public_key()
        self.groups: dict[str, str] = {}

    def try_launch(self, region: str, instance_type: str, warm_ami: "ImageTypeDef | None") -> "str | None":
        client = ec2.client_for(region)
        ec2.ensure_key_pair(client, region, self.key_name, self.public_key)
        if region not in self.groups:
            self.groups[region] = ec2.create_security_group(client, self.alias, self.ports)

        if warm_ami is not None:
            ami_id = warm_ami["ImageId"]
            root_device_name = warm_ami["RootDeviceName"]
            size = self.root_volume_size
        else:
            # A cold region: the image is built on this instance, on the
            # definition's own size (§8.8.3).
            ami_id, root_device_name = ec2.find_stock_ami(client, self.definition.owner, self.definition.name)
            size = self.definition.root_volume_size

        mappings: list[BlockDeviceMappingTypeDef] = [
            {
                "DeviceName": root_device_name,
                "Ebs": {"VolumeSize": size, "VolumeType": "gp3", "DeleteOnTermination": True},
            }
        ]
        return ec2.try_run_instance(
            region, ami_id, instance_type, self.groups[region], self.alias, self.tag_name, mappings,
            self.definition.build_id, self.key_name,
        )

    def drop_groups(self, keep: "str | None") -> None:
        """Deletes the groups made in regions where nothing was launched."""
        for region, group_id in self.groups.items():
            if region != keep:
                ec2.delete_security_group(ec2.client_for(region), group_id)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _set_up_instance(
    alias: str,
    region: str,
    instance_id: str,
    public_ip: str,
    definition: Definition,
    warm_ami: "ImageTypeDef | None",
    claim: Claim,
) -> None:
    """Brings a launched instance to where a job can start on it. An
    instance whose setup fails is terminated."""
    localstate.write_instance_alias(alias, public_ip, region, definition.user, new_host=True)
    try:
        build.wait_for_ssh(alias)
        if warm_ami is not None:
            build.touch_last_used(ec2.client_for(region), warm_ami["ImageId"])
        else:
            print(f"{region} is cold -- building the image of {definition.label} on this instance...")
            build.run_build(alias, definition)
            build.install_idle_hook(alias)
            build.register_ami(ec2.client_for(region), region, instance_id, definition)
        if not claim(alias):
            raise RuntimeError(f"could not write the job record on the new instance {alias}")
    except BaseException:
        print(f"Setup of {instance_id} failed -- terminating it...")
        ec2.terminate_instance(region, instance_id)
        localstate.remove_alias(alias)
        raise


def _scan_warm_regions(regions: list[str], build_id: str) -> dict[str, ImageTypeDef]:
    warm: dict[str, ImageTypeDef] = {}
    for region in regions:
        warm_image = build.current_warm(ec2.client_for(region), build_id)
        if warm_image is not None:
            warm[region] = warm_image
    print(f"Warm regions: {', '.join(sorted(warm)) or '(none)'}")
    return warm


def _warm_candidates(
    warm_regions: Iterable[str], filters: list[InstanceFilter], gpu_types: GpuTypes, all_regions: list[str]
) -> set[tuple[str, str]]:
    return {
        (region, instance_type)
        for region in warm_regions
        for instance_type in gpu_types
        if region in gpu_types.get(instance_type, {}).get("regions", [])
        and _matches_any(filters, region, instance_type, gpu_types, all_regions)
    }


def _uses_backends(filters: list[InstanceFilter], pod_types: GpuTypes) -> tuple[bool, bool]:
    """(uses EC2, uses OpenShift): whether any filter can match an EC2
    type, and whether any can match a pod type."""
    uses_aws = any(f.instance_types is None or any(t not in pod_types for t in f.instance_types) for f in filters)
    uses_ocp = any(f.instance_types is None or any(t in pod_types for t in f.instance_types) for f in filters)
    return uses_aws, uses_ocp


# pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def request_instance(
    instance_filters: list[Any],
    definition: "Definition | None",
    root_volume_size: "int | None",
    ports: list[int],
    claim: Claim,
) -> str:
    """The alias of a host for one job, holding that job's record: `claim`
    is called with a host's alias and returns whether it made the host
    hold the record, which fails when the host already holds one.

    `definition` is the loaded AMI definition of the profile's `ami`, with
    its build-id; it is None only when no filter can select an EC2 type."""
    tiers = _normalize_tiers(instance_filters)
    full_filters = _flatten(tiers)
    if not full_filters:
        raise RuntimeError("instanceFilters is empty")

    pod_types = ocp_pods.load_pod_types()
    use_aws, use_ocp = _uses_backends(full_filters, pod_types)
    if use_aws and definition is None:
        raise RuntimeError("instanceFilters can select an EC2 instance type, so the profile must name its `ami`")
    if use_ocp and (definition is None or definition.shipped_name != POD_COUNTERPART):
        # A pod runs the pod image, which is the counterpart of the
        # default AMI only.
        if not use_aws:
            raise RuntimeError(
                f"pod types run the counterpart of '{POD_COUNTERPART}' only, but instanceFilters names only pod types"
            )
        use_ocp = False
    if use_ocp and not ocp_config.IMAGE_REPO:
        # Pod types cannot be used without the pod image's repository.
        if not use_aws:
            raise RuntimeError("pod types need $RUN_REMOTE_IMAGE_REPO: the registry repository of the pod image")
        if any(t in pod_types for f in full_filters for t in f.instance_types or []):
            print("WARNING: $RUN_REMOTE_IMAGE_REPO is not set, skipping pod types")
        use_ocp = False
    if use_ocp and not ocp_pods.available():
        print("WARNING: not logged in to OpenShift (oc whoami failed), skipping pod types")
        use_ocp = False

    volume = 0
    if definition is not None:
        volume = root_volume_size if root_volume_size is not None else definition.root_volume_size
    aws_regions: list[str] = ec2.list_regions() if use_aws else []
    candidate_regions = sorted({r for f in full_filters for r in _filter_regions(f, aws_regions)})

    # Garbage collection comes first, before anything for this job.
    if use_aws:
        _collect_aws_garbage(candidate_regions)
    if use_ocp:
        _collect_pod_garbage()

    gpu_types: GpuTypes = {}
    if use_aws:
        gpu_types.update(gpu_instance_types.ensure_fresh())
        named = {t for f in full_filters for t in f.instance_types or []}
        cpu_named = sorted(named - set(gpu_types) - set(pod_types))
        gpu_types.update(gpu_instance_types.ensure_cpu_types(cpu_named))
    if use_ocp:
        gpu_types.update(pod_types)
    all_regions = aws_regions + ([ocp_config.REGION] if use_ocp else [])

    image_hash = ocp_image.build_hash()
    if use_ocp:
        pod_alias = _reuse_pod(full_filters, gpu_types, all_regions, image_hash, claim)
        if pod_alias is not None:
            print(f"Reusing existing pod aliased '{pod_alias}'")
            return pod_alias

    if use_aws:
        assert definition is not None
        reused = _reuse_instance(full_filters, gpu_types, all_regions, definition, volume, ports, claim)
        if reused is not None:
            return reused

    warm_amis: dict[str, ImageTypeDef] = {}
    if use_aws:
        assert definition is not None
        warm_amis = _scan_warm_regions(candidate_regions, definition.build_id)

    image_ref = ocp_image.image_ref(image_hash)
    ocp_warm = False
    if use_ocp:
        ocp_warm = ocp_image.exists(image_ref)
        print(f"OpenShift is {'warm' if ocp_warm else 'cold'} ({image_ref})")

    launcher = (
        _Launcher(_next_automanaged_alias(aws_regions), definition, volume, ports)
        if use_aws and definition is not None
        else None
    )
    pod_alias = ocp_pods.next_alias() if use_ocp else ""
    public_key = localstate.public_key()
    start = time.monotonic()
    round_num = 0

    try:
        while True:
            round_num += 1
            permissiveness = min(int((time.monotonic() - start) // PERMISSIVENESS_INTERVAL_SECONDS), len(tiers) - 1)
            active_filters = _flatten(tiers[: permissiveness + 1])

            warm_regions = [*warm_amis, *([ocp_config.REGION] if ocp_warm else [])]
            tier_candidates = _candidates_for_filters(active_filters, gpu_types, all_regions)
            warm_candidates = _warm_candidates(warm_regions, full_filters, gpu_types, all_regions)
            candidates = sorted(warm_candidates) + sorted(tier_candidates - warm_candidates)

            for region, instance_type in candidates:
                print(
                    f"\r\x1b[2K[round {round_num}, permissiveness {permissiveness}] "
                    f"trying {region} {instance_type}...",
                    end="", flush=True,
                )
                if region == ocp_config.REGION:
                    if not ocp_warm:
                        print("\r\x1b[2K", end="", flush=True)
                        print("OpenShift is cold -- building the pod image...")
                        ocp_image.build_and_push(image_ref)
                        ocp_warm = True
                    if not ocp_pods.try_launch(
                        pod_alias, instance_type, gpu_types[instance_type], image_ref, image_hash, public_key
                    ):
                        continue
                    print("\r\x1b[2K", end="", flush=True)
                    print(f"Winner: {region} {instance_type} ({ocp_config.pod_name(pod_alias)})")
                    ocp_pods.wait_for_running(pod_alias)
                    _write_pod_alias(pod_alias, new_host=True)
                    if not claim(pod_alias):
                        ocp_pods.delete(pod_alias)
                        localstate.remove_alias(pod_alias)
                        raise RuntimeError(f"could not write the job record on the new pod {pod_alias}")
                    if launcher is not None:
                        launcher.drop_groups(keep=None)
                    return pod_alias

                assert launcher is not None
                instance_id = launcher.try_launch(region, instance_type, warm_amis.get(region))
                if instance_id is None:
                    continue
                print("\r\x1b[2K", end="", flush=True)
                print(f"Winner: {region} {instance_type} ({instance_id})")
                launcher.drop_groups(keep=region)

                _instance_id, public_ip, _region = ec2.wait_for_running(region, instance_id)
                _set_up_instance(
                    launcher.alias, region, instance_id, public_ip, launcher.definition, warm_amis.get(region), claim
                )
                return launcher.alias

            print("\r\x1b[2K", end="", flush=True)
            print(f"No capacity in any of {len(candidates)} candidates (round {round_num}); retrying...")
            time.sleep(POLL_ROUND_INTERVAL)
    except BaseException:
        # Nothing was launched in these regions for this request; a group
        # whose instance was launched goes with that instance instead.
        if launcher is not None:
            launcher.drop_groups(keep=None)
        raise
