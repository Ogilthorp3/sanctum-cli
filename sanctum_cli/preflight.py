"""Can this Mac use the Rust suite or the model? The answer comes before the download.

A suite that needs a newer macOS does not start, a Mac with little memory cannot hold the
model, and a full disk stops a download of 16 GB near its end. So the install and the update
ask here first. ``SANCTUM_SKIP_PREFLIGHT=1`` skips the check for people who know better.
"""

from __future__ import annotations

import math
import os
import platform
import shutil
import subprocess
from typing import TYPE_CHECKING

from sanctum_cli import release_feed

if TYPE_CHECKING:
    from pathlib import Path

ENV_SKIP = "SANCTUM_SKIP_PREFLIGHT"
MIN_RAM_GB = 16
GB = 1_000_000_000  # as macOS and disk makers count
# The archive, the copy that is checked and the copy that is installed, all at the same time.
SUITE_BYTES = 2 * GB
# Room that macOS keeps for swap and for its own work next to a loaded model.
MODEL_MARGIN_BYTES = 10 * GB


def macos_version() -> str:
    """The version of this macOS, or ``""``.

    Not from ``platform`` first: a Python that was built long ago gets a compatibility number.
    """
    try:
        out = subprocess.run(
            ["/usr/bin/sw_vers", "-productVersion"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    return (out or "").strip() or platform.mac_ver()[0]


def still_to_download(total_bytes: int, folder: Path) -> int:
    """``total_bytes`` less what an earlier run already put into ``folder``."""
    present = 0
    if folder.is_dir():
        present = sum(p.lstat().st_size for p in folder.rglob("*") if p.is_file())
    return max(0, total_bytes - present)


def problem(
    *,
    ram_gb: int,
    download_bytes: int,
    folder: Path,
    margin_bytes: int = 0,
    suite: str = "",
    min_macos: str = "",
) -> str | None:
    """1 sentence about why this Mac cannot use the download, or ``None``.

    ``folder`` is where the files go. It does not have to exist. ``suite`` and ``min_macos``
    belong together: the tag of the Rust suite and the oldest macOS that can run it.
    """
    if os.environ.get(ENV_SKIP, "").strip().lower() in ("1", "true", "yes"):
        return None
    way_out = f"({ENV_SKIP}=1 skips this check)"

    if min_macos and (have := macos_version()) and release_feed.is_newer(min_macos, have):
        return (
            f"The Rust suite {suite} needs macOS {min_macos} or newer, "
            f"and this Mac has macOS {have} {way_out}."
        )
    if 0 < ram_gb < MIN_RAM_GB:
        return (
            f"The local brain needs {MIN_RAM_GB} GB of memory, "
            f"and this Mac has {ram_gb} GB {way_out}."
        )
    place = folder
    while not place.exists() and place != place.parent:
        place = place.parent
    need, free = download_bytes + margin_bytes, shutil.disk_usage(place).free
    if free < need:
        return (
            f"This needs {math.ceil(need / GB)} GB of free disk space "
            f"({math.ceil(download_bytes / GB)} GB for the files, the rest to work), "
            f"and this Mac has {free // GB} GB free {way_out}."
        )
    return None
