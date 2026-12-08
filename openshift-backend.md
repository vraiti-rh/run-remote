# OpenShift backend

Add OpenShift as a second place `run-remote` can get a GPU host, next to AWS EC2. The model is deliberately the same as EC2's:

| EC2 | OpenShift |
|---|---|
| warm AMI of `rhel-10-cuda`, built from `ami/rhel-10-cuda/build.sh` | `run-remote-ubi10-cuda` image, built from `openshift/Containerfile` |
| AMI `run-remote-build-id` tag = the definition's build-id | image tag = sha256 of the `openshift/` build context |
| warm region (current AMI exists) | warm cluster (current image tag exists) |
| instance | pod |
| instance type, e.g. `g7e.2xlarge` | pod type, e.g. `ocp.h100x1` |
| region | none: a pod matches any region |
| `run_instances` capacity error | pod unschedulable for lack of GPUs, CPU or memory |
| `automanaged-N` alias in `~/.local/run-remote/ssh_config` | `ocp-N` alias in `~/.local/run-remote/ssh_config` |
| PAM idle hook halts the host, `InstanceInitiatedShutdownBehavior=terminate` | idle hook exits the container, pod ends `Succeeded`, is deleted |
| gp3 root volume (200 GB for `rhel-10-cuda`), lost on terminate | ephemeral container storage, lost when the pod ends |

Once a pod exists and its alias is written, nothing downstream changes: base packages, toolset sync, repo sync, remote artifacts, `worker.py`, log tailing with reconnect, and log pull all run over ssh exactly as they do against EC2.

## Profile

There is no new profile key. OpenShift pods are selected through the existing `instanceFilters` keys:

