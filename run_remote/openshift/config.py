from __future__ import annotations

import os
import shlex
from pathlib import Path

# The pseudo-region every pod type is offered in; region globs never exclude it.
REGION = "openshift"

POD_TYPES_PATH = Path(__file__).resolve().parent / "pod_types.json"
BUILD_CONTEXT = Path(__file__).resolve().parents[2] / "openshift"
# The registry repository of the pod image, e.g. quay.io/<you>/run-remote.
IMAGE_REPO = os.environ.get("RUN_REMOTE_IMAGE_REPO", "")
IMAGE_TAG_PREFIX = "ubi10-cuda-"

APP_LABEL = "run-remote"
ALIAS_PREFIX = "ocp-"
SSH_KEY_SECRET = "run-remote-ssh-key"
PULL_SECRET = "run-remote-pull"
SSH_USER = "ec2-user"


def pod_name(alias: str) -> str:
    return f"run-remote-{alias}"


def proxy_command(alias: str, context: str, namespace: str) -> str:
    """The ssh ProxyCommand of a pod's alias: sshd in inetd mode inside the
    pod, reached through `oc exec`."""
    return shlex.join(
        ["oc", f"--context={context}", "exec", "-i", "-n", namespace, pod_name(alias), "--", "/usr/sbin/sshd", "-i"]
    )
