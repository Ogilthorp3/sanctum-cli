"""Constitutional Ulysses Pacts engine (Art. I s3, II s2/4/5, IV s5, V s2, VI s1-6, IX s5).

Self-authored, expiring transition scaffolding for consenting adults with:
- Strict air-gap from health/neurotype stores (Art. VI s6 entrenched): this module
  never imports, reads, or touches health, biometric, or neurotype files.
- Fail-closed Lean 4 kernel verification (`sanctum-law-kernel --verify-pact -`).
- Local 0600 HMAC-signed pact ledger (`~/.sanctum/pacts/pacts.json`), bounded TTL
  (1..30 days), and instant 1-step owner override / physical kill-switch.
- Reversible actuators only: Firewalla Slow Lane (`:4077 /screen/slowlane`),
  Home Assistant `light.*` / `scene.*` / `media_player.*` transition cues, and
  local UI focus sprint cues. Thermal/plumbing/lock/climate actuators are banned.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from sanctum_cli.errors import LocalError, UserError

MAX_PACT_TTL_DAYS = 30
MAX_ACTUATOR_MINUTES = 480
SLOWLANE_MBIT_MIN = 1.0
SLOWLANE_MBIT_MAX = 50.0

ALLOWED_ACTUATOR_KINDS: tuple[str, ...] = (
    "network_slow_lane",
    "ha_light_chime",
    "focus_sprint_cue",
)
BANNED_ACTUATOR_KINDS: tuple[str, ...] = ("thermal_plumbing",)

ALLOWED_HA_DOMAINS: frozenset[str] = frozenset({"light", "scene", "media_player"})
FORBIDDEN_HA_DOMAINS: frozenset[str] = frozenset(
    {
        "water_heater",
        "valve",
        "climate",
        "lock",
        "switch",
        "cover",
        "alarm_control_panel",
        "fan",
        "humidifier",
    }
)

ENV_PACTS_DIR = "SANCTUM_PACTS_DIR"
ENV_LAW_KERNEL = "SANCTUM_LAW_KERNEL"
ENV_SCREEN_TIME_URL = "SANCTUM_SCREEN_TIME_URL"
ENV_SCREEN_TIME_TOKEN = "SANCTUM_SCREEN_TIME_TOKEN"
ENV_FIREWALLA_BRIDGE_URL = "FIREWALLA_BRIDGE_URL"
ENV_FIREWALLA_BRIDGE_TOKEN = "FIREWALLA_BRIDGE_TOKEN"
ENV_HA_URL = "HA_GREEN_URL"
ENV_HA_TOKEN = "HA_GREEN_TOKEN"

_DEFAULT_SCREEN_TIME_URL = "http://127.0.0.1:4077"
_DEFAULT_FIREWALLA_BRIDGE_URL = "http://127.0.0.1:1984"
_DEFAULT_HA_URL = "http://homeassistant.local:8123"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


@dataclass(frozen=True)
class PactTemplate:
    """Built-in starter Ulysses Pact template for consenting adults."""

    template_id: str
    title: str
    actuator_kind: str
    duration_minutes: int
    ttl_days: int
    schedule_hint: str
    description: str
    default_mbit: float | None = None
    default_warm_kelvin: int | None = None
    default_cool_kelvin: int | None = None


BUILT_IN_TEMPLATES: tuple[PactTemplate, ...] = (
    PactTemplate(
        template_id="evening-social-dimmer",
        title="Evening Social Media Slow Lane",
        actuator_kind="network_slow_lane",
        duration_minutes=60,
        ttl_days=30,
        schedule_hint="Daily 22:00 local",
        description=(
            "Gradual 1 Mbps Slow Lane dimmer on your own device target after 22:00: "
            "infinite video feeds lose pull while messaging and emergency calls stay live."
        ),
        default_mbit=1.0,
    ),
    PactTemplate(
        template_id="morning-shower-ramp",
        title="Morning Bathroom Warm-to-Cool Transition Ramp",
        actuator_kind="ha_light_chime",
        duration_minutes=12,
        ttl_days=30,
        schedule_hint="10 min transition cue (light + soft chime)",
        description=(
            "Shifts bathroom light from warm amber (2700K) to crisp daylight (5500K) "
            "with an optional chime at minute 10. Zero plumbing or thermal hazard."
        ),
        default_warm_kelvin=2700,
        default_cool_kelvin=5500,
    ),
    PactTemplate(
        template_id="deep-work-sprint",
        title="25-Minute Focus Sprint Transition Cue",
        actuator_kind="focus_sprint_cue",
        duration_minutes=25,
        ttl_days=30,
        schedule_hint="On demand during deep-work blocks",
        description=(
            "Writes a local 0600 sprint boundary cue with auto-expiry and zero cloud telemetry."
        ),
    ),
)


@dataclass
class UlyssesPact:
    """One explicit, subject-signed, expiring Ulysses Pact stored on local 0600 disk."""

    pact_id: str
    subject_id: str
    subject_role: str  # "adult" | "minor"
    title: str
    actuator_kind: str
    duration_minutes: int
    ttl_days: int
    signed_at: str
    expires_at: str
    subject_signed: bool = True
    parent_signed: bool = False
    transparent_notice: bool = True
    revoked_at: str | None = None
    paused_until: str | None = None
    schedule_hint: str = ""
    target: str = ""
    mbit: float = 1.0
    ha_entity_id: str = ""
    ha_chime_entity_id: str = ""
    warm_kelvin: int = 2700
    cool_kelvin: int = 5500
    transition_seconds: int = 120
    signature_hmac: str = ""

    def canonical_payload(self) -> dict[str, Any]:
        """Fields bound by the local HMAC signature (tamper-evident)."""
        return {
            "pact_id": self.pact_id,
            "subject_id": self.subject_id,
            "subject_role": self.subject_role,
            "title": self.title,
            "actuator_kind": self.actuator_kind,
            "duration_minutes": self.duration_minutes,
            "ttl_days": self.ttl_days,
            "signed_at": self.signed_at,
            "expires_at": self.expires_at,
            "subject_signed": self.subject_signed,
            "parent_signed": self.parent_signed,
            "transparent_notice": self.transparent_notice,
            "schedule_hint": self.schedule_hint,
            "target": self.target,
            "mbit": self.mbit,
            "ha_entity_id": self.ha_entity_id,
            "ha_chime_entity_id": self.ha_chime_entity_id,
            "warm_kelvin": self.warm_kelvin,
            "cool_kelvin": self.cool_kelvin,
            "transition_seconds": self.transition_seconds,
        }


@dataclass(frozen=True)
class LeanVerdict:
    """Result from the fail-closed Lean 4 SanctumLaw.UlyssesPact kernel."""

    ok: bool
    verdict: str  # "ALLOW" | "DENY" | "ABORT_TO_BASELINE"
    reason: str
    kernel: str = "Lean 4.36.0 (SanctumLaw.UlyssesPact)"
    raw: dict[str, Any] = field(default_factory=dict)


def pacts_dir() -> Path:
    """Resolve the 0600 local pact directory dynamically (never bound at import)."""
    env = os.environ.get(ENV_PACTS_DIR, "").strip()
    return Path(env).expanduser() if env else Path.home() / ".sanctum" / "pacts"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def _write_private_json(path: Path, data: Any) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
    finally:
        if tmp.exists():
            tmp.chmod(0o600)
    tmp.replace(path)
    path.chmod(0o600)


def _append_private_jsonl(path: Path, record: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(line)
    path.chmod(0o600)


def _pacts_file() -> Path:
    return pacts_dir() / "pacts.json"


def _signing_key_file() -> Path:
    return pacts_dir() / ".signing.key"


def _killswitch_file() -> Path:
    return pacts_dir() / "killswitch"


def _pilot_metrics_file() -> Path:
    return pacts_dir() / "pilot-metrics.jsonl"


def _active_cues_file() -> Path:
    return pacts_dir() / "active-cues.json"


def _load_or_create_signing_key() -> bytes:
    key_path = _signing_key_file()
    _ensure_private_dir(key_path.parent)
    if key_path.exists():
        raw = key_path.read_text(encoding="utf-8").strip()
        if raw:
            return raw.encode("utf-8")
    token = secrets.token_hex(32)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    key_path.chmod(0o600)
    return token.encode("utf-8")


def sign_pact(pact: UlyssesPact) -> str:
    """Compute a local-only HMAC-SHA256 signature over canonical pact fields."""
    key = _load_or_create_signing_key()
    encoded = json.dumps(pact.canonical_payload(), sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hmac.new(key, encoded, hashlib.sha256).hexdigest()


def verify_pact_signature(pact: UlyssesPact) -> bool:
    """Constant-time check that pact fields have not been modified on disk."""
    if not pact.signature_hmac or not _signing_key_file().exists():
        return False
    expected = sign_pact(pact)
    return hmac.compare_digest(expected, pact.signature_hmac)


def is_killswitch_active() -> bool:
    """True when the Art. IX s5 physical/local kill-switch marker is present."""
    return _killswitch_file().exists()


def set_killswitch(*, active: bool, reason: str = "") -> None:
    """Arm or disarm the Art. IX s5 kill-switch."""
    ks = _killswitch_file()
    if active:
        _write_private_json(
            ks,
            {
                "active": True,
                "triggered_at": datetime.now(UTC).isoformat(),
                "reason": reason or "owner_kill_switch",
            },
        )
        _append_private_jsonl(
            _pilot_metrics_file(),
            {
                "event": "kill_switch_engaged",
                "at": datetime.now(UTC).isoformat(),
                "reason": reason or "owner_kill_switch",
            },
        )
    else:
        ks.unlink(missing_ok=True)
        _append_private_jsonl(
            _pilot_metrics_file(),
            {
                "event": "kill_switch_cleared",
                "at": datetime.now(UTC).isoformat(),
            },
        )


def validate_ha_entity(entity_id: str) -> None:
    """Strictly allowlist reversible HA domains and ban thermal/plumbing/locks."""
    ent = entity_id.strip().lower()
    if not _ENTITY_RE.match(ent):
        raise UserError(
            f"Invalid Home Assistant entity id {entity_id!r}.",
            fix="Expected format like 'light.bathroom_vanity' or 'scene.morning_crisp'.",
        )
    domain = ent.split(".", 1)[0]
    if domain in FORBIDDEN_HA_DOMAINS or domain not in ALLOWED_HA_DOMAINS:
        raise UserError(
            f"Home Assistant domain {domain!r} is constitutionally blocked for Ulysses Pacts.",
            fix=f"Allowed reversible domains only: {', '.join(sorted(ALLOWED_HA_DOMAINS))}.",
        )


def _validate_local_endpoint(url: str, label: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise LocalError(f"Invalid {label} URL: {url!r}")
    is_local = (
        host in ("127.0.0.1", "localhost", "::1")
        or host.endswith(".local")
        or host.endswith(".ts.net")
        or host.startswith("10.")
        or host.startswith("192.168.")
        or host.startswith("172.")
    )
    if not is_local:
        raise LocalError(
            f"Art. II s2/s4 refusal: {label} host {host!r} is outside the local Haus boundary."
        )


def resolve_law_kernel() -> Path:
    env = os.environ.get(ENV_LAW_KERNEL, "").strip()
    if env:
        return Path(env).expanduser()
    return (
        Path.home()
        / ".sanctum"
        / "formal"
        / "sanctum-law"
        / ".lake"
        / "build"
        / "bin"
        / "sanctum-law-kernel"
    )


def _parse_iso_epoch(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp())
    except ValueError:
        return 0


def is_pact_paused(pact: UlyssesPact, *, now_epoch: int | None = None) -> bool:
    now = int(time.time()) if now_epoch is None else now_epoch
    return _parse_iso_epoch(pact.paused_until) > now


def verify_pact_with_lean(
    pact: UlyssesPact,
    *,
    now_epoch: int | None = None,
    health_source_attached: bool = False,
    psych_profiled: bool = False,
    crosses_to_third_party: bool = False,
    federates_to_peer: bool = False,
    verify_hmac: bool = True,
) -> LeanVerdict:
    """Fail-closed constitutional verification through the compiled Lean 4 kernel."""
    now = int(time.time()) if now_epoch is None else now_epoch

    if verify_hmac and not verify_pact_signature(pact):
        return LeanVerdict(
            ok=False,
            verdict="DENY",
            reason="BLOCKED: LOCAL HMAC SIGNATURE INVALID OR TAMPERED ON DISK",
        )

    kernel = resolve_law_kernel()
    if not kernel.is_file():
        return LeanVerdict(
            ok=False,
            verdict="DENY",
            reason=f"FAIL-CLOSED: Lean 4 kernel missing at {kernel}",
        )

    payload = {
        "subject_role": pact.subject_role,
        "actuator_kind": pact.actuator_kind,
        "subject_signed": bool(pact.subject_signed),
        "parent_signed": bool(pact.parent_signed),
        "transparent_notice": bool(pact.transparent_notice),
        "revoked": bool(pact.revoked_at),
        "ttl_days": int(pact.ttl_days),
        "actuator_minutes": int(pact.duration_minutes),
        "now_epoch": now,
        "expires_at_epoch": _parse_iso_epoch(pact.expires_at),
        "owner_override_active": is_pact_paused(pact, now_epoch=now),
        "physical_kill_switch": is_killswitch_active(),
        "health_source_attached": bool(health_source_attached),
        "psych_profiled": bool(psych_profiled),
        "crosses_to_third_party": bool(crosses_to_third_party),
        "federates_to_peer": bool(federates_to_peer),
    }

    try:
        proc = subprocess.Popen(
            [str(kernel), "--verify-pact", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = proc.communicate(json.dumps(payload), timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return LeanVerdict(
            ok=False,
            verdict="DENY",
            reason=f"FAIL-CLOSED: Lean 4 kernel invocation failed ({exc})",
        )

    try:
        parsed = json.loads(stdout.strip()) if stdout.strip() else {}
    except json.JSONDecodeError:
        return LeanVerdict(
            ok=False,
            verdict="DENY",
            reason=f"FAIL-CLOSED: unparseable Lean 4 output (stderr={stderr.strip()[:160]})",
        )

    ok = bool(parsed.get("ok")) and proc.returncode == 0 and parsed.get("verdict") == "ALLOW"
    return LeanVerdict(
        ok=ok,
        verdict=str(parsed.get("verdict") or "DENY"),
        reason=str(parsed.get("reason") or "DENIED BY LEAN 4 KERNEL"),
        kernel=str(parsed.get("kernel") or "Lean 4.36.0 (SanctumLaw.UlyssesPact)"),
        raw=parsed,
    )


def load_pacts() -> dict[str, UlyssesPact]:
    path = _pacts_file()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("pacts", {}) if isinstance(raw, dict) else {}
    out: dict[str, UlyssesPact] = {}
    for pid, entry in items.items():
        if isinstance(entry, dict):
            out[pid] = UlyssesPact(**entry)
    return out


def save_pacts(pacts: dict[str, UlyssesPact]) -> None:
    _write_private_json(
        _pacts_file(),
        {
            "schema_version": 1,
            "updated_at": datetime.now(UTC).isoformat(),
            "pacts": {pid: asdict(p) for pid, p in sorted(pacts.items())},
        },
    )


def create_pact(
    *,
    pact_id: str,
    title: str,
    actuator_kind: str,
    duration_minutes: int,
    ttl_days: int = 30,
    subject_id: str = "operator",
    subject_role: str = "adult",
    schedule_hint: str = "",
    target: str = "",
    mbit: float = 1.0,
    ha_entity_id: str = "",
    ha_chime_entity_id: str = "",
    warm_kelvin: int = 2700,
    cool_kelvin: int = 5500,
    transition_seconds: int = 120,
    signed: bool = False,
) -> tuple[UlyssesPact, LeanVerdict]:
    """Create, validate, HMAC-sign, Lean-verify, and persist a new Ulysses Pact."""
    if not _SLUG_RE.match(pact_id):
        raise UserError(
            f"Invalid pact id {pact_id!r}.",
            fix="Use 2-64 lowercase letters, digits, hyphens, or underscores.",
        )
    if not signed:
        raise UserError(
            "Explicit subject consent is required to create a Ulysses Pact (Art. I s3, V s2).",
            fix="Pass --sign to record your explicit opt-in signature.",
        )
    if subject_role != "adult":
        raise UserError(
            "V1 Ulysses Pacts are strictly adult opt-in only (Art. VI s1-5).",
            fix="Minors remain exclusively on visible parent-owned sanctum-screen-time rules.",
        )
    if actuator_kind in BANNED_ACTUATOR_KINDS or actuator_kind not in ALLOWED_ACTUATOR_KINDS:
        raise UserError(
            f"Actuator kind {actuator_kind!r} is not permitted.",
            fix=f"Permitted reversible kinds: {', '.join(ALLOWED_ACTUATOR_KINDS)}.",
        )
    if not 1 <= ttl_days <= MAX_PACT_TTL_DAYS:
        raise UserError(
            f"ttl_days must be 1..{MAX_PACT_TTL_DAYS} (got {ttl_days}).",
            fix="Every pact must carry a finite sunset under Art. V s2.",
        )
    if not 1 <= duration_minutes <= MAX_ACTUATOR_MINUTES:
        raise UserError(
            f"duration_minutes must be 1..{MAX_ACTUATOR_MINUTES} (got {duration_minutes})."
        )
    if actuator_kind == "network_slow_lane":
        if not target.strip():
            raise UserError(
                "network_slow_lane requires --target <mac:XX:XX:XX:XX:XX:XX or screen-time-target>."
            )
        mac_addr = _parse_mac_target(target)
        if mac_addr is not None and mac_addr in _local_interface_macs():
            raise UserError(
                f"Refusing to throttle this host's own network interface ({mac_addr}).",
                fix="Target a personal phone or tablet MAC instead of the Sanctum host.",
            )
        if not SLOWLANE_MBIT_MIN <= mbit <= SLOWLANE_MBIT_MAX:
            raise UserError(
                f"mbit must be {SLOWLANE_MBIT_MIN}..{SLOWLANE_MBIT_MAX} (got {mbit})."
            )
    if actuator_kind == "ha_light_chime":
        if not ha_entity_id.strip():
            raise UserError("ha_light_chime requires --entity light.<name> or scene.<name>.")
        validate_ha_entity(ha_entity_id)
        if ha_chime_entity_id.strip():
            validate_ha_entity(ha_chime_entity_id)

    now_dt = datetime.now(UTC)
    exp_dt = now_dt + timedelta(days=ttl_days)
    pacts = load_pacts()
    is_renewal = pact_id in pacts

    pact = UlyssesPact(
        pact_id=pact_id,
        subject_id=subject_id.strip() or "operator",
        subject_role="adult",
        title=title.strip()[:120],
        actuator_kind=actuator_kind,
        duration_minutes=duration_minutes,
        ttl_days=ttl_days,
        signed_at=now_dt.isoformat(),
        expires_at=exp_dt.isoformat(),
        subject_signed=True,
        parent_signed=False,
        transparent_notice=True,
        schedule_hint=schedule_hint.strip()[:120],
        target=target.strip(),
        mbit=float(mbit),
        ha_entity_id=ha_entity_id.strip().lower(),
        ha_chime_entity_id=ha_chime_entity_id.strip().lower(),
        warm_kelvin=int(warm_kelvin),
        cool_kelvin=int(cool_kelvin),
        transition_seconds=max(5, min(int(transition_seconds), 600)),
    )
    pact.signature_hmac = sign_pact(pact)

    verdict = verify_pact_with_lean(pact, now_epoch=int(now_dt.timestamp()))
    if not verdict.ok:
        raise LocalError(f"Lean 4 UlyssesPact gate refused creation: {verdict.reason}")

    pacts[pact_id] = pact
    save_pacts(pacts)
    _append_private_jsonl(
        _pilot_metrics_file(),
        {
            "event": "pact_renewed" if is_renewal else "pact_created",
            "pact_id": pact_id,
            "actuator_kind": actuator_kind,
            "ttl_days": ttl_days,
            "at": now_dt.isoformat(),
        },
    )
    return pact, verdict


def _parse_mac_target(target: str) -> str | None:
    """Return uppercased MAC when target is 'mac:AA:BB:CC:DD:EE:FF', else None."""
    raw = target.strip()
    if not raw.lower().startswith("mac:"):
        return None
    mac = raw[4:].strip().upper()
    if not _MAC_RE.match(mac):
        raise UserError(
            f"Invalid MAC target {target!r}.",
            fix="Use format mac:AA:BB:CC:DD:EE:FF.",
        )
    return mac


def _local_interface_macs() -> frozenset[str]:
    """Return this host's own MAC addresses so an adult pact can never self-lockout the host."""
    found: set[str] = set()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.check_output(["ifconfig"], text=True, timeout=3)
        for m in re.finditer(r"\bether\s+([0-9a-fA-F:]{17})\b", out):
            found.add(m.group(1).upper())
    return frozenset(found)


