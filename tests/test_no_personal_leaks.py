"""The repository must hold no private network name, no home folder and no hardware address."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_SKIP_SUFFIXES = frozenset({
    ".crt", ".key", ".pem", ".p12", ".der",
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp",
    ".pyc", ".pyo", ".so", ".dylib", ".whl", ".tar", ".gz", ".zip",
})
_SCAN_ROOTS = (
    "sanctum_cli", "deploy", "tests", "tools", "docs",
    "README.md", "pyproject.toml", "CHANGELOG.md", "SECURITY.md", ".github",
)

# Only shapes stand here, never a value: this file is public.
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private network", re.compile(r"\btail(?!0{6}\b|1a2b3c\b)[0-9a-f]{6}\b", re.I)),
    ("home folder", re.compile(r"/Users/(?!(?:operator|sanctum|alice|bob|zoe)\b)[a-z]", re.I)),
    # Each hardware address that is not one of the usual examples.
    ("hardware address", re.compile(
        r"(?<![0-9a-f:])"
        r"(?!02:00:00|00:00:5e|aa:bb:cc|11:22:33:44|00:11:22:33|cc:dd:ee|a4:83:e7:11:22|ff:ff:ff)"
        r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}(?![0-9a-f:])", re.I
    )),
)

_CGNAT_IP_RE = re.compile(r"\b(100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b")
_CGNAT_CIDR_RE = re.compile(r"\b100\.64\.0\.0/10\b")


def _tracked_files() -> list[Path]:
    if (REPO_ROOT / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        )
        paths = [
            REPO_ROOT / rel
            for rel in proc.stdout.decode("utf-8").split("\0")
            if rel
        ]
        self_path = Path(__file__).resolve()
        if self_path not in paths:
            paths.append(self_path)
    else:
        paths = []
        for entry in _SCAN_ROOTS:
            target = REPO_ROOT / entry
            if target.is_file():
                paths.append(target)
            elif target.is_dir():
                paths.extend(p for p in target.rglob("*") if p.is_file())
    return [
        p for p in sorted(paths)
        if p.is_file()
        and p.suffix.lower() not in _SKIP_SUFFIXES
        and "__pycache__" not in p.parts
    ]


def _scan_text(text: str, rel: str) -> list[str]:
    hits: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pat in _FORBIDDEN_PATTERNS:
            if pat.search(line):
                hits.append(f"{rel}:{lineno}: {label}")
        stripped = _CGNAT_CIDR_RE.sub("", line)
        for m in _CGNAT_IP_RE.finditer(stripped):
            ip = m.group(1)
            if not ip.startswith("100.64.0."):
                hits.append(f"{rel}:{lineno}: address in a private network {ip}")
    return hits


def test_repo_has_no_personal_leaks() -> None:
    violations: list[str] = []
    for path in _tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(_scan_text(text, rel))
    assert not violations, "These lines hold data of a real home:\n" + "\n".join(violations)


def test_leak_scanner_catches_patterns_and_allows_placeholders() -> None:
    # In 2 pieces, so that the test above does not find its own examples.
    sample_bad = "\n".join([
        "host=hub." + "tail" + "5f6e7d.ts.net",
        "path=/Users/" + "somebody/Projects",
        "ip=100.99." + "1.1",
        "mac=3c:22:fb:" + "12:34:56",
    ])
    hits = _scan_text(sample_bad, "synthetic.py")
    assert [h.split(": ", 1)[1].split(" 100.")[0] for h in hits] == [
        "private network", "home folder", "address in a private network", "hardware address",
    ]

    sample_ok = "\n".join([
        "cidr = '100.64.0.0/10'",
        "peer = '100.64.0.5'",
        "dns = 'home.tailnet-abc.ts.net'",
        "mac = '02:00:00:00:00:01'",
        "home = '/Users/operator/.sanctum'",
    ])
    assert _scan_text(sample_ok, "clean.py") == []
