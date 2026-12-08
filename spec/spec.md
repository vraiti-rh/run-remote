# run-remote

## 1. Scope

1. `run-remote` runs a job, described by a profile, on a remote host, and exits with the job's exit code.
2. `recipes` manages the profiles.
3. This spec is developed using sbr.

## 2. Vocabulary

- A **profile** is a YAML file `recipes/recipes/<name>.yaml`. Its **name** is its path under `recipes/recipes/` without `.yaml`, and may contain `/`.
- A **template** is a profile that declares parameters (§4.5). An **argument** is the value given for a parameter.
- A **secrets file** is `recipes/secrets/<name>.txt`, for the profile of that name.
- A **host** is a machine reached over ssh by an **alias**: a `Host` entry of run-remote's own ssh configuration file.
- run-remote's **ssh configuration file** is `~/.local/run-remote/ssh_config`. run-remote passes it to ssh with `-F`. It holds instances and pods alike, and run-remote never writes to `~/.ssh`. Host keys are recorded in `~/.local/run-remote/known_hosts`, and control sockets are kept in `~/.local/run-remote/`.
- run-remote's **key** is the private ssh key `~/.local/run-remote/id_ed25519`. The person puts it there, and it is expected to be the same for all run-remote clients. run-remote never generates it: when the file is missing, a command that needs it fails with a message that says where to put it.
- The **project directory** is the local directory that a profile's sync paths resolve against: the profile's `localHome`, or else the current directory.
- The **project root** is the directory on the host that a job runs in: the profile's `home`, or else `$HOME/run-remote`.
- The **toolset** is this repository's working tree as shipped to a host, at `/tmp/run-remote-toolset`.
- A **job** is one run of a profile's command or commands on a host.
- A **job record** is what a host holds about a job (§7.7). A host that holds a job record is **busy**.
- An **instance** is an AWS EC2 host that run-remote launched. A **pod** is an OpenShift host that run-remote launched.
- An **instance type** is the name of an EC2 instance type (`g7e.2xlarge`). A **pod type** is the name of an entry of the pod type table (`ocp.h100x1`). A **type** is either.
- A **filter** selects pairs of a region and a type. A **tier** is one filter or a list of filters. A **candidate** is a pair of a region and a type that some filter selects.
- An **AMI definition** is a directory that says how an image is built (§8.4). An **image** is what a profile's `ami` key names: an AMI definition. The **build-id** of a definition identifies its images (§8.4.4).
- A region is **warm** for an image when a warm AMI with the image's build-id exists in it, and **cold** otherwise. The cluster is warm when the current pod image exists in its registry.

## 3. Command line

### 3.1 run-remote

1. `run-remote [-q] [--args <YAML string>] <profile>` starts a job of the profile. Exactly one profile name is given; otherwise the command prints its usage and exits 1.
2. `--args` gives a template's arguments: a YAML map from parameter names to values (§4.5).
3. `run-remote --list` lists jobs, and `run-remote --attach <id>` attaches to one (§7.7). `--attach` takes exactly one id; with none or several it prints its usage and exits 1.
4. `-q` hides the dump of the resolved profile, the names of the secrets, the progress messages of the sync steps, and the reconnect messages. `-q` is recognized at any position in the arguments.
5. Nothing on the command line is passed on to the profile's command, other than through `--args`.
6. There is no help option: any argument other than `-q`, `--args` and its value, `--list` and `--attach` is taken as a profile name.
7. The exit code is the job's exit code. It is 1 when the profile is invalid or the job's exit code cannot be read.

### 3.2 recipes

| Command | Effect |
|---|---|
| `recipes ls` | Prints every profile name, sorted. |
| `recipes get <name>` | Prints the profile with its includes resolved (§4.3). |
| `recipes mod <name>` | Creates the profile as `{}` if it does not exist, then opens it in `$EDITOR`, or `vim` if that is unset. |
| `recipes rm <name>` | Deletes the profile. Its secrets file is kept. |
| `recipes mv <old> <new>` | Renames the profile and moves its secrets file with it. Fails if `<new>` exists. |

