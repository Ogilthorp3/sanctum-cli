"""Sanctum Portal Browser (Door 1): isolated, allowlisted, fail-closed agent-browser lanes.

Keeps macOS TCC grants at zero for authenticated web portals (Apple Developer,
Cloudflare, GitHub, etc.). Human completes 2FA in a headed isolated Chromium
window; the agent drives CDP accessibility refs inside strict domain, loopback,
download-quarantine, content-boundary, and fail-closed audit guardrails.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from sanctum_cli.errors import LocalError, UserError

LANE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # ip-allow: RFC 6598 CGNAT block for egress guard

DEFAULT_IDLE_TIMEOUT_SECONDS = 180
MAX_IDLE_TIMEOUT_SECONDS = 1800
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

ALLOWED_UPLOAD_SUFFIXES: frozenset[str] = frozenset(
    {
        ".certsigningrequest",
        ".csr",
        ".txt",
        ".json",
        ".csv",
        ".png",
        ".jpg",
        ".jpeg",
        ".pdf",
        ".zip",
    }
)

FORBIDDEN_UPLOAD_SUFFIXES: frozenset[str] = frozenset(
    {
        ".key",
        ".pem",
        ".p8",
        ".p12",
        ".pfx",
        ".kdbx",
        ".age",
        ".sops",
        ".env",
        ".db",
        ".sqlite",
        ".der",
    }
)

FORBIDDEN_UPLOAD_MARKERS: tuple[bytes, ...] = (
    b"PRIVATE KEY-----",
    b"AGE-SECRET-KEY-",
    b"OPENSSH PRIVATE KEY",
)

# NOTE: agent-browser splits AGENT_BROWSER_ARGS on commas, so --host-resolver-rules
# must carry a single comma-free rule (AGENT_BROWSER_ALLOWED_DOMAINS + validate_url_for_lane
# already block localhost, *.local, *.internal, RFC1918, CGNAT, and DNS rebinding).
CHROME_HOST_BLOCK_RULES = "MAP *.ts.net ~NOTFOUND"

#: The lanes that ship with the program: sites that every user may need. A lane for the bank, the
#: school or the shop of one person belongs in that person's own file (see ``own_lanes``).
LANE_POLICIES: dict[str, tuple[str, ...]] = {
    "apple-dev": (
        "developer.apple.com",
        "idmsa.apple.com",
        "appleid.apple.com",
        "appstoreconnect.apple.com",
        "apple.com",
        "cdn-apple.com",
        "mzstatic.com",
    ),
    "github": (
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
    ),
    "cloudflare": (
        "dash.cloudflare.com",
        "cloudflare.com",
        "challenges.cloudflare.com",
    ),
    "google": (
        "accounts.google.com",
        "console.cloud.google.com",
        "aistudio.google.com",
    ),
}


@dataclass(frozen=True)
class BrowserActionResult:
    """Structured outcome of a single Door 1 browser command."""

    lane: str
    session: str
    action: str
    ok: bool
    stdout: str
    stderr: str
    download_dir: str
    allowed_domains: list[str]
    ephemeral: bool


def default_browser_root() -> Path:
    return Path.home() / ".sanctum" / "browser"


def own_lanes_file(*, root: Path | None = None) -> Path:
    return (root or default_browser_root()) / "my-lanes.yaml"


def own_lanes(*, root: Path | None = None) -> dict[str, tuple[str, ...]]:
    """The lanes that the user named in ``~/.sanctum/browser/my-lanes.yaml``, one lane per line.

    The file gives a lane no more than ``--allow-domain`` gives it, and ``resolve_allowed_domains``
    checks its addresses in the same way.
    """
    path = own_lanes_file(root=root)
    example = "Write one lane per line, for example: my-bank: [forms.example.com, login.example.com]"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise UserError(f"The file with your browser lanes cannot be read: {path}", fix=example) from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise UserError(f"The file with your browser lanes holds no lanes: {path}", fix=example)
    lanes: dict[str, tuple[str, ...]] = {}
    for name, value in raw.items():
        domains = [value] if isinstance(value, str) else value
        if name in LANE_POLICIES:
            raise UserError(
                f"{name!r} is a built-in browser lane, but it also stands in {path}.",
                fix="Give your lane another name, or add a site to the built-in one with --allow-domain.",
            )
        if (
            not isinstance(name, str)
            or not LANE_NAME_RE.match(name)
            or not isinstance(domains, list)
            or not domains
            or not all(isinstance(d, str) and d.strip() for d in domains)
        ):
            raise UserError(f"The browser lane {name!r} in {path} is not written right.", fix=example)
        lanes[name] = tuple(domains)
    return lanes


def default_browser_audit_log() -> Path:
    return Path.home() / ".openclaw" / "logs" / "sanctum-browser-access.jsonl"


def validate_lane_name(lane: str) -> str:
    clean = lane.strip().lower()
    if not LANE_NAME_RE.match(clean):
        raise UserError(
            f"Invalid browser lane name {lane!r}; expected lowercase slug [a-z0-9-].",
            fix="Use a built-in lane (apple-dev, github, cloudflare, google) or a short slug.",
        )
    return clean


def resolve_allowed_domains(
    lane: str, extra_domains: list[str] | None = None, *, root: Path | None = None
) -> list[str]:
    """Return deduplicated strict domain allowlist for a lane; refuse empty or wildcard."""
    base = LANE_POLICIES[lane] if lane in LANE_POLICIES else own_lanes(root=root).get(lane, ())
    merged = [d.strip().lower().lstrip(".") for d in (*base, *(extra_domains or [])) if d.strip()]
    cleaned: list[str] = []
    for dom in merged:
        if not dom or "*" in dom or "/" in dom or ":" in dom or " " in dom:
            raise UserError(f"Invalid or wildcard domain not allowed: {dom!r}")
        if dom in ("localhost", "local") or dom.endswith((".localhost", ".local", ".ts.net", ".internal")):
            raise UserError(f"Private/local domain refused in browser lane: {dom!r}")
        if dom not in cleaned:
            cleaned.append(dom)
    if not cleaned:
        raise UserError(
            f"Custom lane {lane!r} requires at least one explicit --allow-domain.",
            fix="Pass --allow-domain example.com, or use a built-in lane (apple-dev, github, cloudflare, "
            f"google), or name the lane and its sites in {own_lanes_file(root=root)}.",
        )
    return cleaned


def host_matches_allowlist(host: str, allowed_domains: list[str]) -> bool:
    """Exact domain or strict subdomain match (never matches evil-example.com)."""
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    for dom in allowed_domains:
        d = dom.strip().lower().rstrip(".")
        if h == d or h.endswith("." + d):
            return True
    return False


def is_forbidden_ip(addr: str) -> bool:
    """Block loopback, RFC1918, link-local, CGNAT/Tailscale, multicast, and reserved IPs."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return True
    ip = getattr(ip, "ipv4_mapped", None) or ip  # ::ffff:1.2.3.4 is 1.2.3.4
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NET