def _firewalla_bridge_url() -> str:
    url = os.environ.get(ENV_FIREWALLA_BRIDGE_URL, "").strip() or _DEFAULT_FIREWALLA_BRIDGE_URL
    _validate_local_endpoint(url, "Firewalla Bridge")
    return url.rstrip("/")


def _firewalla_bridge_headers() -> dict[str, str]:
    token = os.environ.get(ENV_FIREWALLA_BRIDGE_TOKEN, "").strip()
    if not token:
        token_path = Path.home() / ".sanctum" / "secrets" / "firewalla-bridge-token"
        if token_path.is_file():
            token = token_path.read_text(encoding="utf-8").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _screen_time_url() -> str:
    url = os.environ.get(ENV_SCREEN_TIME_URL, "").strip() or _DEFAULT_SCREEN_TIME_URL
    _validate_local_endpoint(url, "screen-time")
    return url.rstrip("/")


def _screen_time_headers() -> dict[str, str]:
    token = os.environ.get(ENV_SCREEN_TIME_TOKEN, "").strip()
    if not token:
        token_path = Path.home() / ".sanctum" / "secrets" / "screen-control-token"
        if token_path.is_file():
            token = token_path.read_text(encoding="utf-8").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _ha_url() -> str:
    url = os.environ.get(ENV_HA_URL, "").strip()
    if not url:
        ep_path = Path.home() / ".sanctum" / "endpoints.json"
        if ep_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError, AttributeError):
                ep = json.loads(ep_path.read_text(encoding="utf-8"))
                svcs = ep.get("services") or {}
                for key in ("ha_internal", "ha"):
                    cand = (svcs.get(key) or {}).get("url")
                    if isinstance(cand, str) and cand.strip():
                        url = cand.strip()
                        break
    url = url or _DEFAULT_HA_URL
    _validate_local_endpoint(url, "Home Assistant")
    return url.rstrip("/")


