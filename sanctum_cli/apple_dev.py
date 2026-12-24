"""Apple Developer, iOS provisioning, App Store Connect API, and APNs toolkit.

Pure, testable service layer behind ``sanctum apple``. Uses native macOS
developer tools (``xcodegen``, ``xcodebuild``, ``xcrun devicectl``,
``xcrun notarytool``, ``security``, ``codesign``) plus cross-platform EC P-256
ES256 JWT signing via ``cryptography`` and HTTP via ``httpx``.
"""

from __future__ import annotations

import base64
import contextlib
import grp
import hashlib
import json
import os
import plistlib
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from sanctum_cli import browser_lane
from sanctum_cli.errors import LocalError, NetworkError, ProviderError, UserError
from sanctum_cli.keychain import ask as ask_keychain
from sanctum_cli.keychain import must_be_open as keychain_must_be_open

ASC_API_BASE = "https://api.appstoreconnect.apple.com/v1"
DEFAULT_FORCE_FLOW_URL = "http://127.0.0.1:4077"
DEFAULT_BUNDLE_ID = "fyi.sanctum.screen"
APNS_KEY_ID_RE = re.compile(r"^[A-Z0-9]{10}$")
AUTHKEY_FILENAME_RE = re.compile(r"^AuthKey_([A-Z0-9]{10})\.p8$", re.IGNORECASE)
TEAM_ID_RE = re.compile(r"^[A-Z0-9]{10}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
IDENTITY_LINE_RE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"([^"]+)"')
TEAM_IN_IDENTITY_RE = re.compile(r"\(([A-Z0-9]{10})\)\s*$")


@dataclass(frozen=True)
class SignIdentity:
    """One valid code-signing identity from the macOS login keychain."""

    sha1: str
    name: str
    kind: str
    team_or_member_id: str | None


@dataclass(frozen=True)
class ProvisioningProfile:
    """Parsed metadata from one local ``.mobileprovision`` file."""

    path: str
    name: str
    app_id: str
    team_id: str
    family_controls: bool
    aps_environment: str | None
    keychain_groups: list[str]
    app_groups: list[str]
    device_count: int
    expiration: str | None


@dataclass(frozen=True)
class IosDevice:
    """One physical Apple device reported by ``xcrun devicectl``."""

    udid: str
    name: str
    model: str
    platform: str
    os_version: str
    state: str


@dataclass(frozen=True)
class AscConfig:
    """App Store Connect REST API v1 credentials."""

    issuer_id: str
    key_id: str
    key_path: Path
    team_id: str | None = None


@dataclass(frozen=True)
class ApnsInstallResult:
    """Outcome of installing an Apple APNs ``.p8`` key for Force Flow."""

    key_id: str
    team_id: str
    bundle_id: str
    default_env: str
    p8_dest: str
    config_path: str
    apns_verified: bool
    source_removed: bool
    engine_ready: bool
    engine_status: str


def default_secrets_dir() -> Path:
    return Path.home() / ".sanctum" / "secrets"


def default_asc_config_path() -> Path:
    return default_secrets_dir() / "apple-asc.json"


def default_apns_config_path() -> Path:
    return default_secrets_dir() / "apns-screen-time.json"


def default_profiles_dir() -> Path:
    return Path.home() / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles"


def default_sanctum_screen_source() -> Path:
    return Path.home() / "Projects" / "sanctum-screen-time" / "ios" / "SanctumScreen"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _is_world_readable(path: Path) -> bool:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return True
    return bool(mode & 0o004)


