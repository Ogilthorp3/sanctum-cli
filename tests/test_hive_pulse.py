"""Hermetic unit tests for sanctum_cli.hive_pulse and `sanctum hive`."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
from typer.testing import CliRunner

from sanctum_cli import hive_pulse
from sanctum_cli.cli import app
from sanctum_cli.commands import hive_cmd

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

runner = CliRunner()


def _make_mock_transport(captured: list[tuple[str, str, dict | None]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append((request.method, str(request.url), body))
        if request.method == "POST" and request.url.path == "/pulse":
            return httpx.Response(200, json={"ok": True, "hive_nodes": 7, "active_7d": 5})
        if request.method == "DELETE" and request.url.path.startswith("/pulse/"):
            return httpx.Response(200, json={"ok": True, "removed": True})
        if request.method == "GET" and request.url.path == "/latest.json":
            return httpx.Response(
                200,
                json={
                    "latest_version": "1.2.0",
                    "min_supported": "1.0.0",
                    "release_url": "https://github.com/sanctum-haus/sanctum-cli/releases/latest",
                },
            )
        if request.method == "GET" and request.url.path == "/analytics":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "total_nodes": 7,
                    "onboard_completed": 6,
                    "active_24h": 4,
                    "active_7d": 5,
                    "active_30d": 7,
                    "total_ram_gb": 512,
                    "version_checks_24h": 12,
                    "version_checks_7d": 40,
                    "by_chip": {"Apple M4 Pro": 4, "Apple M1": 3},
                    "by_country": {"CA": 5, "US": 2},
                },
            )
        return httpx.Response(404, json={"ok": False})

    return httpx.MockTransport(handler)


def test_opt_in_join_heartbeat_throttle_and_leave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "hive-pulse.json"
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(state_file))
    monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, "https://hive.test")

    captured: list[tuple[str, str, dict | None]] = []
    transport = _make_mock_transport(captured)

    # Strictly NO-OP before explicit opt-in
    assert hive_pulse.maybe_heartbeat("status", transport=transport) is False
    assert captured == []

    # Opt-in join sends anonymous payload (no hostname/user/ip)
    res = hive_pulse.join_hive(event="onboard", transport=transport)
    assert res["ok"] is True
    assert res["hive_nodes"] == 7
    assert len(captured) == 1
    method, url, payload = captured[0]
    assert method == "POST"
    assert url == "https://hive.test/pulse"
    assert payload is not None
    assert payload["event"] == "onboard"
    assert payload["onboard_completed"] is True
    assert 16 <= len(payload["node_id"]) <= 64
    assert "hostname" not in payload
    assert "ip" not in payload

    # Second heartbeat within 24h is throttled
    assert hive_pulse.maybe_heartbeat("status", min_interval_hours=24.0, transport=transport) is False
    assert len(captured) == 1

    # Forced/expired interval sends heartbeat
    assert hive_pulse.maybe_heartbeat("backup", min_interval_hours=0.0, transport=transport) is True
    assert len(captured) == 2
    assert captured[1][2] is not None
    assert captured[1][2]["event"] == "backup"

    # Leave deletes remote record and disables local state
    left = hive_pulse.leave_hive(transport=transport)
    assert left["ok"] is True
    assert left["removed"] is True
    assert captured[2][0] == "DELETE"
    assert hive_pulse.load_state()["enabled"] is False
    assert hive_pulse.maybe_heartbeat("status", min_interval_hours=0.0, transport=transport) is False


def test_update_check_respects_opt_out_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "hive-pulse.json"
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(state_file))
    monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, "https://hive.test")

    captured: list[tuple[str, str, dict | None]] = []
    transport = _make_mock_transport(captured)

    # Opt-out env var suppresses network call
    monkeypatch.setenv(hive_pulse.ENV_NO_UPDATE_CHECK, "1")
    assert hive_pulse.maybe_check_update(current_version="1.0.1", transport=transport) is None
    assert captured == []

    # Re-enable: detects 1.2.0 > 1.0.1 and caches for 24h
    monkeypatch.delenv(hive_pulse.ENV_NO_UPDATE_CHECK)
    newer = hive_pulse.maybe_check_update(current_version="1.0.1", transport=transport)
    assert newer == "1.2.0"
    assert len(captured) == 1
    assert "node_id" not in captured[0][1]

    # Cached response does not hit network again within 24h
    newer2 = hive_pulse.maybe_check_update(current_version="1.0.1", transport=transport)
    assert newer2 == "1.2.0"
    assert len(captured) == 1

    # Already on latest returns None
    assert hive_pulse.maybe_check_update(current_version="1.2.0", transport=transport) is None


def test_cli_hive_status_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(tmp_path / "hive-pulse.json"))
    res = runner.invoke(app, ["hive", "status", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["enabled"] is False
    assert "payload_preview" in data


def test_hive_join_seed_one_celebration_and_crest_open_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svg_file = tmp_path / "sovereign-seal.svg"
    svg_file.write_text("<svg/>", encoding="utf-8")

    fake_res = {
        "ok": True,
        "hive_nodes": 4,
        "active_7d": 4,
        "newly_minted": True,
        "seal_svg_path": str(svg_file),
        "seal": {
            "seat_number": 1,
            "tier": "seed-1",
            "title": "Seed #1 — First Beyond the Walls",
            "motto": "First sovereign Mac to answer from beyond the Founder's Fleet.",
            "claim_code": "SEED1-TEST-0001",
            "minted_at": "2026-11-29T20:00:00Z",
            "public_hash": "abcdef0123456789",
            "verify_url": "https://hive.sanctum.run/verify-seal?code=SEED1-TEST-0001",
        },
        "payload": {
            "chip": "Apple M4 Pro",
            "memory_gb": 64,
            "os_version": "macOS 26.0",
            "country": "CA",
            "cli_version": "1.0.11",
            "modules": [],
        },
    }
    monkeypatch.setattr(hive_pulse, "join_hive", lambda **_kw: fake_res)

    # Under pytest, _should_auto_open_crest() must refuse to launch GUI apps
    assert hive_cmd._should_auto_open_crest() is False

    # Even with desktop open simulated, --no-open suppresses launching Safari/open
    opened: list[str] = []
    monkeypatch.setattr(hive_cmd, "_should_auto_open_crest", lambda: True)
    monkeypatch.setattr(hive_cmd, "_open_crest_svg", lambda p: (opened.append(p), True)[1])

    res_no_open = runner.invoke(app, ["hive", "join", "--no-open"])
    assert res_no_open.exit_code == 0, res_no_open.output
    assert "YOU ARE SEED #1" in res_no_open.output
    assert "First sovereign Mac outside the founder's house" in res_no_open.output
    assert opened == []

    # Without --no-open on interactive desktop, Gold SVG crest opens automatically
    res_open = runner.invoke(app, ["hive", "join"])
    assert res_open.exit_code == 0, res_open.output
    assert opened == [str(svg_file)]
    assert "Opened your Gold Sovereign Crest SVG" in res_open.output


def test_hive_join_invite_token_header_and_403_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "hive-pulse.json"
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(state_file))
    monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, "https://hive.test")

    seen_headers: list[str] = []

    def gated_handler(request: httpx.Request) -> httpx.Response:
        inv = request.headers.get("x-sanctum-invite", "")
        seen_headers.append(inv)
        if inv != "SEED1-VALID":
            return httpx.Response(
                403,
                json={"ok": False, "error": "invite_required", "reserved_seat": 1},
            )
        return httpx.Response(200, json={"ok": True, "hive_nodes": 4, "active_7d": 4})

    transport = httpx.MockTransport(gated_handler)

    blocked = hive_pulse.join_hive(event="join", transport=transport)
    assert blocked["ok"] is False
    assert blocked["error"] == "invite_required"
    assert blocked["reserved_seat"] == 1
    assert hive_pulse.load_state()["enabled"] is False

    allowed = hive_pulse.join_hive(event="join", invite_token="SEED1-VALID", transport=transport)
    assert allowed["ok"] is True
    assert seen_headers == ["", "SEED1-VALID"]
    assert hive_pulse.load_state()["enabled"] is True
