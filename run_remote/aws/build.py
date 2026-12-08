"""Building an image from its AMI definition, and its warm AMIs (spec §8.6)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import shlex
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from commands import scp as scpw
from commands import ssh as sshw

from . import config

if TYPE_CHECKING:
    from mypy_boto3_ec2.client import EC2Client
    from mypy_boto3_ec2.type_defs import ImageTypeDef

    from .definition import Definition


IDLE_HOOK_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "install-idle-hook.sh"

LAST_USED_TAG = "last-used"
MAX_AGE_TAG = "max-age"

# A build.sh that exits with this code asks for a reboot (§8.6.4).
REBOOT_EXIT_CODE = 100
# What it may write before it does: the arguments of its next run.
NEXT_ARGS_PATH = "/tmp/run-remote-next-args"
# Where the definition directory is copied on the instance.
REMOTE_DEFINITION_DIR = "/tmp/run-remote-ami"


def wait_for_ssh(alias: str, *, attempts: int = 60, interval: float = 5) -> None:
    """A launched or rebooted host takes a while to accept ssh. Its alias
    is already in run-remote's ssh configuration file."""
    print("Polling SSH readiness...")
    for i in range(1, attempts + 1):
        result = subprocess.run(
            [*sshw.base_argv(), "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", alias, "true"],
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return
        print(f"Attempt {i}/{attempts} — SSH not ready, retrying in {interval:.0f}s...")
        time.sleep(interval)
    raise RuntimeError(f"SSH did not become ready after {attempts * interval:.0f}s")


def _read_next_args(alias: str) -> list[str]:
    """The arguments a build.sh named for its next run, split as the shell
    would split them. None written means none."""
    text = sshw.read_remote_file(alias, NEXT_ARGS_PATH, default="") or ""
    return shlex.split(text)


def _reboot(alias: str) -> None:
    # The connection drops as the host goes down.
    sshw.run(alias, "sudo systemctl reboot", check=False, capture=True)
    time.sleep(15)
    wait_for_ssh(alias)


def _copy_definition(alias: str, path: Path) -> None:
    """Copies the definition directory to the instance. Symbolic links are
    followed, so a definition may link to files it shares with its project."""
    remote = f"rm -rf {REMOTE_DEFINITION_DIR} && mkdir -p {REMOTE_DEFINITION_DIR} && tar -xf - -C {REMOTE_DEFINITION_DIR}"
    with subprocess.Popen(["tar", "-chf", "-", "-C", str(path), "."], stdout=subprocess.PIPE) as tar:
        result = subprocess.run([*sshw.base_argv(), alias, remote], stdin=tar.stdout, check=False)
    if tar.returncode != 0 or result.returncode != 0:
        raise RuntimeError(f"copying the AMI definition {path} to {alias} failed")


def run_build(alias: str, definition: Definition) -> None:
    """Runs the definition's build.sh on an instance launched from its
    stock image, with the whole definition directory beside it, rebooting
    whenever it asks to (§8.6.4)."""
    print(f"Copying the AMI definition {definition.path} to the instance...")
    _copy_definition(alias, definition.path)

    args: list[str] = []
    reboots = 0
    while True:
        # A file left by an earlier run is never read.
        sshw.run(alias, f"rm -f {NEXT_ARGS_PATH}", check=True, capture=True)
        argv = " ".join(shlex.quote(a) for a in args)
        print(f"Running build.sh {argv}".rstrip() + "...")
        result = sshw.run(
            alias,
            f"cd {REMOTE_DEFINITION_DIR} && bash ./build.sh {argv}",
            check=False,
            capture=False,
        )
        if result.returncode == 0:
            return
        if result.returncode != REBOOT_EXIT_CODE:
            raise RuntimeError(f"build.sh failed on {alias} (exit {result.returncode})")
        reboots += 1
        if reboots > definition.max_reboots:
            raise RuntimeError(
                f"build.sh asked for reboot {reboots}, beyond maxReboots ({definition.max_reboots})"
            )
        # Read before rebooting: the reboot may clear /tmp.
        args = _read_next_args(alias)
        print(f"build.sh asked for a reboot ({reboots}/{definition.max_reboots})...")
        _reboot(alias)


def install_idle_hook(alias: str) -> None:
    """Installed by run-remote on every instance it builds, after build.sh
    (§8.6.5): without it the instance would never shut itself down."""
    print("Installing the idle SSH auto-stop hook...")
    remote_script = f"/tmp/{IDLE_HOOK_SCRIPT_PATH.name}"
    scpw.copy_to(alias, str(IDLE_HOOK_SCRIPT_PATH), remote_script)
    result = sshw.run(alias, f"sudo bash {remote_script}", check=False, capture=False)
    if result.returncode != 0:
        raise RuntimeError(f"installing the idle hook failed on {alias} (exit {result.returncode})")


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def register_ami(client: EC2Client, region: str, instance_id: str, definition: Definition) -> str:
    """Fires create_image and returns immediately -- AWS snapshots the
    volume and finishes registering the AMI on its own, in the background,
    without needing the source instance kept idle or blocked on it. The
    image is "pending" until some later run notices it turned "available"."""
    name = f"run-remote-{definition.label}-{definition.build_id[:12]}-{region}-{int(time.time())}"
    print(f"[{region}] creating AMI '{name}' from {instance_id} (finishes in the background)...")
    image_id = client.create_image(
        InstanceId=instance_id,
        Name=name,
        Description=f"run-remote image from {definition.label}, built {_today()}",
        # The instance goes straight on to run the job that triggered the
        # build; the default reboot for a clean snapshot would kill it.
        NoReboot=True,
        TagSpecifications=[
            {
                "ResourceType": "image",
                "Tags": [
                    {"Key": "Name", "Value": f"run-remote-{definition.label}"},
                    {"Key": "Project", "Value": config.PROJECT_TAG},
                    {"Key": config.BUILD_ID_TAG, "Value": definition.build_id},
                    {"Key": LAST_USED_TAG, "Value": _today()},
                    {"Key": MAX_AGE_TAG, "Value": str(config.WARM_MAX_AGE_DAYS)},
                ],
            }
        ],
    )["ImageId"]
    return image_id


def touch_last_used(client: EC2Client, image_id: str) -> None:
    client.create_tags(Resources=[image_id], Tags=[{"Key": LAST_USED_TAG, "Value": _today()}])


def _tag_value(image: ImageTypeDef, key: str) -> "str | None":
    return next((t["Value"] for t in image.get("Tags", []) if t["Key"] == key), None)


def is_stale(image: ImageTypeDef) -> bool:
    """Stale by age alone: a warm AMI of another build-id is simply never
    matched, and goes when it passes its own age limit."""
    last_used = _tag_value(image, LAST_USED_TAG)
    if last_used is None:
        return True
    try:
        max_age = int(_tag_value(image, MAX_AGE_TAG) or config.WARM_MAX_AGE_DAYS)
    except ValueError:
        max_age = config.WARM_MAX_AGE_DAYS
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=max_age)
    return datetime.fromisoformat(last_used).date() < cutoff


