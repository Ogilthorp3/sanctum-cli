"""Thunderbolt 5 Auto-Dock state machine & daemon (``sanctum hive tb5 auto``).

Watches the dedicated 80 Gb/s Thunderbolt 5 bridge (``bridge0``, ``10.0.5.1 <-> 10.0.5.2``):
- Auto-boots the 192 GB Sovereign Oracle (``sanctum hive tb5 up --engine omlx`` on ``:31337``)
  after ``debounce_ticks`` consecutive ready checks when the MBP is plugged into AC power,
  awake, GPU-idle, and has sufficient free RAM.
- Refreshes ``~/.sanctum/state/tb5-cluster.json`` heartbeat every 5 minutes while ``:31337``
  is genuinely healthy so Castellan's 6h stale-lease TTL never expires during long docked
  sessions (while preserving instant 2s fail-closed rescue if the cluster PID dies).
- Tears down the cluster and wakes local Arete/Qui-Gon/TTS/Laya on cable pull or cluster
  crash (and after ``unhealthy_ticks`` consecutive endpoint failures on sleep).
- Honors manual ``sanctum hive tb5 down`` via a ``paused_until_undock`` latch so the daemon
  never fights the operator until the cable is physically unplugged and replugged (or ``auto resume``).
- Calls the cable unplugged only after ``carrier_down_ticks`` consecutive carrier misses
  (about 10 s at the default poll). One missed read is not an unplugged cable: the carrier
  probe is an ``ifconfig`` call with a 3 s limit, and a single slow or failed call used to
  stop a healthy cluster and release the manual-down latch.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from sanctum_cli.hive.tb5_cluster import (
    DEFAULT_CLUSTER_PORT,
    DEFAULT_TB5_PEER_HOST,
    DEFAULT_TB5_PEER_IP,
    _atomic_write_0600,
    current_boot_id,
    detect_active_heavy_builds,
    heartbeat_cluster_lease,
    load_cluster_state,
    reap_remote_tb5_workers,
    stop_tb5_cluster,
    validate_tb5_peer_host,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = [
    "AUTODOCK_AGENT_LABEL",
    "DEFAULT_COOLDOWN_SEC",
    "DEFAULT_DEBOUNCE_TICKS",
    "DEFAULT_HEARTBEAT_SEC",
    "DEFAULT_POLL_SEC",
    "DEFAULT_PREFLIGHT_BACKOFF_SEC",
    "DEFAULT_UNHEALTHY_TICKS",
    "MBP_BUSY_GPU_PATTERNS",
    "MBP_MAX_COMPRESSED_GIB",
    "MBP_MAX_WIRED_GIB",
    "MBP_MIN_AVAIL_GIB",
    "POST_BOOT_GRACE_SEC",
    "AutoDockController",
    "PreflightResult",
    "StepDecision",
    "autodock_lock_path",
    "autodock_log_path",
    "autodock_state_path",
    "clear_manual_pause",
    "is_cluster_process_alive",
    "is_host_boot_ready",
    "latch_manual_down",
    "load_autodock_state",
    "parse_mbp_preflight",
    "probe_bridge_carrier",
    "probe_cluster_endpoint",
    "probe_mbp_preflight",
    "read_bridge_carrier",
    "run_autodock_loop",
    "save_autodock_state",
    "set_autodock_enabled",
    "system_uptime_sec",
]

AUTODOCK_AGENT_LABEL = "haus.sanctum.tb5-autodock"
DEFAULT_POLL_SEC = 5.0
DEFAULT_DEBOUNCE_TICKS = 3
# Consecutive carrier misses before the cable counts as unplugged. A pulled cable stays
# down, so it is confirmed two polls later; a probe that timed out once is not.
DEFAULT_CARRIER_DOWN_TICKS = 3
DEFAULT_UNHEALTHY_TICKS = 2
DEFAULT_COOLDOWN_SEC = 300.0
DEFAULT_HEARTBEAT_SEC = 300.0
DEFAULT_PREFLIGHT_BACKOFF_SEC = 30.0
BOOT_GRACE_SEC = 300.0
POST_BOOT_GRACE_SEC = 60.0
LOG_MAX_BYTES = 2 * 1024 * 1024

# 128 GB MBP allocates ~102 GiB for GLM-5.3-Flash-oQ3e-mtp; keep thresholds tight enough
# to avoid the Metal paging cliff while allowing normal idle macOS (~4 GiB wired, ~90 GiB avail).
MBP_MAX_WIRED_GIB = 22.0
MBP_MIN_AVAIL_GIB = 76.0
MBP_MAX_COMPRESSED_GIB = 16.0

# Processes on the MBP that indicate competing GPU / training / heavy interactive work.
MBP_BUSY_GPU_PATTERNS: tuple[str, ...] = (
    "mlx_lm.lora",
    "mlx_lm.server",
    "mlx_lm.generate",
    "ds4-agent",
    "ds4-bench",
    "ds4-eval",
    "council-autoresearch/rl/",
    "raft.py",
    "distill_dragon",
    "voice_judge",
    "pairwise_judge",
    "train_t3",
    "comfyui",
    "ComfyUI",
    "ollama serve",
    "LM Studio",
    "lm-studio",
    "steam_osx",
    "air-lld",
    "Metal.xctoolchain",
)

_VM_PAGE_RE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_RE = re.compile(
    r"^Pages (free|active|inactive|speculative|wired down|purgeable|occupied by compressor):\s+(\d+)\.",
    re.M,
)
# pmset -g powerstate IOPMrootDomain columns: Driver ID | Current State | Max State | Desc
# Capture column 1 (Current State), NOT column 2 (Max State, which is always 4).
_POWERSTATE_RE = re.compile(r"IOPMrootDomain\s+(\d+)\s+\d+")
_BOOTTIME_RE = re.compile(r"sec\s*=\s*(\d+)")

_CONTROL_FIELDS: tuple[str, ...] = ("enabled", "paused_until_undock", "cooldown_until_epoch")
_OBSERVABLE_FIELDS: tuple[str, ...] = (
    "enabled",
    "paused_until_undock",
    "phase",
    "last_event",
    "last_reason",
    "consecutive_ready",
    "consecutive_fail",
    "cooldown_until_epoch",
    "last_heartbeat_at",
)


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    reason: str
    ac_power: bool = False
    awake: bool = False
    wired_gib: float = 0.0
    avail_gib: float = 0.0
    compressed_gib: float = 0.0
    busy_proc: str | None = None
    orphan_tb5_procs: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepDecision:
    action: str
    phase: str
    reason: str


def _sanctum_root() -> Path:
    return Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))


def autodock_state_path() -> Path:
    return _sanctum_root() / "state" / "tb5-autodock.json"


def autodock_state_lock_path() -> Path:
    return _sanctum_root() / "state" / "tb5-autodock.state.lock"


def autodock_lock_path() -> Path:
    return _sanctum_root() / "state" / "tb5-autodock.lock"


def autodock_log_path() -> Path:
    return _sanctum_root() / "logs" / "tb5-autodock.log"


@contextlib.contextmanager
def _autodock_state_lock() -> Iterator[None]:
    lock_path = autodock_state_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        msg = f"refusing symlinked autodock state lock: {lock_path}"
        raise RuntimeError(msg)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _default_autodock_state() -> dict[str, Any]:
    return {
        "enabled": True,
        "paused_until_undock": False,
        "phase": "idle",
        "last_event": "init",
        "last_reason": "",
        "consecutive_ready": 0,
        "consecutive_fail": 0,
        "cooldown_until_epoch": 0.0,
        "last_heartbeat_at": None,
        "updated_at": None,
    }


def load_autodock_state() -> dict[str, Any]:
    path = autodock_state_path()
    default = _default_autodock_state()
    if not path.is_file() or path.is_symlink():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = dict(default)
            merged.update(raw)
            return merged
    except (OSError, json.JSONDecodeError):
        pass
    return default


def save_autodock_state(data: dict[str, Any]) -> Path:
    path = autodock_state_path()
    payload = dict(data)
    payload["updated_at"] = datetime.now(UTC).isoformat()
    _atomic_write_0600(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path


def _state_signature(state: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(state.get(k) for k in _OBSERVABLE_FIELDS)


def set_autodock_enabled(enabled: bool) -> dict[str, Any]:
    with _autodock_state_lock():
        state = load_autodock_state()
        state["enabled"] = bool(enabled)
        if enabled:
            state["paused_until_undock"] = False
            state["cooldown_until_epoch"] = 0.0
            state["phase"] = "idle"
            state["last_event"] = "enabled"
            state["last_reason"] = "operator enabled auto-dock"
        else:
            state["phase"] = "disabled"
            state["last_event"] = "disabled"
            state["last_reason"] = "operator disabled auto-dock"
        save_autodock_state(state)
        return state


def latch_manual_down(*, bridge_active: bool | None = None) -> dict[str, Any]:
    """Pause auto-dock until physical cable undock when operator manually runs ``tb5 down``."""
    if bridge_active is None:
        # One missed read must not decide this either: without the latch the daemon docks
        # again seconds after the operator's `tb5 down`. A good read ends the question;
        # only ``DEFAULT_CARRIER_DOWN_TICKS`` misses in a row mean the cable is out.
        bridge_active = False
        for attempt in range(DEFAULT_CARRIER_DOWN_TICKS):
            carrier, _ = probe_bridge_carrier(check_peer=False)
            if carrier:
                bridge_active = True
                break
            if attempt + 1 < DEFAULT_CARRIER_DOWN_TICKS:
                time.sleep(0.5)
    with _autodock_state_lock():
        state = load_autodock_state()
        if bridge_active:
            state["paused_until_undock"] = True
            state["phase"] = "paused_until_undock"
            state["last_event"] = "manual_down"
            state["last_reason"] = "operator ran tb5 down while docked; waiting for undock or auto resume"
        else:
            state["paused_until_undock"] = False
            state["phase"] = "idle"
            state["last_event"] = "manual_down"
            state["last_reason"] = "operator ran tb5 down"
        state["consecutive_ready"] = 0
        state["consecutive_fail"] = 0
        save_autodock_state(state)
        return state


def clear_manual_pause() -> dict[str, Any]:
    with _autodock_state_lock():
        state = load_autodock_state()
        state["paused_until_undock"] = False
        state["cooldown_until_epoch"] = 0.0
        if state.get("phase") in ("paused_until_undock", "cooldown"):
            state["phase"] = "idle"
        state["last_event"] = "resumed"
        state["last_reason"] = "manual pause cleared"
        save_autodock_state(state)
        return state


# ─── Live Probes ─────────────────────────────────────────────────────────────


def system_uptime_sec() -> float:
    """Return local host uptime in seconds (high fallback on non-macOS/failure)."""
    bid = current_boot_id()
    if bid > 0:
        return max(0.0, time.time() - float(bid))
    return POST_BOOT_GRACE_SEC + 1.0


def is_host_boot_ready(*, boot_id: int | None = None, uptime_sec: float | None = None) -> bool:
    """Honor Sanctum's permanent ``boot-ready.json`` contract before parking local seats after reboot.

    Prevents Auto-Dock from parking ``:1337``/``:8008`` at ``t+60s`` while ``apple-post-boot.sh``
    is still waiting for core listeners to bind (which otherwise causes false Signal pages).
    """
    uptime = system_uptime_sec() if uptime_sec is None else uptime_sec
    if uptime < POST_BOOT_GRACE_SEC:
        return False
    marker = _sanctum_root() / "state" / "boot-ready.json"
    if not marker.is_file() or marker.is_symlink():
        return True
    bid = current_boot_id() if boot_id is None else boot_id
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and int(data.get("boot_id") or 0) == bid and data.get("ready") is True:
            return True
    except (OSError, json.JSONDecodeError, ValueError):
        return uptime >= 660.0
    # Fallback after 11 minutes so a wedged post-boot script never blocks Auto-Dock forever
    return uptime >= 660.0


def read_bridge_carrier(bridge_iface: str = "bridge0") -> tuple[bool, str]:
    """Return ``(carrier_up, why_not)`` from one ``ifconfig`` read of the bridge.

    ``why_not`` is empty when the carrier is up. Otherwise it names the kind of miss:
    ``ifconfig_timeout`` (no answer within 3 s), ``ifconfig_rc=N``, ``ifconfig_<Error>``,
    or ``status_not_active``. Only the last one is ifconfig saying the link is down; the
    others are a probe that failed, which says nothing about the cable.
    """
    try:
        res = subprocess.run(
            ["/sbin/ifconfig", bridge_iface],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "ifconfig_timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"ifconfig_{type(exc).__name__}"
    if res.returncode != 0:
        return False, f"ifconfig_rc={res.returncode}"
    if "status: active" not in res.stdout:
        return False, "status_not_active"
    return True, ""


def probe_bridge_carrier(
    *,
    bridge_iface: str = "bridge0",
    peer_ip: str = DEFAULT_TB5_PEER_IP,
    peer_port: int = 22,
    check_peer: bool = True,
) -> tuple[bool, bool]:
    """Return ``(carrier_up, peer_reachable)`` for the local Thunderbolt 5 bridge.

    Uses a direct TCP connect to ``peer_ip:22`` rather than ICMP ping because macOS
    Application Firewall Stealth Mode silently drops ICMP echo packets on TB5.
    Pass ``check_peer=False`` to check physical carrier locally without touching MBP sshd.
    """
    carrier, _why_not = read_bridge_carrier(bridge_iface)
    if not carrier:
        return False, False
    if not check_peer:
        return True, True

    try:
        with socket.create_connection((peer_ip, peer_port), timeout=1.5):
            return True, True
    except OSError:
        return True, False


def parse_mbp_preflight(
    raw: str,
    *,
    max_wired_gib: float = MBP_MAX_WIRED_GIB,
    min_avail_gib: float = MBP_MIN_AVAIL_GIB,
    max_compressed_gib: float = MBP_MAX_COMPRESSED_GIB,
    busy_patterns: tuple[str, ...] = MBP_BUSY_GPU_PATTERNS,
) -> PreflightResult:
    """Parse batched MBP preflight output into a structured PreflightResult."""
    # Split off PS explicitly so an arbitrary process argv line containing `=== ... ===`
    # can never spoof earlier BATT / POWER / VM sections.
    header_part, ps_sep, ps_text = raw.partition("=== PS ===")
    if not ps_sep:
        ps_text = ""

    sections: dict[str, str] = {}
    current = ""
    buf: list[str] = []
    for line in header_part.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            if current:
                sections[current] = "\n".join(buf)
            current = line[4:-4].strip()
            buf = []
        else:
            buf.append(line)
    if current:
        sections[current] = "\n".join(buf)

    batt = sections.get("BATT", "")
    ac_power = "'AC Power'" in batt or "AC Power" in batt

    pwr = sections.get("POWER", "")
    m_pwr = _POWERSTATE_RE.search(pwr)
    # IOPMrootDomain Current State (col 1): 4 = ON/awake, <4 = DarkWake/Sleep
    awake = bool(m_pwr and int(m_pwr.group(1)) >= 4)

    vm = sections.get("VM", "")
    m_page = _VM_PAGE_RE.search(vm)
    page_size = int(m_page.group(1)) if m_page else 16384
    pages: dict[str, int] = {m.group(1): int(m.group(2)) for m in _VM_STAT_RE.finditer(vm)}
    gib = float(1024**3)
    wired_gib = round((pages.get("wired down", 0) * page_size) / gib, 2)
    compressed_gib = round((pages.get("occupied by compressor", 0) * page_size) / gib, 2)
    avail_pages = (
        pages.get("free", 0)
        + pages.get("inactive", 0)
        + pages.get("speculative", 0)
        + pages.get("purgeable", 0)
    )
    avail_gib = round((avail_pages * page_size) / gib, 2)

    busy_proc: str | None = None
    orphan_procs: list[str] = []
    for line in ps_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if (
            "omlx_tb5_runner" in stripped
            or "omlx.cluster.inference_worker" in stripped
            or "sanctum_mlx_peer_guard" in stripped
            or ("sanctum-mlx" in stripped and "--layer-range" in stripped)
            or ("ds4-server" in stripped and f"--port {DEFAULT_CLUSTER_PORT}" in stripped)
        ):
            orphan_procs.append(stripped[:120])
            continue
        if busy_proc is None:
            for pat in busy_patterns:
                if pat in stripped:
                    busy_proc = f"{pat} ({stripped[:80]})"
                    break

    orphans = tuple(orphan_procs)

    if not ac_power:
        return PreflightResult(
            ok=False,
            reason="mbp_on_battery",
            ac_power=False,
            awake=awake,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            orphan_tb5_procs=orphans,
        )
    if not awake:
        return PreflightResult(
            ok=False,
            reason="mbp_not_awake",
            ac_power=ac_power,
            awake=False,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            orphan_tb5_procs=orphans,
        )
    if busy_proc is not None:
        return PreflightResult(
            ok=False,
            reason=f"mbp_gpu_busy:{busy_proc}",
            ac_power=ac_power,
            awake=awake,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            busy_proc=busy_proc,
            orphan_tb5_procs=orphans,
        )
    if wired_gib > max_wired_gib:
        return PreflightResult(
            ok=False,
            reason=f"mbp_wired_high:{wired_gib:.1f}GiB>{max_wired_gib:.0f}GiB",
            ac_power=ac_power,
            awake=awake,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            orphan_tb5_procs=orphans,
        )
    if compressed_gib > max_compressed_gib:
        return PreflightResult(
            ok=False,
            reason=f"mbp_compressed_high:{compressed_gib:.1f}GiB>{max_compressed_gib:.0f}GiB",
            ac_power=ac_power,
            awake=awake,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            orphan_tb5_procs=orphans,
        )
    if avail_gib < min_avail_gib:
        return PreflightResult(
            ok=False,
            reason=f"mbp_avail_low:{avail_gib:.1f}GiB<{min_avail_gib:.0f}GiB",
            ac_power=ac_power,
            awake=awake,
            wired_gib=wired_gib,
            avail_gib=avail_gib,
            compressed_gib=compressed_gib,
            orphan_tb5_procs=orphans,
        )
    return PreflightResult(
        ok=True,
        reason="ok",
        ac_power=True,
        awake=True,
        wired_gib=wired_gib,
        avail_gib=avail_gib,
        compressed_gib=compressed_gib,
        orphan_tb5_procs=orphans,
    )


def probe_mbp_preflight(peer_host: str = DEFAULT_TB5_PEER_HOST) -> PreflightResult:
    """Query MBP AC power, wake state, VM headroom, and competing GPU processes in one SSH call."""
    clean_peer = validate_tb5_peer_host(peer_host)
    remote_cmd = (
        "echo '=== BATT ==='; /usr/bin/pmset -g batt; "
        "echo '=== POWER ==='; /usr/bin/pmset -g powerstate IOPMrootDomain; "
        "echo '=== VM ==='; /usr/bin/vm_stat; "
        "echo '=== PS ==='; /bin/ps -axo command="
    )
    try:
        res = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=3",
                "-o",
                "ServerAliveInterval=2",
                "-o",
                "ServerAliveCountMax=1",
                "--",
                clean_peer,
                remote_cmd,
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if res.returncode != 0:
            return PreflightResult(ok=False, reason=f"mbp_ssh_rc_{res.returncode}")
        return parse_mbp_preflight(res.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        return PreflightResult(ok=False, reason=f"mbp_ssh_error:{exc.__class__.__name__}")


def is_cluster_process_alive(cluster_state: dict[str, Any], *, boot_id: int | None = None) -> bool:
    if not cluster_state.get("active"):
        return False
    lease_bid = int(cluster_state.get("boot_id") or 0)
    cur_bid = current_boot_id() if boot_id is None else boot_id
    if lease_bid > 0 and cur_bid > 0 and lease_bid != cur_bid:
        return False
    pid = int(cluster_state.get("pid") or 0)
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    worker_pid = int(cluster_state.get("worker_pid") or 0)
    if worker_pid > 1:
        try:
            os.kill(worker_pid, 0)
        except OSError:
            return False
    tunnel_pid = int(cluster_state.get("tunnel_pid") or 0)
    if tunnel_pid > 1:
        try:
            os.kill(tunnel_pid, 0)
        except OSError:
            return False
    return True


def _validated_loopback_base(endpoint: str) -> str | None:
    """Strictly allow ``http://127.0.0.1:<port>`` or ``http://127.0.0.1:<port>/v1``."""
    try:
        parsed = urlparse(endpoint.strip())
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port is None
        or port < 1024
        or port > 65535
    ):
        return None
    clean_path = parsed.path.rstrip("/")
    if clean_path not in ("", "/v1"):
        return None
    return f"http://127.0.0.1:{port}{clean_path}"