def validate_url_for_lane(
    url: str,
    allowed_domains: list[str],
    *,
    resolve_dns: bool = True,
) -> str:
    """Validate URL scheme, credentials, allowlist membership, and DNS resolution."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise UserError(
            f"Only https:// URLs are allowed in Sanctum Portal Browser, got scheme {parsed.scheme!r}."
        )
    if parsed.username or parsed.password:
        raise UserError("Embedded URL credentials are forbidden.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UserError("URL must include a hostname.")
    try:
        ipaddress.ip_address(host)
        raise UserError(f"Direct IP URLs are forbidden in Sanctum Portal Browser: {host}")
    except ValueError:
        pass
    if not host_matches_allowlist(host, allowed_domains):
        raise UserError(
            f"Host {host!r} is outside lane allowlist ({', '.join(allowed_domains)}).",
            fix="Use the matching lane or pass --allow-domain explicitly.",
        )
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise LocalError(f"DNS resolution failed for {host}: {exc}") from exc
        if not infos:
            raise LocalError(f"DNS returned no addresses for {host}")
        for info in infos:
            sockaddr = info[4]
            if sockaddr and is_forbidden_ip(str(sockaddr[0])):
                raise UserError(
                    f"DNS rebinding/loopback guard blocked {host} -> {sockaddr[0]}."
                )
    return url.strip()


def append_audit_event(
    *,
    lane: str,
    action: str,
    decision: str,
    detail: dict[str, Any] | None = None,
    audit_log: Path | None = None,
) -> Path:
    """Fail-closed append-only JSONL audit record (mode 0600)."""
    log_path = audit_log or default_browser_audit_log()
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "door": "sanctum-browser",
        "lane": lane,
        "action": action,
        "decision": decision,
        "pid": os.getpid(),
    }
    if detail:
        record["detail"] = detail
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            written = os.write(fd, line)
            if written != len(line):
                raise OSError("short write to audit log")
        finally:
            os.close(fd)
    except OSError as exc:
        raise LocalError(
            f"browser_audit_log_unavailable: cannot write {log_path}: {exc}",
            fix="Check disk space and permissions on ~/.openclaw/logs before running browser actions.",
        ) from exc
    return log_path


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def lane_download_dir(lane: str, *, root: Path | None = None) -> Path:
    return _ensure_private_dir((root or default_browser_root()) / "downloads" / lane)


def lane_profile_dir(lane: str, *, root: Path | None = None) -> Path:
    return _ensure_private_dir((root or default_browser_root()) / "profiles" / lane)


def lane_state_file(lane: str, *, root: Path | None = None) -> Path:
    meta_dir = _ensure_private_dir((root or default_browser_root()) / "lanes")
    return meta_dir / f"{lane}.json"


def _save_lane_meta(
    lane: str,
    *,
    allowed_domains: list[str],
    ephemeral: bool,
    download_dir: Path,
    idle_seconds: int,
    headed: bool = True,
    root: Path | None = None,
) -> None:
    meta = {
        "lane": lane,
        "session": f"sanctum-{lane}",
        "allowed_domains": allowed_domains,
        "ephemeral": ephemeral,
        "headed": headed,
        "download_dir": str(download_dir),
        "idle_seconds": idle_seconds,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    sf = lane_state_file(lane, root=root)
    sf.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    sf.chmod(0o600)


def _load_lane_meta(lane: str, *, root: Path | None = None) -> dict[str, Any]:
    sf = lane_state_file(lane, root=root)
    if not sf.is_file():
        return {}
    try:
        raw = json.loads(sf.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def build_agent_browser_env(
    lane: str,
    allowed_domains: list[str],
    *,
    download_dir: Path,
    headed: bool = True,
    ephemeral: bool = True,
    idle_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
    root: Path | None = None,
) -> dict[str, str]:
    """Construct strict environment variables for Vercel ``agent-browser``."""
    clamped_idle = max(30, min(idle_seconds, MAX_IDLE_TIMEOUT_SECONDS))
    env = dict(os.environ)
    ab_domains: list[str] = []
    for dom in allowed_domains:
        clean_dom = dom.strip().lower().rstrip(".")
        if clean_dom and clean_dom not in ab_domains:
            ab_domains.append(clean_dom)
        sub_pat = f"*.{clean_dom}"
        if clean_dom and sub_pat not in ab_domains:
            ab_domains.append(sub_pat)
    env["AGENT_BROWSER_SESSION"] = f"sanctum-{lane}"
    env["AGENT_BROWSER_ALLOWED_DOMAINS"] = ",".join(ab_domains)
    env["AGENT_BROWSER_DOWNLOAD_PATH"] = str(download_dir)
    env["AGENT_BROWSER_CONTENT_BOUNDARIES"] = "1"
    env["AGENT_BROWSER_NO_AUTO_DIALOG"] = "1"
    env["AGENT_BROWSER_IDLE_TIMEOUT_MS"] = str(clamped_idle * 1000)
    env["AGENT_BROWSER_ARGS"] = f"--host-resolver-rules={CHROME_HOST_BLOCK_RULES}"
    env.pop("AGENT_BROWSER_ALLOW_FILE_ACCESS", None)
    env.pop("AGENT_BROWSER_AUTO_CONNECT", None)
    if headed:
        env["AGENT_BROWSER_HEADED"] = "1"
    else:
        env.pop("AGENT_BROWSER_HEADED", None)
    if not ephemeral:
        env["AGENT_BROWSER_PROFILE"] = str(lane_profile_dir(lane, root=root))
    else:
        env.pop("AGENT_BROWSER_PROFILE", None)
    return env


def _agent_browser_bin() -> str:
    found = shutil.which("agent-browser")
    if not found:
        raise LocalError(
            "agent-browser binary not found on PATH.",
            fix="Install via Homebrew (`brew install agent-browser`) and run `agent-browser install`.",
        )
    return found


def _run_agent_browser(
    args: list[str],
    *,
    env: dict[str, str],
    timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    binary = _agent_browser_bin()
    try:
        return subprocess.run(
            [binary, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise LocalError(f"agent-browser command timed out after {timeout}s") from exc


def open_lane_url(
    lane: str,
    url: str,
    *,
    extra_domains: list[str] | None = None,
    headed: bool = True,
    ephemeral: bool = True,
    idle_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
    resolve_dns: bool = True,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> BrowserActionResult:
    """Open an allowlisted HTTPS URL inside an isolated Sanctum Portal Browser lane."""
    clean_lane = validate_lane_name(lane)
    allowed = resolve_allowed_domains(clean_lane, extra_domains, root=root)
    try:
        safe_url = validate_url_for_lane(url, allowed, resolve_dns=resolve_dns)
    except UserError as exc:
        append_audit_event(
            lane=clean_lane,
            action="open",
            decision="refused",
            detail={"url_host": urlparse(url).hostname or "", "reason": exc.message},
            audit_log=audit_log,
        )
        raise

    dl_dir = lane_download_dir(clean_lane, root=root)
    env = build_agent_browser_env(
        clean_lane,
        allowed,
        download_dir=dl_dir,
        headed=headed,
        ephemeral=ephemeral,
        idle_seconds=idle_seconds,
        root=root,
    )
    append_audit_event(
        lane=clean_lane,
        action="open",
        decision="allow",
        detail={
            "host": urlparse(safe_url).hostname or "",
            "headed": headed,
            "ephemeral": ephemeral,
            "allowed_domains": allowed,
        },
        audit_log=audit_log,
    )
    _save_lane_meta(
        clean_lane,
        allowed_domains=allowed,
        ephemeral=ephemeral,
        download_dir=dl_dir,
        idle_seconds=idle_seconds,
        headed=headed,
        root=root,
    )
    proc = _run_agent_browser(["open", safe_url], env=env, timeout=60)
    if proc.returncode != 0:
        raise LocalError(
            f"agent-browser open failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}"
        )
    if headed and sys.platform == "darwin" and not os.environ.get("PYTEST_CURRENT_TEST"):
        ab_browsers = Path.home() / ".agent-browser" / "browsers"
        if ab_browsers.is_dir():
            apps = sorted(ab_browsers.glob("*/Google Chrome for Testing.app"), reverse=True)
            if apps:
                subprocess.run(
                    ["/usr/bin/open", "-a", str(apps[0])],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
    return BrowserActionResult(
        lane=clean_lane,
        session=f"sanctum-{clean_lane}",
        action="open",
        ok=True,
        stdout=proc.stdout.strip(),
        stderr=proc.stderr.strip(),
        download_dir=str(dl_dir),
        allowed_domains=allowed,
        ephemeral=ephemeral,
    )


def _lane_runtime_context(
    lane: str, *, root: Path | None = None
) -> tuple[str, list[str], Path, bool, dict[str, str]]:
    clean_lane = validate_lane_name(lane)
    meta = _load_lane_meta(clean_lane, root=root)
    allowed = meta.get("allowed_domains") or resolve_allowed_domains(clean_lane, root=root)
    ephemeral = bool(meta.get("ephemeral", True))
    headed = bool(meta.get("headed", True))
    idle_seconds = int(meta.get("idle_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS))
    dl_dir = lane_download_dir(clean_lane, root=root)
    env = build_agent_browser_env(
        clean_lane,
        list(allowed),
        download_dir=dl_dir,
        headed=headed,
        ephemeral=ephemeral,
        idle_seconds=idle_seconds,
        root=root,
    )
    return clean_lane, list(allowed), dl_dir, ephemeral, env


def run_lane_action(
    lane: str,
    action: str,
    argv: list[str],
    *,
    audit_detail: dict[str, Any] | None = None,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> BrowserActionResult:
    """Execute one audited action (`snapshot`, `click`, `fill`, `check`, `select`, `close`)."""
    clean_lane, allowed, dl_dir, ephemeral, env = _lane_runtime_context(lane, root=root)
    append_audit_event(
        lane=clean_lane,
        action=action,
        decision="allow",
        detail=audit_detail or {},
        audit_log=audit_log,
    )
    proc = _run_agent_browser(argv, env=env, timeout=45)
    if proc.returncode != 0:
        raise LocalError(
            f"agent-browser {action} failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    return BrowserActionResult(
        lane=clean_lane,
        session=f"sanctum-{clean_lane}",
        action=action,
        ok=True,
        stdout=proc.stdout.strip(),
        stderr=proc.stderr.strip(),
        download_dir=str(dl_dir),
        allowed_domains=allowed,
        ephemeral=ephemeral,
    )


def validate_safe_upload_file(file_path: Path) -> tuple[Path, int, str]:
    """Fail-closed guard preventing private keys, secrets, symlinks, or special files from uploading."""
    expanded = file_path.expanduser()
    try:
        lst = os.lstat(expanded)
    except OSError as exc:
        raise UserError(f"Upload file does not exist: {expanded}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise UserError(f"Upload file must be a regular non-symlink file: {expanded}")

    resolved = expanded.resolve()
    home = Path.home().resolve()
    forbidden_roots = (
        home / ".ssh",
        home / ".gnupg",
        home / ".aws",
        home / ".config" / "gcloud",
        home / ".sanctum" / "secrets",
        home / "Library" / "Keychains",
        Path("/etc").resolve(),
    )
    for froot in forbidden_roots:
        if resolved == froot or froot in resolved.parents:
            raise UserError(f"Refusing to upload file from sensitive directory: {froot}")

    name_lower = resolved.name.lower()
    suffixes = [s.lower() for s in resolved.suffixes]
    if any(s in FORBIDDEN_UPLOAD_SUFFIXES for s in suffixes) or name_lower.startswith(".env"):
        raise UserError(f"Refusing to upload private key or secret file extension: {resolved.name}")
    ext = resolved.suffix.lower()
    if ext not in ALLOWED_UPLOAD_SUFFIXES:
        raise UserError(
            f"Unsupported upload extension {ext!r} for {resolved.name}.",
            fix=f"Allowed extensions: {', '.join(sorted(ALLOWED_UPLOAD_SUFFIXES))}",
        )

    if lst.st_size <= 0 or lst.st_size > MAX_UPLOAD_BYTES:
        raise UserError(f"Upload file size {lst.st_size} bytes is outside 1..{MAX_UPLOAD_BYTES} bounds.")

    raw = resolved.read_bytes()
    upper_probe = raw[:262_144].upper()
    for marker in FORBIDDEN_UPLOAD_MARKERS:
        if marker in upper_probe:
            raise UserError(
                f"Refusing to upload {resolved.name}: detected private key material inside file bytes."
            )

    digest = hashlib.sha256(raw).hexdigest()
    return resolved, len(raw), digest


def upload_in_lane(
    lane: str,
    ref: str,
    file_path: Path,
    *,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> tuple[BrowserActionResult, Path]:
    """Attach a strictly validated non-secret local file to a file input inside an isolated lane."""
    clean_lane = validate_lane_name(lane)
    try:
        resolved, size, sha256_hex = validate_safe_upload_file(file_path)
    except UserError as exc:
        append_audit_event(
            lane=clean_lane,
            action="upload",
            decision="refused",
            detail={"filename": file_path.name, "reason": exc.message},
            audit_log=audit_log,
        )
        raise
    res = run_lane_action(
        clean_lane,
        "upload",
        ["upload", ref, str(resolved)],
        audit_detail={"ref": ref, "filename": resolved.name, "bytes": size, "sha256": sha256_hex},
        root=root,
        audit_log=audit_log,
    )
    return res, resolved


def _quarantine_dest(
    lane: str,
    filename: str,
    *,
    allowed_suffixes: tuple[str, ...] | None = None,
    root: Path | None = None,
) -> tuple[str, str, Path]:
    clean_name = filename.strip()
    if not SAFE_FILENAME_RE.match(clean_name) or ".." in clean_name:
        raise UserError(
            f"Unsafe download filename {filename!r}; must match [A-Za-z0-9._-] with no path separators."
        )
    if allowed_suffixes is not None and not clean_name.lower().endswith(allowed_suffixes):
        raise UserError(
            f"Unsupported artifact extension for {clean_name!r}; expected {', '.join(allowed_suffixes)}."
        )
    clean_lane = validate_lane_name(lane)
    dl_dir = lane_download_dir(clean_lane, root=root)
    dest = (dl_dir / clean_name).resolve()
    if dest.parent != dl_dir.resolve():
        raise UserError("Download destination escaped quarantine directory.")
    return clean_lane, clean_name, dest


def download_in_lane(
    lane: str,
    ref: str,
    filename: str,
    *,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> tuple[BrowserActionResult, Path]:
    """Download a file strictly inside the lane's quarantined download directory."""
    clean_lane, clean_name, dest = _quarantine_dest(lane, filename, root=root)
    res = run_lane_action(
        clean_lane,
        "download",
        ["download", ref, str(dest)],
        audit_detail={"ref": ref, "filename": clean_name},
        root=root,
        audit_log=audit_log,
    )
    if dest.is_file():
        dest.chmod(0o600)
    return res, dest