| Key | OpenShift meaning |
|---|---|
| `instanceTypes` | Pod types (see [Pod types](#pod-types)) are valid entries next to EC2 types. If omitted, every GPU type, pod types included. |
| `regions` | Ignored for pods: a pod type matches any `regions` value. |
| `maxHourlyCost` | Pod types cost 0, so they always pass. |

Example: prefer one H100 on OpenShift, then fall back to EC2 from the second minute.

```yaml
instanceFilters:
- instanceTypes: [ocp.h100x1]
- regions: [us-*, eu-*, ca-*]
  instanceTypes: [g7e.2xlarge]
  maxHourlyCost: 5
```

## Pod types

A static catalog, `run_remote/openshift/pod_types.json`, plays the role of `gpu_instance_types.json`. Each entry gives a pod's resource requests and is merged into the poller's GPU type table with `regions: ["openshift"]` and `cost_per_hour_usd: 0`.

| Type | `nvidia.com/gpu` | GPU product (nodeSelector) | CPU | Memory | Ephemeral storage |
|---|---|---|---|---|---|
| `ocp.h100x1` | 1 | NVIDIA-H100-80GB-HBM3 | 28 | 224Gi | 90Gi |
| `ocp.h100x2` | 2 | NVIDIA-H100-80GB-HBM3 | 56 | 448Gi | 180Gi |
| `ocp.h100x4` | 4 | NVIDIA-H100-80GB-HBM3 | 112 | 896Gi | 360Gi |

The sizes are a quarter of a GPU node per GPU (128 CPUs, about 1 TB of RAM and about 400 GiB of ephemeral storage per 4× H100 node), so four `ocp.h100x1` pods fit on one node.

## Image

`openshift/Containerfile`, based on `ubi10/ubi`, with the idle hook in `openshift/idle-shutdown.sh`. It plays the role of both runs of `ami/rhel-10-cuda/build.sh`:

- EPEL and the NVIDIA RHEL 10 CUDA repo, as on the AMI. The CUDA toolkit is installed as its parts (`cuda-compiler-13-0`, `cuda-libraries-devel-13-0`, ..., matching the cluster driver's CUDA 13.0) minus `cuda-visual-tools`, whose nsight GUIs need X libraries UBI doesn't ship. The driver comes from the cluster's GPU Operator.
- `openssh-server`, `rsync`, `sudo`, `procps-ng`, plus everything `remote_setup.ensure_base_packages` checks for (uv, python3-pip, python3-devel, git, mesa-libGL, sqlite-devel, zstd, oras), so those checks are no-ops.
- An `ec2-user` user with passwordless sudo, the same user as the AMI, so `home: $HOME/run-remote`, `worker.py`'s `sudo dnf` and scripts that assume ec2-user work unchanged.
- `/opt/dlami/nvme` as a world-writable directory on ephemeral storage, so `a job's `ensure-dlami-link.sh`` works unchanged.
- Host keys generated at build time.
- The idle hook as the entrypoint (see [Lifetime](#lifetime)).

Tag: `quay.io/<you>/run-remote:ubi10-cuda-<sha256 of openshift/>[:12]`. If the tag doesn't exist, the cluster is cold: `run-remote` builds it locally with `podman build` and pushes it (podman and skopeo read `$REGISTRY_AUTH_FILE`), like a cold region builds a new AMI. Editing anything in `openshift/` makes the cluster cold, like editing the AMI script does. There is no image GC.

## Reaching the pod over ssh

The pod runs no sshd daemon and needs no Service or Route. The alias tunnels ssh through `oc exec`, with sshd in inetd mode on the other end:

```
Host ocp-0
    User ec2-user
    IdentityFile ~/.local/run-remote/id_ed25519
    ProxyCommand oc --context=<current context> exec -i -n <namespace> run-remote-ocp-0 -- /usr/sbin/sshd -i
    ControlMaster auto
    ControlPath ~/.local/run-remote/cm-%C
    ControlPersist 10m
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
```

`ControlMaster` keeps run-remote's many short ssh calls from each paying for a new `oc exec`. The pod runs as root so `sshd -i` can switch to `ec2-user`, which needs the `anyuid` SCC. The public key of `~/.local/run-remote/id_ed25519` is put in a `run-remote-ssh-key` Secret (like the EC2 key pair) and mounted at `/etc/ssh/authorized_keys/ec2-user`. If `$REGISTRY_AUTH_FILE` has a `quay.io` entry, that entry alone goes into a `run-remote-pull` pull Secret. Both are applied on every launch.

The namespace and context are the current `oc` project and context, captured when the alias is written.

## Finding a host

`aws/poller.request_instance` keeps its flow and gains OpenShift candidates alongside EC2 ones. OpenShift code is in `run_remote/openshift/`, with a thin `oc` wrapper in `commands/oc.py`.

- The poller adds a pseudo-region `openshift` to its region list. `_filter_regions` always includes it, so region globs never exclude a pod type.
- If `oc whoami` fails (not logged in), OpenShift candidates are dropped with a warning, and the run continues with EC2 only.

1. **Reuse:** among running EC2 instances and `Running` pods labelled `app=run-remote` with the current image tag, reuse the first that matches *any* tier, and rewrite its alias. Before this check, pods that are `Succeeded` or `Failed` (idle-shut-down "instances") are deleted.
2. **Warm scan:** the cluster is warm if the current image tag exists in the registry. Unlike the EC2 scan, nothing is garbage-collected.
3. **Launch loop:** unchanged. Warm candidates that match any tier come first, then the rest of the active tiers, and permissiveness adds one tier per minute. Trying a pod-type candidate means:
   - creating pod `run-remote-ocp-N` for the next free `ocp-N`:
     - `restartPolicy: Never`
     - labels `app=run-remote` and `run-remote/alias=ocp-N`
     - the pod type's requests and limits (no CPU limit, to avoid throttling), and its nodeSelector
     - the ssh-key Secret, and a memory-backed `/dev/shm` (the container default of 64 MiB is too small for vllm)
   - waiting up to 15 seconds for it to be scheduled. If the scheduler reports `Insufficient` resources, the pod is deleted and the candidate is treated as a capacity error, so the loop moves on. Any other failure (image pull, SCC, quota) aborts the run, like a non-capacity AWS error.
4. **Cold cluster:** if the winning pod type's image tag was missing, the image is built and pushed before the pod is created.
5. **Alias:** once the pod is `Running`, the alias is written to `~/.local/run-remote/ssh_config`.

## Lifetime

The entrypoint applies the same idle rule as the AMI's PAM hook: every minute it checks for `sshd` processes, and once none have existed for 15 minutes it exits 0. A `ControlPersist` master counts as a session, so a pod lives up to 10 minutes longer after the last run than an instance would. The pod ends `Succeeded` and is deleted by the next run's reuse step. While `run-remote` is attached, its ssh session keeps the pod alive. To keep a pod for inspection, hold an ssh session open.

Everything on the pod is ephemeral: venvs, synced repos, Hugging Face downloads, `/tmp/logs`. As on EC2, only `remote-artifact` entries survive.

## Recipes

A profile opts in by listing a pod type in `instanceTypes`. Because includes put the included profile's list items first, a profile that includes a base profile gets the base's EC2 tier ahead of its own. So to prefer OpenShift for every recipe that includes a base, add the pod type to the tier in that base.

`openshift/smoke` is a minimal profile that checks the GPU, CUDA toolkit, storage and sudo on an `ocp.h100x1` pod.

## Out of scope

Persistent volumes, exposing ports outside the cluster (use `oc port-forward`), in-cluster image builds, and multiple clusters.

## Code

- `openshift/`: the image build context.
- `run_remote/openshift/config.py`: names, labels, and writing `~/.local/run-remote/ssh_config`.
- `run_remote/openshift/image.py`: the build-context hash, existence check (skopeo), build and push (podman).
- `run_remote/openshift/pods.py`: Secrets, pod manifest, launch, wait, reuse queries, clean-up.
- `run_remote/openshift/pod_types.json`: the pod type catalog.
- `run_remote/aws/poller.py`: pod types as candidates. A profile whose filters name only pod types makes no AWS calls.
- `commands/oc.py` (in the sibling `commands` repo): the `oc` wrapper.
