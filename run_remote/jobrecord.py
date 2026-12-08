"""The job record a host holds (spec §7.7), handled from the local side
over ssh with plain shell, so that it works before the toolset is on the
host.

The record is a directory. It exists from the moment a run selects the
host until a local side has pushed the job's changed remote artifacts and
copied its logs; a host that has it is busy. Its files:

  profile          the job's profile name
  artifacts.json   the project root and the remote artifacts of the profile
  baseline.json    the artifacts' content hashes after the pull
  job.json         the job description the worker runs from
  exit_code        the job's exit code, once the job has ended
  attached/beat    exists while a local side is attached; its modification
                   time is refreshed while that local side is alive
"""
from __future__ import annotations

import subprocess

from commands import ssh as sshw

RECORD_DIR = "/tmp/run-remote-job"
# A local side that has not refreshed its attachment for this long is gone.
ATTACH_STALE_SECONDS = 30

_CLAIM = f"""
d={RECORD_DIR}/attached
if mkdir "$d" 2>/dev/null; then touch "$d/beat"; echo ok
elif [ $(( $(date +%s) - $(stat -c %Y "$d/beat" 2>/dev/null || echo 0) )) -gt {ATTACH_STALE_SECONDS} ]; then
  touch "$d/beat"; echo ok
else echo refused
fi
"""


def path(name: str) -> str:
    return f"{RECORD_DIR}/{name}"


def create(alias: str, profile_name: str) -> bool:
    """Makes the host busy with a job of this profile, attached to by this
    local side. False if the host already holds a record: mkdir is atomic,
    so of two runs that select one host, one gets it."""
    command = (
        f"mkdir {RECORD_DIR} 2>/dev/null && printf %s {sshw.quote(profile_name)} > {path('profile')} "
        f"&& mkdir {path('attached')} && touch {path('attached/beat')}"
    )
    return sshw.run(alias, command, check=False).returncode == 0


def is_busy(alias: str) -> bool:
    return sshw.test_path(alias, RECORD_DIR, kind="d")


def read(alias: str, name: str) -> "str | None":
    return sshw.read_remote_file(alias, path(name), default=None)


def write(alias: str, name: str, text: str) -> None:
    sshw.run(alias, f"cat > {sshw.quote(path(name))}", input=text)


def claim(alias: str) -> bool:
    """Attaches this local side to the host's job. Refused while another
    local side is attached and alive."""
    return sshw.run(alias, _CLAIM).stdout.strip().endswith("ok")


def beat(alias: str) -> None:
    sshw.run(alias, f"touch {path('attached/beat')}", check=False)


def release(alias: str) -> None:
    """Detaches without finishing, so that another local side can attach at once."""
    sshw.run(alias, f"rm -rf {path('attached')}", check=False)


def remove(alias: str) -> None:
    sshw.run(alias, f"rm -rf {RECORD_DIR}", check=False)


def profile_of_quick(alias: str) -> "str | None":
    """The profile of the job the host holds, or None when it holds none
    or cannot be reached within a few seconds."""
    result = subprocess.run(
        [*sshw.base_argv(), "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", alias, f"cat {path('profile')} 2>/dev/null"],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() or None if result.returncode == 0 else None
