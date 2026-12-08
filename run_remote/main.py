#!/usr/bin/env python3
"""Local entrypoint/CLI:

    run-remote [-q] [--args <YAML string>] <profile>    start a job
    run-remote --list                                   list the jobs hosts hold
    run-remote --attach <id>                            attach to one of them

Starting a job provisions or reuses a host, syncs project repos plus this
toolset itself, launches the remote worker, streams its output back with
reconnect support, and exits with the job's real exit code.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

# The repo root (one level up from this package): on the remote, the shipped
# toolset keeps commands/ there, next to run_remote/ (see sync.sync_toolset).
# Locally commands is installed in the venv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jobrecord  # pylint: disable=wrong-import-position
import localstate  # pylint: disable=wrong-import-position
import recipes  # pylint: disable=wrong-import-position
import remote_setup  # pylint: disable=wrong-import-position
import sync  # pylint: disable=wrong-import-position
from models import JobSpec, Profile  # pylint: disable=wrong-import-position

from aws import poller as aws_poller  # pylint: disable=wrong-import-position
from aws import definition as ami_definition  # pylint: disable=wrong-import-position
from commands import ssh as sshw  # pylint: disable=wrong-import-position

# Where this package's own files land under the shipped toolset tree
# (sync.sync_toolset ships the repo root, preserving this same relative
# path) -- worker.py and tail_watch.py are invoked from here, not from
# remote_toolset_dir's own top level.
REMOTE_PACKAGE_DIR = "run_remote"


USAGE = """Usage: run-remote [-q] [--args <YAML string>] <profile>
       run-remote --list
       run-remote --attach <id>"""


class Usage(Exception):
    pass


def parse_args(argv: list[str]) -> dict[str, object]:
    """-q is recognized at any position. Anything that is not an option or
    an option's value is a profile name."""
    parsed: dict[str, object] = {"quiet": False, "args": None, "list": False, "attach": None, "profiles": []}
    names: list[str] = []
    attach: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "-q":
            parsed["quiet"] = True
        elif arg == "--list":
            parsed["list"] = True
        elif arg == "--args":
            index += 1
            if index >= len(argv) or parsed["args"] is not None:
                raise Usage
            parsed["args"] = argv[index]
        elif arg == "--attach":
            parsed["attach"] = attach
        elif parsed["attach"] is not None:
            attach.append(arg)
        else:
            names.append(arg)
        index += 1
    parsed["profiles"] = names
    if parsed["list"]:
        if names or parsed["attach"] is not None or parsed["args"] is not None:
            raise Usage
    elif parsed["attach"] is not None:
        # --attach takes exactly one id.
        if len(attach) != 1 or names or parsed["args"] is not None:
            raise Usage
    elif len(names) != 1:
        raise Usage
    return parsed


def load_profile_secrets(profile_name: str) -> dict[str, str]:
    secrets_path = recipes.secrets_path(profile_name)
    if not secrets_path.is_file():
        return {}
    secrets: dict[str, str] = {}
    for line in secrets_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        key, _, value = line.partition("=")
        secrets[key] = value
    return secrets


def watch_job(alias: str, remote_toolset_dir: str, log_file: str, *, quiet: bool) -> int:
    """Streams the job's log from its start until the job record holds an
    exit code, reconnecting when the connection drops, and returns the code."""
    exit_file = jobrecord.path("exit_code")
    offset = 0
    while True:
        cmd = (
            f"python3 {sshw.quote(f'{remote_toolset_dir}/{REMOTE_PACKAGE_DIR}/tail_watch.py')} "
            f"{sshw.quote(log_file)} {sshw.quote(exit_file)} --from-offset {offset} "
            f"--beat {sshw.quote(jobrecord.path('attached/beat'))}"
        )
        sshw.run_tty(alias, cmd)

        if sshw.test_path(alias, exit_file, kind="f"):
            break

        if not quiet:
            print(f"Connection to {alias} dropped, reconnecting in 5s...", file=sys.stderr)
        time.sleep(5)
        # Ask the remote for the log's true current size rather than trying
        # to count bytes as they streamed through the just-dropped ssh -tt
        # session -- a dropped connection gives tail_watch.py no chance to
        # report anything back itself, so the only reliable source of "how
        # much has actually been written" is a fresh, separate query.
        size_result = sshw.run(alias, f"stat -c%s {sshw.quote(log_file)} 2>/dev/null", check=False)
        if size_result.returncode == 0 and size_result.stdout.strip():
            offset = int(size_result.stdout.strip())

    exit_code_str = sshw.read_remote_file(alias, exit_file, default="1")
    return int((exit_code_str or "1").strip() or "1")