def _deregister(client: EC2Client, region: str, image: ImageTypeDef, reason: str) -> None:
    image_id = image["ImageId"]
    print(f"[{region}] deregistering {reason} AMI {image_id}...")
    client.deregister_image(ImageId=image_id)
    for mapping in image.get("BlockDeviceMappings", []):
        snapshot_id = mapping.get("Ebs", {}).get("SnapshotId")
        if snapshot_id:
            client.delete_snapshot(SnapshotId=snapshot_id)


def _warm_images(client: EC2Client, build_id: "str | None" = None) -> list[ImageTypeDef]:
    """The account's warm AMIs, of any definition, or of one build-id."""
    if build_id is None:
        filters = [{"Name": "tag-key", "Values": [config.BUILD_ID_TAG]}]
    else:
        filters = [{"Name": f"tag:{config.BUILD_ID_TAG}", "Values": [build_id]}]
    return client.describe_images(Owners=["self"], Filters=filters)["Images"]  # type: ignore[arg-type]


def collect_amis(client: EC2Client, region: str) -> None:
    """Garbage collection: deregisters the stale and the failed warm AMIs,
    whichever definition they were built from, and deletes their snapshots.
    A "pending" image (create_image still snapshotting) is neither warm nor
    stale yet."""
    for image in _warm_images(client):
        if image["State"] == "pending":
            continue
        if image["State"] == "failed":
            _deregister(client, region, image, "failed")
        elif is_stale(image):
            _deregister(client, region, image, "stale")


def current_warm(client: EC2Client, build_id: str) -> "ImageTypeDef | None":
    """The region's newest available warm AMI with this build-id."""
    warm = [image for image in _warm_images(client, build_id) if image["State"] == "available" and not is_stale(image)]
    return max(warm, key=lambda i: i["CreationDate"]) if warm else None
