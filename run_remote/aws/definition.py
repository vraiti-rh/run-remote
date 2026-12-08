"""AMI definitions (spec §8.4): a directory that says how an image is built.

    build.sh      builds the image on an instance
    build-id.sh   prints the build-id, which identifies the definition's images
    config.yaml   from: {owner, name, user}, rootVolumeSize, maxReboots
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

# The definitions that ship with run-remote: a bare name for `ami` is one of these.
SHIPPED_DIR = Path(__file__).resolve().parents[2] / "ami"
# The one image that a pod image is the counterpart of.
POD_COUNTERPART = "rhel-10-cuda"

BUILD_SCRIPT = "build.sh"
BUILD_ID_SCRIPT = "build-id.sh"
CONFIG_FILE = "config.yaml"


@dataclass(frozen=True)
class Definition:
    """One AMI definition, with the build-id that its build-id.sh printed."""

    # What the profile wrote for `ami`.
    ami: str
    path: Path
    owner: str
    # A name pattern for the stock image; the newest match is used.
    name: str
    user: str
    root_volume_size: int
    max_reboots: int
    build_id: str

    @property
    def shipped_name(self) -> "str | None":
        """The bare name of a definition that ships with run-remote."""
        return self.ami if "/" not in self.ami else None

    @property
    def label(self) -> str:
        """A short name for messages and for the names of AWS resources."""
        return self.path.name


def resolve(ami: str) -> Path:
    """A value with no "/" names a shipped definition; any other is a path
    relative to the current directory of the run-remote process."""
    path = SHIPPED_DIR / ami if "/" not in ami else Path(ami)
    if not path.is_dir():
        raise RuntimeError(f"ami '{ami}': no AMI definition at {path}")
    for name in (BUILD_SCRIPT, BUILD_ID_SCRIPT, CONFIG_FILE):
        if not (path / name).is_file():
            raise RuntimeError(f"ami '{ami}': the definition at {path} has no {name}")
    return path.resolve()


def compute_build_id(path: Path) -> str:
    """Runs build-id.sh on this machine, in the definition's directory."""
    result = subprocess.run(
        ["bash", BUILD_ID_SCRIPT], cwd=path, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{path / BUILD_ID_SCRIPT} failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    lines = result.stdout.strip().splitlines()
    if len(lines) != 1 or not lines[0].strip():
        raise RuntimeError(f"{path / BUILD_ID_SCRIPT} must print the build-id as one line")
    return lines[0].strip()


def load(ami: str) -> Definition:
    path = resolve(ami)
    config = yaml.safe_load((path / CONFIG_FILE).read_text(encoding="utf-8")) or {}
    try:
        source = config["from"]
        owner, name, user = str(source["owner"]), str(source["name"]), str(source["user"])
        root_volume_size = int(config["rootVolumeSize"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            f"{path / CONFIG_FILE}: needs `from: {{owner, name, user}}` and `rootVolumeSize` ({exc})"
        ) from exc
    max_reboots = int(config.get("maxReboots", 0))
    unknown = set(config) - {"from", "rootVolumeSize", "maxReboots"}
    if unknown:
        raise RuntimeError(f"{path / CONFIG_FILE}: unknown key(s) {', '.join(sorted(unknown))}")
    return Definition(
        ami=ami,
        path=path,
        owner=owner,
        name=name,
        user=user,
        root_volume_size=root_volume_size,
        max_reboots=max_reboots,
        build_id=compute_build_id(path),
    )