Profile names are completed by argcomplete.

## 4. Profiles

### 4.1 Keys

| Key | Value | Meaning |
|---|---|---|
| `include` | an entry, or a list of entries. An entry is a profile name, or `{recipe, with}` | Profiles to inherit from (§4.3), with values fixed for their parameters (§4.5). |
| `parameters` | map of name to a schema | The profile's parameters (§4.5). |
| `command` | list of strings | The argv of the job's one command, run in the top-level `venv`. |
| `commands` | list of `{command, venv}` | Commands run in parallel (§7.4). Each runs in the entry of `venvs` that its `venv` names, or in the top-level `venv` if it names none. |
| `venv` | `{python, packages, requirements, finiCommands}` | The top-level venv (§7.2). |
| `venvs` | map of name to a value shaped like `venv` | Named venvs. A name is non-empty and has no `/`. |
| `initializer` | string | A bash snippet run before the command or commands (§7.3). |
| `envvars` | list of `KEY=VALUE` strings | Set on the host before system packages, the venv build, the initializer and the commands. |
| `env` | map | Environment of the initializer and the commands only. |
| `system.packages` | list of strings | dnf packages installed on the host before the venv build. |
| `sync` | map of path to a list of flags | What is sent to the host (§6). |
| `dependencies` | `{<sync dir>: {<upstream dir>: <bash hook>}}` | Local rebuilds before the sync (§6.4). |
| `instanceFilters` | list of tiers | Where to find or launch the job's host (§8.2). |
| `ports` | list of TCP port numbers | Ports of a launched or reused instance that are open to any address, beside 22 (§8.8). |
| `ami` | a name with no `/`, or a path | The AMI definition of the image a launched instance starts from (§8.4). It has no default. |
| `rootVolumeSize` | number of GB | The size of the root volume of an instance launched for the job (§8.8.3). Default: the size in the image's definition. |
| `home` | string | The project root. It is expanded by the host's shell. |
| `localHome` | string | The project directory. |

### 4.2 Validation

1. A profile is validated after its includes are resolved and its arguments applied (§4.5), and before anything touches the network.
2. A profile has exactly one of `command` and `commands`, and no command is empty.
3. A profile has `instanceFilters`. A profile whose filters select an instance type has `ami`, and its `rootVolumeSize`, if given, is at least the size in the image's definition.
4. A command that names no venv requires the top-level `venv`. A venv that a command names is a key of `venvs`.
5. Only the venvs that some command uses are built.
6. A sync flag other than those of §6.1 is an error. The removed flag `git-push` is an error that names its replacement, `~/projects/autocommit`.
7. A profile that fails validation is reported with the offending key, and the run exits 1.

### 4.3 Includes

1. `include` is resolved recursively. A circular include is an error.
2. The including profile's own value wins over an included value.
3. Two maps under the same key merge key by key, recursively.
4. Two lists under the same key are concatenated, the included profile's items first. The exceptions are `command`, `commands` and `instanceFilters`: there the including profile's value replaces the included one.
5. Among several includes, the last-listed one wins for a key that the including profile does not set. List items keep the order in which the includes are listed.
6. A profile that exists only to be included need not satisfy §4.2.
7. `parameters` is not merged by rule 3. It follows §4.5.6.

### 4.4 Secrets

1. A secrets file holds `KEY=VALUE` lines. Empty lines are skipped. A line is split at its first `=`.
2. The secrets are merged into `env`, and a secret wins over an `env` entry of the same key.
3. Only the names of the secrets are printed.
4. Secrets are not inherited through includes: a run reads only the secrets file of the profile it was given.
5. `recipes/secrets/` is gitignored and is never shipped with the toolset.

### 4.5 Templates

