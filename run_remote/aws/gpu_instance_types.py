from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
from botocore.exceptions import ClientError

from . import config, ec2

if TYPE_CHECKING:
    from mypy_boto3_ec2.client import EC2Client
    from mypy_boto3_ec2.type_defs import InstanceTypeInfoTypeDef
    from mypy_boto3_pricing.client import PricingClient


GPU_TYPES_PATH = Path(__file__).resolve().parent / "gpu_instance_types.json"
GPU_TYPES_MAX_AGE_SECONDS = 4 * 60 * 60
# Types without a GPU. There are hundreds, so unlike the GPU table this one
# holds only the types that some profile has named in `instanceTypes`.
CPU_TYPES_PATH = Path(__file__).resolve().parent / "cpu_instance_types.json"


def _offerings_for_region(region: str, only: "list[str] | None" = None) -> dict[str, set[str]]:
    client = ec2.client_for(region)
    result: dict[str, set[str]] = {}
    paginator = client.get_paginator("describe_instance_type_offerings")
    filters = [{"Name": "instance-type", "Values": only}] if only else []
    for page in paginator.paginate(LocationType="region", Filters=filters):  # type: ignore[arg-type]
        for offering in page["InstanceTypeOfferings"]:
            result.setdefault(offering["InstanceType"], set()).add(region)
    return result


def _all_offerings(regions: list[str], only: "list[str] | None" = None) -> dict[str, set[str]]:
    combined: dict[str, set[str]] = {}
    with ThreadPoolExecutor(max_workers=min(10, len(regions))) as pool:
        futures = [pool.submit(_offerings_for_region, region, only) for region in regions]
        for future in as_completed(futures):
            for instance_type, regions_set in future.result().items():
                combined.setdefault(instance_type, set()).update(regions_set)
    return combined


