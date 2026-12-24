"""Hermetic unit tests for ``sanctum bug-report``, ``sanctum ui``, and ``sanctum haus seats``."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from typing import TYPE_CHECKING

import httpx
import pytest
import yaml
from typer.testing import CliRunner

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

from sanctum_cli import brain, hive_pulse
from sanctum_cli.cli import app
from sanctum_cli.commands import bug_report as bug_report_cmd
from sanctum_cli.commands import haus_cmd, ui_cmd

runner = CliRunner()


def test_bug_report_redact_text_scrubs_all_secrets_and_pii() -> None:
    sample = (
        "anthropic=sk-ant-api03-secretvalue1234567890 "
        "or=sk-or-v1-abcdef1234567890abcdef "
        "xai=xai-SuperSecretToken9876543210 "
        "gh=ghp_1234567890abcdefghij1234567890 "  # secret-scan: allow synthetic redaction test fixture
        "google=AIzaSyA1234567890abcdefghijklmno "  # secret-scan: allow synthetic redaction test fixture
        "Authorization: Bearer super_secret_bearer_token_value "
        "email=alice@example.org phone=+15145551234 "
        "home=/Users/alice/.sanctum/config.yaml "
        "lan=192.168.1.42 ts=100.64.0.42 host=hub.tail000000.ts.net "
        "loopback=127.0.0.1:4040"
    )
    cleaned = bug_report_cmd.redact_text(sample)
    for leaked in (
        "sk-ant-api03",
        "sk-or-v1-",
        "xai-SuperSecret",
        "ghp_123456",
        "AIzaSyA12345",
        "super_secret_bearer_token_value",
        "alice@example.org",
        "+15145551234",
        "/Users/alice",
        "192.168.1.42",
        "100.64.0.42",
        "hub.tail000000.ts.net",
    ):
        assert leaked not in cleaned, f"leaked {leaked} in {cleaned}"
    assert "127.0.0.1:4040" in cleaned


def test_bug_report_hides_the_new_kind_of_a_google_key() -> None:
    key = "AQ." + "Ab8_-" * 10
    assert key[:12] not in bug_report_cmd.redact_text(f"401 for {key}, says Google")


def test_bug_report_cli_json_and_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        haus_cmd,
        "probe_core_services",
        lambda: {"proxyd (:4040 TLS)": True, "sanctum-mlx (:1337 mTLS)": False},
    )
    res_json = runner.invoke(
        app,
        ["bug-report", "--skip-self-test", "--json", "--summary", "test at /Users/bob"],
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["services"]["proxyd (:4040 TLS)"] == "UP"
    assert "/Users/bob" not in data["summary"]
    assert "/Users/<redacted>" in data["summary"]

    res_md = runner.invoke(
        app,
        ["bug-report", "--skip-self-test", "--no-open", "--no-copy", "-m", "crash test"],
    )
    assert res_md.exit_code == 0, res_md.output
    assert "Sanctum Redacted Bug Report" in res_md.output
    assert "github.com/sanctum-haus/sanctum-cli/issues/new" in res_md.output


def _self_test_that_takes(seconds: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stand-in for ``sanctum self-test --json`` on a Mac where the brain does not answer."""
    payload = {
        "tier": "haus",
        "passed": 6,
        "failed": 1,
        "not_applicable": 9,
        "probes": [
            {"name": "network reachability", "passed": True, "detail": "ok"},
            {
                "name": "Yoda cathedral (:1337)",
                "passed": False,
                "detail": "the port is open, but the brain does not answer: no answer within 60 seconds",
            },
        ],
    }

    real_run = subprocess.run

    def run(cmd, **kw):
        if cmd[1:] != ["self-test", "--json"]:
            return real_run(cmd, **kw)
        if kw["timeout"] < seconds:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return subprocess.CompletedProcess(cmd, 1, json.dumps(payload), "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(haus_cmd, "probe_core_services", dict)
    monkeypatch.setattr(subprocess, "run", run)


def test_bug_report_waits_until_the_self_test_has_given_up_on_the_brain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The self-test gives a silent brain 60 seconds, and the other checks need some seconds too.
    A report that stops earlier says nothing about the fault that the user reports."""
    _self_test_that_takes(brain.SELF_TEST_TIMEOUT_S + 30, monkeypatch)
    report = bug_report_cmd.collect_redacted_report()
    assert [p["name"] for p in report["failed_probes"]] == ["Yoda cathedral (:1337)"]
    assert "does not answer" in report["failed_probes"][0]["detail"]
    assert "failed=1" in report["self_test"]


def test_bug_report_says_skipped_only_when_the_user_skipped_the_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _self_test_that_takes(10_000, monkeypatch)
    assert bug_report_cmd.collect_redacted_report(run_self_test=False)["self_test"] == "skipped"
    report = bug_report_cmd.collect_redacted_report()
    assert "skipped" not in report["self_test"]
    assert "no result" in report["self_test"]
    # The user must not think that the program hangs, and --json must stay JSON.
    human = runner.invoke(app, ["bug-report", "--no-open", "--no-copy"])
    assert "can take 2 minutes" in human.output
    machine = runner.invoke(app, ["bug-report", "--json"])
    assert "no result" in json.loads(machine.output)["self_test"]


def test_haus_resolve_client_cert_and_subscription_seats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Direct client.crt layout
    c1 = tmp_path / "c1"
    c1.mkdir()
    (c1 / "client.crt").write_text("CERT")
    (c1 / "client.key").write_text("KEY")
    assert haus_cmd._resolve_client_cert(c1) == (c1 / "client.crt", c1 / "client.key")

    # 2. Per-service certs/clients/*.crt layout (operator hub)
    c2 = tmp_path / "c2"
    (c2 / "clients").mkdir(parents=True)
    (c2 / "clients" / "svc.crt").write_text("CERT")
    (c2 / "clients" / "svc.key").write_text("KEY")
    assert haus_cmd._resolve_client_cert(c2) == (
        c2 / "clients" / "svc.crt",
        c2 / "clients" / "svc.key",
    )

    # 3. Wire $0 subscription seats into portable proxyd config.yaml
    cfg_path = tmp_path / "config.yaml"
    haus_cmd.write_portable_proxyd_config(
        config_path=cfg_path, certs_dir=c1, api_model_name="Qwen3.8-27B-4bit"
    )
    assert haus_cmd.wire_subscription_seat_in_proxyd(config_path=cfg_path, seat="grok")
    assert haus_cmd.wire_subscription_seat_in_proxyd(config_path=cfg_path, seat="gemini")
    assert haus_cmd.wire_subscription_seat_in_proxyd(config_path=cfg_path, seat="claude")

    parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    by_name = {m["name"]: m for m in parsed["models"]}
    assert by_name["council-finance"]["api_base"] == "http://127.0.0.1:4200"
    assert by_name["gemini-31-pro"]["api_base"] == "http://127.0.0.1:6543"
    assert by_name["council-max-thinking"]["api_base"] == "http://127.0.0.1:3456"
    assert parsed["fallbacks"]["council-finance"] == ["council-mlx"]
    assert "council-finance" not in parsed["model_aliases"]

    monkeypatch.setattr(
        haus_cmd,
        "probe_subscription_seats",
        lambda: {"grok-oauth": {"port": 4200, "seat": "council-finance", "up": True}},
    )
    res = runner.invoke(app, ["haus", "seats", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["grok-oauth"]["up"] is True


@pytest.fixture
def enable(tmp_path: Path) -> Callable[..., str]:
    """``sanctum haus seats --enable``, after an install."""
    file = haus_cmd.sanctum_root() / "sanctum-proxy" / "config.yaml"
    haus_cmd.write_portable_proxyd_config(config_path=file, certs_dir=tmp_path, api_model_name="m")

    def run(seat: str, exit_code: int = 0) -> str:
        res = runner.invoke(app, ["haus", "seats", "--enable", seat])
        assert res.exit_code == exit_code, res.output
        return " ".join(res.output.split())

    return run


@pytest.mark.parametrize(
    ("seat", "words"),
    [
        (
            "claude",
            "No program answers on port 3456, so this seat stays silent. The download has no program "
            "for a Claude subscription. Use your own API key: `sanctum onboard`",
        ),
        (
            "gemini",
            "No program with a login answers on port 6543, so this seat stays silent. "
            "Use your own API key: `sanctum onboard`",
        ),
        (
            "grok",
            "No program with a login answers on port 4200, so this seat stays silent. "
            "The login comes from the Grok program: `grok login --device-auth`",
        ),
    ],
)
def test_a_seat_that_cannot_answer_is_not_green(
    seat: str, words: str, enable: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The program for Gemini lists its models without a login too.
    monkeypatch.setattr(haus_cmd, "_probe_http", lambda url, **_k: url.endswith(":6543/v1/models"))
    said = enable(seat)
    assert f"! Seat {seat}: {words}" in said
    assert "✓" not in said
    assert "LIVE" not in said

    monkeypatch.setattr(haus_cmd, "_probe_http", lambda _url, **_k: True)
    said = enable(seat)
    assert f"✓ Seat {seat}: moved to your subscription" in said
    assert "silent" not in said


def test_the_program_of_a_seat_starts_before_somebody_looks(
    enable: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    program = haus_cmd.sanctum_root() / "bin" / "sanctum-grok-proxy"
    program.parent.mkdir()
    program.touch()
    slept: list[float] = []
    monkeypatch.setattr(haus_cmd.time, "sleep", slept.append)
    monkeypatch.setattr(haus_cmd, "load_job", lambda _plist, _label: True)
    monkeypatch.setattr(haus_cmd, "_probe_http", lambda url, **_k: ":4200" in url and bool(slept))
    said = enable("all")
    assert "✓ Seat grok" in said
    assert "! Seat gemini" in said
    assert "! Seat claude" in said


def test_a_seat_without_a_suite_or_with_a_typo_is_an_error(enable: Callable[..., str]) -> None:
    assert "Choose grok, gemini, claude or all" in enable("cluade", exit_code=1)
    (haus_cmd.sanctum_root() / "sanctum-proxy" / "config.yaml").unlink()
    said = enable("all", exit_code=1)
    assert said == "✗ proxyd config.yaml not found. Run `sanctum haus install` first."


def test_ui_loopback_server_snapshot_and_csrf_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        haus_cmd,
        "probe_core_services",
        lambda: {"proxyd (:4040 TLS)": True, "sanctum-mlx (:1337 mTLS)": True},
    )
    monkeypatch.setattr(
        haus_cmd,
        "probe_subscription_seats",
        lambda: {"grok-oauth": {"port": 4200, "seat": "council-finance", "up": True}},
    )
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: {"pool_mb": 51200, "used_mb": 20000, "headroom_mb": 31200})
    monkeypatch.setattr(ui_cmd, "dispatch_local_chat", lambda *, model, prompt: (True, f"echo:{model}:{prompt}", "proxyd :4040"))

    server, csrf = ui_cmd.create_ui_server(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=5.0) as client:
            r_html = client.get(f"{base}/")
            assert r_html.status_code == 200
            assert "SANCTUM LOCAL CONTROL" in r_html.text
            assert r_html.headers.get("X-Frame-Options") == "DENY"

            # Unauthenticated /api/snapshot must be rejected (403)
            assert client.get(f"{base}/api/snapshot").status_code == 403
            r_snap = client.get(f"{base}/api/snapshot", headers={"X-Sanctum-UI-Token": csrf})
            assert r_snap.status_code == 200
            snap = r_snap.json()
            assert snap["services_up"] == 2
            assert snap["castellan"]["pool_mb"] == 51200

            # Host / Origin / Sec-Fetch-Site anti-rebinding & cross-site guards
            assert client.get(f"{base}/", headers={"Host": f"evil.attacker.test:{port}"}).status_code == 403
            assert (
                client.get(
                    f"{base}/api/snapshot",
                    headers={"X-Sanctum-UI-Token": csrf, "Sec-Fetch-Site": "cross-site"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"{base}/api/chat",
                    headers={"X-Sanctum-UI-Token": csrf, "Origin": "https://evil.example"},
                    json={"model": "council-mlx", "prompt": "hi"},
                ).status_code
                == 403
            )

            # CSRF enforced on /api/bug-report and /api/chat
            assert client.get(f"{base}/api/bug-report").status_code == 403
            r_bug = client.get(f"{base}/api/bug-report", headers={"X-Sanctum-UI-Token": csrf})
            assert r_bug.status_code == 200
            assert "Sanctum" in r_bug.json()["markdown"] or "sanctum-cli" in r_bug.json()["markdown"]

            assert client.post(f"{base}/api/chat", json={"model": "council-mlx", "prompt": "hi"}).status_code == 403
            r_chat = client.post(
                f"{base}/api/chat",
                headers={"X-Sanctum-UI-Token": csrf, "Origin": f"http://127.0.0.1:{port}"},
                json={"model": "council-mlx", "prompt": "hi"},
            )
            assert r_chat.status_code == 200
            assert r_chat.json()["reply"] == "echo:council-mlx:hi"
    finally:
        server.shutdown()
        server.server_close()


def test_sovereign_seal_mint_svg_ui_and_bug_report_privacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "hive-pulse.json"
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(state_file))
    monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, "https://hive.example.test")

    fake_seal = {
        "seat_number": 1,
        "tier": "seed-1",
        "title": "Seed #1 — First Beyond the Walls",
        "short_badge": "SEED #1",
        "motto": "First sovereign Mac to answer from beyond the Founder's Fleet.",
        "minted_at": "2026-11-27T04:00:00.000Z",
        "claim_code": "SEED1-ABCD-1234",
        "signature": "a" * 64,
        "public_hash": "0123456789abcdef",
        "verify_url": "https://hive.sanctum.run/verify-seal?code=SEED1-ABCD-1234",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/pulse":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "hive_nodes": 4,
                    "active_7d": 4,
                    "newly_minted": True,
                    "seal": fake_seal,
                    "zero_pii": True,
                },
            )
        if request.method == "GET" and request.url.path == "/verify-seal":
            code = request.url.params.get("code")
            if code == "SEED1-ABCD-1234":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "valid": True,
                        "seat_number": 1,
                        "tier": "seed-1",
                        "title": fake_seal["title"],
                        "chip": "Apple M4 Max",
                        "memory_gb": 128,
                        "country": "CA",
                        "minted_date": "2026-11-27",
                        "public_hash": fake_seal["public_hash"],
                    },
                )
            return httpx.Response(404, json={"ok": True, "valid": False})
        return httpx.Response(404, json={"ok": False})

    transport = httpx.MockTransport(handler)
    res = hive_pulse.join_hive(event="join", transport=transport)
    assert res["ok"] is True
    assert hive_pulse.seal_path().is_file()
    assert hive_pulse.seal_svg_path().is_file()

    svg_text = hive_pulse.seal_svg_path().read_text(encoding="utf-8")
    assert svg_text.startswith("<?xml")
    assert "Seed #1" in svg_text
    assert "SEED1-ABCD-1234" not in svg_text  # private claim_code never burned into public SVG

    # Verify remote claim code check
    verified = hive_pulse.verify_seal_remote("seed1-abcd-1234", transport=transport)
    assert verified["valid"] is True
    assert verified["seat_number"] == 1

    # Verify CLI `sanctum hive seal --json`
    cli_seal = runner.invoke(app, ["hive", "seal", "--json"])
    assert cli_seal.exit_code == 0, cli_seal.output
    parsed_seal = json.loads(cli_seal.output)
    assert parsed_seal["tier"] == "seed-1"

    # Verify `sanctum bug-report` surfaces public title but NEVER leaks claim_code
    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: {"proxyd (:4040 TLS)": True})
    rep = bug_report_cmd.collect_redacted_report(run_self_test=False)
    md = bug_report_cmd.render_markdown_report(rep)
    assert "Seed #1 — First Beyond the Walls" in md
    assert "SEED1-ABCD-1234" not in md

    # Verify `sanctum ui` returns public seal (without claim_code) + serves /api/seal.svg
    monkeypatch.setattr(haus_cmd, "probe_subscription_seats", lambda: {})
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: None)
    server, csrf = ui_cmd.create_ui_server(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            snap = client.get(
                f"http://127.0.0.1:{port}/api/snapshot",
                headers={"X-Sanctum-UI-Token": csrf},
            ).json()
            assert snap["seal"]["tier"] == "seed-1"
            assert "claim_code" not in snap["seal"]
            assert "signature" not in snap["seal"]

            r_svg = client.get(f"http://127.0.0.1:{port}/api/seal.svg")
            assert r_svg.status_code == 200
            assert "image/svg+xml" in r_svg.headers["content-type"]
            assert "<svg" in r_svg.text
            assert "beta_feedback.yml" in snap["feedback_url"]
            assert "Seed+%231" in snap["feedback_url"]
            assert "SEED1-ABCD-1234" not in snap["feedback_url"]
    finally:
        server.shutdown()
        server.server_close()


def test_ui_beta_feedback_url_chips_and_expand_card(monkeypatch: pytest.MonkeyPatch) -> None:
    url = ui_cmd.build_beta_feedback_url(
        cli_version="1.0.11",
        os_ver="macOS 26.0",
        chip="Apple M4 Pro",
        ram_gb=64,
        seal_title="Seed #1 — First Beyond the Walls",
    )
    assert url.startswith("https://github.com/sanctum-haus/sanctum-cli/issues/new?")
    assert "template=beta_feedback.yml" in url
    assert "sanctum-version=1.0.11" in url
    assert "Apple+M4+Pro" in url
    assert "Seed+%231" in url

    html = ui_cmd.render_dashboard_html(csrf_token="test-tok")
    assert 'id="btn-feedback"' in html
    assert "Say Hi / 1-Line Beta Feedback" in html
    assert html.count("data-prompt=") == 3
    assert 'id="next-card"' in html
    assert "sanctum yoda setup" in html
    assert "sanctum onboard --recipe family" in html
    assert "sanctum haus seats" in html
    # A normal install has every seat on this Mac. Only `--enable` moves one to its company.
    assert "Every seat answers on this Mac, until you move it with `sanctum haus seats --enable`." in html
    assert "A seat that you moved sends your question to its company." in html
    assert "answers stay" not in html

    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: {})
    monkeypatch.setattr(haus_cmd, "probe_subscription_seats", lambda: {})
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: None)
    snap = ui_cmd.collect_ui_snapshot()
    assert "feedback_url" in snap
    assert isinstance(snap["yoda_installed"], bool)
    assert isinstance(snap["backup_configured"], bool)
