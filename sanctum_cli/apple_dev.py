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
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from sanctum_cli.errors import LocalError, NetworkError, ProviderError, UserError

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