def _batched(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _describe_batch(client: EC2Client, batch: list[str]) -> list[InstanceTypeInfoTypeDef]:
    while batch:
        try:
            return client.describe_instance_types(InstanceTypes=batch)["InstanceTypes"]  # type: ignore[arg-type]
        except ClientError as exc:
            message = exc.response.get("Error", {}).get("Message", "")
            match = re.search(r"do not exist: \[(.*?)\]", message)
            if not match:
                raise
            invalid = {t.strip() for t in match.group(1).split(",")}
            batch = [t for t in batch if t not in invalid]
    return []


def _gpu_instance_specs(client: EC2Client, instance_types: list[str]) -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for batch in _batched(instance_types, 100):
        for info in _describe_batch(client, batch):
            gpu_info = info.get("GpuInfo")
            if not gpu_info:
                continue
            gpus = gpu_info["Gpus"]
            gpu_partition_size = gpus[0].get("GpuPartitionSize", 1.0)
            is_fractional = gpu_partition_size < 1.0
            gpu_count = sum(g.get("LogicalGpuCount") or g["Count"] for g in gpus) if is_fractional else sum(
                g["Count"] for g in gpus
            )
            total_memory_mib = gpu_info.get("TotalGpuMemoryInMiB")
            if total_memory_mib is None:
                total_memory_mib = sum(g["MemoryInfo"]["SizeInMiB"] * g["Count"] for g in gpus)
            specs[info["InstanceType"]] = {
                "gpu_count": gpu_count,
                "gpu_partition_size": gpu_partition_size if is_fractional else None,
                "gpu_model": gpus[0]["Name"],
                "gpu_vram_gib": round(total_memory_mib / 1024, 1),
            }
    return specs


_PRICE_FILTERS = [
    {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
    {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
    {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
    {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
    {"Type": "TERM_MATCH", "Field": "marketoption", "Value": "OnDemand"},
]


def _prices_for_type(pricing: PricingClient, instance_type: str) -> dict[str, float]:
    """{region: on-demand Linux price} of one instance type, in every
    region the Pricing API lists it for."""
    filters = [{"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type}, *_PRICE_FILTERS]
    prices: dict[str, float] = {}
    token: "str | None" = None
    while True:
        attempts = 0
        while True:
            try:
                kwargs: dict[str, Any] = {"ServiceCode": "AmazonEC2", "Filters": filters, "MaxResults": 100}
                if token:
                    kwargs["NextToken"] = token
                response = pricing.get_products(**kwargs)
                break
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ThrottlingException" or attempts >= 5:
                    raise
                attempts += 1
                time.sleep(2**attempts)
        for price_str in response["PriceList"]:
            product = json.loads(price_str)
            region = product.get("product", {}).get("attributes", {}).get("regionCode")
            for term in product["terms"].get("OnDemand", {}).values():
                for dimension in term["priceDimensions"].values():
                    # Some partitions price in another currency; they are
                    # not regions this account can launch in.
                    usd = dimension["pricePerUnit"].get("USD")
                    if region and usd is not None and float(usd) > 0:
                        prices[region] = float(usd)
        token = response.get("NextToken")
        if not token:
            return prices


def _price_all(specs: dict[str, dict[str, Any]]) -> None:
    """Sets each type's `prices`: its price in each region."""
    pricing: PricingClient = boto3.client("pricing", region_name=config.PRICING_REGION)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_prices_for_type, pricing, instance_type): instance_type for instance_type in specs}
        for future in as_completed(futures):
            specs[futures[future]]["prices"] = future.result()


def _has_prices(table: dict[str, dict[str, Any]]) -> bool:
    """False for a table written before prices were held per region."""
    return all("prices" in info for info in table.values())


def build_gpu_instance_type_map() -> dict[str, dict[str, Any]]:
    regions = ec2.list_regions()
    offerings = _all_offerings(regions)

    describe_client = ec2.client_for(config.PRICING_REGION)
    specs = _gpu_instance_specs(describe_client, sorted(offerings))

    for instance_type, info in specs.items():
        info["regions"] = sorted(offerings[instance_type])

    _price_all(specs)
    return specs


def ensure_fresh() -> dict[str, dict[str, Any]]:
    age = None if not GPU_TYPES_PATH.is_file() else time.time() - GPU_TYPES_PATH.stat().st_mtime
    if age is not None and age <= GPU_TYPES_MAX_AGE_SECONDS:
        table: dict[str, dict[str, Any]] = json.loads(GPU_TYPES_PATH.read_text(encoding="utf-8"))
        if _has_prices(table):
            return table
    print(f"{GPU_TYPES_PATH.name} missing or stale, refreshing...")
    specs = build_gpu_instance_type_map()
    GPU_TYPES_PATH.write_text(json.dumps(specs, indent=2, sort_keys=True), encoding="utf-8")
    return specs


def _cpu_instance_specs(client: EC2Client, instance_types: list[str]) -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for batch in _batched(instance_types, 100):
        for info in _describe_batch(client, batch):
            name = info["InstanceType"]
            if "x86_64" not in info.get("ProcessorInfo", {}).get("SupportedArchitectures", []):
                raise RuntimeError(f"instance type '{name}' is not x86_64, and every `ami` is")
            specs[name] = {
                "gpu_count": 0,
                "vcpus": info["VCpuInfo"]["DefaultVCpus"],
                "memory_gib": round(info["MemoryInfo"]["SizeInMiB"] / 1024, 1),
            }
    return specs


def ensure_cpu_types(names: list[str]) -> dict[str, dict[str, Any]]:
    """Specs, regions and prices of the named EC2 types that have no GPU,
    looked up for the ones cpu_instance_types.json lacks. A name that is no
    EC2 type, or a type offered in no region, is an error: a profile names
    these types explicitly, so a typo must not turn into an endless wait
    for capacity."""
    age = None if not CPU_TYPES_PATH.is_file() else time.time() - CPU_TYPES_PATH.stat().st_mtime
    fresh = age is not None and age <= GPU_TYPES_MAX_AGE_SECONDS
    cached: dict[str, dict[str, Any]] = json.loads(CPU_TYPES_PATH.read_text(encoding="utf-8")) if fresh else {}
    if not _has_prices(cached):
        cached = {}
    missing = sorted(name for name in names if name not in cached)
    if missing:
        print(f"Looking up instance type(s) {', '.join(missing)}...")
        specs = _cpu_instance_specs(ec2.client_for(config.PRICING_REGION), missing)
        unknown = [name for name in missing if name not in specs]
        if unknown:
            raise RuntimeError(f"not EC2 instance types: {', '.join(unknown)}")
        offerings = _all_offerings(ec2.list_regions(), missing)
        nowhere = [name for name in missing if not offerings.get(name)]
        if nowhere:
            raise RuntimeError(f"instance type(s) offered in no region: {', '.join(nowhere)}")
        for instance_type, info in specs.items():
            info["regions"] = sorted(offerings[instance_type])
        _price_all(specs)
        cached.update(specs)
        CPU_TYPES_PATH.write_text(json.dumps(cached, indent=2, sort_keys=True), encoding="utf-8")
    return {name: cached[name] for name in names}