1. A profile is a template simply if it declares parameters. It declares them in the top-level `parameters` key: a map from each parameter's name to a schema for its value, written in YAML in the vocabulary of JSON Schema.

       parameters:
         threads: {type: integer, minimum: 1, default: 8}
         theories: {type: array, items: {type: string}}

2. A template uses a parameter in two ways.
   - `!param name`, a YAML tag in place of a value, supplies the argument as a whole value of any type: `threads: !param threads`.
   - `~{name}` inside a string value inserts a string argument as it is, and a number or boolean as its YAML text. A sequence or map there is an error.
3. A use inside a string is `~{`, then a name that starts with a letter and has only letters, digits and underscores, then `}`. Any other text after `~{`, such as `~{alice,bob}` or `~{2}`, is not a use and is left as it is. In a template, `~~{` stands for a literal `~{`. In a profile that is not a template, no text is a use.
4. A parameter may be used in any value, at any depth, of any key. It is never used in a key.
5. A declaration may give a default, with the `default` keyword of its schema. The default must satisfy the schema. A parameter without a default must be given an argument. A template whose parameters all have defaults runs without `--args`.
6. An included profile's parameters become the including profile's, and the including profile may declare more or redeclare one. When two includes declare the same parameter, it is an error unless the two declarations are equal or the including profile redeclares the parameter.
7. An including profile may fix the value of an included profile's parameter, in the `with` map of that include's entry:

       include:
       - myproject/base
       - recipe: isabelle/build
         with: {threads: 8}

   A parameter that is fixed is removed from the including profile's parameters.
8. Arguments are applied once, after the includes are resolved: the values fixed by `with`, then those of `--args`, then the defaults.
9. These are errors:
   - an argument, a `with` value or a default that does not satisfy its parameter's schema;
   - an argument or a `with` entry for a parameter that is not declared, or that was removed by rule 7;
   - a parameter that has no argument and no default;
   - `--args` given to a profile that is not a template;
   - a use of a name that is not declared.

## 5. A run

A run does the following, in order.

1. Load the profile, resolve its includes, apply its arguments (§4.5), validate it, and read its secrets.
2. Run the image's `build-id.sh` (§8.4.4). Print the resolved profile, the build-id, and the names of the secrets.
3. Check that every `sync` path that is not a remote artifact exists as a local directory. Otherwise fail, before any host is contacted.
4. Collect garbage (§8.10), then select the host (§8.1).
5. Install the base packages on the host, each only if it is missing: uv, python3-pip, python3-devel, git, mesa-libGL, sqlite-devel, zstd, rsync, oras. uv is installed with its install script, oras as its latest release into `/usr/local/bin`, and the others with dnf.
6. Create the project root.
7. Ship the toolset (§6.6).
8. Pull the remote artifacts on the host (§6.5).
9. Sync the other `sync` entries (§6.1 to §6.4).
10. Write the job description to the host and start the worker there with `uv run` (§7).
11. Follow the job's log until the job ends (§7.6).
12. Push the changed remote artifacts (§6.5).
13. Copy the host's `/tmp/logs` into `run-remote/tmp/logs/` under the current directory (§6.7).

Steps 12 and 13 run whatever the job's exit code is. After them, the job record is removed from the host.

`run-remote --attach <id>` does steps 11 to 13 for a job that an earlier run started (§7.7).

## 6. Sync

### 6.1 Flags

Each key of `sync` names a directory under the project root. Its value is a list of flags.

| Flag | Meaning |
|---|---|
| `rsync` | The local directory of the same name, relative to the project directory or absolute, is synced to the host. |
| `site-package-overlay:<path>` | The local directory `<path>` is sent in place of the key's own directory, into the key's directory on the host. Requires `rsync`. |
| `remote-artifact:<oci ref>` | The directory is a remote artifact (§6.5). Cannot be combined with the other flags. |

An entry has `rsync` or `remote-artifact`.

### 6.2 Auto-commit

