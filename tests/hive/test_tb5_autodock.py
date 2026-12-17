"""Unit tests for Thunderbolt 5 Auto-Dock state machine, preflight parser, and CLI."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from typer.testing import CliRunner

from sanctum_cli.cli import app as cli_app
from sanctum_cli.hive import tb5_autodock
from sanctum_cli.hive.tb5_autodock import (
    AutoDockController,
    PreflightResult,
    autodock_state_path,
    clear_manual_pause,
    latch_manual_down,
    load_autodock_state,
    parse_mbp_preflight,
    probe_bridge_carrier,
    probe_cluster_endpoint,
    read_bridge_carrier,
    set_autodock_enabled,
)
from sanctum_cli.hive.tb5_cluster import (
    _LOCAL_MLX_LABELS,
    DEFAULT_CLUSTER_PORT,
    heartbeat_cluster_lease,
    save_cluster_state,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


SAMPLE_IDLE_MBP = """=== BATT ===
Now drawing from 'AC Power'
 -InternalBattery-0 (id=24707171)\t100%; charged; 0:00 remaining present: true
=== POWER ===
IOPMrootDomain              4          4  ON
=== VM ===
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                  3420563.
Pages active:                                2197787.
Pages inactive:                              2258544.
Pages speculative:                            178252.
Pages wired down:                             276808.
Pages purgeable:                              211334.
Pages occupied by compressor:                      0.
=== PS ===
/sbin/launchd
/usr/bin/ssh-agent
"""


def test_default_port_is_eleet_and_omlx_quigon_is_parked() -> None:
    assert DEFAULT_CLUSTER_PORT == 31337
    assert "haus.sanctum.omlx-quigon" in _LOCAL_MLX_LABELS
    assert "haus.sanctum.mlx" in _LOCAL_MLX_LABELS


def test_parse_mbp_preflight_ready_and_guards() -> None:
    ok = parse_mbp_preflight(SAMPLE_IDLE_MBP)
    assert ok.ok is True
    assert ok.ac_power is True
    assert ok.awake is True
    assert ok.wired_gib < 10.0
    assert ok.avail_gib > 80.0
    assert ok.compressed_gib == 0.0

    # Battery blocks auto-dock
    batt = parse_mbp_preflight(SAMPLE_IDLE_MBP.replace("AC Power", "Battery Power"))
    assert batt.ok is False and batt.reason == "mbp_on_battery"

    # Real macOS column order: col 1 = Current State (2 = DarkWake), col 2 = Max State (always 4)
    asleep = parse_mbp_preflight(SAMPLE_IDLE_MBP.replace("4          4  ON", "2          4  DARKWAKE"))
    assert asleep.ok is False and asleep.reason == "mbp_not_awake"

    # Competing GPU training or interactive ds4-agent blocks auto-dock, while idle editor on repo path does not
    busy = parse_mbp_preflight(SAMPLE_IDLE_MBP + "\npython3 /Users/operator/Projects/council-autoresearch/rl/raft.py\n")
    assert busy.ok is False and busy.reason.startswith("mbp_gpu_busy:")
    busy_ds4 = parse_mbp_preflight(SAMPLE_IDLE_MBP + "\n/Users/operator/Projects/ds4/ds4-agent -m gguf/model.gguf\n")
    assert busy_ds4.ok is False and busy_ds4.reason.startswith("mbp_gpu_busy:ds4-agent")
    editor = parse_mbp_preflight(SAMPLE_IDLE_MBP + "\nvim /Users/operator/Projects/council-autoresearch/README.md\n")
    assert editor.ok is True

    # Our own omlx_tb5_runner, sanctum-mlx --layer-range, and TB5 ds4-server --port 31337 workers are classified as orphans
    own = parse_mbp_preflight(SAMPLE_IDLE_MBP + "\npython3 /Users/operator/.sanctum/run/tb5/omlx_tb5_runner.py\n")
    assert own.ok is True
    assert len(own.orphan_tb5_procs) == 1
    own_rust = parse_mbp_preflight(
        SAMPLE_IDLE_MBP
        + "\n/Users/operator/.sanctum/bin/sanctum-mlx --model /Users/operator/.omlx/models/GLM-5.3-Flash-oQ3e-mtp --layer-range 14..45\n"
    )
    assert own_rust.ok is True
    assert len(own_rust.orphan_tb5_procs) == 1
    own_ds4 = parse_mbp_preflight(
        SAMPLE_IDLE_MBP
        + "\n/Users/operator/Projects/ds4/ds4-server -m gguf/DeepSeek-V4.1-Flash-1214-IQ2_XXS-Q2_K-imatrix.gguf --host 127.0.0.1 --port 31337 --ssd-streaming\n"
    )
    assert own_ds4.ok is True
    assert len(own_ds4.orphan_tb5_procs) == 1

    # High wired RAM (>22 GiB) blocks auto-dock
    heavy_ram = parse_mbp_preflight(SAMPLE_IDLE_MBP.replace("276808.", "1800000."))
    assert heavy_ram.ok is False and heavy_ram.reason.startswith("mbp_wired_high:")

    # High compressed memory (>16 GiB) blocks auto-dock
    heavy_comp = parse_mbp_preflight(
        SAMPLE_IDLE_MBP.replace("Pages occupied by compressor:                      0.", "Pages occupied by compressor:                1200000.")
    )
    assert heavy_comp.ok is False and heavy_comp.reason.startswith("mbp_compressed_high:")

    # Process argv spoofing === BATT === in PS section cannot override real Battery Power
    spoof = SAMPLE_IDLE_MBP.replace("AC Power", "Battery Power") + "\npython3 -c '=== BATT ===\\nAC Power'\n"
    spoofed = parse_mbp_preflight(spoof)
    assert spoofed.ok is False and spoofed.reason == "mbp_on_battery"


def test_autodock_debounce_start_heartbeat_and_cable_pull(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    bridge = [True, True]
    cluster: dict[str, Any] = {"active": False}
    endpoint_ok = [True]
    starts: list[int] = []
    stops: list[int] = []
    heartbeats: list[int] = []

    def _start() -> tuple[bool, str]:
        starts.append(1)
        cluster.clear()
        cluster.update({
            "active": True,
            "phase": "running",
            "pid": os.getpid(),
            "endpoint": "http://127.0.0.1:31337/v1",
        })
        return True, "ok"

    def _stop() -> dict[str, Any]:
        stops.append(1)
        cluster.clear()
        cluster["active"] = False
        return {"ok": True}

    def _hb() -> bool:
        heartbeats.append(1)
        return True

    ctrl = AutoDockController(
        debounce_ticks=3,
        unhealthy_ticks=2,
        heartbeat_sec=300.0,
        preflight_backoff_sec=0.0,
        probe_bridge_fn=lambda: (bridge[0], bridge[1]),
        probe_preflight_fn=lambda: PreflightResult(ok=True, reason="ok", ac_power=True, awake=True),
        probe_endpoint_fn=lambda _ep: endpoint_ok[0],
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda c: bool(c.get("active")),
        detect_local_builds_fn=lambda: [],
        start_cluster_fn=_start,
        stop_cluster_fn=_stop,
        heartbeat_fn=_hb,
        uptime_fn=lambda: 999.0,
    )

    # 2 ticks debounce, 3rd tick boots
    assert ctrl.step(now_mono=10.0, now_epoch=1000.0).action == "debounce"
    assert ctrl.step(now_mono=15.0, now_epoch=1005.0).action == "debounce"
    assert len(starts) == 0
    dec = ctrl.step(now_mono=20.0, now_epoch=1010.0)
    assert dec.action == "started" and len(starts) == 1

    # Active healthy ticks; heartbeat fires after 300s; repeated unchanged ticks skip disk writes
    assert ctrl.step(now_mono=100.0, now_epoch=1090.0).action == "healthy"
    assert len(heartbeats) == 0
    mtime_before = autodock_state_path().stat().st_mtime_ns
    assert ctrl.step(now_mono=105.0, now_epoch=1095.0).action == "healthy"
    assert autodock_state_path().stat().st_mtime_ns == mtime_before

    assert ctrl.step(now_mono=325.0, now_epoch=1315.0).action == "healthy"
    assert len(heartbeats) == 1

    # Cable pulled -> deadman teardown once the carrier has missed 3 reads in a row (about
    # 10 s at the default poll). Not on the first miss: see the one-missed-read tests below.
    bridge[0] = False
    bridge[1] = False
    dec_miss = ctrl.step(now_mono=330.0, now_epoch=1320.0)
    assert dec_miss.action == "wait" and dec_miss.reason == "carrier_miss:1/3"
    assert ctrl.step(now_mono=335.0, now_epoch=1325.0).reason == "carrier_miss:2/3"
    assert len(stops) == 0
    dec_pull = ctrl.step(now_mono=340.0, now_epoch=1330.0)
    assert dec_pull.action == "stopped"
    assert dec_pull.reason == "cable_unplugged"
    assert len(stops) == 1


def test_autodock_manual_down_latch_survives_mbp_sleep_and_rearms_only_on_undock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    bridge = [True, True]
    starts: list[int] = []
    ctrl = AutoDockController(
        debounce_ticks=1,
        preflight_backoff_sec=0.0,
        probe_bridge_fn=lambda: (bridge[0], bridge[1]),
        probe_preflight_fn=lambda: PreflightResult(ok=True, reason="ok", ac_power=True, awake=True),
        load_cluster_fn=lambda: {"active": False},
        detect_local_builds_fn=lambda: [],
        start_cluster_fn=lambda: (starts.append(1) or True, "ok"),
        uptime_fn=lambda: 999.0,
    )

    latch_manual_down(bridge_active=True)
    assert ctrl.step(now_mono=10.0, now_epoch=1000.0).action == "paused"
    assert len(starts) == 0

    # MBP sleeps while cable stays plugged (carrier_up=True, peer_ping=False) -> latch MUST STAY SET
    bridge[1] = False
    assert ctrl.step(now_mono=15.0, now_epoch=1005.0).action == "paused"
    assert load_autodock_state()["paused_until_undock"] is True

    # MBP wakes while still plugged -> still paused!
    bridge[1] = True
    assert ctrl.step(now_mono=20.0, now_epoch=1010.0).action == "paused"
    assert len(starts) == 0

    # One missed carrier read with the cable still in (a slow `ifconfig`) -> latch MUST STAY SET.
    # On 2026-12-07 and 2026-12-08 one such miss re-armed the dock minutes after `tb5 down`.
    bridge[0] = False
    bridge[1] = False
    dec_blip = ctrl.step(now_mono=22.0, now_epoch=1012.0)
    assert dec_blip.action == "wait" and dec_blip.reason == "carrier_miss:1/3"
    assert dec_blip.phase == "paused_until_undock"
    assert load_autodock_state()["paused_until_undock"] is True
    bridge[0] = True
    bridge[1] = True
    assert ctrl.step(now_mono=23.0, now_epoch=1013.0).action == "paused"
    assert load_autodock_state()["paused_until_undock"] is True
    assert len(starts) == 0

    # Physical unplug (carrier down on 3 reads in a row) clears latch, and not before
    bridge[0] = False
    bridge[1] = False
    assert ctrl.step(now_mono=25.0, now_epoch=1015.0).action == "wait"
    assert ctrl.step(now_mono=26.0, now_epoch=1016.0).action == "wait"
    assert load_autodock_state()["paused_until_undock"] is True
    dec_undock = ctrl.step(now_mono=27.0, now_epoch=1017.0)
    assert dec_undock.action == "idle" and dec_undock.reason == "cable disconnected; auto-dock re-armed"
    assert load_autodock_state()["paused_until_undock"] is False

    # Replug boots automatically
    bridge[0] = True
    bridge[1] = True
    assert ctrl.step(now_mono=30.0, now_epoch=1020.0).action == "started"
    assert len(starts) == 1


def test_autodock_preserves_concurrent_auto_off_and_post_boot_grace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    set_autodock_enabled(True)

    # Simulate operator running `tb5 auto off` mid-preflight while step() is in flight
    def _preflight_with_concurrent_off() -> PreflightResult:
        set_autodock_enabled(False)
        return PreflightResult(ok=False, reason="mbp_on_battery")

    ctrl = AutoDockController(
        debounce_ticks=1,
        preflight_backoff_sec=0.0,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=_preflight_with_concurrent_off,
        load_cluster_fn=lambda: {"active": False},
        detect_local_builds_fn=lambda: [],
        uptime_fn=lambda: 999.0,
    )
    ctrl.step(now_mono=10.0, now_epoch=1000.0)
    # Operator's enabled=False MUST survive commit!
    assert load_autodock_state()["enabled"] is False

    # Post-boot grace (<60s uptime) defers without touching MBP
    set_autodock_enabled(True)
    ctrl_boot = AutoDockController(
        debounce_ticks=1,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=lambda: (_ for _ in ()).throw(AssertionError("should not SSH during boot grace")),
        load_cluster_fn=lambda: {"active": False},
        detect_local_builds_fn=lambda: [],
        uptime_fn=lambda: 12.0,
    )
    dec = ctrl_boot.step(now_mono=10.0, now_epoch=1000.0)
    assert dec.action == "defer" and dec.reason == "post_boot_grace"


def test_autodock_respects_external_boot_grace_cable_pull_and_unhealthy_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    now_dt = datetime.now(UTC)
    bridge = [True, True]
    cluster: dict[str, Any] = {
        "active": True,
        "phase": "booting",
        "pid": os.getpid(),
        "started_at": now_dt.isoformat(),
    }
    stops: list[int] = []
    ctrl = AutoDockController(
        unhealthy_ticks=2,
        probe_bridge_fn=lambda: (bridge[0], bridge[1]),
        probe_endpoint_fn=lambda _ep: False,
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda _c: True,
        stop_cluster_fn=lambda: (stops.append(1) or {"ok": True}),
    )

    # During boot grace with cable plugged, must NOT tear down
    assert ctrl.step(now_mono=10.0, now_epoch=now_dt.timestamp() + 20.0).action == "wait"
    assert len(stops) == 0

    # Once running, 1 miss = degraded, 2nd miss = deadman stop
    cluster["phase"] = "running"
    assert ctrl.step(now_mono=15.0, now_epoch=now_dt.timestamp() + 25.0).action == "degraded"
    assert len(stops) == 0
    dec = ctrl.step(now_mono=20.0, now_epoch=now_dt.timestamp() + 30.0)
    assert dec.action == "stopped" and dec.reason == "endpoint_unhealthy"
    assert len(stops) == 1

    # Physical cable pull during booting MUST stop on the third missed read (never wait 300s)
    cluster["phase"] = "booting"
    bridge[0] = False
    bridge[1] = False
    assert ctrl.step(now_mono=25.0, now_epoch=now_dt.timestamp() + 35.0).action == "wait"
    assert ctrl.step(now_mono=30.0, now_epoch=now_dt.timestamp() + 40.0).action == "wait"
    assert len(stops) == 1
    dec_boot_pull = ctrl.step(now_mono=35.0, now_epoch=now_dt.timestamp() + 45.0)
    assert dec_boot_pull.action == "stopped" and dec_boot_pull.reason == "cable_unplugged"
    assert len(stops) == 2


def test_autodock_one_missed_carrier_read_does_not_stop_a_live_cluster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A carrier miss that does not last is reported and nothing else.

    The carrier probe is an ``ifconfig`` call with a 3 s limit. Four times between
    2026-12-06 and 2026-12-08 the daemon logged an unplugged cable and saw the link up
    again 6 to 34 s later: twice it stopped a healthy cluster on that single read.
    """
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    bridge = [True, True]
    cluster: dict[str, Any] = {
        "active": True,
        "phase": "running",
        "pid": os.getpid(),
        "endpoint": "http://127.0.0.1:31337/v1",
    }
    stops: list[int] = []
    endpoint_probes: list[int] = []
    ctrl = AutoDockController(
        unhealthy_ticks=2,
        probe_bridge_fn=lambda: (bridge[0], bridge[1]),
        probe_endpoint_fn=lambda _ep: (endpoint_probes.append(1) or True),
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda _c: True,
        stop_cluster_fn=lambda: (stops.append(1) or {"ok": True}),
        heartbeat_fn=lambda: True,
    )
    assert ctrl.step(now_mono=10.0, now_epoch=1000.0).action == "healthy"
    probes_before = len(endpoint_probes)

    # Misses that never last three reads: each good read starts the count again
    seen = []
    for i, up in enumerate([False, True, False, False, True, False, False]):
        bridge[0] = bridge[1] = up
        seen.append(ctrl.step(now_mono=15.0 + 5 * i, now_epoch=1005.0 + 5 * i))
    assert [d.action for d in seen] == ["wait", "healthy", "wait", "wait", "healthy", "wait", "wait"]
    assert [d.reason for d in seen if d.action == "wait"] == [
        "carrier_miss:1/3",
        "carrier_miss:1/3",
        "carrier_miss:2/3",
        "carrier_miss:1/3",
        "carrier_miss:2/3",
    ]
    assert all(d.phase == "active" for d in seen)
    assert stops == []
    assert load_autodock_state()["phase"] == "active"
    # A missed read decides nothing: the endpoint is probed only on the two good reads
    assert len(endpoint_probes) - probes_before == 2

    # The third miss in a row is the unplugged cable
    dec = ctrl.step(now_mono=60.0, now_epoch=1050.0)
    assert dec.action == "stopped" and dec.reason == "cable_unplugged"
    assert len(stops) == 1


