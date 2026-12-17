"""Tests for Sanctum Ulysses Pacts (Art. I s3, II s2/4/5, IV s5, V s2, VI s6, IX s5)."""

from __future__ import annotations

import inspect
import json
import stat
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from sanctum_cli import pacts as pact_engine
from sanctum_cli.cli import app
from sanctum_cli.errors import LocalError, UserError

runner = CliRunner()


def _install_fake_lean_kernel(tmp_path: Path) -> Path:
    """Portable deterministic Lean 4 UlyssesPact mirror for Linux/macOS CI."""
    script = tmp_path / "fake-sanctum-law-kernel"
    script.write_text(
        """#!/usr/bin/env python3
import json, sys
if len(sys.argv) != 3 or sys.argv[1] != "--verify-pact" or sys.argv[2] != "-":
    sys.exit(2)
d = json.loads(sys.stdin.read())
if d.get("owner_override_active") or d.get("physical_kill_switch"):
    out = {"ok": False, "verdict": "ABORT_TO_BASELINE", "reason": "ABORTED BY OVERRIDE OR KILL-SWITCH", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
if d.get("health_source_attached"):
    out = {"ok": False, "verdict": "DENY", "reason": "HEALTH SOURCE ATTACHED", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
if d.get("crosses_to_third_party") or d.get("federates_to_peer"):
    out = {"ok": False, "verdict": "DENY", "reason": "CLOUD OR FEDERATION FORBIDDEN", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
if d.get("actuator_kind") not in ("network_slow_lane", "ha_light_chime", "focus_sprint_cue"):
    out = {"ok": False, "verdict": "DENY", "reason": "UNSAFE ACTUATOR BANNED", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
if d.get("revoked") or not d.get("transparent_notice"):
    out = {"ok": False, "verdict": "DENY", "reason": "REVOKED OR OPAQUE", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
ttl = int(d.get("ttl_days", 0))
mins = int(d.get("actuator_minutes", 0))
if not (1 <= ttl <= 30) or not (1 <= mins <= 480) or int(d.get("expires_at_epoch", 0)) <= int(d.get("now_epoch", 0)):
    out = {"ok": False, "verdict": "DENY", "reason": "TTL OR EXPIRY INVALID", "kernel": "fake-lean"}
    print(json.dumps(out))
    sys.exit(1)
role = d.get("subject_role")
if role == "adult" and d.get("subject_signed"):
    print(json.dumps({"ok": True, "verdict": "ALLOW", "reason": "PERMITTED", "kernel": "fake-lean"}))
    sys.exit(0)
if role == "minor" and not d.get("psych_profiled") and d.get("parent_signed") and d.get("actuator_kind") == "network_slow_lane":
    print(json.dumps({"ok": True, "verdict": "ALLOW", "reason": "PERMITTED", "kernel": "fake-lean"}))
    sys.exit(0)
print(json.dumps({"ok": False, "verdict": "DENY", "reason": "CONSENT OR MINOR RULE VIOLATED", "kernel": "fake-lean"}))
sys.exit(1)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.fixture
def pact_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pdir = tmp_path / "pacts"
    kernel = _install_fake_lean_kernel(tmp_path)
    monkeypatch.setenv(pact_engine.ENV_PACTS_DIR, str(pdir))
    monkeypatch.setenv(pact_engine.ENV_LAW_KERNEL, str(kernel))
    monkeypatch.setenv(pact_engine.ENV_SCREEN_TIME_URL, "http://127.0.0.1:4077")
    monkeypatch.setenv(pact_engine.ENV_SCREEN_TIME_TOKEN, "test-screen-token")
    monkeypatch.setenv(pact_engine.ENV_HA_URL, "http://homeassistant.local:8123")
    monkeypatch.setenv(pact_engine.ENV_HA_TOKEN, "test-ha-token")
    return pdir


def test_art_vi_s6_source_code_health_airgap() -> None:
    """Enforce zero coupling from pact engine to health or neurotype stores."""
    src = inspect.getsource(pact_engine)
    forbidden = (
        "neuro-optimization.json",
        "cilghal-coach",
        "health_profile",
        "neuro_confirm",
        "medications.json",
    )
    for token in forbidden:
        assert token not in src, f"Art. VI s6 air-gap violation: {token!r} found in pacts.py"


def test_create_requires_explicit_signature_and_bounded_ttl(pact_env: Path) -> None:
    with pytest.raises(UserError, match="Explicit subject consent"):
        pact_engine.create_pact(
            pact_id="evening-dimmer",
            title="Evening Dimmer",
            actuator_kind="network_slow_lane",
            duration_minutes=60,
            target="operator_phone",
            signed=False,
        )
    with pytest.raises(UserError, match="ttl_days"):
        pact_engine.create_pact(
            pact_id="evening-dimmer",
            title="Evening Dimmer",
            actuator_kind="network_slow_lane",
            duration_minutes=60,
            ttl_days=31,
            target="operator_phone",
            signed=True,
        )


def test_bans_thermal_plumbing_and_unsafe_ha_domains(pact_env: Path) -> None:
    with pytest.raises(UserError, match="not permitted"):
        pact_engine.create_pact(
            pact_id="cold-shower",
            title="Cool Shower Valve",
            actuator_kind="thermal_plumbing",
            duration_minutes=10,
            signed=True,
        )
    for bad_entity in (
        "water_heater.main",
        "valve.master_shower",
        "climate.bathroom",
        "lock.front_door",
        "switch.boiler",
    ):
        with pytest.raises(UserError, match="constitutionally blocked"):
            pact_engine.create_pact(
                pact_id="bad-ha",
                title="Unsafe HA",
                actuator_kind="ha_light_chime",
                duration_minutes=10,
                ha_entity_id=bad_entity,
                signed=True,
            )


def test_bans_minor_pact_creation_in_v1(pact_env: Path) -> None:
    with pytest.raises(UserError, match="adult opt-in only"):
        pact_engine.create_pact(
            pact_id="kid-nudge",
            title="Minor Nudge",
            actuator_kind="network_slow_lane",
            duration_minutes=30,
            subject_role="minor",
            target="child_phone",
            signed=True,
        )


def test_fail_closed_when_lean_kernel_missing(pact_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pact_engine.ENV_LAW_KERNEL, str(pact_env / "nonexistent-kernel"))
    with pytest.raises(LocalError, match="FAIL-CLOSED"):
        pact_engine.create_pact(
            pact_id="evening-dimmer",
            title="Evening Dimmer",
            actuator_kind="focus_sprint_cue",
            duration_minutes=25,
            signed=True,
        )


def test_hmac_tamper_detection_blocks_modified_pact(pact_env: Path) -> None:
    _pact, verdict = pact_engine.create_pact(
        pact_id="sprint-25",
        title="25m Sprint",
        actuator_kind="focus_sprint_cue",
        duration_minutes=25,
        signed=True,
    )
    assert verdict.ok
    assert stat.S_IMODE((pact_env / "pacts.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((pact_env / ".signing.key").stat().st_mode) == 0o600

    # Tamper directly with duration_minutes on disk
    raw = json.loads((pact_env / "pacts.json").read_text(encoding="utf-8"))
    raw["pacts"]["sprint-25"]["duration_minutes"] = 240
    (pact_env / "pacts.json").write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(LocalError, match="HMAC SIGNATURE INVALID"):
        pact_engine.fire_pact("sprint-25", dry_run=True)


def test_cloud_endpoint_refused_by_art_ii_airgap(
    pact_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pact_engine.create_pact(
        pact_id="evening-dimmer",
        title="Evening Dimmer",
        actuator_kind="network_slow_lane",
        duration_minutes=60,
        target="operator_phone",
        signed=True,
    )
    monkeypatch.setenv(pact_engine.ENV_SCREEN_TIME_URL, "https://api.example.com")
    with pytest.raises(LocalError, match=r"Art\. II s2/s4 refusal"):
        pact_engine.fire_pact("evening-dimmer", dry_run=True)


@respx.mock
def test_slow_lane_fire_pause_restore_and_pilot_metrics(pact_env: Path) -> None:
    pact_engine.create_pact(
        pact_id="evening-social-dimmer",
        title="Evening Social Media Slow Lane",
        actuator_kind="network_slow_lane",
        duration_minutes=60,
        mbit=1.0,
        target="operator_phone",
        signed=True,
    )
    post_route = respx.post("http://127.0.0.1:4077/screen/slowlane").mock(
        return_value=httpx.Response(200, json={"status": "slowlane", "target": "operator_phone"})
    )
    del_route = respx.delete("http://127.0.0.1:4077/screen/slowlane/operator_phone").mock(
        return_value=httpx.Response(200, json={"status": "slowlane_cleared"})
    )

    fired = pact_engine.fire_pact("evening-social-dimmer", dry_run=False)
    assert fired["verdict"] == "ALLOW"
    assert post_route.called
    sent_body: dict[str, Any] = json.loads(post_route.calls.last.request.content)
    assert sent_body == {"target": "operator_phone", "mbit": 1.0, "duration_minutes": 60}

    # Instant 1-step owner override restores baseline immediately and blocks subsequent fire
    paused_pact, restore = pact_engine.pause_pact("evening-social-dimmer", minutes=45, dry_run=False)
    assert paused_pact.paused_until is not None
    assert restore["restored"] is True
    assert del_route.called

    with pytest.raises(LocalError, match="ABORTED BY OVERRIDE"):
        pact_engine.fire_pact("evening-social-dimmer", dry_run=True)

    pact_engine.log_transition("evening-social-dimmer", minutes=6, note="Stopped scrolling")
    summary = pact_engine.pilot_summary()
    assert summary["pacts_created"] == 1
    assert summary["pacts_fired"] == 1
    assert summary["owner_overrides"] == 1
    assert summary["avg_transition_minutes"] == 6.0


@respx.mock
def test_ha_light_ramp_fire_and_killswitch_abort(pact_env: Path) -> None:
    pact_engine.create_pact(
        pact_id="morning-shower-ramp",
        title="Morning Bathroom Light Ramp",
        actuator_kind="ha_light_chime",
        duration_minutes=12,
        ha_entity_id="light.bathroom_vanity",
        warm_kelvin=2700,
        cool_kelvin=5500,
        signed=True,
    )
    ha_route = respx.post("http://homeassistant.local:8123/api/services/light/turn_on").mock(
        return_value=httpx.Response(200, json=[])
    )
    out = pact_engine.fire_pact("morning-shower-ramp", dry_run=False)
    assert out["verdict"] == "ALLOW"
    assert ha_route.called
    payload = json.loads(ha_route.calls.last.request.content)
    assert payload["entity_id"] == "light.bathroom_vanity"
    assert payload["color_temp_kelvin"] == 5500

    # Art. IX s5 kill-switch restores baseline and blocks all firing
    restored = pact_engine.kill_all_pacts(reason="manual_stop", dry_run=False)
    assert "morning-shower-ramp" in restored
    assert pact_engine.is_killswitch_active()
    with pytest.raises(LocalError, match="KILL-SWITCH"):
        pact_engine.fire_pact("morning-shower-ramp", dry_run=True)

    pact_engine.set_killswitch(active=False)
    assert not pact_engine.is_killswitch_active()


def test_cli_templates_create_list_verify_pilot_and_revoke(pact_env: Path) -> None:
    r_tmpl = runner.invoke(app, ["pact", "templates", "--json"])
    assert r_tmpl.exit_code == 0
    assert len(json.loads(r_tmpl.stdout)) == 3

    r_create = runner.invoke(
        app,
        [
            "pact",
            "create",
            "deep-work-sprint",
            "--title",
            "25m Deep Work",
            "--kind",
            "focus_sprint_cue",
            "--duration-minutes",
            "25",
            "--ttl-days",
            "14",
            "--sign",
            "--json",
        ],
    )
    assert r_create.exit_code == 0, r_create.output
    assert json.loads(r_create.stdout)["verdict"]["verdict"] == "ALLOW"

    r_list = runner.invoke(app, ["pact", "list", "--json"])
    assert r_list.exit_code == 0
    assert len(json.loads(r_list.stdout)["pacts"]) == 1

    r_fire = runner.invoke(app, ["pact", "fire", "deep-work-sprint", "--json"])
    assert r_fire.exit_code == 0
    assert json.loads(r_fire.stdout)["result"]["fired"] is True

    r_verify = runner.invoke(app, ["pact", "verify", "deep-work-sprint", "--json"])
    assert r_verify.exit_code == 0

    r_revoke = runner.invoke(app, ["pact", "revoke", "deep-work-sprint", "--dry-run"])
    assert r_revoke.exit_code == 0

    r_verify_after = runner.invoke(app, ["pact", "verify", "deep-work-sprint"])
    assert r_verify_after.exit_code != 0

    r_pilot = runner.invoke(app, ["pact", "pilot", "--json"])
    assert r_pilot.exit_code == 0
    pilot = json.loads(r_pilot.stdout)
    assert pilot["pacts_created"] == 1
    assert pilot["pacts_fired"] == 1
    assert pilot["pacts_revoked"] == 1


@respx.mock
def test_direct_firewalla_bridge_mac_slow_lane_and_self_mac_guard(
    pact_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(pact_engine.ENV_FIREWALLA_BRIDGE_URL, "http://127.0.0.1:1984")
    monkeypatch.setenv(pact_engine.ENV_FIREWALLA_BRIDGE_TOKEN, "test-bridge-token")
    monkeypatch.setattr(pact_engine, "_local_interface_macs", lambda: frozenset({"AA:BB:CC:DD:EE:01"}))

    # Self-host MAC must be refused before creation
    with pytest.raises(UserError, match="own network interface"):
        pact_engine.create_pact(
            pact_id="self-lockout",
            title="Host MAC Refused",
            actuator_kind="network_slow_lane",
            duration_minutes=60,
            target="mac:AA:BB:CC:DD:EE:01",
            signed=True,
        )

    pact_engine.create_pact(
        pact_id="phone-slow-lane",
        title="Adult Phone Slow Lane",
        actuator_kind="network_slow_lane",
        duration_minutes=60,
        mbit=1.0,
        target="mac:AA:BB:CC:DD:EE:99",
        signed=True,
    )
    throttle_route = respx.post("http://127.0.0.1:1984/host/AA:BB:CC:DD:EE:99/throttle").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    unthrottle_route = respx.post("http://127.0.0.1:1984/host/AA:BB:CC:DD:EE:99/unthrottle").mock(
        return_value=httpx.Response(200, json={"success": True})
    )

    out = pact_engine.fire_pact("phone-slow-lane", dry_run=False)
    assert out["verdict"] == "ALLOW"
    assert throttle_route.called
    body = json.loads(throttle_route.calls.last.request.content)
    assert body["mbit"] == 1.0
    assert body["expire"] > 0

    _paused, restore = pact_engine.pause_pact("phone-slow-lane", minutes=30, dry_run=False)
    assert restore["restored"] is True
    assert unthrottle_route.called


def test_ha_url_auto_discovers_endpoints_json(
    pact_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(pact_engine.ENV_HA_URL, raising=False)
    fake_home = tmp_path / "home"
    (fake_home / ".sanctum").mkdir(parents=True, exist_ok=True)
    (fake_home / ".sanctum" / "endpoints.json").write_text(
        json.dumps({"services": {"ha_internal": {"url": "http://192.168.1.50:8123"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: fake_home))
    assert pact_engine._ha_url() == "http://192.168.1.50:8123"
