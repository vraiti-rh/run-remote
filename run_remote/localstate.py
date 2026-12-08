"""run-remote's own files on the local machine, all under ~/.local/run-remote:
its ssh configuration file (passed to ssh with -F, so ~/.ssh is never
written), the host keys it has seen, its control sockets, and its key.
"""
from __future__ import annotations

import base64
import hashlib
import re
import subprocess
from pathlib import Path

from commands import ssh as sshw

DIR = Path.home() / ".local" / "run-remote"
SSH_CONFIG = DIR / "ssh_config"
KNOWN_HOSTS = DIR / "known_hosts"
KEY = DIR / "id_ed25519"

INSTANCE_ALIAS_RE = re.compile(r"^automanaged-(\d+)$")
POD_ALIAS_RE = re.compile(r"^ocp-(\d+)$")


def use_ssh_config() -> None:
    """Points every ssh, rsync and scp call of this process at run-remote's
    own configuration file."""
    DIR.mkdir(parents=True, exist_ok=True)
    SSH_CONFIG.touch()
    sshw.CONFIG_FILE = str(SSH_CONFIG)


def require_key() -> Path:
    """run-remote never generates its key: the person puts it there, the
    same one on every client."""
    if not KEY.is_file():
        raise RuntimeError(
            f"run-remote's ssh key is missing. Put the private key at {KEY} (mode 600); "
            "it is expected to be the same for all run-remote clients."
        )
    return KEY


def public_key() -> str:
    result = subprocess.run(
        ["ssh-keygen", "-y", "-f", str(require_key())], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def key_fingerprint() -> str:
    """Twelve hex characters of the sha256 of the public key's blob."""
    blob = base64.b64decode(public_key().split()[1])
    return hashlib.sha256(blob).hexdigest()[:12]


def _read_blocks() -> list[list[str]]:
    if not SSH_CONFIG.is_file():
        return []
    blocks: list[list[str]] = []
    for line in SSH_CONFIG.read_text(encoding="utf-8").splitlines():
        if line.startswith("Host "):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return blocks


def _write_blocks(blocks: list[list[str]]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    lines = [line for block in blocks for line in block]
    SSH_CONFIG.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _block_alias(block: list[str]) -> str:
    return block[0].split(None, 1)[1].strip()


def aliases() -> list[str]:
    return [_block_alias(block) for block in _read_blocks()]


def alias_region(alias: str) -> "str | None":
    for block in _read_blocks():
        if _block_alias(block) == alias:
            for line in block[1:]:
                stripped = line.strip()
                if stripped.startswith("# aws-region:"):
                    return stripped.split(":", 1)[1].strip()
    return None


def forget_host_key(alias: str) -> None:
    if KNOWN_HOSTS.is_file():
        subprocess.run(
            ["ssh-keygen", "-R", alias, "-f", str(KNOWN_HOSTS)], capture_output=True, check=False
        )
        Path(f"{KNOWN_HOSTS}.old").unlink(missing_ok=True)


def _put_block(alias: str, body: list[str]) -> None:
    blocks = [block for block in _read_blocks() if _block_alias(block) != alias]
    blocks.append([f"Host {alias}", *body, ""])
    _write_blocks(blocks)


def write_instance_alias(alias: str, hostname: str, region: str, user: str, *, new_host: bool) -> None:
    """new_host: a host launched just now, whose key cannot be the one a
    previous holder of this alias had."""
    if new_host:
        forget_host_key(alias)
    _put_block(
        alias,
        [
            f"    HostName {hostname}",
            f"    User {user}",
            f"    IdentityFile {KEY}",
            "    IdentitiesOnly yes",
            # Host keys are recorded under the alias, not the address:
            # addresses are recycled between instances.
            f"    HostKeyAlias {alias}",
            f"    UserKnownHostsFile {KNOWN_HOSTS}",
            "    StrictHostKeyChecking accept-new",
            "    GSSAPIAuthentication no",
            f"    # aws-region: {region}",
        ],
    )


def write_pod_alias(alias: str, user: str, proxy_command: str, *, new_host: bool) -> None:
    if new_host:
        forget_host_key(alias)
    _put_block(
        alias,
        [
            f"    User {user}",
            f"    IdentityFile {KEY}",
            "    IdentitiesOnly yes",
            f"    ProxyCommand {proxy_command}",
            # Every run-remote ssh call would otherwise pay for a new `oc exec`.
            "    ControlMaster auto",
            f"    ControlPath {DIR}/cm-%C",
            "    ControlPersist 10m",
            # Every pod of one image has the image's host key, and a
            # rebuilt image has another: recorded, but not enforced.
            f"    HostKeyAlias {alias}",
            f"    UserKnownHostsFile {KNOWN_HOSTS}",
            "    StrictHostKeyChecking no",
            "    LogLevel ERROR",
            "    GSSAPIAuthentication no",
        ],
    )


def remove_alias(alias: str) -> None:
    _write_blocks([block for block in _read_blocks() if _block_alias(block) != alias])
    forget_host_key(alias)