def test_autodock_dead_cluster_is_named_for_what_is_known_and_ticks_one_is_immediate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    cluster: dict[str, Any] = {
        "active": True,
        "phase": "running",
        "pid": os.getpid(),
        "endpoint": "http://127.0.0.1:31337/v1",
    }

    # The cluster process died on the same tick as one missed carrier read: it is stopped,
    # and for the reason that is established (with its cooldown), not as an unplugged cable
    stops: list[int] = []
    ctrl = AutoDockController(
        probe_bridge_fn=lambda: (False, False),
        probe_endpoint_fn=lambda _ep: True,
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda _c: False,
        stop_cluster_fn=lambda: (stops.append(1) or {"ok": True}),
    )
    dec = ctrl.step(now_mono=10.0, now_epoch=1000.0)
    assert dec.action == "stopped" and dec.reason == "cluster_pid_exited" and dec.phase == "cooldown"
    assert len(stops) == 1

    # carrier_down_ticks=1 is the old behaviour: the first miss is the unplugged cable
    stops_now: list[int] = []
    ctrl_now = AutoDockController(
        carrier_down_ticks=1,
        probe_bridge_fn=lambda: (False, False),
        probe_endpoint_fn=lambda _ep: True,
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda _c: True,
        stop_cluster_fn=lambda: (stops_now.append(1) or {"ok": True}),
    )
    dec_now = ctrl_now.step(now_mono=10.0, now_epoch=1000.0)
    assert dec_now.action == "stopped" and dec_now.reason == "cable_unplugged"
    assert len(stops_now) == 1


