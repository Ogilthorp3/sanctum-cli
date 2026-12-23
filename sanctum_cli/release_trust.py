"""Which downloads the CLI accepts as a Sanctum release.

The update feed gives the address and the hash of a release together. So the hash proves only
that the file matches the feed. The two checks here do not depend on the feed:

1. The address is a release file of one of our own GitHub repositories.
2. Every program in the Rust suite is signed by our Apple Developer team.
"""

from __future__ import annotations

import subprocess
import sys
import urllib.parse
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

RELEASE_TEAM_ID = "GJ994MN2YF"
RELEASE_PATHS = (
    "/sanctum-haus/homebrew-sanctum/releases/download/",
    "/ogilthorp3/homebrew-sanctum/releases/download/",  # the repo's place before 2026-12
)
# GitHub sends a release download on to one of these hosts. They are never a valid start.
REDIRECT_HOSTS = frozenset(
    {"objects.githubusercontent.com", "release-assets.githubusercontent.com"}
)
# The only file types in the suite that are data. Everything else must be a signed program.
DATA_SUFFIXES = (".metallib", ".safetensors", ".txt", ".json")
_MACH_O_MAGIC = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
_REQUIREMENT = f'=anchor apple generic and certificate leaf[subject.OU] = "{RELEASE_TEAM_ID}"'

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def is_release_url(
    url: str,
    *,
    redirected: bool = False,
    extra_hosts: frozenset[str] = frozenset(),
) -> bool:
    """True when ``url`` is a release file of our own repositories.

    ``redirected`` is for the final address of a download that started at a valid one.
    ``extra_hosts`` is for tests with their own feed."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in extra_hosts or (redirected and host in REDIRECT_HOSTS):
        return True
    path = parsed.path.lower()
    if host != "github.com" or ".." in path or "%" in path or "\\" in path or "//" in path:
        return False
    return path.startswith(RELEASE_PATHS)


def require_signed_suite(
    folder: Path, names: Iterable[str], *, run: Runner = subprocess.run
) -> None:
    """Raise ValueError unless every program in ``folder`` is signed by our team.

    A file that is neither data nor a Mac program is refused too: a script cannot carry a
    signature that we can check."""
    if sys.platform != "darwin":
        msg = "the Rust suite can only be checked and installed on a Mac"
        raise ValueError(msg)
    checked = 0
    for name in names:
        if name.endswith(DATA_SUFFIXES):
            continue
        path = folder / name
        with path.open("rb") as fh:
            magic = fh.read(4)
        if magic not in _MACH_O_MAGIC:
            msg = f"refusing the Rust suite: {name} is not a Mac program"
            raise ValueError(msg)
        result = run(
            ["/usr/bin/codesign", "--verify", "--strict", "-R", _REQUIREMENT, str(path)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0:
            msg = f"refusing the Rust suite: {name} is not signed by team {RELEASE_TEAM_ID}"
            raise ValueError(msg)
        checked += 1
    if checked == 0:
        msg = "refusing the Rust suite: it holds no program"
        raise ValueError(msg)