def _ha_headers() -> dict[str, str]:
    token = os.environ.get(ENV_HA_TOKEN, "").strip()
    if not token:
        token_path = Path.home() / ".sanctum" / "secrets" / "ha-token"
        if token_path.is_file():
            token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise LocalError(
            "Home Assistant token missing.",
            fix="Set HA_GREEN_TOKEN or provision ~/.sanctum/secrets/ha-token.",
        )
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def restore_pact_baseline(pact: UlyssesPact, *, dry_run: bool = False) -> dict[str, Any]:
    """Immediately restore an actuator to its clean baseline (Art. IV s5 / Art. IX s5)."""
    if pact.actuator_kind == "network_slow_lane":
        mac_addr = _parse_mac_target(pact.target)
        if mac_addr is not None:
            url = f"{_firewalla_bridge_url()}/host/{mac_addr}/unthrottle"
            if dry_run:
                return {"restored": True, "dry_run": True, "method": "POST", "url": url}
            resp = httpx.post(url, headers=_firewalla_bridge_headers(), json={}, timeout=10.0)
            resp.raise_for_status()
            return {"restored": True, "status_code": resp.status_code, "url": url}
        url = f"{_screen_time_url()}/screen/slowlane/{pact.target}"
        if dry_run:
            return {"restored": True, "dry_run": True, "method": "DELETE", "url": url}
        resp = httpx.delete(url, headers=_screen_time_headers(), timeout=10.0)
        resp.raise_for_status()
        return {"restored": True, "status_code": resp.status_code, "url": url}

    if pact.actuator_kind == "ha_light_chime":
        validate_ha_entity(pact.ha_entity_id)
        domain = pact.ha_entity_id.split(".", 1)[0]
        if domain == "light":
            url = f"{_ha_url()}/api/services/light/turn_on"
            body = {
                "entity_id": pact.ha_entity_id,
                "color_temp_kelvin": 3000,
                "transition": 2,
            }
            if dry_run:
                return {"restored": True, "dry_run": True, "url": url, "body": body}
            resp = httpx.post(url, headers=_ha_headers(), json=body, timeout=10.0)
            resp.raise_for_status()
            return {"restored": True, "status_code": resp.status_code, "url": url}
        return {"restored": True, "dry_run": dry_run, "note": f"{domain} requires no reset"}

    cues_path = _active_cues_file()
    if not dry_run and cues_path.exists():
        data = json.loads(cues_path.read_text(encoding="utf-8"))
        cues = data.get("cues", {}) if isinstance(data, dict) else {}
        cues.pop(pact.pact_id, None)
        _write_private_json(cues_path, {"cues": cues, "updated_at": datetime.now(UTC).isoformat()})
    return {"restored": True, "dry_run": dry_run, "kind": "focus_sprint_cue"}