1. Before the sync, the Git repository of every `sync` directory that is a Git directory (§6.3), if it has uncommitted changes, untracked files included, is committed onto the branch `AUTOCOMMIT/<branch>`, and the repository is left checked out on that branch.
2. The commit is made without changing the working tree. Its message is `run-remote auto-commit` with a sign-off trailer.
3. A repository with a detached HEAD uses `detached-<short sha>` as its branch name.
4. Initialized submodules are auto-committed in the same way, recursively.
5. run-remote does not push to a Git remote.

### 6.3 What is sent

1. A directory is a **Git directory** when it is a Git repository or is inside one, and a **plain directory** otherwise.
2. For a Git directory, the files under it that are committed at HEAD of its repository are sent, with the committed files of the initialized submodules under it. For a plain directory, its contents are sent as they are.
3. Files on the host that are not in what is sent are deleted.
4. The host records what it last received in `<directory>/.rrr-synced-commit`. A directory is skipped when this record equals its local identity: the HEAD commit of a Git directory's repository, or a hash of the path, modification time and size of every file of a plain directory.

### 6.4 Dependencies

1. For each `<sync dir>` and `<upstream dir>` of `dependencies`, the hook is run locally with bash, in the project directory, when the upstream directory's HEAD differs from the commit recorded in `<sync dir>/.COMMIT_<upstream dir>`. The record is then updated.
2. An upstream directory that is not a Git repository is skipped with a warning.
3. The hooks run before the auto-commit (§6.2), so what a hook writes into a Git directory is committed and sent in the same run.

### 6.5 Remote artifacts

1. A remote artifact never exists locally.
2. Before the job, on the host, its directory is deleted and then filled from the OCI reference with oras. A reference that does not exist yet leaves the directory empty.
3. After the job, on the host, the directory is pushed to the reference if its content hash differs from the one taken after the pull. The content hash covers the relative path and bytes of every file.
4. An artifact is one zstd-compressed tar layer, annotated with its content hash.
5. The local `$REGISTRY_AUTH_FILE` is copied to the host for the duration of each oras call and then removed. Without it, the pull is made without credentials, and the push is skipped with a warning.
6. A failed push is a warning and does not change the job's exit code.

### 6.6 Toolset

1. Every file of this repository that Git does not ignore, committed or not, is synced to `/tmp/run-remote-toolset` on the host.
2. The `commands` package, from where it is installed locally, is synced to `/tmp/run-remote-toolset/commands`.

### 6.7 Logs

1. The host's `/tmp/logs` is copied into `run-remote/tmp/logs/` under the current directory. Local files that the host no longer has are kept.
2. A failed copy is a warning.

## 7. The job on the host

The worker runs on the host and does §7.1 to §7.5, in order.

### 7.1 Environment and packages

1. Each `envvars` entry is set in the worker's environment. An entry without `=` is an error.
2. `system.packages` are installed with `sudo dnf install -y`.

### 7.2 Venvs

1. A venv is stored at `~/.venvs/venvs/venv-<key>`. A venv whose directory exists is reused, and one that does not is built.
2. A venv's **key** is a sha256 over everything that could affect the venv, so that content-identical venvs are shared, and no others. It covers:
   - the venv's spec: `python`, `packages`, `requirements` and `finiCommands`;
   - the contents of each `requirements` file;
   - the project root;
   - the profile's `envvars`;
   - the profile's `system.packages`;
   - for each `packages` entry that installs a local directory without `-e`, what was last synced into that directory.
   It does not cover the package versions resolved from an index at build time.
3. The top-level venv is linked at `~/.venvs/<profile>`, and a named venv at `~/.venvs/<profile>--<name>`.
4. A build creates the venv with uv and the spec's `python`, or Python 3.14 if it has none. It then installs each `packages` entry in order, then each `requirements` file in order, then runs each `finiCommands` entry with bash.
5. A `packages` entry is split into words as a shell would split it. Relative paths in `packages` and `requirements` resolve against the project root.
6. The installs and `finiCommands` run in the project root with the venv activated. `/usr/local/cuda/bin` and `/usr/local/cuda/lib64` are added to the search paths when the first exists.
7. After the venvs are ensured, every stored venv that no link under `~/.venvs` points to is deleted.