def _run(
    argv: list[str],
    *,
    timeout: int = 30,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LocalError(
            f"Required binary not found: {argv[0]}",
            fix="Install Xcode Command Line Tools or Homebrew dependency.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise LocalError(f"Command timed out after {timeout}s: {' '.join(argv[:3])}") from exc


# ── Local macOS signing, Xcode, profiles, devices ─────────────────────


def parse_signing_identities(output: str) -> list[SignIdentity]:
    """Parse ``security find-identity -v -p codesigning`` stdout."""
    results: list[SignIdentity] = []
    for line in output.splitlines():
        match = IDENTITY_LINE_RE.match(line)
        if not match:
            continue
        sha1, name = match.group(1), match.group(2)
        if name.startswith("Developer ID Application:"):
            kind = "developer_id"
        elif name.startswith("Apple Development:"):
            kind = "apple_development"
        elif name.startswith("Apple Distribution:"):
            kind = "apple_distribution"
        else:
            kind = "other"
        team_match = TEAM_IN_IDENTITY_RE.search(name)
        results.append(
            SignIdentity(
                sha1=sha1,
                name=name,
                kind=kind,
                team_or_member_id=team_match.group(1) if team_match else None,
            )
        )
    return results


def list_signing_identities() -> list[SignIdentity]:
    proc = _run(["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"], timeout=10)
    if proc.returncode != 0:
        return []
    return parse_signing_identities(proc.stdout)


def detect_team_id() -> str | None:
    """Detect the Apple Developer Team ID from Xcode prefs or Developer ID cert."""
    proc = _run(
        [
            "/usr/bin/defaults",
            "read",
            "com.apple.dt.Xcode",
            "IDEProvisioningTeamManagerLastSelectedTeamID",
        ],
        timeout=5,
    )
    if proc.returncode == 0:
        candidate = proc.stdout.strip()
        if TEAM_ID_RE.match(candidate):
            return candidate
    for ident in list_signing_identities():
        if ident.kind == "developer_id" and ident.team_or_member_id:
            return ident.team_or_member_id
    return None


def list_xcode_accounts() -> list[str]:
    proc = _run(
        [
            "/usr/bin/defaults",
            "read",
            "com.apple.dt.Xcode",
            "DVTDeveloperAccountManagerAppleIDLists",
        ],
        timeout=5,
    )
    if proc.returncode != 0:
        return []
    return sorted(set(re.findall(r'username\s*=\s*"([^"]+)"', proc.stdout)))


def parse_provisioning_plist(xml_bytes: bytes, path: Path) -> ProvisioningProfile:
    """Parse decoded XML plist bytes from a ``.mobileprovision`` CMS envelope."""
    data = plistlib.loads(xml_bytes)
    ent = data.get("Entitlements") or {}
    teams = data.get("TeamIdentifier") or []
    team_id = str(teams[0]) if teams else str(ent.get("com.apple.developer.team-identifier") or "")
    exp = data.get("ExpirationDate")
    exp_iso = exp.isoformat() if hasattr(exp, "isoformat") else (str(exp) if exp else None)
    devices = data.get("ProvisionedDevices") or []
    return ProvisioningProfile(
        path=str(path),
        name=str(data.get("Name") or path.stem),
        app_id=str(ent.get("application-identifier") or ""),
        team_id=team_id,
        family_controls=bool(ent.get("com.apple.developer.family-controls")),
        aps_environment=(
            str(ent["aps-environment"]) if ent.get("aps-environment") is not None else None
        ),
        keychain_groups=[str(x) for x in (ent.get("keychain-access-groups") or [])],
        app_groups=[str(x) for x in (ent.get("com.apple.security.application-groups") or [])],
        device_count=len(devices) if isinstance(devices, list) else 0,
        expiration=exp_iso,
    )


def inspect_provisioning_profiles(
    profiles_dir: Path | None = None,
) -> list[ProvisioningProfile]:
    """Read all local Xcode ``.mobileprovision`` profiles via ``security cms -D``."""
    root = profiles_dir or default_profiles_dir()
    if not root.is_dir():
        return []
    found: list[ProvisioningProfile] = []
    for path in sorted(root.glob("*.mobileprovision")):
        proc = subprocess.run(
            ["/usr/bin/security", "cms", "-D", "-i", str(path)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            continue
        try:
            found.append(parse_provisioning_plist(proc.stdout, path))
        except Exception:
            continue
    return found


def check_notary_profile(profile: str = "sanctum") -> dict[str, Any]:
    """Verify whether an ``xcrun notarytool`` keychain profile is active."""
    proc = _run(
        ["/usr/bin/xcrun", "notarytool", "history", "--keychain-profile", profile],
        timeout=12,
    )
    ok = proc.returncode == 0 and "Successfully received submission history" in proc.stdout
    return {
        "profile": profile,
        "ready": ok,
        "detail": "ok" if ok else (proc.stderr.strip() or proc.stdout.strip())[:160],
    }


def parse_devicectl_json(payload: dict[str, Any]) -> list[IosDevice]:
    """Extract physical iOS/iPadOS/visionOS devices from ``devicectl --json-output``."""
    devices_raw = (payload.get("result") or {}).get("devices") or []
    out: list[IosDevice] = []
    for item in devices_raw:
        if not isinstance(item, dict):
            continue
        hw = item.get("hardwareProperties") or {}
        if str(hw.get("reality") or "").lower() != "physical":
            continue
        props = item.get("deviceProperties") or {}
        conn = item.get("connectionProperties") or {}
        udid = str(hw.get("udid") or item.get("identifier") or "").strip()
        if not udid:
            continue
        out.append(
            IosDevice(
                udid=udid,
                name=str(props.get("name") or "Unknown Device"),
                model=str(hw.get("marketingName") or hw.get("productType") or "Apple Device"),
                platform=str(hw.get("platform") or "iOS"),
                os_version=str(props.get("osVersionNumber") or ""),
                state=str(conn.get("tunnelState") or conn.get("pairingState") or "unknown"),
            )
        )
    return out


def list_ios_devices() -> list[IosDevice]:
    """List physical Apple devices visible to ``xcrun devicectl``."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        proc = _run(
            ["/usr/bin/xcrun", "devicectl", "list", "devices", "--json-output", str(tmp_path)],
            timeout=15,
        )
        if proc.returncode != 0 or not tmp_path.is_file():
            return []
        raw = json.loads(tmp_path.read_text(encoding="utf-8"))
        return parse_devicectl_json(raw)
    except (OSError, json.JSONDecodeError):
        return []
    finally:
        tmp_path.unlink(missing_ok=True)


def install_ios_app(app_path: Path, udid: str) -> str:
    """Install a signed ``.app`` bundle onto a physical iOS device via ``devicectl``."""
    if not app_path.is_dir():
        raise LocalError(f"App bundle not found: {app_path}")
    proc = _run(
        ["/usr/bin/xcrun", "devicectl", "device", "install", "app", "--device", udid, str(app_path)],
        timeout=120,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise LocalError(
            f"devicectl install failed (rc={proc.returncode}): {detail}",
            fix="Unlock the iPhone, tap Trust This Computer, and ensure Developer Mode is enabled.",
        )
    return proc.stdout.strip()


# ── Crypto: EC P-256 .p8 validation & ES256 JWT minting ───────────────


def validate_p8_key(p8_path: Path) -> ec.EllipticCurvePrivateKey:
    """Load and validate an Apple ES256 (P-256) ``.p8`` private key."""
    if not p8_path.is_file():
        raise UserError(f"Key file not found: {p8_path}")
    try:
        raw = p8_path.read_bytes()
        key = serialization.load_pem_private_key(raw, password=None)
    except Exception as exc:
        raise UserError(f"Invalid PEM private key at {p8_path}: {exc}") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise UserError(
            f"Expected an EC P-256 (ES256) .p8 key at {p8_path}, got {type(key).__name__}"
        )
    # Smoke-sign a test payload to confirm usability.
    sig = key.sign(b"sanctum-p8-check", ec.ECDSA(hashes.SHA256()))
    r_val, s_val = utils.decode_dss_signature(sig)
    _ = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    return key


def mint_es256_jwt(
    key_path: Path,
    key_id: str,
    issuer_id: str,
    *,
    audience: str | None = "appstoreconnect-v1",
    ttl_seconds: int = 900,
    now_ts: int | None = None,
) -> str:
    """Mint a signed ES256 JWT for App Store Connect API or APNs."""
    key = validate_p8_key(key_path)
    now = int(time.time()) if now_ts is None else int(now_ts)
    header_obj = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    claims_obj: dict[str, Any] = {"iss": issuer_id, "iat": now}
    if audience:
        claims_obj["exp"] = now + ttl_seconds
        claims_obj["aud"] = audience

    header_b64 = _b64url(json.dumps(header_obj, separators=(",", ":")).encode("utf-8"))
    claims_b64 = _b64url(json.dumps(claims_obj, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")

    der_sig = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = utils.decode_dss_signature(der_sig)
    raw_rs = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    return f"{header_b64}.{claims_b64}.{_b64url(raw_rs)}"


# ── App Store Connect REST API v1 ─────────────────────────────────────


def save_asc_config(
    *,
    issuer_id: str,
    key_id: str,
    p8_path: Path,
    team_id: str | None = None,
    config_path: Path | None = None,
) -> AscConfig:
    """Validate and save App Store Connect API credentials with mode 0600."""
    issuer = issuer_id.strip()
    kid = key_id.strip().upper()
    if not UUID_RE.match(issuer):
        raise UserError(f"issuer_id must be a UUID, got {issuer_id!r}")
    if not APNS_KEY_ID_RE.match(kid):
        raise UserError(f"key_id must be 10 alphanumeric characters, got {key_id!r}")
    resolved_p8 = p8_path.expanduser().resolve()
    validate_p8_key(resolved_p8)
    if _is_world_readable(resolved_p8):
        resolved_p8.chmod(0o600)

    dest = config_path or default_asc_config_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "issuer_id": issuer,
        "key_id": kid,
        "key_path": str(resolved_p8),
        "team_id": team_id or detect_team_id(),
    }
    dest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    dest.chmod(0o600)
    return AscConfig(
        issuer_id=issuer,
        key_id=kid,
        key_path=resolved_p8,
        team_id=payload["team_id"],
    )


def load_asc_config(config_path: Path | None = None) -> tuple[AscConfig | None, str | None]:
    """Load App Store Connect credentials safely; refuse world-readable files."""
    path = config_path or default_asc_config_path()
    if not path.is_file():
        return None, "not_configured"
    if _is_world_readable(path):
        return None, "secret_world_readable"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "invalid_json"
    if not isinstance(raw, dict):
        return None, "invalid_json"
    issuer = str(raw.get("issuer_id") or "").strip()
    kid = str(raw.get("key_id") or "").strip()
    kp = Path(str(raw.get("key_path") or "")).expanduser()
    if not (issuer and kid and kp.is_file()):
        return None, "missing_fields_or_key"
    if _is_world_readable(kp):
        return None, "key_world_readable"
    team = str(raw.get("team_id") or "").strip() or None
    return AscConfig(issuer_id=issuer, key_id=kid, key_path=kp, team_id=team), None


def asc_request(
    cfg: AscConfig,
    method: str,
    endpoint: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Execute one authenticated App Store Connect REST API v1 request."""
    jwt = mint_es256_jwt(cfg.key_path, cfg.key_id, cfg.issuer_id, audience="appstoreconnect-v1")
    url = f"{ASC_API_BASE}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"

    owns_client = client is None
    http = client or httpx.Client(timeout=20.0)
    try:
        resp = http.request(method.upper(), url, headers=headers, json=payload, params=params)
    except httpx.HTTPError as exc:
        raise NetworkError(f"App Store Connect request failed: {exc}") from exc
    finally:
        if owns_client:
            http.close()

    if resp.status_code >= 400:
        detail = resp.text[:300]
        try:
            errs = resp.json().get("errors") or []
            if errs and isinstance(errs[0], dict):
                detail = f"{errs[0].get('title', '')}: {errs[0].get('detail', '')}".strip(": ")
        except Exception:
            pass
        raise ProviderError(f"App Store Connect HTTP {resp.status_code}: {detail}")
    if not resp.content:
        return {}
    data: dict[str, Any] = resp.json()
    return data


def asc_list_bundles(
    cfg: AscConfig,
    *,
    identifier_filter: str | None = None,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    params = {"filter[identifier]": identifier_filter} if identifier_filter else None
    body = asc_request(cfg, "GET", "bundleIds", params=params, client=client)
    return list(body.get("data") or [])


def asc_ensure_bundle(
    cfg: AscConfig,
    identifier: str,
    name: str,
    *,
    platform: str = "IOS",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    existing = asc_list_bundles(cfg, identifier_filter=identifier, client=client)
    for item in existing:
        attrs = item.get("attributes") or {}
        if attrs.get("identifier") == identifier:
            return item
    body = {
        "data": {
            "type": "bundleIds",
            "attributes": {
                "identifier": identifier,
                "name": name,
                "platform": platform.upper(),
            },
        }
    }
    resp = asc_request(cfg, "POST", "bundleIds", payload=body, client=client)
    result: dict[str, Any] = resp.get("data") or {}
    return result


def asc_enable_capability(
    cfg: AscConfig,
    bundle_resource_id: str,
    capability_type: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    body = {
        "data": {
            "type": "bundleIdCapabilities",
            "attributes": {"capabilityType": capability_type.upper()},
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bundle_resource_id}}
            },
        }
    }
    resp = asc_request(cfg, "POST", "bundleIdCapabilities", payload=body, client=client)
    result: dict[str, Any] = resp.get("data") or {}
    return result


def asc_list_devices(
    cfg: AscConfig, *, client: httpx.Client | None = None
) -> list[dict[str, Any]]:
    body = asc_request(cfg, "GET", "devices", client=client)
    return list(body.get("data") or [])


def asc_register_device(
    cfg: AscConfig,
    *,
    name: str,
    udid: str,
    platform: str = "IOS",
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    body = {
        "data": {
            "type": "devices",
            "attributes": {
                "name": name,
                "udid": udid,
                "platform": platform.upper(),
            },
        }
    }
    resp = asc_request(cfg, "POST", "devices", payload=body, client=client)
    result: dict[str, Any] = resp.get("data") or {}
    return result


# ── APNs provisioning & Force Flow /screen/apple control ──────────────


def infer_key_id_from_path(p8_path: Path) -> str | None:
    """Extract the 10-character Apple Key ID from ``AuthKey_<ID>.p8``."""
    match = AUTHKEY_FILENAME_RE.match(p8_path.name)
    return match.group(1).upper() if match else None


def find_latest_downloaded_p8(downloads_dir: Path | None = None) -> Path:
    """Find the most recently modified ``AuthKey_*.p8`` in Door 1 quarantine or ``~/Downloads``."""
    search_dirs: list[Path]
    if downloads_dir is not None:
        if not downloads_dir.is_dir():
            raise UserError(
                f"Downloads directory not found: {downloads_dir}",
                fix="Pass --p8 <path> explicitly.",
            )
        search_dirs = [downloads_dir]
    else:
        search_dirs = [
            d
            for d in (
                Path.home() / ".sanctum" / "browser" / "downloads" / "apple-dev",
                Path.home() / "Downloads",
            )
            if d.is_dir()
        ]
        if not search_dirs:
            raise UserError(
                "No downloads directory found.",
                fix="Pass --p8 <path> explicitly.",
            )

    candidates: list[Path] = []
    for root in search_dirs:
        candidates.extend(
            p for p in root.glob("AuthKey_*.p8") if p.is_file() and infer_key_id_from_path(p)
        )
    if not candidates:
        searched = ", ".join(str(d) for d in search_dirs)
        raise UserError(
            f"No AuthKey_<10-char>.p8 file found in {searched}.",
            fix="Download an APNs .p8 key via sanctum browser or Safari, or pass --p8 <path>.",
        )
    return max(candidates, key=lambda p: p.stat().st_mtime)


def verify_apns_key_live(
    p8_path: Path,
    key_id: str,
    team_id: str,
    bundle_id: str,
    *,
    env: str = "development",
) -> dict[str, Any]:
    """Prove Apple APNs accepts this ``.p8`` JWT and topic using a dummy device token.

    Apple returns HTTP 400 ``BadDeviceToken`` when the provider JWT and topic
    are valid, and HTTP 403 ``InvalidProviderToken`` or HTTP 400
    ``TopicDisallowed`` when the key is wrong or lacks APNs scope.
    """
    jwt = mint_es256_jwt(p8_path, key_id, team_id, audience=None)
    host = (
        "https://api.push.apple.com"
        if env == "production"
        else "https://api.sandbox.push.apple.com"
    )
    curl_cfg = (
        f'header = "authorization: bearer {jwt}"\n'
        f'header = "apns-topic: {bundle_id}"\n'
        'header = "apns-push-type: alert"\n'
    )
    try:
        proc = subprocess.run(
            [
                "/usr/bin/curl",
                "-sS",
                "--http2",
                "-K",
                "-",
                "-w",
                "\n%{http_code}",
                "-X",
                "POST",
                f"{host}/3/device/{'0' * 64}",
                "-d",
                '{"aps":{"alert":"probe"}}',
            ],
            input=curl_cfg,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LocalError("Required binary not found: /usr/bin/curl") from exc
    except subprocess.TimeoutExpired as exc:
        raise NetworkError(f"APNs live verification timed out against {host}") from exc

    if proc.returncode != 0:
        raise NetworkError(f"APNs probe failed (curl rc={proc.returncode}): {proc.stderr.strip()}")
    lines = proc.stdout.strip().splitlines()
    code = int(lines[-1]) if lines and lines[-1].isdigit() else 0
    body_text = "\n".join(lines[:-1]).strip()
    reason = ""
    try:
        reason = str(json.loads(body_text).get("reason") or "")
    except Exception:
        reason = body_text[:120]

    if code == 400 and reason == "BadDeviceToken":
        return {"verified": True, "env": env, "http_code": code, "reason": reason}
    raise UserError(
        f"Apple APNs rejected key {key_id} for {bundle_id} ({env}): HTTP {code} {reason or 'unknown'}",
        fix="Create a dedicated APNs-enabled .p8 key in Apple Developer Portal (not an ASC or MusicKit key).",
    )


def install_apns_key(
    *,
    p8_path: Path | None = None,
    key_id: str | None = None,
    team_id: str | None = None,
    bundle_id: str = DEFAULT_BUNDLE_ID,
    default_env: str = "development",
    verify_live: bool = False,
    remove_source: bool = False,
    secrets_dir: Path | None = None,
    service_group: str = "sanctum",
    base_url: str = DEFAULT_FORCE_FLOW_URL,
    client: httpx.Client | None = None,
) -> ApnsInstallResult:
    """Validate an APNs ``.p8`` key, install it with 0640 sanctum perms, and verify live."""
    src_p8 = (p8_path or find_latest_downloaded_p8()).expanduser().resolve()
    validate_p8_key(src_p8)

    resolved_kid = (key_id or infer_key_id_from_path(src_p8) or "").strip().upper()
    if not APNS_KEY_ID_RE.match(resolved_kid):
        raise UserError(
            f"APNs key_id must be 10 alphanumeric characters, got {key_id!r}",
            fix="Name the file AuthKey_<10-CHAR>.p8 or pass --key-id <10-CHAR>.",
        )
    resolved_team = (team_id or detect_team_id() or "").strip().upper()
    if not TEAM_ID_RE.match(resolved_team):
        raise UserError(
            "Apple Team ID could not be detected; pass --team-id <10-char Team ID>."
        )
    env_clean = default_env.strip().lower()
    if env_clean not in ("development", "production"):
        raise UserError("env must be 'development' or 'production'")

    apns_verified = False
    if verify_live:
        verify_apns_key_live(
            src_p8, resolved_kid, resolved_team, bundle_id.strip(), env=env_clean
        )
        apns_verified = True

    sec_root = secrets_dir or default_secrets_dir()
    sec_root.mkdir(parents=True, exist_ok=True)
    p8_dest = sec_root / f"AuthKey_{resolved_kid}.p8"
    copied = src_p8 != p8_dest.resolve()
    if copied:
        shutil.copy2(src_p8, p8_dest)
    cfg_dest = sec_root / "apns-screen-time.json"
    cfg_payload = {
        "team_id": resolved_team,
        "key_id": resolved_kid,
        "bundle_id": bundle_id.strip(),
        "default_env": env_clean,
        "key_path": str(p8_dest),
    }
    cfg_dest.write_text(json.dumps(cfg_payload, indent=2) + "\n", encoding="utf-8")

    gid: int | None = None
    try:
        gid = grp.getgrnam(service_group).gr_gid
    except KeyError:
        gid = None

    for target in (p8_dest, cfg_dest):
        target.chmod(0o640)
        if gid is not None:
            with contextlib.suppress(PermissionError):
                os.chown(target, -1, gid)

    source_removed = False
    if remove_source and copied:
        src_p8.unlink(missing_ok=True)
        source_removed = True

    engine_ready = False
    engine_status = "unreachable"
    try:
        status = screen_time_apple_status(base_url=base_url, client=client)
        engine_ready = bool(status.get("apns_configured"))
        engine_status = str(status.get("apns_status") or "unknown")
    except Exception as exc:
        engine_status = f"probe_error: {type(exc).__name__}"

    return ApnsInstallResult(
        key_id=resolved_kid,
        team_id=resolved_team,
        bundle_id=bundle_id.strip(),
        default_env=env_clean,
        p8_dest=str(p8_dest),
        config_path=str(cfg_dest),
        apns_verified=apns_verified,
        source_removed=source_removed,
        engine_ready=engine_ready,
        engine_status=engine_status,
    )


def screen_time_apple_status(
    *,
    base_url: str = DEFAULT_FORCE_FLOW_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    owns = client is None
    http = client or httpx.Client(timeout=8.0)
    try:
        resp = http.get(f"{base_url.rstrip('/')}/screen/apple")
    except httpx.HTTPError as exc:
        raise NetworkError(f"Could not reach Force Flow at {base_url}: {exc}") from exc
    finally:
        if owns:
            http.close()
    if resp.status_code != 200:
        raise ProviderError(f"GET /screen/apple returned HTTP {resp.status_code}: {resp.text[:200]}")
    data: dict[str, Any] = resp.json()
    return data


def screen_time_pair(
    device: str,
    *,
    base_url: str = DEFAULT_FORCE_FLOW_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    owns = client is None
    http = client or httpx.Client(timeout=8.0)
    try:
        resp = http.post(f"{base_url.rstrip('/')}/screen/agent/pairing", json={"device": device})
    except httpx.HTTPError as exc:
        raise NetworkError(f"Could not reach Force Flow at {base_url}: {exc}") from exc
    finally:
        if owns:
            http.close()
    if resp.status_code != 200:
        raise ProviderError(
            f"POST /screen/agent/pairing returned HTTP {resp.status_code}: {resp.text[:200]}"
        )
    data: dict[str, Any] = resp.json()
    return data


def screen_time_push(
    device: str,
    *,
    action: str = "lock",
    minutes: int | None = 2,
    reason: str = "sanctum_apple_test",
    base_url: str = DEFAULT_FORCE_FLOW_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"device": device, "action": action, "reason": reason}
    if minutes is not None:
        payload["minutes"] = minutes
    owns = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(f"{base_url.rstrip('/')}/screen/apple/push", json=payload)
    except httpx.HTTPError as exc:
        raise NetworkError(f"Could not reach Force Flow at {base_url}: {exc}") from exc
    finally:
        if owns:
            http.close()
    if resp.status_code != 200:
        raise ProviderError(
            f"POST /screen/apple/push returned HTTP {resp.status_code}: {resp.text[:200]}"
        )
    data: dict[str, Any] = resp.json()
    return data


def wait_for_canary_confirm(
    device: str,
    push_id: str | None,
    *,
    timeout_s: int = 20,
    poll_interval_s: float = 1.5,
    base_url: str = DEFAULT_FORCE_FLOW_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """Poll ``GET /screen/apple`` until the phone confirms ``push_id`` or timeout expires."""
    deadline = time.monotonic() + max(1, timeout_s)
    last_dev: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        status = screen_time_apple_status(base_url=base_url, client=client)
        for dev in status.get("devices") or []:
            if isinstance(dev, dict) and dev.get("device") == device:
                last_dev = dev
                canary = dev.get("canary") or {}
                if canary.get("status") == "confirmed" and (
                    not push_id or dev.get("last_push_acked_id") == push_id
                ):
                    return last_dev
        time.sleep(poll_interval_s)
    return last_dev


# ── Clean scratch-copy iOS builder ────────────────────────────────────


def build_sanctum_screen(
    *,
    mode: str = "device",
    team_id: str | None = None,
    source_dir: Path | None = None,
    scratch_dir: Path | None = None,
    derived_dir: Path | None = None,
) -> dict[str, Any]:
    """Build ``SanctumScreen`` in a scratch copy so the live git tree stays clean."""
    if mode not in ("device", "device-unsigned", "sim"):
        raise UserError(f"Unsupported build mode: {mode}")
    src = source_dir or default_sanctum_screen_source()
    if not (src / "build.sh").is_file():
        raise LocalError(f"SanctumScreen source not found at {src}")

    resolved_team = team_id or detect_team_id()
    if mode == "device" and not resolved_team:
        raise UserError("Could not detect Apple Team ID; pass --team-id <10-char Team ID>.")

    work = scratch_dir or Path("/tmp/SanctumScreen-build")
    derived = derived_dir or Path("/tmp/SanctumScreen-DerivedData")
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(src, work)

    env = dict(os.environ)
    env["DERIVED_DATA"] = str(derived)
    if resolved_team:
        env["DEVELOPMENT_TEAM"] = resolved_team

    proc = _run([str(work / "build.sh"), mode], timeout=240, cwd=work, env=env)
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-20:])
        raise LocalError(f"SanctumScreen build ({mode}) failed:\n{tail}")

    sdk_dir = "Debug-iphonesimulator" if mode == "sim" else "Debug-iphoneos"
    app_path = derived / "Build" / "Products" / sdk_dir / "SanctumScreen.app"
    signed_valid = False
    if mode == "device" and app_path.is_dir():
        verify = _run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_path)],
            timeout=15,
        )
        signed_valid = verify.returncode == 0
        if not signed_valid:
            raise LocalError(f"codesign verification failed: {verify.stderr.strip()}")

    return {
        "mode": mode,
        "team_id": resolved_team,
        "app_path": str(app_path),
        "signed_valid": signed_valid,
    }


def collect_doctor_report(*, base_url: str = DEFAULT_FORCE_FLOW_URL) -> dict[str, Any]:
    """Aggregate complete Apple Developer and SanctumScreen readiness facts."""
    identities = list_signing_identities()
    team_id = detect_team_id()
    accounts = list_xcode_accounts()
    profiles = inspect_provisioning_profiles()
    sanctum_profiles = [p for p in profiles if "fyi.sanctum.screen" in p.app_id]
    devices = list_ios_devices()
    asc_cfg, asc_err = load_asc_config()
    notary = check_notary_profile("sanctum")

    apns_cfg_path = default_apns_config_path()
    try:
        apple_live: dict[str, Any] | None = screen_time_apple_status(base_url=base_url)
        apple_err: str | None = None
    except Exception as exc:
        apple_live = None
        apple_err = str(exc)

    p8_candidates = sorted(
        str(p) for p in (Path.home() / ".keys").rglob("*.p8") if p.is_file()
    ) if (Path.home() / ".keys").is_dir() else []

    return {
        "team_id": team_id,
        "xcode_accounts": accounts,
        "signing_identities": [asdict(i) for i in identities],
        "notary": notary,
        "asc_api": {
            "configured": asc_cfg is not None,
            "status": "ready" if asc_cfg is not None else asc_err,
            "key_id": asc_cfg.key_id if asc_cfg else None,
            "local_p8_candidates": p8_candidates,
        },
        "provisioning_profiles": {
            "total": len(profiles),
            "sanctum_screen_targets": len(sanctum_profiles),
            "all_5_targets_ready": len(sanctum_profiles) >= 5
            and all(p.family_controls for p in sanctum_profiles),
            "profiles": [asdict(p) for p in sanctum_profiles],
        },
        "apns": {
            "config_path": str(apns_cfg_path),
            "config_exists": apns_cfg_path.is_file(),
            "engine_configured": bool(apple_live and apple_live.get("apns_configured")),
            "engine_status": (
                apple_live.get("apns_status") if apple_live else (apple_err or "unreachable")
            ),
            "paired_devices": (apple_live.get("devices") if apple_live else []),
        },
        "physical_devices": [asdict(d) for d in devices],
    }


# ── Frictionless Apple Signing Certificate Status & Renewal (S-23) ────

CERT_PEM_BLOCK_RE = re.compile(
    r"(SHA-1 hash:\s*([0-9A-F]{40}).*?-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----)",
    re.S,
)
XCODE_CODESIGN_ALLOCATE = Path(
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/codesign_allocate"
)


def _parse_openssl_utc(raw_line: str) -> datetime:
    val = raw_line.split("=", 1)[-1].strip()
    for fmt in ("%b %d %H:%M:%S %Y %Z", "%b  %d %H:%M:%S %Y %Z"):
        with contextlib.suppress(ValueError):
            return datetime.strptime(val.replace("GMT", "UTC"), fmt).replace(tzinfo=UTC)
    return parsedate_to_datetime(val).astimezone(UTC)


def _load_keychain_cert_pems() -> dict[str, str]:
    by_sha1: dict[str, str] = {}
    for prefix in ("Apple Development", "Developer ID Application", "Apple Distribution"):
        proc = _run(
            ["/usr/bin/security", "find-certificate", "-a", "-Z", "-c", prefix, "-p"],
            timeout=15,
        )
        if proc.returncode != 0:
            continue
        for full_match, sha1 in CERT_PEM_BLOCK_RE.findall(proc.stdout):
            idx = full_match.find("-----BEGIN CERTIFICATE-----")
            if idx >= 0:
                by_sha1[sha1.upper()] = full_match[idx:]
    return by_sha1


def _cert_not_after_utc(pem: str) -> datetime | None:
    try:
        proc = subprocess.run(
            ["/usr/bin/openssl", "x509", "-noout", "-enddate"],
            input=pem,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    for ln in proc.stdout.splitlines():
        if ln.startswith("notAfter="):
            return _parse_openssl_utc(ln)
    return None


def collect_signing_cert_posture(
    *,
    team_id: str | None = None,
    min_days: int = 90,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return enriched Keychain code-signing identities, expiry runway, and Gate 3 readiness."""
    ref_now = now or datetime.now(UTC)
    resolved_team = team_id or detect_team_id()
    identities = list_signing_identities()
    pems = _load_keychain_cert_pems()
    rows: list[dict[str, Any]] = []

    for ident in identities:
        sha1 = ident.sha1.upper()
        pem = pems.get(sha1)
        end_dt = _cert_not_after_utc(pem) if pem else None
        days_left = int((end_dt - ref_now).total_seconds() // 86400) if end_dt else None
        rows.append(
            {
                "sha1": sha1,
                "name": ident.name,
                "kind": ident.kind,
                "team_or_member_id": ident.team_or_member_id,
                "not_after": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else None,
                "days_left": days_left,
            }
        )

    dev_ids = [
        r
        for r in rows
        if r["kind"] == "developer_id"
        and (not resolved_team or r["team_or_member_id"] == resolved_team)
    ]
    apple_devs = [r for r in rows if r["kind"] == "apple_development"]
    single_dev_id = len(dev_ids) == 1
    apple_dev_fresh = any((r["days_left"] or 0) > min_days for r in apple_devs)
    dev_id_fresh = bool(dev_ids) and all((r["days_left"] or 0) > min_days for r in dev_ids)

    return {
        "checked_at": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "team_id": resolved_team,
        "min_days": min_days,
        "single_developer_id_ok": single_dev_id,
        "apple_development_fresh": apple_dev_fresh,
        "developer_id_fresh": dev_id_fresh,
        "renewed_ok": single_dev_id and apple_dev_fresh and dev_id_fresh,
        "identities": rows,
    }


def zero_shred_file(path: Path | None) -> None:
    """Overwrite file bytes with zeros, fsync, and unlink (best-effort, symlink-safe)."""
    if path is None:
        return
    try:
        lst = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(lst.st_mode):
        with contextlib.suppress(OSError):
            path.unlink()
        return
    if not stat.S_ISREG(lst.st_mode):
        return
    try:
        size = lst.st_size
        if size > 0:
            fd = os.open(str(path), os.O_WRONLY)
            try:
                chunk = b"\x00" * min(65536, size)
                remaining = size
                while remaining > 0:
                    n = os.write(fd, chunk[:remaining])
                    if n <= 0:
                        break
                    remaining -= n
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        pass
    with contextlib.suppress(OSError):
        path.unlink()


def _name_of_this_user() -> str:
    """The full name of the macOS user, or the login name when there is none."""
    me = pwd.getpwuid(os.getuid())
    return me.pw_gecos.split(",")[0].strip() or me.pw_name


def generate_signing_csr(
    work_dir: Path,
    *,
    email: str,
    common_name: str,
    label: str = "signing",
) -> tuple[Path, Path]:
    """Create a mode-0600 RSA-2048 private key and PKCS#10 CSR inside a mode-0700 directory."""
    clean_email = email.strip()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
        raise UserError(f"Invalid email address for CSR: {email!r}")
    plain = unicodedata.normalize("NFKD", common_name)  # "é" becomes "e" and an accent
    safe_cn = re.sub(r"[^A-Za-z0-9 ._-]", "", plain).strip() or "Sanctum Signing"
    safe_label = re.sub(r"[^a-z0-9-]", "", label.lower()) or "signing"

    work_dir.mkdir(parents=True, exist_ok=True)
    work_dir.chmod(0o700)
    stamp = f"{int(time.time())}-{os.getpid()}"
    key_path = work_dir / f"apple-{safe_label}-{stamp}.key.pem"
    csr_path = work_dir / f"apple-{safe_label}-{stamp}.certSigningRequest"

    for target in (key_path, csr_path):
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)

    proc = _run(
        [
            "/usr/bin/openssl",
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(csr_path),
            "-subj",
            f"/emailAddress={clean_email}/CN={safe_cn}/C=CA",
        ],
        timeout=20,
    )
    if proc.returncode != 0:
        zero_shred_file(key_path)
        zero_shred_file(csr_path)
        raise LocalError(f"openssl req failed: {(proc.stderr or proc.stdout).strip()[:240]}")

    key_path.chmod(0o600)
    csr_path.chmod(0o600)
    return key_path, csr_path


def _cert_sha1_from_file(cer_path: Path) -> str:
    raw = cer_path.read_bytes()
    if b"-----BEGIN CERTIFICATE-----" in raw:
        b64 = b"".join(
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not ln.strip().startswith(b"-----")
        )
        der = base64.b64decode(b64)
    else:
        der = raw
    if not der or der[0] != 0x30:
        raise LocalError(f"Downloaded certificate {cer_path.name} is not valid X.509 DER/PEM.")
    return hashlib.sha1(der).hexdigest().upper()


def default_login_keychain() -> Path:
    return Path.home() / "Library" / "Keychains" / "login.keychain-db"


def import_and_verify_signing_cert(
    key_path: Path,
    cer_path: Path,
) -> str:
    """Import 0600 private key + .cer into the default keychain and verify non-interactive codesign."""
    sha1 = _cert_sha1_from_file(cer_path)

    trusted_tools = [
        "/usr/bin/codesign",
        "/usr/bin/security",
        "/usr/bin/productbuild",
    ]
    if XCODE_CODESIGN_ALLOCATE.is_file():
        trusted_tools.append(str(XCODE_CODESIGN_ALLOCATE))

    import_key_cmd = ["/usr/bin/security", "import", str(key_path)]
    for tool in trusted_tools:
        import_key_cmd.extend(["-T", tool])

    k_proc = ask_keychain(import_key_cmd)
    if k_proc.returncode != 0:
        raise LocalError(
            f"Keychain private-key import failed: {(k_proc.stderr or k_proc.stdout).strip()[:240]}"
        )

    c_proc = ask_keychain(["/usr/bin/security", "import", str(cer_path)])
    if c_proc.returncode != 0 and "already exists" not in (c_proc.stderr + c_proc.stdout).lower():
        raise LocalError(
            f"Keychain certificate import failed: {(c_proc.stderr or c_proc.stdout).strip()[:240]}"
        )

    # Verify non-interactive codesign + strict verification on a scratch Mach-O copy.
    with tempfile.TemporaryDirectory(prefix="sanctum-codesign-canary-") as td:
        canary = Path(td) / "canary-echo"
        shutil.copyfile("/bin/echo", canary)
        canary.chmod(0o755)
        sign_proc = _run(
            [
                "/usr/bin/codesign",
                "--force",
                "--options",
                "runtime",
                "--timestamp=none",
                "-s",
                sha1,
                str(canary),
            ],
            timeout=15,
        )
        if sign_proc.returncode != 0:
            raise LocalError(
                f"codesign canary failed for imported cert {sha1[:10]}: "
                f"{(sign_proc.stderr or sign_proc.stdout).strip()[:240]}"
            )
        ver_proc = _run(["/usr/bin/codesign", "--verify", "--strict", str(canary)], timeout=10)
        if ver_proc.returncode != 0:
            raise LocalError(
                f"codesign --verify failed for imported cert {sha1[:10]}: "
                f"{(ver_proc.stderr or ver_proc.stdout).strip()[:240]}"
            )
    return sha1


def retire_local_keychain_cert(sha1: str, *, keychain: Path | None = None) -> bool:
    """Remove an expiring certificate locally from login.keychain-db (never revokes on Apple)."""
    kc = keychain or default_login_keychain()
    clean_sha1 = sha1.strip().upper()
    if not re.fullmatch(r"[0-9A-F]{40}", clean_sha1):
        raise UserError(f"Expected 40-char hex SHA-1 fingerprint, got {sha1!r}")
    proc = ask_keychain(["/usr/bin/security", "delete-certificate", "-Z", clean_sha1, str(kc)])
    return proc.returncode == 0


def _mint_cert_via_asc_api(
    cfg: AscConfig,
    csr_path: Path,
    out_cer: Path,
    *,
    cert_types: tuple[str, ...],
) -> tuple[str, str]:
    csr_pem = csr_path.read_text(encoding="utf-8")
    csr_b64 = "".join(
        ln.strip() for ln in csr_pem.splitlines() if ln.strip() and not ln.startswith("-----")
    )
    last_exc: Exception | None = None
    for ctype in cert_types:
        try:
            resp = asc_request(
                cfg,
                "POST",
                "certificates",
                payload={
                    "data": {
                        "type": "certificates",
                        "attributes": {
                            "certificateType": ctype,
                            "csrContent": csr_b64,
                        },
                    }
                },
            )
            data = resp.get("data") or {}
            attrs = data.get("attributes") or {}
            cer_bytes = base64.b64decode(str(attrs.get("certificateContent") or ""))
            out_cer.write_bytes(cer_bytes)
            out_cer.chmod(0o600)
            return str(data.get("id") or ""), ctype
        except Exception as exc:
            last_exc = exc
    raise ProviderError(f"ASC API certificate mint failed: {last_exc}")


def _strip_content_boundaries(raw: str) -> str:
    lines = [
        ln
        for ln in raw.splitlines()
        if not ln.startswith("--- AGENT_BROWSER_PAGE_CONTENT ")
        and not ln.startswith("--- END_AGENT_BROWSER_PAGE_CONTENT ")
    ]
    return "\n".join(lines).strip()


def _browser_eval_json(lane: str, js_expr: str) -> Any:
    res = browser_lane.run_lane_action(
        lane,
        "eval",
        ["eval", js_expr],
        audit_detail={"op": "apple_cert_portal_probe"},
    )
    raw = _strip_content_boundaries(res.stdout)
    if not raw:
        return None
    try:
        val = json.loads(raw)
        if isinstance(val, str):
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(val)
        return val
    except json.JSONDecodeError:
        return raw


def _mint_cert_via_portal_browser(
    csr_path: Path,
    out_cer: Path,
    *,
    cert_kind: str,
    persist: bool = True,
    login_timeout_s: int = 300,
    on_waiting_login: Callable[[str], None] | None = None,
) -> Path:
    """Drive https://developer.apple.com/account/resources/certificates/add in Door 1 (0 TCC)."""
    lane = "apple-dev"
    account_url = "https://developer.apple.com/account"
    add_url = "https://developer.apple.com/account/resources/certificates/add"
    dl_dir = browser_lane.lane_download_dir(lane)
    pre_existing = {p.name: p.stat().st_mtime for p in dl_dir.glob("*.cer") if p.is_file()}

    # Open /account first so Apple Developer's SPA bootstraps the team session token before /certificates/add.
    browser_lane.open_lane_url(
        lane,
        account_url,
        headed=True,
        ephemeral=not persist,
        idle_seconds=max(600, login_timeout_s),
    )
    notified_login = False
    bootstrapped_account = False
    empty_add_polls = 0
    try:
        # 1. Wait until user completes sign-in (if needed) and radio options appear on /certificates/add
        probe_js = (
            "JSON.stringify({"
            "href: String(location.href || ''),"
            "host: String(location.hostname || ''),"
            "signedIn: Boolean(document.body && document.body.innerText && "
            "document.body.innerText.includes('Certificates, IDs & Profiles') || "
            "document.body.innerText.includes('Certificates, Identifiers & Profiles')),"
            "radios: document.querySelectorAll('input[type=\"radio\"]').length,"
            "files: document.querySelectorAll('input[type=\"file\"]').length"
            "})"
        )
        deadline = time.monotonic() + max(30, login_timeout_s)
        while time.monotonic() < deadline:
            state = _browser_eval_json(lane, probe_js)
            if isinstance(state, dict):
                href = str(state.get("href") or "")
                radios = int(state.get("radios") or 0)
                signed_in = bool(state.get("signedIn"))
                if "developer.apple.com/account/resources/certificates/add" in href and radios > 0:
                    break
                if (
                    "developer.apple.com/account" in href
                    and "/certificates/add" not in href
                    and "idmsa.apple.com" not in href
                    and signed_in
                ):
                    if not bootstrapped_account:
                        bootstrapped_account = True
                        time.sleep(1.5)
                    browser_lane.open_lane_url(
                        lane,
                        add_url,
                        headed=True,
                        ephemeral=not persist,
                        idle_seconds=max(600, login_timeout_s),
                    )
                    empty_add_polls = 0
                    time.sleep(2.0)
                    continue
                if "developer.apple.com/account/resources/certificates/add" in href and radios == 0:
                    empty_add_polls += 1
                    if empty_add_polls >= 4:
                        # Re-bootstrap /account session context then return to /certificates/add
                        browser_lane.open_lane_url(
                            lane,
                            account_url,
                            headed=True,
                            ephemeral=not persist,
                            idle_seconds=max(600, login_timeout_s),
                        )
                        empty_add_polls = 0
                        time.sleep(2.0)
                        continue
                if (
                    "idmsa.apple.com" in href or "account.apple.com" in href or not signed_in
                ) and not notified_login:
                    notified_login = True
                    if on_waiting_login:
                        on_waiting_login(
                            "Sign in once to Apple Developer in the Sanctum Portal Browser window; "
                            "certificate renewal will continue automatically."
                        )
            time.sleep(1.5)
        else:
            raise LocalError(
                "Timed out waiting for Apple Developer certificate creation form in Portal Browser."
            )

        # 2. Select certificate radio option and click Continue
        want_phrase = (
            "Developer ID Application" if cert_kind == "developer_id" else "Apple Development"
        )
        select_js = f"""
        JSON.stringify((() => {{
          const want = {json.dumps(want_phrase)};
          const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
          const candidates = [];
          for (const r of radios) {{
            if (r.disabled) continue;
            let txt = '';
            let lbl = null;
            if (r.id) {{
              lbl = document.querySelector('label[for="' + CSS.escape(r.id) + '"]');
              if (lbl) txt += ' ' + lbl.innerText;
            }}
            const wrap = r.closest('li, tr, label, div');
            if (wrap) txt += ' ' + wrap.innerText;
            const norm = txt.replace(/\\s+/g, ' ').trim();
            if (norm.includes(want) && !(want === 'Developer ID Application' && norm.includes('Developer ID Installer'))) {{
              candidates.push({{el: r, lbl: lbl, text: norm, g2: norm.includes('G2') || String(r.value).includes('G2')}});
            }}
          }}
          if (!candidates.length) return {{ok: false, reason: 'radio_not_found', count: radios.length}};
          candidates.sort((a, b) => Number(b.g2) - Number(a.g2));
          const chosen = candidates[0].el;
          if (candidates[0].lbl) candidates[0].lbl.click();
          chosen.click();
          return {{ok: true, selected: candidates[0].text.slice(0, 120)}};
        }})())
        """
        sel_res = _browser_eval_json(lane, select_js)
        if not (isinstance(sel_res, dict) and sel_res.get("ok")):
            raise LocalError(f"Failed selecting {want_phrase} on Apple portal: {sel_res}")

        click_cont1_js = """
        JSON.stringify((() => {
          const btns = Array.from(document.querySelectorAll('#action-continue, button, a[role="button"], input[type="submit"]'));
          const cont = btns.find(b => !b.disabled && !b.classList.contains('tb-btn--disabled') && /^continue$/i.test((b.innerText || b.value || '').trim()));
          if (!cont) return {ok: false};
          cont.click();
          return {ok: true};
        })())
        """
        for _ in range(20):
            time.sleep(0.3)
            c1 = _browser_eval_json(lane, click_cont1_js)
            if isinstance(c1, dict) and c1.get("ok"):
                break
        else:
            raise LocalError("Timed out waiting for Continue button to enable after selecting certificate type.")

        # 3. Wait for <input type="file">, upload validated public CSR via CDP, and click Continue
        for _ in range(30):
            fcount = _browser_eval_json(
                lane, "document.querySelectorAll('input[type=\"file\"]').length"
            )
            if isinstance(fcount, int) and fcount > 0:
                break
            if isinstance(fcount, str) and fcount.isdigit() and int(fcount) > 0:
                break
            time.sleep(0.5)
        else:
            raise LocalError("Timed out waiting for CSR file upload input on Apple portal.")

        browser_lane.upload_in_lane(lane, 'input[type="file"]', csr_path)
        _browser_eval_json(
            lane,
            "(() => { const fi = document.querySelector('input[type=\"file\"]'); "
            "if (fi) { fi.dispatchEvent(new Event('input', {bubbles: true})); "
            "fi.dispatchEvent(new Event('change', {bubbles: true})); } return true; })()",
        )

        click_cont2_js = """
        JSON.stringify((() => {
          const btns = Array.from(document.querySelectorAll('#action-continue, button, a[role="button"], input[type="submit"]'));
          const cont = btns.find(b => !b.disabled && !b.classList.contains('tb-btn--disabled') && /^(continue|generate)$/i.test((b.innerText || b.value || '').trim()));
          if (!cont) return {ok: false};
          cont.click();
          return {ok: true};
        })())
        """
        for _ in range(20):
            time.sleep(0.5)
            c2 = _browser_eval_json(lane, click_cont2_js)
            if isinstance(c2, dict) and c2.get("ok"):
                break
        else:
            raise LocalError("Timed out waiting for enabled Continue button after CSR upload.")

        # 4. Wait for Download button/link, trigger download into Door 1 quarantine, and collect .cer
        click_dl_js = """
        JSON.stringify((() => {
          const els = Array.from(document.querySelectorAll('a, button, [role="button"]'));
          const dl = els.find(e => !e.disabled && (
            /^download$/i.test((e.innerText || '').trim()) ||
            (e.getAttribute && String(e.getAttribute('download') || '').endsWith('.cer'))
          ));
          if (!dl) return {ok: false};
          dl.click();
          return {ok: true, tag: dl.tagName};
        })())
        """
        dl_clicked = False
        for _ in range(40):
            time.sleep(0.5)
            dres = _browser_eval_json(lane, click_dl_js)
            if isinstance(dres, dict) and dres.get("ok"):
                dl_clicked = True
                break
        if not dl_clicked:
            raise LocalError("Timed out waiting for Download button on Apple portal.")

        downloaded: Path | None = None
        for _ in range(40):
            time.sleep(0.5)
            for cand in sorted(dl_dir.glob("*.cer"), key=lambda p: p.stat().st_mtime, reverse=True):
                if not cand.is_file():
                    continue
                st = cand.stat()
                if st.st_size >= 200 and (
                    cand.name not in pre_existing or st.st_mtime > pre_existing[cand.name]
                ):
                    downloaded = cand
                    break
            if downloaded is not None:
                break
        if downloaded is None:
            raise LocalError(
                f"Certificate download did not appear in quarantine directory {dl_dir}."
            )

        shutil.copyfile(downloaded, out_cer)
        out_cer.chmod(0o600)
        zero_shred_file(downloaded)
        return out_cer
    finally:
        with contextlib.suppress(Exception):
            browser_lane.run_lane_action(lane, "close", ["close"])


def renew_apple_signing_certificates(
    *,
    team_id: str | None = None,
    min_days: int = 90,
    email: str | None = None,
    common_name: str | None = None,
    persist_browser: bool = True,
    retire_expiring: bool = True,
    login_timeout_s: int = 300,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Frictionlessly renew Apple Development + Developer ID Application certificates (0 TCC)."""
    before = collect_signing_cert_posture(team_id=team_id, min_days=min_days)
    resolved_team = before["team_id"]
    accounts = list_xcode_accounts()
    resolved_email = email or (accounts[0] if accounts else "sanctum@example.com")
    common_name = common_name or _name_of_this_user()
    asc_cfg, _ = load_asc_config()

    work_dir = Path.home() / ".sanctum" / "private-state" / "apple-csr"
    work_dir.mkdir(parents=True, exist_ok=True)
    work_dir.chmod(0o700)
    # Sweep any stale CSR/key left behind by a previously SIGKILL-interrupted run.
    for leftover in list(work_dir.glob("apple-*")):
        zero_shred_file(leftover)

    actions: list[dict[str, Any]] = []
    retired_sha1s: list[str] = []

    # 1. Apple Development
    if not before["apple_development_fresh"]:
        if on_progress:
            on_progress("Renewing Apple Development certificate...")
        keychain_must_be_open()  # the only private key of the new certificate goes there
        key_p, csr_p = generate_signing_csr(
            work_dir, email=resolved_email, common_name=common_name, label="dev"
        )
        cer_p = work_dir / f"{csr_p.stem}.cer"
        try:
            via = "portal_browser"
            if asc_cfg is not None:
                try:
                    _mint_cert_via_asc_api(
                        asc_cfg, csr_p, cer_p, cert_types=("DEVELOPMENT", "MAC_APP_DEVELOPMENT")
                    )
                    via = "asc_api"
                except ProviderError:
                    _mint_cert_via_portal_browser(
                        csr_p,
                        cer_p,
                        cert_kind="apple_development",
                        persist=persist_browser,
                        login_timeout_s=login_timeout_s,
                        on_waiting_login=on_progress,
                    )
            else:
                _mint_cert_via_portal_browser(
                    csr_p,
                    cer_p,
                    cert_kind="apple_development",
                    persist=persist_browser,
                    login_timeout_s=login_timeout_s,
                    on_waiting_login=on_progress,
                )
            new_sha1 = import_and_verify_signing_cert(key_p, cer_p)
            actions.append({"kind": "apple_development", "sha1": new_sha1, "via": via})
        finally:
            zero_shred_file(key_p)
            zero_shred_file(csr_p)
            zero_shred_file(cer_p)

    # 2. Developer ID Application
    if not before["developer_id_fresh"]:
        if on_progress:
            on_progress("Renewing Developer ID Application certificate...")
        keychain_must_be_open()
        key_p, csr_p = generate_signing_csr(
            work_dir, email=resolved_email, common_name=common_name, label="devid"
        )
        cer_p = work_dir / f"{csr_p.stem}.cer"
        try:
            via = "portal_browser"
            minted_asc = False
            if asc_cfg is not None:
                try:
                    _mint_cert_via_asc_api(
                        asc_cfg,
                        csr_p,
                        cer_p,
                        cert_types=("DEVELOPER_ID_APPLICATION_G2", "DEVELOPER_ID_APPLICATION"),
                    )
                    via = "asc_api"
                    minted_asc = True
                except ProviderError:
                    minted_asc = False
            if not minted_asc:
                _mint_cert_via_portal_browser(
                    csr_p,
                    cer_p,
                    cert_kind="developer_id",
                    persist=persist_browser,
                    login_timeout_s=login_timeout_s,
                    on_waiting_login=on_progress,
                )
            new_devid_sha1 = import_and_verify_signing_cert(key_p, cer_p)
            actions.append({"kind": "developer_id", "sha1": new_devid_sha1, "via": via})
        finally:
            zero_shred_file(key_p)
            zero_shred_file(csr_p)
            zero_shred_file(cer_p)

    # 3. Retire older expiring Developer ID Application certs locally so single-Developer-ID Gate 3 holds
    mid = collect_signing_cert_posture(team_id=resolved_team, min_days=min_days)
    if retire_expiring:
        fresh_dev_ids = [
            r
            for r in mid["identities"]
            if r["kind"] == "developer_id"
            and (not resolved_team or r["team_or_member_id"] == resolved_team)
            and (r["days_left"] or 0) > min_days
        ]
        stale_dev_ids = [
            r
            for r in mid["identities"]
            if r["kind"] == "developer_id"
            and (not resolved_team or r["team_or_member_id"] == resolved_team)
            and (r["days_left"] or 0) <= min_days
        ]
        if fresh_dev_ids and stale_dev_ids:
            for stale in stale_dev_ids:
                if retire_local_keychain_cert(stale["sha1"]):
                    retired_sha1s.append(stale["sha1"])

    after = collect_signing_cert_posture(team_id=resolved_team, min_days=min_days)
    return {
        "ok": bool(after["renewed_ok"]),
        "team_id": resolved_team,
        "minted": actions,
        "retired_local_sha1s": retired_sha1s,
        "posture": after,
    }
