"""Pods are the OpenShift counterpart of EC2 instances: one per `ocp-N`
alias, labelled app=run-remote, ending on their own once idle (see
openshift/idle-shutdown.sh) and deleted by the next run's clean-up."""
from __future__ import annotations

import base64
import json
import os
import re
import time
from typing import Any

from commands import oc

from . import config

ALIAS_RE = re.compile(rf"^{config.ALIAS_PREFIX}(\d+)$")
SCHEDULE_TIMEOUT_SECONDS = 15.0
POLL_INTERVAL = 5.0
# A waiting container in one of these states won't start without someone
# fixing the image, Secret or pod spec.
FATAL_WAITING_REASONS = {
    "ImagePullBackOff",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
}


def available() -> bool:
    return oc.run(["whoami"], check=False).returncode == 0


def current_context() -> str:
    return oc.run(["config", "current-context"]).stdout.strip()


def current_namespace() -> str:
    return oc.run(["project", "-q"]).stdout.strip()


def load_pod_types() -> dict[str, dict[str, Any]]:
    types: dict[str, dict[str, Any]] = json.loads(config.POD_TYPES_PATH.read_text(encoding="utf-8"))
    return types


def _all_pods() -> list[dict[str, Any]]:
    pods: list[dict[str, Any]] = oc.get_json(["pods", "-l", f"app={config.APP_LABEL}"])["items"]
    return pods


def delete_finished() -> None:
    """Pods whose idle hook already ended them -- terminated "instances"."""
    oc.run(
        [
            "delete", "pod", "-l", f"app={config.APP_LABEL}",
            "--field-selector=status.phase!=Running,status.phase!=Pending", "--ignore-not-found",
        ]
    )


def running_pods() -> list[dict[str, Any]]:
    return [
        pod
        for pod in _all_pods()
        if pod["status"].get("phase") == "Running" and not pod["metadata"].get("deletionTimestamp")
    ]


def existing_aliases() -> set[str]:
    """The aliases of every run-remote pod there is, in any phase."""
    return {p["metadata"].get("labels", {}).get("run-remote/alias", "") for p in _all_pods()}


def delete(alias: str) -> None:
    _delete(config.pod_name(alias))


def next_alias() -> str:
    indices = [
        int(m.group(1))
        for m in (ALIAS_RE.match(p["metadata"].get("labels", {}).get("run-remote/alias", "")) for p in _all_pods())
        if m
    ]
    return f"{config.ALIAS_PREFIX}{max(indices, default=-1) + 1}"


def _pull_secret_auths() -> dict[str, Any] | None:
    """Only the image registry's entry of $REGISTRY_AUTH_FILE goes into the
    cluster, not every credential the file holds."""
    path = os.environ.get("REGISTRY_AUTH_FILE")
    if not path or not os.path.isfile(path):
        return None
    registry = config.IMAGE_REPO.split("/", 1)[0]
    with open(path, encoding="utf-8") as f:
        entry = json.load(f).get("auths", {}).get(registry)
    return {registry: entry} if entry else None