### 7.3 Detaching and the initializer

1. After the venvs, the worker detaches from the ssh session that started it. From then on its output goes to the job's log, `/tmp/logs/rrr-<YYYYMMDD-HHMMSS>.log`.
2. The initializer runs once, with bash, in the project root, in the venv of the first command. A failing initializer ends the job with exit code 1.

### 7.4 Commands

1. A command runs in the project root with its venv activated and `env` applied over the worker's environment.
2. A job with one command has that command's exit code.
3. A job with several commands starts them all at once, each in its own process group. The job ends when the first one exits, and has that command's exit code. The others are sent SIGTERM, and SIGKILL 30 seconds later.
4. With several commands, each output line is prefixed `[<index>:<venv name>]`, where the top-level venv is named `venv`.

### 7.5 Exit code

1. The worker writes the job's exit code to the job record.
2. An error in the worker after it detaches gives exit code 1.

### 7.6 Following the job

1. The local side streams the log over ssh until the job record holds an exit code.
2. If the connection drops, it reconnects after 5 seconds and resumes from the log's current size on the host.
3. The job runs on the host whether or not the local side is connected.
4. The local side reads the exit code from the job record.

### 7.7 Job records and attaching

1. A host holds a job record from the moment a run selects the host, before its sync and venv build, until a local side has finished steps 12 and 13 of §5 for that job.
2. The record holds the job's profile name, what following the job needs, what steps 12 and 13 need, and the job's exit code once the job has ended.
3. A host is busy while it holds a job record. A host whose job ended with no local side attached stays busy until a local side attaches to that job, or the host is gone.
4. run-remote asks a host over ssh whether it is busy.
5. `run-remote <profile>` always starts a job. It never attaches.
6. `run-remote --list` prints one word for each job that a host holds a record of: the job's **id**, `<alias>:<profile>`. It asks the hosts that have an alias in the ssh configuration file. It makes no AWS or `oc` call, and does not see a host that was launched from another machine.
7. `run-remote --attach <id>` attaches to the job of that id. A job has at most one local side attached: attaching to a job that a local side is attached to is refused.
8. Attaching prints the job's whole log, from the start of the job.
9. Attaching to a job that is running then follows it as in §7.6, does steps 12 and 13 of §5, and exits with the job's exit code.
10. Attaching to a job that has ended does steps 12 and 13 of §5, and exits with the job's exit code.

## 8. Hosts on AWS

### 8.1 Host selection

1. A job runs only on a host that run-remote provisioned: an instance or a pod.
2. The host is one that the profile's `instanceFilters` select: a reused host (§8.5, §9.3), or else a launched one (§8.7).

### 8.2 Filters and tiers

1. `instanceFilters` is a list of tiers, the most preferred first.
2. A filter has three optional keys.
   - `regions`: glob patterns over region names. Omitted, it selects every region.
   - `instanceTypes`: exact type names. Omitted, it selects every type that has a GPU, pod types included.
   - `maxHourlyCost`: US dollars per hour. A candidate whose price in its own region is above it, or unknown, is not selected.
3. An instance type without a GPU is selected only by a filter that names it.
4. A pod type is selected whatever `regions` says.

### 8.3 Type tables

1. `run_remote/aws/gpu_instance_types.json` lists every EC2 instance type that has a GPU, with its GPU count, GPU model, GPU memory, and its price in each region that offers it.
2. `run_remote/aws/cpu_instance_types.json` lists the instance types without a GPU that some profile has named, with their vCPUs, memory, and their price in each region that offers them. A named type that the table lacks is looked up and added.
3. Each table is rebuilt from the EC2 and Pricing APIs when its file is more than 4 hours old.
4. A type's price in a region is the on-demand Linux price there.
5. A name in `instanceTypes` that is neither in the GPU table nor a pod type must be an x86_64 EC2 instance type offered in at least one region. Otherwise the run fails before the launch loop.
6. `run_remote/openshift/pod_types.json` lists the pod types (§9.1).

