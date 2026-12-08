# run-remote

`run-remote` runs a job described by a YAML recipe ("profile") on a remote host that it provisions itself: an AWS EC2 instance or an OpenShift pod. It syncs your local repos to the host, builds the job's venv there, runs the command, streams the output back, and exits with the job's exit code.

The design is specified in `spec/spec.md`, which is developed with sbr. This file is the working guide; where the two differ, the spec is right.

```
run-remote [-q] [--args <YAML string>] <profile>    start a job
run-remote --list                                   list the jobs that hosts hold
run-remote --attach <id>                            attach to one of them
```

- `<profile>` is a path under `recipes/recipes/` without `.yaml`, e.g. `myproject/pytest`. There is no `--help`.
- `-q` hides the resolved profile dump, secret names, sync progress and reconnect messages.
- `--args` gives a template's arguments as a YAML map, e.g. `--args '{threads: 8}'` (see [Templates](#templates)). Nothing else on the command line reaches the job's command.

**Run it from the local project directory** (e.g. `~/work/<project>`), not from this repo. Sync paths in a profile are resolved against the current directory (or `localHome` if the profile sets it), and logs land in `./run-remote/tmp/logs/` under the current directory.

**It costs money and has side effects.** A run can launch an on-demand instance. It also auto-commits your local repos (see [Sync](#sync)), and it begins by collecting garbage in AWS: it deletes security groups and deregisters stale AMIs (see [Garbage collection](#garbage-collection)). Get the user's approval before running a profile that would launch a new instance. Never retry a failing run in a loop.

## Local files

Everything run-remote keeps on the local machine is in `~/.local/run-remote/`. It never writes to `~/.ssh`.

| File | What it is |
|---|---|
| `id_ed25519` | run-remote's ssh key. **You put it there** (mode 600); run-remote never generates it, and a command that needs it fails with a message when it is missing. It is expected to be the same on every run-remote client. |
| `ssh_config` | The aliases of the hosts, instances and pods alike. run-remote passes it to ssh with `-F`. |
| `known_hosts` | The host keys it has seen. |
| `cm-*` | ssh control sockets of pods. |

To log in to a host by hand: `ssh -F ~/.local/run-remote/ssh_config <alias>`.

## What a run does

1. Loads `recipes/recipes/<profile>.yaml`, resolves `include`s, applies the arguments, and validates it. A bad profile fails here, before anything touches the network.
2. Merges `env` with secrets from `recipes/secrets/<profile>.txt`.
3. Collects garbage, then picks a host through `instanceFilters`: a free running one that matches, or else a newly launched one. The host holds this job's record from this moment.
4. Installs base packages on the host if missing: uv, python3-pip, python3-devel, git, mesa-libGL, sqlite-devel, zstd, rsync, oras.
5. Rsyncs this repo's working tree (minus gitignored files) to `/tmp/run-remote-toolset` on the host, along with the sibling `commands` package.
6. Pulls `remote-artifact` entries on the host, then syncs the other `sync` entries into the remote project root (`home`, default `$HOME/run-remote`).
7. On the host, `worker.py`:
   1. applies `envvars`;
   2. `dnf install`s `system.packages`;
   3. builds or reuses the venvs;
   4. daemonizes and runs `initializer`, then the command(s), from the remote project root, logging to `/tmp/logs/rrr-<timestamp>.log`.
8. Locally, `run-remote` follows that log over ssh, reconnecting every 5s if the connection drops.
9. Afterwards, it pushes changed `remote-artifact` entries, copies the host's `/tmp/logs` into `./run-remote/tmp/logs/`, and removes the job record, whether or not the job succeeded.

## Jobs, `--list` and `--attach`

A host holds a **job record** (`/tmp/run-remote-job/`) from the moment a run selects it until a local side has finished step 9. While it holds one it is **busy**, and no other run reuses it.

- Ctrl-C detaches: the job keeps running, and run-remote prints the command to attach again.
- `run-remote --list` prints one id, `<alias>:<profile>`, for each job that a host in `ssh_config` holds. It makes no AWS or `oc` call, so it does not see hosts launched from another machine.
- `run-remote --attach <id>` prints the job's whole log from the start, follows it if it is still running, then does step 9 and exits with the job's exit code. It works for a job that ended while nobody was attached, too. It is refused while another local side is attached.
- `run-remote <profile>` always starts a new job. It never attaches.

**An unattended job has a short life.** The idle hook counts ssh connections only, so a host shuts down 15 to 30 minutes after its last ssh session closes, whether or not its job is still running. Attach within that time, or the job and its results are lost.

## Managing recipes

Recipes are YAML files under `recipes/recipes/`. Names can be nested with `/`. Only the examples (`isabelle/`, `openshift/`) are tracked by Git; the rest of `recipes/recipes/` is gitignored and stays local. The `recipes` CLI:

- `recipes ls`: list profile names
- `recipes get <name>`: print the profile with `include`s resolved and its parameters still in it. Use this to check what a recipe will actually do.
- `recipes mv <old> <new>`: rename a profile and move its secrets file with it
- `recipes rm <name>`: delete a profile
- `recipes mod <name>`: opens `$EDITOR` and is interactive, so don't use it. Write the YAML file directly instead.

To validate a profile without running it (run from this repo's root):

```
~/.local/venv/bin/python3 -c "import sys; sys.path.insert(0,'run_remote'); import recipes, models; models.Profile.model_validate(recipes.load_profile(sys.argv[1])); print('ok')" <name>
```

A profile with only shared settings (e.g. `myproject/base`) fails this check because it has no `command`. That's expected: such profiles exist only to be included.

### Profile keys

| Key | Meaning |
|---|---|
| `include` | A profile to inherit from, or a list of them. An entry is a name, or `{recipe: <name>, with: {<parameter>: <value>}}` (see below). |
| `parameters` | The profile's parameters, which make it a template (see [Templates](#templates)). |
| `command` | argv list run in the top-level `venv`. |
| `commands` | List of `{command: [...], venv: <name>}` entries, run **in parallel** on the same host (e.g. server + client over loopback). Each runs in the `venvs` entry it names, or in the top-level `venv` if it names none. The job ends when the **first** one exits: the others get SIGTERM, then SIGKILL after 30s, and the job's exit code is the first exit code. Output lines are prefixed `[index:venv]`. A profile needs exactly one of `command` / `commands`. |
| `venv` | `{python, packages, requirements, finiCommands}`. `packages` entries are split shell-style, so flags work: `-e myproject --no-build-isolation`. Relative paths resolve against the remote project root. Installs happen in order, then `requirements` files, then `finiCommands` (bash, inside the activated venv). Lives at `~/.venvs/<profile>` on the host. |
| `venvs` | Named extra venvs (`~/.venvs/<profile>--<name>`), same shape as `venv`. Use one when a client's dependencies conflict with the server's. |
| `initializer` | One bash snippet run before the command(s), in the first command's venv. A failing initializer fails the job. |
| `envvars` | `KEY=VALUE` strings set before anything on the host runs: system packages, venv build, initializer and command. |
| `env` | Map of env vars for the initializer and command(s) only. |
| `system.packages` | dnf packages installed before the venv build. |
| `sync` | What to send to the host (see [Sync](#sync)). |
| `dependencies` | `{<sync-dir>: {<upstream-dir>: <bash hook>}}`. Runs the hook locally to rebuild `<sync-dir>` whenever `<upstream-dir>`'s HEAD has moved since the last rebuild. |
| `instanceFilters` | **Required.** Where to find or launch the job's host (see [Hosts on AWS](#hosts-on-aws)). A job runs only on a host run-remote provisioned; there is no `host` key. |
| `ports` | TCP ports of the job's instance to open to any address, beside 22. |
| `ami` | The AMI definition of the image a launched EC2 instance starts from: a bare name such as `rhel-10-cuda` ships with run-remote, a path is relative to the current directory (see [Images](#images)). **Required** when the filters can select an EC2 type; there is no default. |
| `rootVolumeSize` | GB of root volume for the job's instance. At least the image's own size, which is the default. |
| `home` | Remote project root (default `$HOME/run-remote`). Every command's working directory. |
| `localHome` | Local project directory, if not the current directory. |

**Venv caching:** a venv is keyed by everything that could affect it: its spec, the contents of its `requirements` files, the project root, the profile's `envvars` and `system.packages`, and, for a local directory installed without `-e`, what was last synced into it. Changing any of these rebuilds it. `finiCommands` therefore only run when the venv is built; per-run setup belongs in `initializer`. A local edit to an editable install (`-e myproject`) needs no rebuild. Venvs no profile links to anymore are garbage-collected.

**Includes:** the including profile's own values always win. Maps merge recursively. Lists are concatenated, the included profile's items *first* (so a base's venv packages install before yours), **except `command`, `commands` and `instanceFilters`, which the including profile replaces**. Among several includes, the last-listed one wins for any key the profile itself doesn't set. Includes can be nested, and circular includes are an error. Secrets are *not* inherited through includes.

**Secrets:** `recipes/secrets/<profile>.txt` holds `KEY=VALUE` lines (e.g. `HF_TOKEN=...`). This directory is gitignored and never shipped with the toolset. Secrets are merged into `env`, and only their names are printed. Never put secrets in a recipe YAML.

### Templates

A profile is a template simply if it declares parameters:

```yaml
parameters:
  threads: {type: integer, minimum: 1, default: 8}
  theories: {type: array, items: {type: string}}
env:
  THREADS: "~{threads}"        # inside a string: strings, numbers, booleans
command: !param theories       # a whole value of any type
```

- A declaration is a schema in the vocabulary of JSON Schema. The checked keywords are the common ones (`type`, `enum`, `const`, the numeric and length bounds, `pattern`, `items`, `properties`, `required`, `additionalProperties`, `anyOf`/`oneOf`/`allOf`/`not`, `default`); a schema that uses any other keyword is refused.
- A parameter without a `default` must be given in `--args`. A template whose parameters all have defaults runs without `--args`.
- `~{name}` needs a well-formed name; `~{a,b}` and `~{2}` are left alone. `~~{` writes a literal `~{`. In a profile that is not a template, nothing is a use.
- Parameters can be used in any value of any key, never in a key.
- An including profile inherits its includes' parameters, and may fix one with `with`, which removes it from its own parameters. Two includes that declare the same parameter differently are an error unless the including profile redeclares it.
- Errors: a value that fails its schema, an argument for a parameter that is not declared, a missing argument with no default, `--args` to a profile that is not a template, and a use of an undeclared name.

### Sync

Each `sync` key names a directory under the remote project root. Its value is a list of flags:

- `rsync`: sync the local directory `<key>` (relative to the project directory, or absolute) to the host. A directory that is a Git repository, **or is inside one**, is a Git directory: only the files **committed at HEAD** under it are shipped, and remote files not among them are deleted. Any other directory is shipped as it is. A directory is skipped if what was last synced is unchanged.
- `site-package-overlay:<local path>`: used with `rsync`. Ships `<local path>` instead of `<key>`, still into remote `<key>`. For example, `vllm: [rsync, site-package-overlay:vllm/vllm]` ships only the committed files of the local vllm Python package.
- `remote-artifact:<oci ref>`: the directory never exists locally. On the host, it is deleted and pulled from the OCI ref with `oras` before the job, or left empty if the ref doesn't exist yet. After the job it is pushed back, but only if its content changed and `$REGISTRY_AUTH_FILE` is set locally. The last push wins. This is how state persists across short-lived instances, e.g. `nv-cache-artifact: [remote-artifact:quay.io/<you>/run-remote:ec2-nv-compute-cache]`. It can't be combined with the other flags.

**Order:** the `dependencies` hooks run first, then the auto-commit, then the sync, so what a hook writes into a Git directory is committed and sent in the same run.

**Auto-commit:** before syncing, the repository of every Git directory in `sync` that has uncommitted changes, untracked files included, is committed onto `AUTOCOMMIT/<branch>`. **The local repo is then left checked out on that branch.** This also applies to a repository that merely contains a synced directory. Afterwards, tell the user which repos switched branches.

**Pushing to a git remote is not run-remote's job.** A profile that still uses the removed `git-push` flag fails validation. To back up a repo's work-in-progress to its git remote, use `~/projects/autocommit`.

Every path in `sync` except `remote-artifact` entries must exist locally, or the run fails before contacting any host.

## Hosts on AWS

The code is in `run_remote/aws/`.

### Filters

`instanceFilters` is a list of **tiers**, most preferred first. Each tier is one filter, or a list of filters that are OR'd together. A filter has:

- `regions`: glob patterns, e.g. `[us-*, eu-*, ca-*]`. If omitted, every region.
- `instanceTypes`: exact EC2 types, e.g. `[g7e.2xlarge]`, or OpenShift pod types, e.g. `[ocp.h100x1]`. If omitted, every GPU type, pod types included. An EC2 type without a GPU, e.g. `[m7i.large]`, is used only when it is named here.
- `maxHourlyCost`: USD/hour, checked against the on-demand Linux price **in the candidate's own region**. A candidate with no known price there is excluded.

```yaml
instanceFilters:
- regions: [us-*, eu-*, ca-*]   # tier 0: preferred
  instanceTypes: [g7e.2xlarge]
  maxHourlyCost: 5
- - instanceTypes: [g6e.2xlarge]  # tier 1: either of these, tried from the second minute
  - instanceTypes: [g7e.4xlarge]
```

GPU types, with their regions and per-region prices, come from `run_remote/aws/gpu_instance_types.json`, rebuilt from the EC2 and Pricing APIs once it is more than 4 hours old. Types without a GPU are looked up when a profile first names them and kept in `cpu_instance_types.json`. A name that is not an EC2 type, an ARM type, or a type offered in no region fails the run before the launch loop.

### Images

Every image is built from an **AMI definition**: a directory holding

- `build.sh`, run over ssh on an instance launched from the stock image, as the image's ssh user (who has sudo), in a copy of the definition directory. Symbolic links in the directory are followed when it is copied, so a definition can link to files of its project. Exit 0 means done, **exit 100 asks for a reboot**, anything else fails the build. Before exiting 100 it may write the arguments of its next run to `/tmp/run-remote-next-args`; the first run has none;
- `build-id.sh`, run locally at the start of every run in the definition directory. It prints one line, the **build-id**, typically a sha256 of `build.sh` and everything it depends on. The build-id is printed with the resolved profile;
- `config.yaml`: `from: {owner, name, user}` (the publisher's account, a name pattern whose newest match is used, the ssh user), `rootVolumeSize` (GB the image is built on) and `maxReboots` (default 0).

run-remote installs the idle hook itself after `build.sh`, so a definition does not.

`ami/rhel-10-cuda` is the one definition that ships: the newest RHEL 10 image from Red Hat, with the NVIDIA driver and CUDA, on 200 GB. It reboots once. Pod types are candidates only with it. Which devices an image needs is the recipe's concern: list instance types that have them.

The build-id alone identifies a definition's images: warm AMIs and instances are tagged `run-remote-build-id=<build-id>`, and a run uses only those with its own build-id. Editing anything the build-id covers makes the old warm AMI unused; it is deleted when it passes its age limit.

### Garbage collection

Every command that starts a job begins with it, before reuse. In each candidate region of the profile's filters it:

- deletes the security groups of instances that no longer exist;
- **deregisters stale and failed warm AMIs and deletes their snapshots**. A warm AMI is stale when it was last used more than its `max-age` tag's days ago (7). This applies to warm AMIs of every definition, not only the run's own;
- removes the aliases of instances that no longer exist from `ssh_config`.

On OpenShift it deletes the pods that have ended and their aliases. `--list` and `--attach` collect nothing.

### Finding an instance

1. **Reuse:** a running instance tagged `Project=aws_manage_managed`, with an `automanaged-N` alias and the build-id of the profile's image, a root volume at least as large as the profile asks for, that matches *any* tier and is **not busy**, is reused. Its security group's rules are replaced by those for the profile's `ports`.
2. **Launch loop:**
   - Every 5 seconds, it tries `run_instances` on each candidate (region, instance type), sorted by region name and then type name. Candidates in a warm region that match *any* tier come first, then the rest of the active tiers.
   - A capacity error **or a quota error** moves on to the next candidate, which is tried again in later rounds.
   - "Permissiveness" starts at tier 0 only and adds one tier per minute of polling.
   - The loop never gives up; interrupt it to stop. Any other AWS error aborts the run.

### Launching

A new instance gets:
- the next free alias `automanaged-N`, and the tags `Name=run-remote-automanaged-<YYYYMMDD>-<alias>`, `Project=aws_manage_managed`, `ssh-alias` and `run-remote-build-id`;
- a gp3 root volume of the profile's `rootVolumeSize`, or the image's own size;
- the key pair `run-remote-<fingerprint of the key>`, imported from run-remote's key if the region lacks it;
- **a security group of its own**, open to the default-VPC CIDR, to port 22 from anywhere, and to the profile's `ports` from anywhere. Garbage collection deletes it once the instance is gone.

**Cold region:** with no warm AMI of the build-id, the instance is launched from the definition's stock image on the definition's own root volume size, built with its `build.sh`, given the idle hook, and snapshotted into a new warm AMI in the background while the job continues on the same instance.

**An instance whose setup fails is terminated**, and the run ends with the error.

### Lifetime

The idle hook is a PAM session hook plus a boot service. A timer starts at boot and whenever an ssh session closes; every 15 minutes it checks for ssh connections and halts the host when there are none. Instances are launched with `InstanceInitiatedShutdownBehavior=terminate`, so **an idle instance is terminated, not stopped**, and everything on it is lost. Only `remote-artifact` entries and warm AMIs persist. To keep an instance around for inspection, hold an ssh session open.

## OpenShift pods

Pod types (`ocp.h100x1`, `ocp.h100x2`, `ocp.h100x4`, defined in `run_remote/openshift/pod_types.json`) are instance types that run as pods on the OpenShift cluster `oc` is logged in to, in its current project. The poller treats them like EC2 types, in the same tiers. The design is in `openshift-backend.md`; the code is in `run_remote/openshift/`.

- **Image repository:** `$RUN_REMOTE_IMAGE_REPO` names the registry repository of the pod image, e.g. `quay.io/<you>/run-remote`. Without it pod types are skipped, and a profile whose filters name only pod types fails.
- **Filters:** a pod type matches any `regions` value and costs 0. If `oc whoami` fails, pod types are skipped with a warning. A profile whose filters name only pod types makes no AWS calls.
- **Reuse:** a `Running` pod labelled `app=run-remote` with the current image and a matching type, that is not busy, is reused.
- **Image:** `<repository>:ubi10-cuda-<hash of openshift/>` plays the role of the warm AMI. If it doesn't exist, it is built with podman and pushed before the first pod launch. Editing anything in `openshift/` rebuilds it.
- **Capacity:** a pod the scheduler can't place within 15s is deleted and counts as no capacity.
- **Access:** the alias `ocp-N` is written to `ssh_config`. ssh tunnels through `oc exec ... sshd -i`, with a `ControlMaster`. The user is `ec2-user`. `ports` does not apply to pods.
- **Lifetime:** the container's entrypoint exits once no `sshd` process has existed for 15 minutes.
- **Shared cluster:** other teams use these GPUs. Don't leave sessions open on a pod longer than needed.

## Tests

`tests/` confirms that the tool behaves as `spec/spec.md` says. The tests are outside the spec, need no AWS access and cost nothing. Run them from the repository root after any change:

```
~/.local/venv/bin/python -m unittest discover -s tests -v
```

| File | What it covers | How |
|---|---|---|
| `test_cli.py` | The command line (§3.1). | Calls the argument parser. |
| `test_templates.py` | Profiles, includes and templates (§4.2, §4.3, §4.5), with every error case. | Loads scratch profiles from a temporary directory. |
| `test_poller.py` | Host selection (§8): garbage collection first, reuse by build-id and root volume, busy hosts, the launch loop, the build of a cold region, failed setup, the price cap. |
| `test_definition.py` | AMI definitions (§8.4) and the build's reboot convention (§8.6.4): bare names and paths, the build-id, `maxReboots`. | Scratch definitions in a temporary directory; ssh is mocked for the build. | AWS is mocked; each test checks the calls made, in order. |
| `test_job_flow.py` | A whole job (§5, §6.3, §7.5 to §7.7): exit code, sync of plain and Git directories, the job record, Ctrl-C, `--list`, `--attach`. | A stand-in `ssh` runs "remote" commands on this machine, and a stand-in `uv` uses the tests' interpreter. Host selection is replaced by `job_flow_driver.py`; the rest is the real code. |

`test_job_flow.py` takes about 20 seconds. It uses `/tmp/run-remote-job`, `/tmp/logs` and `/tmp/run-remote-toolset` on this machine, which are fixed paths on a host, and skips itself if any of them exists.

**Not covered,** because they need a real host: the provisioning scripts, the idle hook and its boot timer, security groups and key pairs in AWS, the image build, and everything on OpenShift.

## Debugging a run

- Job log on the host: `/tmp/logs/rrr-<timestamp>.log`. A copy lands locally in `./run-remote/tmp/logs/` after the run.
- `ssh -F ~/.local/run-remote/ssh_config <alias>` to inspect the host. The project is in `~/run-remote` (or `home`), venvs are in `~/.venvs/<profile>`, the toolset is in `/tmp/run-remote-toolset`, and the job record is in `/tmp/run-remote-job`.
- A host that stays busy with nothing to attach to: `--attach` its id once, which clears the record.
- Profile validation errors name the offending key (e.g. `commands[1] names venv 'client', which is not a key of venvs`).