def screenshot_in_lane(
    lane: str,
    filename: str,
    *,
    full_page: bool = False,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> tuple[BrowserActionResult, Path]:
    """Capture a screenshot strictly inside the lane's quarantined download directory (mode 0600)."""
    clean_lane, clean_name, dest = _quarantine_dest(
        lane, filename, allowed_suffixes=(".png", ".jpg", ".jpeg"), root=root
    )
    argv = ["screenshot", "--full", str(dest)] if full_page else ["screenshot", str(dest)]
    res = run_lane_action(
        clean_lane,
        "screenshot",
        argv,
        audit_detail={"filename": clean_name, "full_page": full_page},
        root=root,
        audit_log=audit_log,
    )
    if dest.is_file():
        dest.chmod(0o600)
    return res, dest


def pdf_in_lane(
    lane: str,
    filename: str,
    *,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> tuple[BrowserActionResult, Path]:
    """Render the current page to PDF inside the lane's quarantined download directory (mode 0600)."""
    clean_lane, clean_name, dest = _quarantine_dest(
        lane, filename, allowed_suffixes=(".pdf",), root=root
    )
    res = run_lane_action(
        clean_lane,
        "pdf",
        ["pdf", str(dest)],
        audit_detail={"filename": clean_name},
        root=root,
        audit_log=audit_log,
    )
    if dest.is_file():
        dest.chmod(0o600)
    return res, dest


def pick_listbox_option(
    lane: str,
    ref: str,
    option_text: str,
    *,
    wait_ms: int = 400,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> BrowserActionResult:
    """Open a custom ARIA/Angular Material listbox (`md-select`, `[role=listbox]`) and pick one exact option."""
    target = option_text.strip()
    if not target:
        raise UserError("Provide a non-empty option label to pick.")
    run_lane_action(lane, "scrollintoview", ["scrollintoview", ref], audit_detail={"ref": ref}, root=root, audit_log=audit_log)
    run_lane_action(lane, "click", ["click", ref], audit_detail={"ref": ref, "for": "pick"}, root=root, audit_log=audit_log)
    run_lane_action(lane, "wait", ["wait", str(max(100, min(wait_ms, 5000)))], audit_detail={"ms": wait_ms}, root=root, audit_log=audit_log)
    want_json = json.dumps(target)
    js = (
        "(function(want){"
        "const pools=["
        "Array.from(document.querySelectorAll('.md-select-menu-container.md-active md-option')),"
        "Array.from(document.querySelectorAll('[role=\"listbox\"] [role=\"option\"], [role=\"option\"]')).filter(el=>el.offsetParent!==null)"
        "];"
        "for(const opts of pools){"
        "const hit=opts.find(o=>(o.textContent||'').trim()===want);"
        "if(hit){hit.scrollIntoView({block:'center'});hit.click();return 'OK';}"
        "}"
        "return 'NOT_FOUND';"
        f"}})({want_json})"
    )
    res = run_lane_action(
        lane,
        "pick",
        ["eval", js],
        audit_detail={"ref": ref, "option_len": len(target)},
        root=root,
        audit_log=audit_log,
    )
    if "NOT_FOUND" in res.stdout:
        raise LocalError(f"Listbox option {target!r} was not found in active menu for {ref}.")
    return res


def list_lane_downloads(lane: str, *, root: Path | None = None) -> list[dict[str, Any]]:
    clean_lane = validate_lane_name(lane)
    dl_dir = lane_download_dir(clean_lane, root=root)
    items: list[dict[str, Any]] = []
    for path in sorted(dl_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.is_file():
            st = path.stat()
            items.append({"name": path.name, "path": str(path), "size": st.st_size})
    return items


def browser_doctor(*, root: Path | None = None, audit_log: Path | None = None) -> dict[str, Any]:
    """Check Door 1 readiness: agent-browser binary, doctor check, quarantine dirs, audit log."""
    binary = shutil.which("agent-browser")
    ab_ok = False
    ab_summary: dict[str, Any] = {}
    if binary:
        proc = subprocess.run(
            [binary, "doctor", "--offline", "--quick", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        try:
            parsed = json.loads(proc.stdout)
            ab_ok = bool(parsed.get("success"))
            ab_summary = parsed.get("summary") or {}
        except Exception:
            ab_ok = proc.returncode == 0
    log_path = audit_log or default_browser_audit_log()
    b_root = root or default_browser_root()
    return {
        "door": "sanctum-browser",
        "tcc_grants_required": 0,
        "agent_browser_bin": binary,
        "agent_browser_ok": ab_ok,
        "agent_browser_summary": ab_summary,
        "browser_root": str(b_root),
        "audit_log": str(log_path),
        "audit_log_exists": log_path.is_file(),
        "builtin_lanes": {k: list(v) for k, v in LANE_POLICIES.items()},
    }


def read_browser_audit(
    *,
    tail: int = 20,
    refusals_only: bool = False,
    audit_log: Path | None = None,
) -> list[dict[str, Any]]:
    """Read recent JSONL audit records from the fail-closed Door 1 log."""
    log_path = audit_log or default_browser_audit_log()
    if not log_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if refusals_only and str(obj.get("decision") or "") == "allow":
            continue
        rows.append(obj)
    limit = max(1, min(tail, 500))
    return rows[-limit:]


def browser_status(
    *,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> dict[str, Any]:
    """Summarize recorded Portal Browser lanes, quarantined files, and audit counts."""
    b_root = root or default_browser_root()
    lanes_dir = b_root / "lanes"
    dl_root = b_root / "downloads"
    recorded: list[dict[str, Any]] = []
    if lanes_dir.is_dir():
        for lf in sorted(lanes_dir.glob("*.json")):
            try:
                meta = json.loads(lf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(meta, dict):
                continue
            lane_name = str(meta.get("lane") or lf.stem)
            dl_dir = dl_root / lane_name
            dl_count = sum(1 for p in dl_dir.iterdir() if p.is_file()) if dl_dir.is_dir() else 0
            recorded.append(
                {
                    "lane": lane_name,
                    "session": str(meta.get("session") or f"sanctum-{lane_name}"),
                    "ephemeral": bool(meta.get("ephemeral", True)),
                    "updated_at": str(meta.get("updated_at") or ""),
                    "downloads": dl_count,
                    "allowed_domains": list(meta.get("allowed_domains") or []),
                }
            )
    all_rows = read_browser_audit(tail=500, refusals_only=False, audit_log=audit_log)
    refusals = sum(1 for r in all_rows if str(r.get("decision") or "") != "allow")
    return {
        "door": "sanctum-browser",
        "tcc_grants_required": 0,
        "browser_root": str(b_root),
        "lanes": recorded,
        "audit_total": len(all_rows),
        "audit_refusals": refusals,
    }


def clean_browser_lane(
    lane: str | None = None,
    *,
    root: Path | None = None,
    audit_log: Path | None = None,
) -> dict[str, Any]:
    """Remove quarantined downloads, lane metadata, and saved profiles inside browser root."""
    b_root = (root or default_browser_root()).resolve()
    targets: list[str]
    if lane is not None:
        targets = [validate_lane_name(lane)]
    else:
        found: set[str] = set()
        for sub in ("downloads", "profiles", "lanes"):
            d = b_root / sub
            if d.is_dir():
                for child in d.iterdir():
                    name = child.stem if sub == "lanes" else child.name
                    if LANE_NAME_RE.match(name):
                        found.add(name)
        targets = sorted(found)

    removed_files = 0
    cleaned_lanes: list[str] = []
    for name in targets:
        lane_touched = False
        for rel in (Path("downloads") / name, Path("profiles") / name):
            target_dir = (b_root / rel).resolve()
            if b_root not in target_dir.parents or target_dir.is_symlink():
                continue
            if target_dir.is_dir():
                for p in target_dir.rglob("*"):
                    if p.is_file() or p.is_symlink():
                        removed_files += 1
                shutil.rmtree(target_dir)
                lane_touched = True
        sf = (b_root / "lanes" / f"{name}.json").resolve()
        if b_root in sf.parents and sf.is_file() and not sf.is_symlink():
            sf.unlink()
            removed_files += 1
            lane_touched = True
        if lane_touched:
            cleaned_lanes.append(name)

    append_audit_event(
        lane=lane or "all",
        action="clean",
        decision="allow",
        detail={"cleaned_lanes": cleaned_lanes, "removed_files": removed_files},
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "cleaned_lanes": cleaned_lanes,
        "removed_files": removed_files,
        "browser_root": str(b_root),
    }


def result_to_dict(res: BrowserActionResult) -> dict[str, Any]:
    return asdict(res)