def fire_pact(
    pact_id: str,
    *,
    dry_run: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Verify pact via Lean 4 kernel and execute safe reversible actuator."""
    pacts = load_pacts()
    pact = pacts.get(pact_id)
    if pact is None:
        raise UserError(f"Unknown pact id {pact_id!r}.")

    verdict = verify_pact_with_lean(pact, now_epoch=now_epoch)
    if not verdict.ok:
        if verdict.verdict == "ABORT_TO_BASELINE":
            with contextlib.suppress(Exception):
                restore_pact_baseline(pact, dry_run=dry_run)
        raise LocalError(f"Lean 4 UlyssesPact gate blocked '{pact_id}': {verdict.reason}")

    now_iso = datetime.now(UTC).isoformat()
    result: dict[str, Any]
    body: dict[str, Any]
    if pact.actuator_kind == "network_slow_lane":
        mac_addr = _parse_mac_target(pact.target)
        if mac_addr is not None:
            if mac_addr in _local_interface_macs():
                raise LocalError(f"Refusing to throttle this host's own MAC ({mac_addr}).")
            expire_ts = int(time.time()) + pact.duration_minutes * 60
            url = f"{_firewalla_bridge_url()}/host/{mac_addr}/throttle"
            body = {"mbit": pact.mbit, "expire": expire_ts}
            if dry_run:
                result = {"fired": False, "dry_run": True, "method": "POST", "url": url, "body": body}
            else:
                resp = httpx.post(url, headers=_firewalla_bridge_headers(), json=body, timeout=10.0)
                resp.raise_for_status()
                result = {"fired": True, "status_code": resp.status_code, "response": resp.json()}
        else:
            url = f"{_screen_time_url()}/screen/slowlane"
            body = {
                "target": pact.target,
                "mbit": pact.mbit,
                "duration_minutes": pact.duration_minutes,
            }
            if dry_run:
                result = {"fired": False, "dry_run": True, "method": "POST", "url": url, "body": body}
            else:
                resp = httpx.post(url, headers=_screen_time_headers(), json=body, timeout=10.0)
                resp.raise_for_status()
                result = {"fired": True, "status_code": resp.status_code, "response": resp.json()}
    elif pact.actuator_kind == "ha_light_chime":
        validate_ha_entity(pact.ha_entity_id)
        domain = pact.ha_entity_id.split(".", 1)[0]
        if domain == "light":
            url = f"{_ha_url()}/api/services/light/turn_on"
            body = {
                "entity_id": pact.ha_entity_id,
                "color_temp_kelvin": pact.cool_kelvin,
                "transition": pact.transition_seconds,
            }
        elif domain == "scene":
            url = f"{_ha_url()}/api/services/scene/turn_on"
            body = {"entity_id": pact.ha_entity_id}
        else:
            url = f"{_ha_url()}/api/services/media_player/volume_set"
            body = {"entity_id": pact.ha_entity_id, "volume_level": 0.35}
        if dry_run:
            result = {"fired": False, "dry_run": True, "method": "POST", "url": url, "body": body}
        else:
            resp = httpx.post(url, headers=_ha_headers(), json=body, timeout=10.0)
            resp.raise_for_status()
            result = {"fired": True, "status_code": resp.status_code, "url": url}
    else:
        exp_iso = (datetime.now(UTC) + timedelta(minutes=pact.duration_minutes)).isoformat()
        cue = {
            "pact_id": pact.pact_id,
            "title": pact.title,
            "started_at": now_iso,
            "expires_at": exp_iso,
            "transparent_notice": True,
        }
        if dry_run:
            result = {"fired": False, "dry_run": True, "cue": cue}
        else:
            cues_path = _active_cues_file()
            existing = (
                json.loads(cues_path.read_text(encoding="utf-8")).get("cues", {})
                if cues_path.exists()
                else {}
            )
            existing[pact.pact_id] = cue
            _write_private_json(cues_path, {"cues": existing, "updated_at": now_iso})
            result = {"fired": True, "cue": cue}

    if not dry_run:
        _append_private_jsonl(
            _pilot_metrics_file(),
            {
                "event": "pact_fired",
                "pact_id": pact_id,
                "actuator_kind": pact.actuator_kind,
                "at": now_iso,
            },
        )
    return {
        "pact_id": pact_id,
        "verdict": verdict.verdict,
        "kernel": verdict.kernel,
        "result": result,
    }


def pause_pact(
    pact_id: str, *, minutes: int = 60, dry_run: bool = False
) -> tuple[UlyssesPact, dict[str, Any]]:
    """Instant 1-step owner override (Art. IV s5): pauses pact and restores baseline."""
    if not 1 <= minutes <= 1440:
        raise UserError("Pause minutes must be 1..1440.")
    pacts = load_pacts()
    pact = pacts.get(pact_id)
    if pact is None:
        raise UserError(f"Unknown pact id {pact_id!r}.")
    now_dt = datetime.now(UTC)
    pact.paused_until = (now_dt + timedelta(minutes=minutes)).isoformat()
    save_pacts(pacts)
    restore = restore_pact_baseline(pact, dry_run=dry_run)
    _append_private_jsonl(
        _pilot_metrics_file(),
        {
            "event": "owner_override_pause",
            "pact_id": pact_id,
            "minutes": minutes,
            "at": now_dt.isoformat(),
        },
    )
    return pact, restore


def revoke_pact(pact_id: str, *, dry_run: bool = False) -> tuple[UlyssesPact, dict[str, Any]]:
    """Permanently revoke a pact and immediately restore baseline."""
    pacts = load_pacts()
    pact = pacts.get(pact_id)
    if pact is None:
        raise UserError(f"Unknown pact id {pact_id!r}.")
    now_dt = datetime.now(UTC)
    pact.revoked_at = now_dt.isoformat()
    save_pacts(pacts)
    restore = restore_pact_baseline(pact, dry_run=dry_run)
    _append_private_jsonl(
        _pilot_metrics_file(),
        {
            "event": "pact_revoked",
            "pact_id": pact_id,
            "at": now_dt.isoformat(),
        },
    )
    return pact, restore


def kill_all_pacts(*, reason: str = "owner_kill_switch", dry_run: bool = False) -> list[str]:
    """Art. IX s5 physical/local kill-switch: disarms engine and restores all pacts."""
    set_killswitch(active=True, reason=reason)
    restored: list[str] = []
    for pid, pact in load_pacts().items():
        try:
            restore_pact_baseline(pact, dry_run=dry_run)
            restored.append(pid)
        except Exception:
            continue
    return restored


def log_transition(pact_id: str, *, minutes: int, note: str = "") -> dict[str, Any]:
    """Record a self-reported transition duration in the local 0600 pilot ledger."""
    if not 0 <= minutes <= 360:
        raise UserError("Transition minutes must be 0..360.")
    entry = {
        "event": "transition_logged",
        "pact_id": pact_id,
        "transition_minutes": minutes,
        "note": note.strip()[:160],
        "at": datetime.now(UTC).isoformat(),
    }
    _append_private_jsonl(_pilot_metrics_file(), entry)
    return entry


def pilot_summary() -> dict[str, Any]:
    """Compute the 3 Council-mandated honest pilot metrics strictly from local disk."""
    path = _pilot_metrics_file()
    events: list[dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    created = sum(1 for e in events if e.get("event") == "pact_created")
    renewed = sum(1 for e in events if e.get("event") == "pact_renewed")
    fired = sum(1 for e in events if e.get("event") == "pact_fired")
    overrides = sum(1 for e in events if e.get("event") == "owner_override_pause")
    revoked = sum(1 for e in events if e.get("event") == "pact_revoked")
    transitions = [
        int(e["transition_minutes"])
        for e in events
        if e.get("event") == "transition_logged" and isinstance(e.get("transition_minutes"), int)
    ]
    avg_transition = round(sum(transitions) / len(transitions), 1) if transitions else None
    return {
        "kill_switch_active": is_killswitch_active(),
        "pacts_created": created,
        "pacts_renewed": renewed,
        "pacts_fired": fired,
        "owner_overrides": overrides,
        "pacts_revoked": revoked,
        "transition_samples": len(transitions),
        "avg_transition_minutes": avg_transition,
        "ledger_path": str(path),
    }