### 8.4 Images

1. An **AMI definition** is a directory holding:
   - `build.sh`: the script that builds the image on an instance (§8.6);
   - `build-id.sh`: the script that gives the build-id (4);
   - `config.yaml`, with these keys:
     - `from: {owner, name, user}`: the stock image the build starts from. `owner` is the publisher's account, `name` is a name pattern for the image, and `user` is its ssh user. The newest available image of that owner whose name matches is used, looked up in the region when an image is to be built there. A definition that wants one exact image writes its exact name.
     - `rootVolumeSize`: the size in GB of the root volume the image is built on.
     - `maxReboots`: the upper bound on the reboots of one build (§8.6.4). It defaults to 0.
2. A profile's `ami` names a definition.
   - A value with no `/` in it names a definition in run-remote's own `ami/` directory (`ami: rhel-10-cuda`).
   - A value with a `/` is the path of a definition's directory, relative to the current directory of the run-remote process.
   - All local paths in a recipe are relative to the current directory of the run-remote process. A bare name for `ami` is the one exception.
   - Every value of `ami` is a built definition. A stock image is not selectable as it is.
3. `rhel-10-cuda` is the one definition that ships with run-remote, at `ami/rhel-10-cuda`. It starts from the newest image named `RHEL-10*x86_64*` owned by Red Hat (`309956199498`), its ssh user is `ec2-user`, and its `maxReboots` is 1.
4. **Build-id.** `build-id.sh` sha256's the build script along with any input files or artifacts (e.g. unpinned web resources).
   - It is run on the local machine at the start of each run (step 2 of §5), before garbage collection and before any launch, with the definition's directory as its current directory.
   - It prints the build-id on standard output, as one line. A non-zero exit fails the run.
   - The build-id alone identifies a definition's images. A warm AMI and an instance are each tagged with the build-id they were built from, and a run uses those whose tag equals the id that `build-id.sh` prints.
5. The recipe is responsible for listing instance types with the devices its image needs.
6. With an image other than `rhel-10-cuda`, pod types are not candidates. A profile whose filters name only pod types then fails.
7. An instance is tagged `run-remote-build-id=<build-id>` at launch.

### 8.5 Reuse

1. A running instance is reused when it is tagged `Project=aws_manage_managed`, has an `ssh-alias` tag of the form `automanaged-<N>`, has a public address, is tagged with the build-id of the profile's image, has a root volume at least the size the profile asks for (§8.8.3), and its region and type are selected by a filter of any tier.
2. Reuse is tried before any launch.
3. A busy instance (§7.7) is not reused.
4. A reused instance has its alias rewritten, and the rules of its security group are replaced by those for the reusing profile's `ports` (§8.8.5). The `last-used` tag of its region's warm AMI with the same build-id is set to today. A region without one is passed over silently.

### 8.6 Warm AMIs

