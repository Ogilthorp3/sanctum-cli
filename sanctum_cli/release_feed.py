"""The update feed: which releases are the newest, or 1 clear reason why that is not known.

An update must not guess. When the feed does not answer, or names something that this program
cannot use, the caller gets a :class:`FeedError`, and its text is made for the user. Tags are
compared as numbers, so ``rust-v1.0.9`` is older than ``rust-v1.0.12``.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from sanctum_cli import hive_pulse

TIMEOUT_S = 10.0
# Python refuses to read a number of more than 4300 digits, so a part has 9 at most.
_TAG_RE = re.compile(r"(?:[a-z]+-)?v?([0-9]{1,9}(?:\.[0-9]{1,9})*)")


class FeedError(RuntimeError):
    """The update feed gave no usable answer."""


def read(*, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """The content of the feed. Raises :class:`FeedError` when there is none."""
    url = f"{hive_pulse._endpoint()}/latest.json"
    try:
        with httpx.Client(timeout=TIMEOUT_S, transport=transport) as client:
            response = client.get(url)
    except Exception as exc:  # whatever went wrong, the user must read it
        raise FeedError(f"the update feed {url} did not answer ({exc})") from exc
    if response.status_code != 200:
        raise FeedError(f"the update feed {url} answered with HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise FeedError(f"the answer of the update feed {url} is not readable") from exc
    if not isinstance(data, dict):
        raise FeedError(f"the answer of the update feed {url} is not readable")
    return data


def number(tag: str) -> tuple[int, ...]:
    """The version number in a tag like ``rust-v1.0.12`` or ``dragon-3``, or ``()``."""
    match = _TAG_RE.fullmatch(tag.strip())
    if match is None:
        return ()
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:  # 1.0 and 1.0.0 are the same version
        parts.pop()
    return tuple(parts)


def is_newer(tag: str, than: str) -> bool:
    return number(tag) > number(than)
