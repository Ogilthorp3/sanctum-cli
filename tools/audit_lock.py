#!/usr/bin/env python3
"""Fail when a package in ``uv.lock`` has a known security problem.

The answer comes from the GitHub advisory list. No answer is a failure, not a pass. So the
first question is about an old package that is on the list for sure. When that one does not
come back, the check itself is broken, and it says so.

Usage: python3 tools/audit_lock.py [uv.lock]
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API = "https://api.github.com/advisories"
KNOWN_BAD = ("certifi", "2022.12.7")  # CVE-2023-37920
BATCH = 50
TIMEOUT_S = 30


class AuditError(RuntimeError):
    """The list gave no usable answer, so nothing is known about the packages."""


def locked(lock: Path) -> list[tuple[str, str]]:
    """Name and version of every package in the lock file that comes from a registry."""
    data = tomllib.loads(lock.read_text(encoding="utf-8"))
    found = {
        (str(p["name"]), str(p["version"]))
        for p in data.get("package", [])
        if "registry" in p.get("source", {})
    }
    if not found:
        raise AuditError(f"no packages in {lock}")
    return sorted(found)


def _get(url: str) -> tuple[Any, str | None]:
    """The JSON at ``url`` and the address of the next page, if there is one."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "lock-file-audit"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            body = json.load(response)
            link = response.headers.get("Link") or ""
    except (OSError, ValueError) as exc:
        raise AuditError(f"no answer from {API}: {exc}") from exc
    following = re.search(r'<([^>]+)>;\s*rel="next"', link)
    return body, following.group(1) if following else None


def advisories(packages: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Every advisory of the list that touches one of ``packages``."""
    found: list[dict[str, Any]] = []
    for kind in ("reviewed", "malware"):
        for start in range(0, len(packages), BATCH):
            query = {
                "type": kind,
                "ecosystem": "pip",
                "affects": ",".join(f"{n}@{v}" for n, v in packages[start : start + BATCH]),
                "per_page": "100",
            }
            url: str | None = f"{API}?{urllib.parse.urlencode(query)}"
            while url:
                body, url = _get(url)
                if not isinstance(body, list):
                    raise AuditError(f"{API} did not answer with a list")
                found += [a for a in body if not a.get("withdrawn_at")]
    return found


def _line(advisory: dict[str, Any], names: set[str]) -> str:
    fixes = sorted(
        {
            f"{v['package']['name']} {v.get('first_patched_version') or '(no fix yet)'}"
            for v in advisory.get("vulnerabilities") or []
            if v.get("package", {}).get("name", "").lower() in names
        }
    )
    return (
        f"{advisory.get('severity', '?'):<9} {advisory.get('ghsa_id', '?')}  "
        f"fixed in: {', '.join(fixes) or '?'}  {advisory.get('html_url', '')}"
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    lock = Path(args[0]) if args else Path(__file__).resolve().parents[1] / "uv.lock"
    try:
        packages = locked(lock)
        if not advisories([KNOWN_BAD]):
            raise AuditError(
                f"the list does not know {KNOWN_BAD[0]} {KNOWN_BAD[1]}, which is unsafe for sure"
            )
        found = advisories(packages)
    except (AuditError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"check did not run: {exc}", file=sys.stderr)
        return 2
    if found:
        print(f"{len(found)} known problem(s) in {lock.name}:")
        for advisory in found:
            print("  " + _line(advisory, {name for name, _ in packages}))
        print("Raise a package with: uv lock --upgrade-package NAME")
        return 1
    print(f"{len(packages)} packages in {lock.name}: no known problem")
    return 0


if __name__ == "__main__":
    sys.exit(main())