def follow_and_finish(alias: str, profile_name: str, remote_toolset_dir: str, *, quiet: bool) -> int:
    """Steps 11 to 13 of a run (spec §5), for the job the host holds:
    follow the log until the job ends, push its changed remote artifacts,
    copy the logs, and remove the job record."""
    job_json = jobrecord.read(alias, "job.json")
    if job_json is None:
        # The run that selected this host stopped before it started the worker.
        print(f"ERROR: {alias}:{profile_name} was never started; removing its record", file=sys.stderr)
        jobrecord.remove(alias)
        return 1
    job = JobSpec.model_validate_json(job_json)
    try:
        exit_code = watch_job(alias, remote_toolset_dir, job.log_file, quiet=quiet)
    except KeyboardInterrupt:
        jobrecord.release(alias)
        print(
            f"\nDetached. The job keeps running on {alias} until the host goes idle; "
            f"attach to it again with: run-remote --attach {alias}:{profile_name}",
            file=sys.stderr,
        )
        return 130

    # These run regardless of the job's own exit code -- an artifact the
    # command modified before later failing should still be saved.
    jobrecord.beat(alias)
    artifacts = json.loads(jobrecord.read(alias, "artifacts.json") or "{}")
    baseline = json.loads(jobrecord.read(alias, "baseline.json") or "{}")
    sync.sync_artifacts_back(
        alias,
        artifacts.get("remote_root", ""),
        remote_toolset_dir,
        artifacts.get("artifacts", {}),
        baseline,
        beat=jobrecord.path("attached/beat"),
        quiet=quiet,
    )
    jobrecord.beat(alias)
    sync.pull_logs(alias, os.getcwd(), quiet=quiet)
    jobrecord.remove(alias)
    return exit_code