def probe_cluster_endpoint(endpoint: str) -> bool:
    """Probe loopback TB5 OpenAI ``/models`` endpoint (strictly 127.0.0.1, no redirects, 2 attempts)."""
    base = _validated_loopback_base(endpoint)
    if not base:
        return False
    url = f"{base}/models"
    for attempt in range(2):
        try:
            resp = httpx.get(url, timeout=5.0, follow_redirects=False)
            if resp.status_code == 200:
                body = resp.json()
                data = body.get("data") if isinstance(body, dict) else None
                if isinstance(data, list) and len(data) > 0:
                    return True
        except (httpx.HTTPError, ValueError):
            pass
        if attempt == 0:
            time.sleep(0.5)
    return False


def _is_within_boot_grace(cluster_state: dict[str, Any], now_epoch: float) -> bool:
    if cluster_state.get("phase") != "booting":
        return False
    started_raw = cluster_state.get("started_at")
    if not isinstance(started_raw, str):
        return False
    try:
        started_dt = datetime.fromisoformat(started_raw)
        age = max(0.0, now_epoch - started_dt.timestamp())
        return age <= BOOT_GRACE_SEC
    except ValueError:
        return False


def _default_start_cluster(
    peer_host: str,
    port: int,
    *,
    stop_check: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    clean_peer = validate_tb5_peer_host(peer_host)
    sanctum_bin = Path(sys.executable).parent / "sanctum"
    if not sanctum_bin.is_file():
        sanctum_bin = Path("/opt/homebrew/bin/sanctum")
    cmd = [
        str(sanctum_bin),
        "hive",
        "tb5",
        "up",
        "--engine",
        "ds4",
        "--peer",
        clean_peer,
        "--port",
        str(port),
        "--wait-ci",
        "0",
        "--json",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"launch_error:{exc}"

    deadline = time.monotonic() + 360.0
    try:
        while proc.poll() is None:
            if stop_check is not None and stop_check():
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5.0)
                return False, "daemon_stopping"
            if time.monotonic() >= deadline:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5.0)
                return False, "launch_timeout_360s"
            time.sleep(0.5)
        stdout, stderr = proc.communicate(timeout=5.0)
        if proc.returncode == 0:
            return True, "ok"
        detail = (stderr or stdout or f"rc={proc.returncode}").strip()
        return False, detail[:240]
    except (OSError, subprocess.SubprocessError) as exc:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        return False, f"launch_error:{exc}"


