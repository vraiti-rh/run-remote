"""The pod image, the OpenShift counterpart of the warm AMI: tagged with a
hash of its build context, so a cluster is "warm" exactly when the image
for the current build context has been pushed."""
from __future__ import annotations

import hashlib
import subprocess

from . import config


def build_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in config.BUILD_CONTEXT.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(config.BUILD_CONTEXT)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def image_ref(image_hash: str) -> str:
    return f"{config.IMAGE_REPO}:{config.IMAGE_TAG_PREFIX}{image_hash[:12]}"


def exists(ref: str) -> bool:
    # skopeo and podman both read $REGISTRY_AUTH_FILE on their own.
    result = subprocess.run(
        ["skopeo", "inspect", "--raw", f"docker://{ref}"], capture_output=True, text=True, check=False
    )
    if result.returncode == 0:
        return True
    if "manifest unknown" in result.stderr:
        return False
    raise RuntimeError(f"could not check for {ref}: {result.stderr.strip()}")


def build_and_push(ref: str) -> None:
    print(f"Building {ref}...")
    subprocess.run(["podman", "build", "-t", ref, str(config.BUILD_CONTEXT)], check=True)
    print(f"Pushing {ref}...")
    subprocess.run(["podman", "push", ref], check=True)