def start(profile_name: str, args_text: "str | None", *, quiet: bool) -> int:  # pylint: disable=too-many-locals
    try:
        args = recipes.parse_args_value(args_text) if args_text is not None else None
        raw_profile = recipes.load_profile(profile_name, args)
        profile = Profile.model_validate(raw_profile)
        venvs, commands = profile.run_units()
    except (ValueError, RuntimeError) as e:  # pydantic's ValidationError is a ValueError
        print(f'ERROR: profile "{profile_name}": {e}', file=sys.stderr)
        return 1

    # The image's build-id, before anything touches the network (§5, step 2).
    definition = None
    if profile.ami is not None:
        try:
            definition = ami_definition.load(profile.ami)
        except RuntimeError as e:
            print(f'ERROR: profile "{profile_name}": {e}', file=sys.stderr)
            return 1
        if profile.root_volume_size is not None and profile.root_volume_size < definition.root_volume_size:
            print(
                f'ERROR: profile "{profile_name}": rootVolumeSize {profile.root_volume_size} is below the '
                f"{definition.root_volume_size} GB that the image of {definition.label} is built on",
                file=sys.stderr,
            )
            return 1

    secrets = load_profile_secrets(profile_name)
    env = {**profile.env, **secrets}

    if not quiet:
        print(f"Using profile '{profile_name}':")
        print(recipes.yaml.dump(raw_profile, sort_keys=False, default_flow_style=False, allow_unicode=True), end="")
        if definition is not None:
            print(f"Image: {definition.path} (build-id {definition.build_id})")
        if secrets:
            print("Using secrets:")
            for key in secrets:
                print(key)

    # Before the host is selected, which can mean launching a real instance.
    project_dir = profile.local_home or os.getcwd()
    sync.check_sync_dirs_exist(project_dir, profile)
    localstate.require_key()

    # Collects garbage, then reuses or launches a host. The host comes back
    # holding this job's record, so no other run will take it.
    alias = aws_poller.request_instance(
        profile.instance_filters,
        definition,
        profile.root_volume_size,
        profile.ports,
        claim=lambda host: jobrecord.create(host, profile_name),
    )

    try:
        remote_setup.ensure_base_packages(alias, quiet=quiet)

        # remote_root_template may contain a literal, unexpanded "$HOME" (the
        # default) -- resolve it against the remote's own $HOME via a plain,
        # unquoted `echo` before using it anywhere else, so every later use
        # below is an already-concrete path.
        remote_root_template = profile.home or "$HOME/run-remote"
        remote_root = sshw.run(alias, f"echo {remote_root_template}").stdout.strip()
        sshw.run(alias, f"mkdir -p {sshw.quote(remote_root)}")

        remote_home = sshw.echo_env(alias, "HOME")
        venvs_root = f"{remote_home}/.venvs"

        remote_toolset_dir = sync.sync_toolset(alias)
        jobrecord.write(
            alias,
            "artifacts.json",
            json.dumps({"remote_root": remote_root, "artifacts": sync.remote_artifacts(profile)}),
        )
        baseline_hashes = sync.prepare_artifacts(alias, remote_root, remote_toolset_dir, profile, quiet=quiet)
        jobrecord.write(alias, "baseline.json", json.dumps(baseline_hashes))
        jobrecord.beat(alias)
        sync.sync_all(alias, remote_root, project_dir, profile, quiet=quiet)
        jobrecord.beat(alias)

        job = JobSpec(
            profile_name=profile_name,
            venvs=venvs,
            envvars=profile.envvars,
            env=env,
            project_root=remote_root,
            initializer=profile.initializer,
            commands=commands,
            venvs_root=venvs_root,
            log_file=f"/tmp/logs/rrr-{time.strftime('%Y%m%d-%H%M%S')}.log",
            record_dir=jobrecord.RECORD_DIR,
            system_packages=profile.system.packages,
        )
        job_json_path = jobrecord.path("job.json")
        jobrecord.write(alias, "job.json", job.model_dump_json())
        # uv run, not a bare python3 -- worker.py declares its own dependencies
        # (pydantic) via inline PEP 723 metadata, so uv builds/caches an
        # ephemeral environment for it on first use instead of requiring the
        # remote's system Python to have pydantic pre-installed.
        worker_path = sshw.quote(f"{remote_toolset_dir}/{REMOTE_PACKAGE_DIR}/worker.py")
        sshw.run(alias, f"uv run {worker_path} {sshw.quote(job_json_path)}", capture=False)
    except BaseException:
        # The job never started: the host must not stay busy with it.
        jobrecord.remove(alias)
        raise

    return follow_and_finish(alias, profile_name, remote_toolset_dir, quiet=quiet)


def list_jobs() -> int:
    """One id, <alias>:<profile>, for each job that a host with an alias in
    the ssh configuration file holds. No AWS or `oc` call is made."""
    for alias in localstate.aliases():
        profile_name = jobrecord.profile_of_quick(alias)
        if profile_name:
            print(f"{alias}:{profile_name}")
    return 0


def attach(job_id: str, *, quiet: bool) -> int:
    alias, separator, profile_name = job_id.partition(":")
    if not separator or alias not in localstate.aliases():
        print(f"ERROR: '{job_id}' is not the id of a job; `run-remote --list` prints the ids", file=sys.stderr)
        return 1
    localstate.require_key()
    held = jobrecord.read(alias, "profile")
    if held is None or held.strip() != profile_name:
        print(f"ERROR: {alias} holds no job of profile '{profile_name}'", file=sys.stderr)
        return 1
    if not jobrecord.claim(alias):
        print(f"ERROR: a local side is already attached to {job_id}", file=sys.stderr)
        return 1
    # This client's tail_watch.py and artifact.py, whatever the host has.
    remote_toolset_dir = sync.sync_toolset(alias)
    return follow_and_finish(alias, profile_name, remote_toolset_dir, quiet=quiet)


def main() -> int:
    try:
        parsed = parse_args(sys.argv[1:])
    except Usage:
        print(USAGE, file=sys.stderr)
        return 1
    quiet = bool(parsed["quiet"])
    localstate.use_ssh_config()
    try:
        if parsed["list"]:
            return list_jobs()
        if parsed["attach"] is not None:
            return attach(parsed["attach"][0], quiet=quiet)  # type: ignore[index]
        return start(parsed["profiles"][0], parsed["args"], quiet=quiet)  # type: ignore[index,arg-type]
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