1. A warm AMI is an AMI owned by the account that run-remote built from a definition. It carries the tags `build-id`, the build-id it was built from; `last-used`, a date; and `max-age`, its age limit in days, which is 7.
2. A warm AMI with a build-id other than the run's is never matched by the run. It is not removed for that. A warm AMI is **stale** when its `last-used` is more than its `max-age` days ago.
3. Stale and failed warm AMIs are removed by garbage collection (§8.10), whichever definition they were built from. An AMI that is still pending is neither warm nor stale. Before the launch loop, the newest warm AMI with the run's build-id in each candidate region makes that region warm.
4. In a cold region, the instance is launched from the definition's stock image, with a root volume of the definition's `rootVolumeSize`, and built over ssh:
   - The whole definition directory is copied to the instance, and `build.sh` is run as the image's ssh user, who has sudo, with that directory as its current directory, so that it can use the files that sit beside it.
   - The first run has no arguments.
   - Exit code 0 is a finished build. Exit code 100 asks for a reboot. Any other code is a failed build.
   - Before it exits with 100, the script may write `/tmp/run-remote-next-args`, giving the arguments to pass to the next run. run-remote reads the file before it reboots the instance, then reboots, waits for ssh, and runs the script again with those arguments. Without the file, the next run has no arguments.
   - run-remote removes `/tmp/run-remote-next-args` before each run, so a file left by an earlier run is never read.
   - A request for a reboot beyond the definition's `maxReboots` fails the build.
   - run-remote has no knowledge of phases. The `build.sh` of `rhel-10-cuda` follows this convention: its first run installs the NVIDIA driver and the service that mounts the instance store at `/opt/dlami/nvme`, writes the arguments for its second run, and exits with 100; its second run installs the CUDA toolkit and verifies the driver.
5. After `build.sh` finishes, run-remote installs the idle hook (§8.9) on the instance with `install-idle-hook.sh`. It does so on every instance it builds, so a definition's `build.sh` does not install the hook.
6. An AMI is then created from the instance without rebooting it, and the job continues on the same instance.

### 8.7 Launch loop

1. **Permissiveness** starts at 0 and rises by 1 for each minute of polling, up to the last tier. The **active tiers** are tiers 0 to the permissiveness.
2. In each round, the candidates are tried in this order: the candidates in a warm region that a filter of any tier selects, then the other candidates of the active tiers. Within each group they are sorted by region name, then type name.
3. A candidate is tried by launching it. A capacity error or a quota error moves on to the next candidate, and the candidate is tried again in later rounds. Any other error ends the run.
4. A round in which no candidate launches is followed by a 5 second wait and another round. The loop has no limit.

### 8.8 Launching an instance

1. The instance gets the alias `automanaged-<N>`, where N is one more than the largest N among the instance aliases in the ssh configuration file and the `ssh-alias` tags of the live managed instances.
2. It is tagged `Name=run-remote-automanaged-<YYYYMMDD>-<alias>`, `Project=aws_manage_managed`, `ssh-alias=<alias>` and `run-remote-build-id=<build-id>`.
3. Its root volume is gp3, deleted on termination. Its size is the profile's `rootVolumeSize`, which is at least the size in the image's definition and is that size by default. An instance that builds an image in a cold region has the definition's size.
4. Its key pair is run-remote's key, under a name that includes a fingerprint of the key, imported into a region that lacks a key pair of that name. An instance accepts the key of the client that launched it, which is every client's key when the clients share one.
5. It has its own security group, created at launch and deleted with the instance. The group allows all traffic from `172.31.0.0/16`, TCP port 22 from any address, and the profile's `ports` from any address.
6. Its shutdown behavior is to terminate.
7. Once it runs, the alias is written to the ssh configuration file with the image's ssh user, run-remote's key, and its region.
8. An instance whose setup fails, in the build of §8.6.4 or the installation of the idle hook (§8.6.5), is terminated, and the run ends with the error.

### 8.9 Lifetime

1. The **idle hook** is a PAM session hook of sshd. At boot, and when an ssh session closes, it starts a timer. Every 15 minutes the timer checks for established connections to port 22, and shuts the host down when there are none. A session that opens cancels the timer.
2. An instance that shuts itself down is terminated, and everything on it is lost.
3. Only remote artifacts and warm AMIs persist between instances.
4. A person logs in to a host with `ssh -F ~/.local/run-remote/ssh_config <alias>`. run-remote has no command for it.

### 8.10 Garbage collection

1. Every `run-remote` command that starts a job begins with garbage collection, before it tries reuse or does anything else for its own job.
2. In each of the run's candidate regions, garbage collection:
   - deletes the security groups of instances that no longer exist;
   - deregisters stale and failed warm AMIs and deletes their snapshots;
   - removes from the ssh configuration file the aliases of instances that no longer exist.