def ensure_secrets(public_key: str) -> bool:
    """Applies the ssh-key Secret (the EC2 key pair's counterpart) and, if
    there are credentials for the image registry, the pull Secret. Returns
    whether the pull Secret exists."""
    oc.apply(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": config.SSH_KEY_SECRET},
            "stringData": {config.SSH_USER: public_key + "\n"},
        }
    )
    auths = _pull_secret_auths()
    if auths is None:
        return False
    docker_config = base64.b64encode(json.dumps({"auths": auths}).encode()).decode()
    oc.apply(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": config.PULL_SECRET},
            "type": "kubernetes.io/dockerconfigjson",
            "data": {".dockerconfigjson": docker_config},
        }
    )
    return True


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _manifest(
    alias: str, pod_type: str, spec: dict[str, Any], ref: str, image_hash: str, pull_secret: bool
) -> dict[str, Any]:
    requests = {
        "cpu": spec["cpu"],
        "memory": spec["memory"],
        "ephemeral-storage": spec["ephemeral_storage"],
        "nvidia.com/gpu": str(spec["gpu_count"]),
    }
    limits = {key: value for key, value in requests.items() if key != "cpu"}
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "nodeSelector": {"nvidia.com/gpu.product": spec["gpu_product"]},
        # Root, so `oc exec ... sshd -i` can switch to ec2-user.
        "securityContext": {"runAsUser": 0},
        "containers": [
            {
                "name": "main",
                "image": ref,
                "resources": {"requests": requests, "limits": limits},
                # sshd chroots its pre-auth child and writes audit records;
                # CRI-O's default capabilities include neither.
                "securityContext": {"capabilities": {"add": ["SYS_CHROOT", "AUDIT_WRITE"]}},
                "volumeMounts": [
                    # A single file: sshd's StrictModes rejects the
                    # world-writable directory a whole Secret volume mounts as.
                    {
                        "name": "ssh-key",
                        "mountPath": f"/etc/ssh/authorized_keys/{config.SSH_USER}",
                        "subPath": config.SSH_USER,
                        "readOnly": True,
                    },
                    # The container default is 64 MiB; vllm and torch need far more.
                    {"name": "shm", "mountPath": "/dev/shm"},
                ],
            }
        ],
        "volumes": [
            {"name": "ssh-key", "secret": {"secretName": config.SSH_KEY_SECRET}},
            {"name": "shm", "emptyDir": {"medium": "Memory"}},
        ],
    }
    if pull_secret:
        pod_spec["imagePullSecrets"] = [{"name": config.PULL_SECRET}]
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": config.pod_name(alias),
            "labels": {
                "app": config.APP_LABEL,
                "run-remote/alias": alias,
                "run-remote/type": pod_type,
                "run-remote/image": image_hash[:12],
            },
        },
        "spec": pod_spec,
    }


def _get_pod(name: str) -> dict[str, Any]:
    pod: dict[str, Any] = oc.get_json(["pod", name])
    return pod


def _delete(name: str) -> None:
    oc.run(["delete", "pod", name, "--ignore-not-found", "--wait=true"], check=False)


def _scheduled_condition(pod: dict[str, Any]) -> dict[str, Any] | None:
    return next((c for c in pod["status"].get("conditions", []) if c["type"] == "PodScheduled"), None)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def try_launch(
    alias: str, pod_type: str, spec: dict[str, Any], ref: str, image_hash: str, public_key: str
) -> bool:
    """Creates the pod and waits briefly for the scheduler. A pod it can't
    place is deleted again and reported as no capacity (False), the way
    run_instances' capacity errors are. Any other failure raises."""
    pull_secret = ensure_secrets(public_key)
    name = config.pod_name(alias)
    oc.create(_manifest(alias, pod_type, spec, ref, image_hash, pull_secret))
    try:
        deadline = time.monotonic() + SCHEDULE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            condition = _scheduled_condition(_get_pod(name))
            if condition is not None and condition["status"] == "True":
                return True
            if condition is not None and condition.get("reason") == "Unschedulable":
                break
            time.sleep(1)
    except BaseException:
        _delete(name)
        raise
    _delete(name)
    return False


def wait_for_running(alias: str) -> None:
    name = config.pod_name(alias)
    print(f"Waiting for pod {name} to start...")
    try:
        while True:
            pod = _get_pod(name)
            phase = pod["status"].get("phase")
            if phase == "Running":
                break
            if phase in ("Succeeded", "Failed"):
                raise RuntimeError(f"pod {name} ended ({phase}) before it started running")
            for status in pod["status"].get("containerStatuses", []):
                waiting = status.get("state", {}).get("waiting", {})
                if waiting.get("reason") in FATAL_WAITING_REASONS:
                    raise RuntimeError(f"pod {name}: {waiting['reason']}: {waiting.get('message', '')}")
            time.sleep(POLL_INTERVAL)
    except BaseException:
        _delete(name)
        raise
    oc.run(["exec", name, "--", "true"])
