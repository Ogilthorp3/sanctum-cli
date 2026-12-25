"""Unit and CLI tests for ``sanctum apple`` (Apple Developer, ASC API, APNs, SanctumScreen)."""

from __future__ import annotations

import base64
import datetime
import json
import plistlib
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from typer.testing import CliRunner

from sanctum_cli import apple_dev, keychain
from sanctum_cli.cli import app
from sanctum_cli.errors import LocalError, ProviderError, UserError

runner = CliRunner()


def _write_p256_p8(path: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    path.chmod(0o600)
    return path


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + pad)


# ── Crypto: .p8 validation & ES256 JWT minting ────────────────────────


def test_validate_p8_and_mint_es256_jwt(tmp_path: Path) -> None:
    p8 = _write_p256_p8(tmp_path / "AuthKey_ABCD123456.p8")
    key = apple_dev.validate_p8_key(p8)
    assert isinstance(key, ec.EllipticCurvePrivateKey)

    token = apple_dev.mint_es256_jwt(
        p8,
        key_id="ABCD123456",
        issuer_id="11111111-2222-3333-4444-555555555555",
        audience="appstoreconnect-v1",
        ttl_seconds=600,
        now_ts=1700000000,
    )
    parts = token.split(".")
    assert len(parts) == 3
    header = json.loads(_b64url_decode(parts[0]))
    claims = json.loads(_b64url_decode(parts[1]))
    sig_raw = _b64url_decode(parts[2])

    assert header == {"alg": "ES256", "kid": "ABCD123456", "typ": "JWT"}
    assert claims == {
        "iss": "11111111-2222-3333-4444-555555555555",
        "iat": 1700000000,
        "exp": 1700000600,
        "aud": "appstoreconnect-v1",
    }
    assert len(sig_raw) == 64