# ─── Controller State Machine ────────────────────────────────────────────────


class AutoDockController:
    """Pure, testable TB5 Auto-Dock controller with injected side-effect seams."""

    def __init__(
        self,
        *,
        peer_host: str = DEFAULT_TB5_PEER_HOST,
        peer_ip: str = DEFAULT_TB5_PEER_IP,
        port: int = DEFAULT_CLUSTER_PORT,
        debounce_ticks: int = DEFAULT_DEBOUNCE_TICKS,
        unhealthy_ticks: int = DEFAULT_UNHEALTHY_TICKS,
        carrier_down_ticks: int = DEFAULT_CARRIER_DOWN_TICKS,
        cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
        heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC,
        preflight_backoff_sec: float = DEFAULT_PREFLIGHT_BACKOFF_SEC,
        probe_bridge_fn: Callable[[], tuple[bool, bool]] | None = None,
        probe_carrier_fn: Callable[[], bool] | None = None,
        probe_preflight_fn: Callable[[], PreflightResult] | None = None,
        probe_endpoint_fn: Callable[[str], bool] | None = None,
        load_cluster_fn: Callable[[], dict[str, Any]] | None = None,
        is_alive_fn: Callable[[dict[str, Any]], bool] | None = None,
        detect_local_builds_fn: Callable[[], list[str]] | None = None,
        start_cluster_fn: Callable[[], tuple[bool, str]] | None = None,
        stop_cluster_fn: Callable[[], dict[str, Any]] | None = None,
        reap_orphan_peer_fn: Callable[[], bool] | None = None,
        heartbeat_fn: Callable[[], bool] | None = None,
        load_state_fn: Callable[[], dict[str, Any]] | None = None,
        save_state_fn: Callable[[dict[str, Any]], Any] | None = None,
        uptime_fn: Callable[[], float] | None = None,
        boot_id_fn: Callable[[], int] | None = None,
        boot_ready_fn: Callable[[], bool] | None = None,
        stop_check_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.peer_host = validate_tb5_peer_host(peer_host)
        self.peer_ip = peer_ip
        self.port = int(port)
        self.debounce_ticks = max(1, int(debounce_ticks))
        self.unhealthy_ticks = max(1, int(unhealthy_ticks))
        self.carrier_down_ticks = max(1, int(carrier_down_ticks))
        self.cooldown_sec = float(cooldown_sec)
        self.heartbeat_sec = float(heartbeat_sec)
        self.preflight_backoff_sec = max(0.0, float(preflight_backoff_sec))

        self._custom_bridge_fn = probe_bridge_fn
        self._probe_bridge = probe_bridge_fn or (lambda: probe_bridge_carrier(peer_ip=self.peer_ip, check_peer=True))
        # What kind of miss the last default carrier read was ("" after a good read, and
        # always "" with an injected probe). It only ends up in a miss's log line.
        self._carrier_miss_why: str = ""
        self._probe_carrier = probe_carrier_fn or (
            (lambda: probe_bridge_fn()[0]) if probe_bridge_fn is not None else self._read_carrier
        )
        self._probe_preflight = probe_preflight_fn or (lambda: probe_mbp_preflight(peer_host=self.peer_host))
        self._probe_endpoint = probe_endpoint_fn or probe_cluster_endpoint
        self._load_cluster = load_cluster_fn or load_cluster_state
        self._is_alive = is_alive_fn or is_cluster_process_alive
        self._detect_local_builds = detect_local_builds_fn or detect_active_heavy_builds
        self._start_cluster = start_cluster_fn or (
            lambda: _default_start_cluster(self.peer_host, self.port, stop_check=stop_check_fn)
        )
        self._stop_cluster = stop_cluster_fn or (lambda: stop_tb5_cluster(unpark_local=True))
        self._reap_orphan_peer = reap_orphan_peer_fn or (
            lambda: reap_remote_tb5_workers(self.peer_host, engine="all", port=self.port)
        )
        self._heartbeat = heartbeat_fn or heartbeat_cluster_lease
        self._uses_default_store = load_state_fn is None and save_state_fn is None
        self._load_state = load_state_fn or load_autodock_state
        self._save_state = save_state_fn or save_autodock_state
        self._uptime = uptime_fn or system_uptime_sec
        self._boot_id = boot_id_fn or current_boot_id
        self._boot_ready = boot_ready_fn or (
            lambda: is_host_boot_ready(boot_id=self._boot_id(), uptime_sec=self._uptime())
        )
        self._last_heartbeat_mono: float = 0.0
        self._preflight_defer_until_mono: float = 0.0
        self._last_defer_reason: str = ""
        self._carrier_misses: int = 0

    def _carrier_lost(self, carrier_up: bool) -> bool:
        """Count one carrier read; True once ``carrier_down_ticks`` in a row have missed.

        Kept in memory, not in the state file: a restarted daemon starts the count again,
        which can only delay the verdict, never hasten it.
        """
        if carrier_up:
            self._carrier_misses = 0
            return False
        self._carrier_misses = min(self._carrier_misses + 1, self.carrier_down_ticks)
        return self._carrier_misses >= self.carrier_down_ticks

    def _read_carrier(self) -> bool:
        """The default carrier read. Keeps the kind of miss, so the log can tell a probe
        that timed out from a link that ifconfig reported down."""
        carrier_up, self._carrier_miss_why = read_bridge_carrier()
        return carrier_up

    def _carrier_miss_decision(self, state: dict[str, Any], default_phase: str) -> StepDecision:
        """A carrier miss that has not lasted: report it, change nothing."""
        why = f":{self._carrier_miss_why}" if self._carrier_miss_why else ""
        return StepDecision(
            action="wait",
            phase=str(state.get("phase") or default_phase),
            reason=f"carrier_miss:{self._carrier_misses}/{self.carrier_down_ticks}{why}",
        )

    def _commit_state(
        self,
        orig: dict[str, Any],
        updated: dict[str, Any],
        *,
        mutated_controls: set[str] | None = None,
    ) -> None:
        """Persist state only on change, preserving concurrent operator control mutations."""
        controls = mutated_controls or set()
        if self._uses_default_store:
            with _autodock_state_lock():
                disk = load_autodock_state()
                merged = dict(updated)
                for key in _CONTROL_FIELDS:
                    if key not in controls:
                        merged[key] = disk.get(key)
                if not merged.get("enabled", True):
                    merged["phase"] = "disabled"
                elif merged.get("paused_until_undock") and merged.get("phase") not in ("active", "active_degraded", "booting_external"):
                    merged["phase"] = "paused_until_undock"
                if _state_signature(disk) != _state_signature(merged):
                    save_autodock_state(merged)
            return

        if _state_signature(orig) != _state_signature(updated):
            self._save_state(updated)

    def step(self, *, now_mono: float | None = None, now_epoch: float | None = None) -> StepDecision:
        mono = time.monotonic() if now_mono is None else now_mono
        epoch = time.time() if now_epoch is None else now_epoch

        orig = self._load_state()
        state = dict(orig)
        if not state.get("enabled", True):
            if state.get("phase") != "disabled":
                state["phase"] = "disabled"
                self._commit_state(orig, state)
            return StepDecision(action="noop", phase="disabled", reason="auto-dock disabled")

        cstate = self._load_cluster()

        # ── Branch A: TB5 cluster is recorded active ──
        if cstate.get("active"):
            # Check physical carrier locally first (no :22 sshd preauth spam while docked)
            carrier_up = self._probe_carrier()
            carrier_lost = self._carrier_lost(carrier_up)
            lease_bid = int(cstate.get("boot_id") or 0)
            cur_bid = self._boot_id()
            stale_boot = lease_bid > 0 and cur_bid > 0 and lease_bid != cur_bid
            alive = False if stale_boot else self._is_alive(cstate)

            # Physical cable pulled, pre-reboot stale lease, or cluster process died -> deadman restore
            if carrier_lost or not alive:
                if carrier_lost:
                    why = "cable_unplugged"
                elif stale_boot:
                    why = "pre_reboot_lease_cleared"
                else:
                    why = "cluster_pid_exited"
                self._stop_cluster()
                state["consecutive_ready"] = 0
                state["consecutive_fail"] = 0
                mutated: set[str] = set()
                if carrier_lost:
                    state["paused_until_undock"] = False
                    mutated.add("paused_until_undock")
                elif not stale_boot:
                    state["cooldown_until_epoch"] = epoch + self.cooldown_sec
                    mutated.add("cooldown_until_epoch")
                state["phase"] = "idle" if (carrier_lost or stale_boot) else "cooldown"
                state["last_event"] = "deadman_down"
                state["last_reason"] = why
                self._commit_state(orig, state, mutated_controls=mutated)
                return StepDecision(action="stopped", phase=state["phase"], reason=why)

            if not carrier_up:
                # A live cluster and one missed carrier read: not an unplugged cable yet.
                # Nothing is stopped, probed or written until the miss has lasted.
                return self._carrier_miss_decision(state, "active")

            if _is_within_boot_grace(cstate, epoch):
                state["phase"] = "booting_external"
                state["last_event"] = "boot_in_progress"
                state["last_reason"] = "TB5 cluster currently booting"
                self._commit_state(orig, state)
                return StepDecision(action="wait", phase="booting_external", reason="boot_in_progress")

            endpoint = str(cstate.get("endpoint") or f"http://127.0.0.1:{self.port}/v1")
            ep_ok = self._probe_endpoint(endpoint)
            if ep_ok:
                state["consecutive_fail"] = 0
                state["consecutive_ready"] = 0
                state["phase"] = "active"
                state["last_reason"] = f"healthy:{endpoint}"
                if (
                    self._last_heartbeat_mono == 0.0
                    or (mono - self._last_heartbeat_mono) >= self.heartbeat_sec
                ) and self._heartbeat():
                    self._last_heartbeat_mono = mono
                    state["last_heartbeat_at"] = datetime.now(UTC).isoformat()
                    state["last_event"] = "heartbeat"
                self._commit_state(orig, state)
                return StepDecision(action="healthy", phase="active", reason=f"healthy:{endpoint}")

            # Endpoint failed while carrier up and PID alive -> check peer :22 to classify cause
            _, peer_ping_ok = self._probe_bridge()
            fails = int(state.get("consecutive_fail") or 0) + 1
            state["consecutive_fail"] = fails
            if fails >= self.unhealthy_ticks:
                why = "peer_unreachable" if not peer_ping_ok else "endpoint_unhealthy"
                self._stop_cluster()
                state["consecutive_fail"] = 0
                state["consecutive_ready"] = 0
                state["cooldown_until_epoch"] = epoch + self.cooldown_sec
                state["phase"] = "cooldown"
                state["last_event"] = "deadman_down"
                state["last_reason"] = why
                self._commit_state(orig, state, mutated_controls={"cooldown_until_epoch"})
                return StepDecision(action="stopped", phase="cooldown", reason=why)

            state["phase"] = "active_degraded"
            state["last_event"] = "probe_miss"
            state["last_reason"] = f"probe_miss:{fails}/{self.unhealthy_ticks}"
            self._commit_state(orig, state)
            return StepDecision(action="degraded", phase="active_degraded", reason=state["last_reason"])

        # ── Branch B: TB5 cluster is NOT active ──
        carrier_up = self._probe_carrier()
        carrier_lost = self._carrier_lost(carrier_up)
        if not carrier_up and not carrier_lost:
            # One missed read must not release the manual-down latch or reset the dock
            # debounce: it did both on 2026-12-07 and 2026-12-08, minutes after `tb5 down`.
            return self._carrier_miss_decision(state, "idle")
        if carrier_lost:
            # ONLY physical cable unplug clears the manual-down pause latch
            cleared = bool(state.get("paused_until_undock"))
            state["paused_until_undock"] = False
            state["consecutive_ready"] = 0
            state["consecutive_fail"] = 0
            state["phase"] = "idle"
            self._preflight_defer_until_mono = 0.0
            if cleared:
                state["last_event"] = "undock_rearmed"
                state["last_reason"] = "cable disconnected; auto-dock re-armed"
            else:
                state["last_reason"] = "bridge_inactive"
            self._commit_state(orig, state, mutated_controls={"paused_until_undock"} if cleared else set())
            return StepDecision(action="idle", phase="idle", reason=state["last_reason"])

        # Honor manual-down latch BEFORE touching MBP :22 or SSH
        if state.get("paused_until_undock"):
            state["phase"] = "paused_until_undock"
            self._commit_state(orig, state)
            return StepDecision(action="paused", phase="paused_until_undock", reason="manual_down_latch")

        cooldown_until = float(state.get("cooldown_until_epoch") or 0.0)
        if epoch < cooldown_until:
            remaining = int(cooldown_until - epoch)
            state["phase"] = "cooldown"
            state["last_reason"] = f"cooldown:{remaining}s"
            self._commit_state(orig, state)
            return StepDecision(action="cooldown", phase="cooldown", reason=state["last_reason"])

        # Wait for post-boot readiness (`boot-ready.json` for THIS boot) so Auto-Dock
        # never parks :1337/:8008 while `apple-post-boot.sh` is still verifying core ports.
        if not self._boot_ready():
            state["consecutive_ready"] = 0
            state["phase"] = "waiting_preflight"
            state["last_reason"] = "post_boot_grace"
            self._commit_state(orig, state)
            return StepDecision(action="defer", phase="waiting_preflight", reason="post_boot_grace")

        # Verify TB5 peer TCP :22 reachability before SSH preflight
        carrier_up, peer_ping_ok = self._probe_bridge()
        if not carrier_up:
            state["consecutive_ready"] = 0
            state["phase"] = "idle"
            state["last_reason"] = "bridge_inactive"
            self._commit_state(orig, state)
            return StepDecision(action="idle", phase="idle", reason="bridge_inactive")
        if not peer_ping_ok:
            # Cable still attached (e.g. MBP asleep) — keep latch untouched, wait quietly
            state["consecutive_ready"] = 0
            state["phase"] = "idle"
            state["last_reason"] = "peer_offline"
            self._commit_state(orig, state)
            return StepDecision(action="idle", phase="idle", reason="peer_offline")

        local_builds = self._detect_local_builds()
        if local_builds:
            state["consecutive_ready"] = 0
            state["phase"] = "waiting_preflight"
            state["last_event"] = "deferred"
            state["last_reason"] = f"local_ci_busy:{local_builds[0][:60]}"
            self._commit_state(orig, state)
            return StepDecision(action="defer", phase="waiting_preflight", reason=state["last_reason"])

        # Back off repeated SSH preflight probes when MBP was recently busy/on-battery
        if self.preflight_backoff_sec > 0.0 and mono < self._preflight_defer_until_mono:
            return StepDecision(
                action="defer",
                phase="waiting_preflight",
                reason=self._last_defer_reason or "preflight_backoff",
            )

        pre = self._probe_preflight()
        if pre.orphan_tb5_procs:
            # Self-heal stranded peer TB5 workers while local cluster state is inactive
            # (otherwise a leaked 103 GiB worker fails preflight with mbp_compressed_high forever).
            # Re-check disk cluster state first so we never collide with a concurrent manual `tb5 up`.
            fresh_cstate = self._load_cluster()
            if not fresh_cstate.get("active"):
                reaped_ok = self._reap_orphan_peer()
                state["consecutive_ready"] = 0
                state["phase"] = "waiting_preflight"
                state["last_event"] = "reaped_orphan" if reaped_ok else "orphan_reap_failed"
                state["last_reason"] = (
                    f"orphan_tb5_reaped:{len(pre.orphan_tb5_procs)}"
                    if reaped_ok
                    else f"orphan_tb5_reap_failed:{len(pre.orphan_tb5_procs)}"
                )
                self._last_defer_reason = state["last_reason"]
                if reaped_ok:
                    self._preflight_defer_until_mono = 0.0
                elif self.preflight_backoff_sec > 0.0:
                    self._preflight_defer_until_mono = mono + self.preflight_backoff_sec
                self._commit_state(orig, state)
                return StepDecision(
                    action="reaped_orphan" if reaped_ok else "defer",
                    phase="waiting_preflight",
                    reason=state["last_reason"],
                )
        if not pre.ok:
            state["consecutive_ready"] = 0
            state["phase"] = "waiting_preflight"
            state["last_event"] = "deferred"
            state["last_reason"] = pre.reason
            self._last_defer_reason = pre.reason
            if self.preflight_backoff_sec > 0.0:
                self._preflight_defer_until_mono = mono + self.preflight_backoff_sec
            self._commit_state(orig, state)
            return StepDecision(action="defer", phase="waiting_preflight", reason=pre.reason)

        self._preflight_defer_until_mono = 0.0
        ready = int(state.get("consecutive_ready") or 0) + 1
        state["consecutive_ready"] = ready
        if ready < self.debounce_ticks:
            state["phase"] = "debouncing"
            state["last_event"] = "debouncing"
            state["last_reason"] = f"dock_debounce:{ready}/{self.debounce_ticks}"
            self._commit_state(orig, state)
            return StepDecision(action="debounce", phase="debouncing", reason=state["last_reason"])

        # Re-check operator control flags immediately before launching 320B
        if self._uses_default_store:
            fresh = load_autodock_state()
            if not fresh.get("enabled", True):
                return StepDecision(action="noop", phase="disabled", reason="auto-dock disabled")
            if fresh.get("paused_until_undock"):
                return StepDecision(action="paused", phase="paused_until_undock", reason="manual_down_latch")

        # Debounce met -> boot TB5 tandem Sovereign Oracle (:31337)
        state["phase"] = "booting"
        state["last_event"] = "booting"
        state["last_reason"] = f"launching ds4 TB5 tandem on :{self.port}"
        self._commit_state(orig, state)

        ok, detail = self._start_cluster()
        post_orig = self._load_state()
        post_state = dict(post_orig)
        post_state["consecutive_ready"] = 0
        post_state["consecutive_fail"] = 0
        if ok:
            self._last_heartbeat_mono = mono
            post_state["phase"] = "active"
            post_state["last_event"] = "started"
            post_state["last_reason"] = f"live on http://127.0.0.1:{self.port}/v1"
            post_state["last_heartbeat_at"] = datetime.now(UTC).isoformat()
            self._commit_state(post_orig, post_state)
            return StepDecision(action="started", phase="active", reason=post_state["last_reason"])

        post_state["phase"] = "cooldown"
        post_state["cooldown_until_epoch"] = epoch + self.cooldown_sec
        post_state["last_event"] = "start_failed"
        post_state["last_reason"] = detail
        self._commit_state(post_orig, post_state, mutated_controls={"cooldown_until_epoch"})
        return StepDecision(action="start_failed", phase="cooldown", reason=detail)


def _log_line(msg: str) -> None:
    log_path = autodock_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size > LOG_MAX_BYTES:
            rotated = log_path.with_name(f"{log_path.name}.1")
            log_path.replace(rotated)
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {msg}\n")


def run_autodock_loop(
    *,
    peer_host: str = DEFAULT_TB5_PEER_HOST,
    peer_ip: str = DEFAULT_TB5_PEER_IP,
    port: int = DEFAULT_CLUSTER_PORT,
    poll_sec: float = DEFAULT_POLL_SEC,
    debounce_ticks: int = DEFAULT_DEBOUNCE_TICKS,
    once: bool = False,
) -> int:
    """Run the single-instance TB5 Auto-Dock daemon loop."""
    lock_path = autodock_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        _log_line(f"ERROR: refusing symlinked lock path {lock_path}")
        return 1
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log_line("another tb5-autodock instance is already running; exiting")
        os.close(lock_fd)
        return 0

    stop_flag = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    ctrl = AutoDockController(
        peer_host=peer_host,
        peer_ip=peer_ip,
        port=port,
        debounce_ticks=debounce_ticks,
        stop_check_fn=lambda: stop_flag,
    )
    last_sig = ("", "")
    _log_line(f"tb5-autodock starting (peer={peer_host}/{peer_ip}, port={port}, poll={poll_sec}s)")

    try:
        while not stop_flag:
            sleep_for = max(1.0, poll_sec)
            try:
                dec = ctrl.step()
            except Exception as exc:
                _log_line(f"ERROR in autodock tick: {exc}")
                dec = StepDecision(action="error", phase="error", reason=str(exc))
                sleep_for = max(sleep_for, 30.0)

            reason_prefix = dec.reason.split(":", 1)[0]
            sig = (dec.phase, reason_prefix)
            if sig != last_sig or dec.action in ("started", "stopped", "start_failed", "reaped_orphan"):
                _log_line(f"action={dec.action} phase={dec.phase} reason={dec.reason}")
                last_sig = sig

            if once:
                break
            # Interruptible sleep so SIGTERM exits promptly
            end = time.monotonic() + sleep_for
            while not stop_flag and time.monotonic() < end:
                time.sleep(min(0.5, max(0.05, end - time.monotonic())))
        return 0
    finally:
        _log_line("tb5-autodock stopped")
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