def test_read_bridge_carrier_names_the_kind_of_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missed read says what kind it was. Only ``status_not_active`` is about the cable."""

    def answering(returncode: int, stdout: str) -> Any:
        return lambda *_a, **_k: SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(tb5_autodock.subprocess, "run", answering(0, "bridge0: flags=8863\n\tstatus: active\n"))
    assert read_bridge_carrier() == (True, "")
    assert probe_bridge_carrier(check_peer=False) == (True, True)

    monkeypatch.setattr(tb5_autodock.subprocess, "run", answering(0, "bridge0: flags=8822\n\tstatus: inactive\n"))
    assert read_bridge_carrier() == (False, "status_not_active")
    assert probe_bridge_carrier(check_peer=False) == (False, False)

    monkeypatch.setattr(tb5_autodock.subprocess, "run", answering(1, ""))
    assert read_bridge_carrier() == (False, "ifconfig_rc=1")

    def timed_out(*_a: Any, **_k: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="ifconfig", timeout=3)

    monkeypatch.setattr(tb5_autodock.subprocess, "run", timed_out)
    assert read_bridge_carrier() == (False, "ifconfig_timeout")
    assert probe_bridge_carrier(check_peer=False) == (False, False)

    def no_binary(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("ifconfig")

    monkeypatch.setattr(tb5_autodock.subprocess, "run", no_binary)
    assert read_bridge_carrier() == (False, "ifconfig_FileNotFoundError")


def test_autodock_miss_reason_says_what_kind_of_miss_it_was(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the default probe, a miss's reason carries its kind.

    The four events of 2026-12-06 to 2026-12-08 left no way to tell a probe that timed
    out from a link that dropped. The first line of a miss now says which it was.
    """
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    def no_peer_probe(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a carrier read must not touch the peer")

    monkeypatch.setattr(tb5_autodock.socket, "create_connection", no_peer_probe)
    reads = [(True, ""), (False, "ifconfig_timeout"), (False, "status_not_active"), (True, "")]
    monkeypatch.setattr(tb5_autodock, "read_bridge_carrier", lambda *_a, **_k: reads.pop(0))

    cluster: dict[str, Any] = {
        "active": True,
        "phase": "running",
        "pid": os.getpid(),
        "endpoint": "http://127.0.0.1:31337/v1",
    }
    stops: list[int] = []
    ctrl = AutoDockController(
        probe_endpoint_fn=lambda _ep: True,
        load_cluster_fn=lambda: dict(cluster),
        is_alive_fn=lambda _c: True,
        stop_cluster_fn=lambda: (stops.append(1) or {"ok": True}),
        heartbeat_fn=lambda: True,
    )
    assert ctrl.step(now_mono=10.0, now_epoch=1000.0).action == "healthy"
    assert ctrl.step(now_mono=15.0, now_epoch=1005.0).reason == "carrier_miss:1/3:ifconfig_timeout"
    assert ctrl.step(now_mono=20.0, now_epoch=1010.0).reason == "carrier_miss:2/3:status_not_active"
    assert ctrl.step(now_mono=25.0, now_epoch=1015.0).action == "healthy"
    assert reads == [] and stops == []


def test_manual_down_latch_is_not_lost_to_one_missed_carrier_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``tb5 down`` reads the carrier to decide whether there is a dock to pause.

    One missed read there left no latch, and the daemon would dock again seconds later.
    """
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    monkeypatch.setattr(tb5_autodock.time, "sleep", lambda _s: None)

    reads = [(False, False), (True, True)]
    monkeypatch.setattr(tb5_autodock, "probe_bridge_carrier", lambda **_k: reads.pop(0))
    state = latch_manual_down()
    assert state["paused_until_undock"] is True and state["phase"] == "paused_until_undock"
    assert reads == []

    # Three misses in a row: the cable is out, and there is no dock to pause
    calls: list[int] = []
    monkeypatch.setattr(tb5_autodock, "probe_bridge_carrier", lambda **_k: (calls.append(1) or (False, False)))
    state = latch_manual_down()
    assert state["paused_until_undock"] is False and state["phase"] == "idle"
    assert len(calls) == 3

    # A caller that already knows is not second-guessed
    calls.clear()
    assert latch_manual_down(bridge_active=True)["paused_until_undock"] is True
    assert calls == []


def test_heartbeat_cluster_lease_and_strict_loopback_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    assert heartbeat_cluster_lease() is False
    # Refuses booting phase
    save_cluster_state({"active": True, "phase": "booting", "pid": os.getpid(), "endpoint": "http://127.0.0.1:31337/v1"})
    assert heartbeat_cluster_lease() is False
    # Accepts running phase with live PID
    save_cluster_state({"active": True, "phase": "running", "pid": os.getpid(), "endpoint": "http://127.0.0.1:31337/v1"})
    assert heartbeat_cluster_lease() is True
    # Dead PID or dead worker_pid fails closed
    save_cluster_state({"active": True, "phase": "running", "pid": 999999, "endpoint": "http://127.0.0.1:31337/v1"})
    assert heartbeat_cluster_lease() is False
    save_cluster_state(
        {
            "active": True,
            "phase": "running",
            "pid": os.getpid(),
            "worker_pid": 999998,
            "endpoint": "http://127.0.0.1:31337/v1",
        }
    )
    assert heartbeat_cluster_lease() is False

    # Non-loopback, malformed, userinfo, query, fragment, and arbitrary path rejected before network call
    for bad in (
        "http://169.254.169.254:31337/v1",
        "https://127.0.0.1:31337/v1",
        "http://127.0.0.1:99999/v1",
        "http://user@127.0.0.1:31337/v1",
        "http://127.0.0.1:31337/v1?x=1",
        "http://127.0.0.1:31337/health#",
        "http://127.0.0.1:80/v1",
    ):
        assert probe_cluster_endpoint(bad) is False


def test_cli_auto_toggles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    monkeypatch.setattr("sanctum_cli.commands.hive_tb5_cmd._kick_autodock_launchagent", lambda en: "mock")
    runner = CliRunner()

    r_off = runner.invoke(cli_app, ["hive", "tb5", "auto", "off", "--json"])
    assert r_off.exit_code == 0, r_off.output
    assert json.loads(r_off.output)["enabled"] is False

    r_on = runner.invoke(cli_app, ["hive", "tb5", "auto", "on", "--json"])
    assert r_on.exit_code == 0, r_on.output
    assert json.loads(r_on.output)["enabled"] is True

    latch_manual_down(bridge_active=True)
    assert load_autodock_state()["phase"] == "paused_until_undock"
    clear_manual_pause()
    assert load_autodock_state()["phase"] == "idle"
    set_autodock_enabled(True)
    assert load_autodock_state()["enabled"] is True


def test_boot_id_prevents_pid_reuse_and_honors_boot_ready_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sanctum_cli.hive.tb5_autodock import is_cluster_process_alive

    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    # Even if pre-reboot PID equals our own live PID, a mismatched boot_id MUST fail closed!
    stale_lease = {"active": True, "boot_id": 1000, "pid": os.getpid()}
    assert is_cluster_process_alive(stale_lease, boot_id=2000) is False
    assert is_cluster_process_alive(stale_lease, boot_id=1000) is True

    # Write a pre-reboot boot-ready.json (boot_id=1000); current boot is 2000 -> not ready yet!
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "boot-ready.json").write_text(json.dumps({"boot_id": 1000, "ready": True}), encoding="utf-8")

    stops: list[int] = []
    cluster: dict[str, Any] = dict(stale_lease)

    def _stop() -> dict[str, Any]:
        stops.append(1)
        cluster.clear()
        cluster["active"] = False
        return {"ok": True}

    ctrl = AutoDockController(
        debounce_ticks=1,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=lambda: PreflightResult(ok=True, reason="ok", ac_power=True, awake=True),
        load_cluster_fn=lambda: dict(cluster),
        stop_cluster_fn=_stop,
        boot_id_fn=lambda: 2000,
        uptime_fn=lambda: 120.0,
    )

    # Tick 1: clears stale pre-reboot lease WITHOUT entering 5m cooldown
    d1 = ctrl.step(now_mono=10.0, now_epoch=5000.0)
    assert d1.action == "stopped" and d1.reason == "pre_reboot_lease_cleared"
    assert d1.phase == "idle"
    assert load_autodock_state()["cooldown_until_epoch"] == 0.0

    # Tick 2: waits for apple-post-boot.sh to mark boot-ready.json for boot_id=2000
    d2 = ctrl.step(now_mono=15.0, now_epoch=5005.0)
    assert d2.action == "defer" and d2.reason == "post_boot_grace"

    # Once apple-post-boot.sh marks boot_id=2000 ready, Auto-Dock proceeds immediately!
    (state_dir / "boot-ready.json").write_text(json.dumps({"boot_id": 2000, "ready": True}), encoding="utf-8")
    starts: list[int] = []
    ctrl._start_cluster = lambda: (starts.append(1) or True, "ok")  # type: ignore[method-assign]
    d3 = ctrl.step(now_mono=20.0, now_epoch=5010.0)
    assert d3.action == "started" and len(starts) == 1


def test_autodock_self_heals_stranded_tb5_orphan_blocking_preflight_ram(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces the Dec 8-16 orphan deadlock: stranded sanctum-mlx pins 70 GiB compressed RAM."""
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    # Stranded orphan causes compressed RAM = 70.3 GiB (>16 GiB) while local cluster is inactive
    stranded_ps = (
        SAMPLE_IDLE_MBP.replace(
            "Pages occupied by compressor:                      0.",
            "Pages occupied by compressor:                4607180.",
        )
        + "\n/Users/operator/.sanctum/bin/sanctum-mlx --model /Users/operator/.omlx/models/GLM-5.3-Flash-oQ3e-mtp --layer-range 14..45\n"
    )
    parsed = parse_mbp_preflight(stranded_ps)
    assert parsed.ok is False
    assert parsed.reason.startswith("mbp_compressed_high:")
    assert len(parsed.orphan_tb5_procs) == 1

    orphan_alive = {"flag": True}
    reaps: list[int] = []
    starts: list[int] = []

    def _preflight() -> PreflightResult:
        if orphan_alive["flag"]:
            return parsed
        return parse_mbp_preflight(SAMPLE_IDLE_MBP)

    def _reap() -> bool:
        reaps.append(1)
        orphan_alive["flag"] = False
        return True

    ctrl = AutoDockController(
        debounce_ticks=1,
        preflight_backoff_sec=30.0,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=_preflight,
        load_cluster_fn=lambda: {"active": False},
        detect_local_builds_fn=lambda: [],
        reap_orphan_peer_fn=_reap,
        start_cluster_fn=lambda: (starts.append(1) or True, "ok"),
        boot_ready_fn=lambda: True,
    )

    # Tick 1: sees stranded orphan despite mbp_compressed_high, reaps it, clears backoff
    d1 = ctrl.step(now_mono=100.0, now_epoch=1000.0)
    assert d1.action == "reaped_orphan"
    assert d1.reason == "orphan_tb5_reaped:1"
    assert len(reaps) == 1
    assert len(starts) == 0

    # Tick 2 (5s later, well inside 30s backoff window): backoff was cleared, RAM is now free -> boots cleanly!
    d2 = ctrl.step(now_mono=105.0, now_epoch=1005.0)
    assert d2.action == "started"
    assert len(starts) == 1


def test_autodock_skips_orphan_reap_when_concurrent_cluster_active_and_backs_off_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))

    orphan_pre = PreflightResult(
        ok=False,
        reason="mbp_compressed_high:70.0GiB>16GiB",
        ac_power=True,
        awake=True,
        compressed_gib=70.0,
        orphan_tb5_procs=("/Users/operator/.sanctum/bin/sanctum-mlx --layer-range 14..45",),
    )

    # Case 1: Concurrent manual `tb5 up` flips cluster active between initial load and preflight -> must NOT reap
    load_calls = {"n": 0}
    reaps: list[int] = []

    def _racy_load() -> dict[str, object]:
        load_calls["n"] += 1
        return {"active": load_calls["n"] >= 2}

    ctrl_race = AutoDockController(
        debounce_ticks=1,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=lambda: orphan_pre,
        load_cluster_fn=_racy_load,
        detect_local_builds_fn=lambda: [],
        reap_orphan_peer_fn=lambda: (reaps.append(1) or True),
        boot_ready_fn=lambda: True,
    )
    d_race = ctrl_race.step(now_mono=10.0, now_epoch=1000.0)
    assert len(reaps) == 0
    assert d_race.action == "defer"
    assert d_race.reason.startswith("mbp_compressed_high:")

    # Case 2: Reap fails (e.g. peer SSH glitch) -> defers with backoff instead of spinning
    fail_reaps: list[int] = []
    ctrl_fail = AutoDockController(
        debounce_ticks=1,
        preflight_backoff_sec=30.0,
        probe_bridge_fn=lambda: (True, True),
        probe_preflight_fn=lambda: orphan_pre,
        load_cluster_fn=lambda: {"active": False},
        detect_local_builds_fn=lambda: [],
        reap_orphan_peer_fn=lambda: (fail_reaps.append(1) and False),
        boot_ready_fn=lambda: True,
    )
    d_f1 = ctrl_fail.step(now_mono=100.0, now_epoch=1000.0)
    assert d_f1.action == "defer" and d_f1.reason == "orphan_tb5_reap_failed:1"
    assert len(fail_reaps) == 1
    # Next tick 5s later honors 30s backoff (does not hammer SSH)
    d_f2 = ctrl_fail.step(now_mono=105.0, now_epoch=1005.0)
    assert d_f2.action == "defer" and d_f2.reason == "orphan_tb5_reap_failed:1"
    assert len(fail_reaps) == 1