def test_validate_p8_rejects_rsa_and_corrupt_files(tmp_path: Path) -> None:
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_path = tmp_path / "rsa.p8"
    rsa_path.write_bytes(
        rsa_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    with pytest.raises(UserError, match="EC P-256"):
        apple_dev.validate_p8_key(rsa_path)

    bad = tmp_path / "garbage.p8"
    bad.write_text("not a pem key", encoding="utf-8")
    with pytest.raises(UserError, match="Invalid PEM"):
        apple_dev.validate_p8_key(bad)

    with pytest.raises(UserError, match="Key file not found"):
        apple_dev.validate_p8_key(tmp_path / "missing.p8")


# ── Parsers: signing identities, provisioning profiles, devicectl ─────


def test_parse_signing_identities() -> None:
    sample = """
  1) 1111111111111111111111111111111111111111 "Developer ID Application: Example Org (TEAM123456)"
  2) 2222222222222222222222222222222222222222 "Apple Development: dev@example.org (MEMB998877)"
  3) 3333333333333333333333333333333333333333 "Apple Distribution: Example Org (TEAM123456)"
     3 valid identities found
"""
    idents = apple_dev.parse_signing_identities(sample)
    assert len(idents) == 3
    assert idents[0].kind == "developer_id"
    assert idents[0].team_or_member_id == "TEAM123456"
    assert idents[1].kind == "apple_development"
    assert idents[1].team_or_member_id == "MEMB998877"
    assert idents[2].kind == "apple_distribution"


def test_parse_provisioning_plist(tmp_path: Path) -> None:
    plist_data = {
        "Name": "iOS Team Provisioning Profile: fyi.sanctum.screen",
        "TeamIdentifier": ["TEAM123456"],
        "ProvisionedDevices": ["UDID-1", "UDID-2"],
        "ExpirationDate": datetime.datetime(2027, 6, 1, 12, 0, tzinfo=datetime.UTC),
        "Entitlements": {
            "application-identifier": "TEAM123456.fyi.sanctum.screen",
            "com.apple.developer.family-controls": True,
            "aps-environment": "development",
            "keychain-access-groups": ["TEAM123456.*"],
            "com.apple.security.application-groups": [],
        },
    }
    raw_xml = plistlib.dumps(plist_data)
    prof = apple_dev.parse_provisioning_plist(raw_xml, tmp_path / "abc.mobileprovision")
    assert prof.app_id == "TEAM123456.fyi.sanctum.screen"
    assert prof.team_id == "TEAM123456"
    assert prof.family_controls is True
    assert prof.aps_environment == "development"
    assert prof.keychain_groups == ["TEAM123456.*"]
    assert prof.device_count == 2


def test_parse_devicectl_json_filters_physical_only() -> None:
    payload = {
        "result": {
            "devices": [
                {
                    "hardwareProperties": {
                        "reality": "physical",
                        "udid": "00008110-000123456789001E",
                        "marketingName": "iPhone 16 Pro",
                        "platform": "iOS",
                    },
                    "deviceProperties": {"name": "Kid iPhone", "osVersionNumber": "18.5"},
                    "connectionProperties": {"tunnelState": "connected"},
                },
                {
                    "hardwareProperties": {
                        "reality": "virtual",
                        "udid": "SIM-1",
                        "marketingName": "iPhone Simulator",
                        "platform": "iOS",
                    },
                    "deviceProperties": {"name": "Sim", "osVersionNumber": "18.5"},
                    "connectionProperties": {"tunnelState": "unavailable"},
                },
            ]
        }
    }
    devs = apple_dev.parse_devicectl_json(payload)
    assert len(devs) == 1
    assert devs[0].udid == "00008110-000123456789001E"
    assert devs[0].model == "iPhone 16 Pro"
    assert devs[0].state == "connected"


# ── ASC API config & REST helpers ─────────────────────────────────────


def test_save_and_load_asc_config_enforces_mode_0600(tmp_path: Path) -> None:
    p8 = _write_p256_p8(tmp_path / "AuthKey_ABCD123456.p8")
    p8.chmod(0o644)  # save_asc_config must tighten to 0600
    cfg_path = tmp_path / "apple-asc.json"

    cfg = apple_dev.save_asc_config(
        issuer_id="11111111-2222-3333-4444-555555555555",
        key_id="abcd123456",
        p8_path=p8,
        team_id="TEAM123456",
        config_path=cfg_path,
    )
    assert cfg.key_id == "ABCD123456"
    assert stat.S_IMODE(p8.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    loaded, err = apple_dev.load_asc_config(cfg_path)
    assert err is None
    assert loaded == cfg

    # World-readable config is refused
    cfg_path.chmod(0o644)
    loaded2, err2 = apple_dev.load_asc_config(cfg_path)
    assert loaded2 is None
    assert err2 == "secret_world_readable"


def test_asc_bundle_capability_and_device_requests(tmp_path: Path) -> None:
    p8 = _write_p256_p8(tmp_path / "AuthKey_ABCD123456.p8")
    cfg = apple_dev.AscConfig(
        issuer_id="11111111-2222-3333-4444-555555555555",
        key_id="ABCD123456",
        key_path=p8,
        team_id="TEAM123456",
    )
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"].startswith("Bearer ")
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/bundleIds"):
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and request.url.path.endswith("/bundleIds"):
            return httpx.Response(
                201,
                json={"data": {"id": "BID123", "attributes": {"identifier": "fyi.sanctum.screen"}}},
            )
        if request.method == "POST" and request.url.path.endswith("/bundleIdCapabilities"):
            return httpx.Response(
                201,
                json={"data": {"id": "CAP1", "attributes": {"capabilityType": "FAMILY_CONTROLS"}}},
            )
        if request.method == "POST" and request.url.path.endswith("/devices"):
            return httpx.Response(
                201, json={"data": {"id": "DEV1", "attributes": {"udid": "UDID-9"}}}
            )
        return httpx.Response(403, json={"errors": [{"title": "FORBIDDEN", "detail": "denied"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bundle = apple_dev.asc_ensure_bundle(
            cfg, "fyi.sanctum.screen", "SanctumScreen", client=client
        )
        assert bundle["id"] == "BID123"
        cap = apple_dev.asc_enable_capability(cfg, "BID123", "family_controls", client=client)
        assert cap["attributes"]["capabilityType"] == "FAMILY_CONTROLS"
        dev = apple_dev.asc_register_device(cfg, name="Test iPhone", udid="UDID-9", client=client)
        assert dev["id"] == "DEV1"
        with pytest.raises(ProviderError, match="FORBIDDEN"):
            apple_dev.asc_request(cfg, "GET", "unknown", client=client)

    assert len(seen) == 5


# ── APNs install & Force Flow /screen/apple helpers ───────────────────


def test_install_apns_key_writes_config_and_probes_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p8 = _write_p256_p8(tmp_path / "AuthKey_ZXCV987654.p8")
    sec_dir = tmp_path / "secrets"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/screen/apple"
        return httpx.Response(200, json={"apns_configured": True, "apns_status": "ok"})

    monkeypatch.setattr(
        apple_dev,
        "verify_apns_key_live",
        lambda *_a, **_kw: {"verified": True, "env": "development", "http_code": 400, "reason": "BadDeviceToken"},
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = apple_dev.install_apns_key(
            p8_path=p8,
            key_id=None,  # auto-inferred from AuthKey_ZXCV987654.p8
            team_id="TEAM123456",
            bundle_id="fyi.sanctum.screen",
            default_env="development",
            verify_live=True,
            remove_source=True,
            secrets_dir=sec_dir,
            service_group="nonexistent-test-group",
            base_url="http://127.0.0.1:4077",
            client=client,
        )

    assert res.key_id == "ZXCV987654"
    assert res.apns_verified is True
    assert res.source_removed is True
    assert not p8.exists()
    assert res.engine_ready is True
    assert res.engine_status == "ok"
    cfg_file = sec_dir / "apns-screen-time.json"
    p8_dest = sec_dir / "AuthKey_ZXCV987654.p8"
    assert cfg_file.is_file()
    assert p8_dest.is_file()
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(p8_dest.stat().st_mode) == 0o640
    cfg_json = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert cfg_json["key_id"] == "ZXCV987654"
    assert cfg_json["team_id"] == "TEAM123456"
    assert cfg_json["key_path"] == str(p8_dest)


def test_verify_apns_key_live_accepts_400_and_rejects_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    p8 = _write_p256_p8(tmp_path / "AuthKey_ZXCV987654.p8")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=["curl"], returncode=0, stdout='{"reason":"BadDeviceToken"}\n400', stderr=""
        ),
    )
    ok = apple_dev.verify_apns_key_live(p8, "ZXCV987654", "TEAM123456", "fyi.sanctum.screen")
    assert ok["verified"] is True

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=["curl"], returncode=0, stdout='{"reason":"InvalidProviderToken"}\n403', stderr=""
        ),
    )
    with pytest.raises(UserError, match="InvalidProviderToken"):
        apple_dev.verify_apns_key_live(p8, "ZXCV987654", "TEAM123456", "fyi.sanctum.screen")


def test_wait_for_canary_confirm_succeeds_on_second_poll() -> None:
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        status = "pending" if calls["n"] == 1 else "confirmed"
        return httpx.Response(
            200,
            json={
                "apns_configured": True,
                "devices": [
                    {
                        "device": "kid-iphone",
                        "shielded": status == "confirmed",
                        "last_push_acked_id": "push-42" if status == "confirmed" else None,
                        "canary": {"status": status},
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dev = apple_dev.wait_for_canary_confirm(
            "kid-iphone", "push-42", timeout_s=5, poll_interval_s=0.01, client=client
        )
    assert dev is not None
    assert dev["canary"]["status"] == "confirmed"
    assert calls["n"] == 2


# ── CLI command tests via Typer CliRunner ─────────────────────────────


def test_cli_apple_doctor_and_apns_commands_json(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_report: dict[str, Any] = {
        "team_id": "TEAM123456",
        "xcode_accounts": ["dev@example.org"],
        "signing_identities": [
            {"sha1": "A" * 40, "name": "Apple Development: x", "kind": "apple_development", "team_or_member_id": "M1"},
            {"sha1": "B" * 40, "name": "Developer ID Application: x", "kind": "developer_id", "team_or_member_id": "TEAM123456"},
        ],
        "notary": {"profile": "sanctum", "ready": True, "detail": "ok"},
        "asc_api": {"configured": False, "status": "not_configured", "key_id": None, "local_p8_candidates": []},
        "provisioning_profiles": {"total": 5, "sanctum_screen_targets": 5, "all_5_targets_ready": True, "profiles": []},
        "apns": {"config_path": "/tmp/apns.json", "config_exists": False, "engine_configured": False, "engine_status": "no_credentials", "paired_devices": []},
        "physical_devices": [],
    }
    monkeypatch.setattr(apple_dev, "collect_doctor_report", lambda **_kw: fake_report)

    res_json = runner.invoke(app, ["apple", "doctor", "--json"])
    assert res_json.exit_code == 0, res_json.output
    assert json.loads(res_json.stdout)["team_id"] == "TEAM123456"

    res_table = runner.invoke(app, ["apple", "doctor"])
    assert res_table.exit_code == 0, res_table.output
    assert "Sanctum Apple Developer Doctor" in res_table.stdout

    monkeypatch.setattr(
        apple_dev,
        "screen_time_pair",
        lambda dev, **_kw: {"device": dev, "pairing_code": "123456", "expires_in": 300},
    )
    res_pair = runner.invoke(app, ["apple", "screen-time", "pair", "kid-iphone", "--json"])
    assert res_pair.exit_code == 0, res_pair.output
    assert json.loads(res_pair.stdout)["pairing_code"] == "123456"

    monkeypatch.setattr(
        apple_dev,
        "screen_time_push",
        lambda _dev, **_kw: {"ok": True, "result": {"status": "sent", "push_id": "p-1"}},
    )
    monkeypatch.setattr(
        apple_dev,
        "wait_for_canary_confirm",
        lambda _dev, _pid, **_kw: {
            "device": "kid-iphone",
            "shielded": True,
            "last_source": "push",
            "canary": {"status": "confirmed"},
        },
    )
    res_push = runner.invoke(app, ["apple", "apns", "test-push", "kid-iphone", "--json"])
    assert res_push.exit_code == 0, res_push.output
    parsed_push = json.loads(res_push.stdout)
    assert parsed_push["canary_after"]["canary"]["status"] == "confirmed"


def test_find_latest_p8_discovers_door1_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    q_dir = tmp_path / ".sanctum" / "browser" / "downloads" / "apple-dev"
    q_dir.mkdir(parents=True)
    p8 = _write_p256_p8(q_dir / "AuthKey_QRTN123456.p8")
    found = apple_dev.find_latest_downloaded_p8()
    assert found == p8


def test_certs_status_and_frictionless_renew_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    old_devid_sha = "6311997AD7BC26A16571F443DB9B68D1EA13AA9F"
    new_devid_sha = "9999888877776666555544443333222211110000"
    dev_sha = "ABABBE55614427AB7DD7243E8E8B51A1C7923724"

    state = {"minted_devid": False, "retired": []}

    def fake_posture(*, team_id: str | None = None, min_days: int = 90, now: datetime | None = None) -> dict[str, Any]:
        _ = now
        t = team_id or "TEAM123456"
        rows = [
            {
                "sha1": dev_sha,
                "name": "Apple Development: Created via API (KEY9876543)",
                "kind": "apple_development",
                "team_or_member_id": "KEY9876543",
                "not_after": "2027-12-14T03:50:03Z",
                "days_left": 364,
            }
        ]
        if old_devid_sha not in state["retired"]:
            rows.append(
                {
                    "sha1": old_devid_sha,
                    "name": f"Developer ID Application: Example Developer ({t})",
                    "kind": "developer_id",
                    "team_or_member_id": t,
                    "not_after": "2027-02-01T22:12:15Z",
                    "days_left": 49,
                }
            )
        if state["minted_devid"]:
            rows.append(
                {
                    "sha1": new_devid_sha,
                    "name": f"Developer ID Application: Example Developer ({t})",
                    "kind": "developer_id",
                    "team_or_member_id": t,
                    "not_after": "2031-12-14T04:00:00Z",
                    "days_left": 1825,
                }
            )
        dev_ids = [r for r in rows if r["kind"] == "developer_id"]
        single_ok = len(dev_ids) == 1
        dev_id_fresh = bool(dev_ids) and all(r["days_left"] > min_days for r in dev_ids)
        return {
            "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "team_id": t,
            "min_days": min_days,
            "single_developer_id_ok": single_ok,
            "apple_development_fresh": True,
            "developer_id_fresh": dev_id_fresh,
            "renewed_ok": single_ok and dev_id_fresh,
            "identities": rows,
        }

    monkeypatch.setattr(apple_dev, "collect_signing_cert_posture", fake_posture)
    monkeypatch.setattr(apple_dev, "list_xcode_accounts", lambda: ["founder@example.test"])
    monkeypatch.setattr(apple_dev, "load_asc_config", lambda: (None, "not_configured"))

    # Before renew: --verify-renewed exits 1 because Developer ID has 49d <= 90d
    st_before = runner.invoke(app, ["apple", "certs", "status", "--verify-renewed"])
    assert st_before.exit_code == 1

    def fake_gen_csr(work_dir: Path, *, email: str, common_name: str, label: str = "signing") -> tuple[Path, Path]:
        _ = (email, common_name)
        work_dir.mkdir(parents=True, exist_ok=True)
        kp = work_dir / f"{label}.key.pem"
        cp = work_dir / f"{label}.certSigningRequest"
        kp.write_bytes(b"PRIVATE-KEY-BYTES")
        cp.write_bytes(b"CSR-BYTES")
        kp.chmod(0o600)
        cp.chmod(0o600)
        return kp, cp

    def fake_portal_mint(csr_path: Path, out_cer: Path, **_kw: Any) -> Path:
        assert csr_path.is_file()
        out_cer.write_bytes(b"\x30\x82\x01\x0a" + b"X" * 260)
        out_cer.chmod(0o600)
        return out_cer

    def fake_import(key_path: Path, cer_path: Path, **_kw: Any) -> str:
        assert key_path.is_file() and cer_path.is_file()
        state["minted_devid"] = True
        return new_devid_sha

    def fake_retire(sha1: str, **_kw: Any) -> bool:
        state["retired"].append(sha1)
        return True

    monkeypatch.setattr(apple_dev, "generate_signing_csr", fake_gen_csr)
    monkeypatch.setattr(apple_dev, "_mint_cert_via_portal_browser", fake_portal_mint)
    monkeypatch.setattr(apple_dev, "import_and_verify_signing_cert", fake_import)
    monkeypatch.setattr(apple_dev, "retire_local_keychain_cert", fake_retire)

    ren = runner.invoke(app, ["apple", "certs", "renew", "--json"])
    assert ren.exit_code == 0, ren.output
    data = json.loads(ren.stdout)
    assert data["ok"] is True
    assert data["minted"] == [{"kind": "developer_id", "sha1": new_devid_sha, "via": "portal_browser"}]
    assert data["retired_local_sha1s"] == [old_devid_sha]
    # Verify zero-shred left zero key/CSR/cer files on disk
    csr_dir = tmp_path / ".sanctum" / "private-state" / "apple-csr"
    assert list(csr_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("full_name", "expected"), [("Zoé Example,,,", "Zoe Example"), ("", "zoe")]
)
def test_the_certificate_request_names_the_user_of_this_mac(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, full_name: str, expected: str
) -> None:
    """The request carries the name of the user of this Mac."""
    asked: list[str] = []
    me = apple_dev.pwd.struct_passwd(("zoe", "*", 501, 20, full_name, "/Users/zoe", "/bin/zsh"))
    monkeypatch.setattr(apple_dev.pwd, "getpwuid", lambda _uid: me)

    def openssl(cmd: list[str], **_kw: Any) -> None:
        asked.extend(cmd)
        raise LocalError("stop here")

    monkeypatch.setattr(apple_dev.subprocess, "run", openssl)
    with pytest.raises(LocalError):
        apple_dev.generate_signing_csr(
            tmp_path / "csr", email="zoe@example.com", common_name=apple_dev._name_of_this_user()
        )
    assert f"/CN={expected}" in " ".join(asked)


def test_a_locked_keychain_gets_no_key_and_opens_no_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keychain, "_locked", lambda: True)
    monkeypatch.setattr(apple_dev, "_cert_sha1_from_file", lambda _path: "AB" * 20)
    with pytest.raises(LocalError, match="import failed: the Keychain is locked"):
        apple_dev.import_and_verify_signing_cert(tmp_path / "key.pem", tmp_path / "cert.cer")
    assert apple_dev.retire_local_keychain_cert("AB" * 20) is False


def test_the_key_goes_to_the_keychain_that_was_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look before is at the default Keychain, and ``-k`` could name another one."""
    asked: list[list[str]] = []

    def ask(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, len(asked) - 1, "", "stop here")

    monkeypatch.setattr(apple_dev, "ask_keychain", ask)
    monkeypatch.setattr(apple_dev, "_cert_sha1_from_file", lambda _path: "AB" * 20)
    with pytest.raises(LocalError, match="stop here"):
        apple_dev.import_and_verify_signing_cert(tmp_path / "key.pem", tmp_path / "cert.cer")
    assert [cmd[1] for cmd in asked] == ["import", "import"]
    assert not any("-k" in cmd for cmd in asked)
