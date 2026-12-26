"""The token that the local services of this Mac ask for: chitti, thalamus, the local memory.

``sanctum haus install`` writes 1 token per Mac, and a call without it gets a 401. The order here
is the order in which the services themselves look for it.
"""

from __future__ import annotations

import os
import urllib.parse
import urllib.request
from pathlib import Path

_TOKEN = ("SANCTUM_CONTROL_PLANE_IPC_TOKEN", "SANCTUM_CONTROL_PLANE_TOKEN")
_TOKEN_FILE = ("SANCTUM_CONTROL_PLANE_IPC_TOKEN_FILE", "SANCTUM_CONTROL_PLANE_TOKEN_FILE")
_THIS_MAC = {"127.0.0.1", "::1", "localhost"}


def _from_the_shell(names: tuple[str, ...]) -> str | None:
    return next((value for name in names if (value := os.environ.get(name, "").strip())), None)


def token() -> str | None:
    """The token of this Mac, or None when there is none."""
    if said := _from_the_shell(_TOKEN):
        return said
    path = _from_the_shell(_TOKEN_FILE)
    try:
        file = Path(path) if path else Path.home() / ".sanctum" / "secrets" / "control-plane-ipc.token"
        return file.read_text(encoding="utf-8").strip() or None
    except (OSError, ValueError, RuntimeError):  # no file, not text, no home folder
        return None


def headers(url: str) -> dict[str, str]:
    """The header for a call to ``url``. Another machine never gets the token of this Mac."""
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return {}
    known = token() if host in _THIS_MAC else None
    return {"Authorization": f"Bearer {known}"} if known else {}


def call(url: str, body: bytes | None = None, *, timeout: float) -> bytes:
    """Ask a local service, and return its answer. ``body`` is JSON for it.

    Never through a proxy of the shell: it does not reach the 127.0.0.1 of this Mac, and it would
    read the token.
    """
    request = urllib.request.Request(url, data=body, headers=headers(url))
    if body is not None:
        request.add_header("Content-Type", "application/json")
    straight = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with straight.open(request, timeout=timeout) as answer:
        return bytes(answer.read())