3. On OpenShift, garbage collection deletes the pods that have ended (§9.3.1) and removes their aliases from the ssh configuration file.
4. `run-remote --list` and `run-remote --attach` do not collect garbage.

## 9. Hosts on OpenShift

### 9.1 Pod types

1. A pod type gives a pod's CPU, memory, ephemeral storage, GPU count and GPU product. Its only region is `openshift`, and its price is 0.
2. The pod types are `ocp.h100x1`, `ocp.h100x2` and `ocp.h100x4`: 1, 2 and 4 H100 GPUs, with 28 CPUs, 224 GiB of memory and 90 GiB of ephemeral storage per GPU.

### 9.2 Cluster and image

1. Pods run on the cluster that `oc` is logged in to, in its current project. If `oc whoami` fails, pod types are not candidates, and a warning says so.
2. A profile whose filters name only pod types makes no AWS calls.
3. The pod image is `<repository>:ubi10-cuda-<first 12 characters of the sha256 of openshift/>`, where `<repository>` is the value of `$RUN_REMOTE_IMAGE_REPO`. Pod types cannot be used without it.
4. When the image does not exist, it is built with podman from `openshift/` and pushed, before the first pod is launched. Images are never deleted.
5. The image holds the CUDA toolkit, an ssh server, the base packages of §5, a user `ec2-user` with passwordless sudo, and a world-writable `/opt/dlami/nvme`.

### 9.3 Reuse

1. A pod labelled `app=run-remote` that is neither running nor pending has ended.
2. A running pod labelled `app=run-remote` is reused when its image label is the current image, a filter of any tier selects its type, and it is not busy (§7.7).
3. Pods are tried for reuse before instances.

### 9.4 Launching a pod

1. A pod is named `run-remote-ocp-<N>`, with the alias `ocp-<N>`, where N is one more than the largest N among the existing pods.
2. It requests the pod type's resources, with limits equal to the requests except for CPU, which has no limit. It is placed on a node with the type's GPU product.
3. It runs as root, with a memory-backed `/dev/shm`, and with the public half of run-remote's key mounted as `ec2-user`'s authorized key.
4. If `$REGISTRY_AUTH_FILE` has an entry for the registry of the pod image, that entry alone is applied to the cluster as the pull secret.
5. A pod that is not scheduled within 15 seconds, or that the scheduler reports as unschedulable, is deleted and counts as a capacity error. Any other failure ends the run.
6. A pod opens no port outside the cluster, and `ports` does not apply to it.
7. The alias is written to the ssh configuration file. Its ssh connection runs `sshd -i` in the pod through `oc exec`, with a control connection that persists for 10 minutes.

### 9.5 Lifetime

1. The pod's entrypoint checks every minute for sshd processes, and exits once none has existed for 15 minutes.
2. Everything on a pod is lost when it ends.

## 10. Project

1. **Language:** Python 3.10 or later.
2. **Dependencies:** argcomplete, boto3, pydantic 2, pyyaml, and the `commands` package from the sibling repository.
3. **Tests and checks:** the project has none.
4. **Layout:**
   - `run_remote/`: the package. `main.py` is `run-remote`, and `recipes.py` is `recipes`.
   - `run_remote/aws/`: instance type tables, images, the launch loop.
   - `run_remote/openshift/`: pod types, the pod image, pods.
   - `recipes/recipes/`: the profiles. `recipes/secrets/`: the secrets files.
   - `ami/rhel-10-cuda/`: the AMI definition of `rhel-10-cuda`: `build.sh`, `build-id.sh` and `config.yaml`.
   - `install-idle-hook.sh`: installs the idle hook on an instance that run-remote has built (§8.6.5).
   - `openshift/`: the build context of the pod image.
   - `spec/`: this spec and its working files.
