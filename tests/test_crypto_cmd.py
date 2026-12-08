"""Hermetic tests for ``sanctum crypto audit``."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import crypto_cmd, haus_cmd
from sanctum_cli.net import tailnet

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _write_rsa_cert(path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "legacy-rsa")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def test_crypto_audit_passes_ecdsa_pki_and_flags_rsa(tmp_path: Path) -> None:
    sdir = tmp_path / ".sanctum"
    haus_cmd.mint_local_pki(sdir / "certs")

    chk_clean = crypto_cmd.check_pki_certs(sdir)
    assert chk_clean.status == "PASS"
    assert "Zero RSA" in chk_clean.summary

    # Dropping an RSA cert into retired/ must NOT fail active PKI audit.
    _write_rsa_cert(sdir / "certs" / "retired" / "old.crt")
    assert crypto_cmd.check_pki_certs(sdir).status == "PASS"

    # Dropping an active RSA cert MUST fail closed.
    _write_rsa_cert(sdir / "certs" / "clients" / "legacy.crt")
    chk_rsa = crypto_cmd.check_pki_certs(sdir)
    assert chk_rsa.status == "FAIL"
    assert "RSA-2048" in chk_rsa.detail


def test_crypto_audit_cli_json_and_strict_exit(monkeypatch, tmp_path: Path) -> None:
    # Hermetic: never read the tailnet of the machine that runs the suite.
    monkeypatch.setattr(crypto_cmd, "_resolve_tailscale", lambda: None)
    sdir = tmp_path / ".sanctum"
    haus_cmd.mint_local_pki(sdir / "certs")

    res = runner.invoke(
        app,
        ["crypto", "audit", "--json", "--skip-network", "--sanctum-dir", str(sdir)],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["scenarios"]["S1_RSA_broken"] == "PASS"
    assert data["posture"] == "lattice hybrids + hash-based signatures + symmetric S4"
    assert set(data["scenarios"]) == {
        "S1_RSA_broken",
        "S2_ECC_broken",
        "S3_Lattice_broken",
        "S4_Crypto_Apocalypse",
    }
    assert len(data["checks"]) == 7
    mesh = next(c for c in data["checks"] if c["id"] == "mesh_slh_default")
    assert mesh["status"] in {"PASS", "FAIL"}
    tailnet = next(c for c in data["checks"] if c["id"] == "tailnet_pq_handshake")
    assert tailnet["status"] == "SKIP"
    assert "not installed" in tailnet["summary"]

    # Active RSA cert triggers non-zero exit under --strict.
    _write_rsa_cert(sdir / "certs" / "bad-rsa.crt")
    res_strict = runner.invoke(
        app,
        [
            "crypto",
            "audit",
            "--json",
            "--strict",
            "--skip-network",
            "--sanctum-dir",
            str(sdir),
        ],
    )
    assert res_strict.exit_code != 0
    data_bad = json.loads(res_strict.output)
    assert data_bad["overall"] == "FAIL"
    assert data_bad["scenarios"]["S1_RSA_broken"] == "FAIL"


def test_check_mesh_signature_posture_flags_legacy_ed25519_identity(
    monkeypatch, tmp_path: Path
) -> None:
    """H-07 regression: legacy unprefixed Ed25519 mesh identity.json reports WARN, composite PASS."""
    monkeypatch.setattr("sanctum_cli.mesh.adapters.slh_dsa_available", lambda: True)
    sdir = tmp_path / ".sanctum"
    id_path = sdir / "mesh" / "identity" / "identity.json"
    id_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Legacy unprefixed Ed25519 key -> WARN
    id_path.write_text(
        json.dumps({"pubkey": "ab" * 32, "label": "legacy", "created": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    chk_legacy = crypto_cmd.check_mesh_signature_posture(sdir)
    assert chk_legacy.status == "WARN"
    assert "legacy" in chk_legacy.summary.lower()

    # 2. Composite SLH-DSA+Ed25519 key -> PASS
    id_path.write_text(
        json.dumps(
            {
                "pubkey": "ed25519+slh-dsa-sha2-128s:" + ("aa" * 32) + ":" + ("bb" * 50),
                "label": "pq",
                "created": "2026-11-30T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    chk_pq = crypto_cmd.check_mesh_signature_posture(sdir)
    assert chk_pq.status == "PASS"

    # 3. Malformed / empty pubkey -> FAIL
    id_path.write_text(json.dumps({"pubkey": ""}), encoding="utf-8")
    assert crypto_cmd.check_mesh_signature_posture(sdir).status == "FAIL"


# ── tailnet handshake (Tailscale 1.106+ hybrid vs classical WireGuard) ───────

HYBRID = "wg-v1-ts-pqh-v1"
CLASSICAL = "wg-v1"


def _peer(name: str, protocol: str | None, *, online: bool = True) -> dict:
    return {
        "DNSName": f"{name}.example-tailnet.ts.net.",
        "HostName": name.upper(),
        "Protocol": protocol,
        "Online": online,
    }


def _ts_status(*peers: dict, version: str = "1.106.4-t0000000", state: str = "Running") -> dict:
    return {
        "Version": version,
        "BackendState": state,
        "Peer": {f"nodekey:{i}": p for i, p in enumerate(peers)},
    }


def _fake_tailscale(monkeypatch, *statuses: dict | None) -> list[str]:
    """Serve the given statuses in order (the last one repeats); record tunnel pings."""
    queue = list(statuses)
    pings: list[str] = []

    def status(_bin: str) -> dict | None:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(crypto_cmd, "_resolve_tailscale", lambda: "/fake/tailscale")
    monkeypatch.setattr(crypto_cmd, "_tailscale_status", status)
    monkeypatch.setattr(crypto_cmd, "_tailscale_tunnel_ping", lambda _bin, peer: pings.append(peer))
    return pings


def test_version_tuple_reads_tailscale_versions() -> None:
    assert tailnet.version_tuple("1.106.4-t495fc46e0") == (1, 106, 4)
    assert tailnet.version_tuple("1.104.7") == (1, 104, 7)
    assert tailnet.version_tuple("") == ()
    assert tailnet.version_tuple(None) == ()
    assert tailnet.version_tuple("unstable") == ()


def test_classify_peer_handshakes_sorts_by_what_was_negotiated() -> None:
    got = tailnet.classify_peer_handshakes(
        _ts_status(
            _peer("laptop", HYBRID),
            _peer("router-a", CLASSICAL),
            _peer("phone", None),
            _peer("tablet", "", online=False),
            _peer("desktop", HYBRID),
        )
    )
    assert got.hybrid == ("desktop", "laptop")
    assert got.classical == ("router-a (wg-v1)",)
    assert got.unmeasured == ("phone", "tablet")
    assert got.probeable == ("phone",)  # the offline tablet is not worth a ping
    assert got.measured == 3
    assert got.backend_state == "Running"
    assert not got.local_predates_hybrid


def test_classify_peer_handshakes_never_guesses() -> None:
    # A protocol this version has never heard of is shown as it is, not called hybrid.
    got = tailnet.classify_peer_handshakes(_ts_status(_peer("odd", "wg-v2")))
    assert got.classical == ("odd (wg-v2)",)
    assert got.hybrid == ()
    # No DNS name: fall back to the host name; nothing at all still yields a label.
    bare = tailnet.classify_peer_handshakes(
        {"Peer": {"a": {"HostName": "Box", "Protocol": HYBRID}, "b": {"Protocol": None}}}
    )
    assert bare.hybrid == ("Box",)
    assert bare.unmeasured == ("unknown-peer",)
    # A malformed document is an empty tailnet, not a crash.
    empty = tailnet.classify_peer_handshakes({"Peer": ["not", "a", "dict"]})
    assert empty.measured == 0 and empty.unmeasured == ()
    # An unreadable local version is not evidence of an old one.
    assert not tailnet.classify_peer_handshakes({"Version": ""}).local_predates_hybrid
    assert tailnet.classify_peer_handshakes({"Version": "1.104.7"}).local_predates_hybrid


def test_tailnet_check_skips_when_tailscale_is_absent(monkeypatch) -> None:
    monkeypatch.setattr(crypto_cmd, "_resolve_tailscale", lambda: None)
    chk = crypto_cmd.check_tailnet_pq_handshake()
    assert (chk.id, chk.category, chk.status) == ("tailnet_pq_handshake", "Tailnet", "SKIP")


def test_tailnet_check_skips_when_status_is_unreadable_or_stopped(monkeypatch) -> None:
    _fake_tailscale(monkeypatch, None)
    assert crypto_cmd.check_tailnet_pq_handshake().status == "SKIP"
    _fake_tailscale(monkeypatch, _ts_status(_peer("laptop", CLASSICAL), state="Stopped"))
    stopped = crypto_cmd.check_tailnet_pq_handshake()
    assert stopped.status == "SKIP"
    assert "Stopped" in stopped.summary


def test_tailnet_check_warns_and_names_each_classical_peer(monkeypatch) -> None:
    pings = _fake_tailscale(
        monkeypatch,
        _ts_status(
            _peer("laptop", HYBRID),
            _peer("desktop", HYBRID),
            _peer("router-a", CLASSICAL),
            _peer("router-b", CLASSICAL),
            _peer("phone", None),
        ),
    )
    chk = crypto_cmd.check_tailnet_pq_handshake()
    assert chk.status == "WARN"
    assert chk.summary.startswith("2 of 4 measured tailnet peer(s) on the classical handshake")
    assert "classical: router-a (wg-v1), router-b (wg-v1)" in chk.detail
    assert "hybrid: desktop, laptop" in chk.detail
    assert "not measured (no handshake on record): phone" in chk.detail
    assert "1.106 or later" in chk.detail
    assert pings == []  # the default is a passive read


def test_tailnet_check_passes_only_on_measured_hybrid_peers(monkeypatch) -> None:
    _fake_tailscale(monkeypatch, _ts_status(_peer("laptop", HYBRID), _peer("phone", None)))
    chk = crypto_cmd.check_tailnet_pq_handshake()
    assert chk.status == "PASS"
    assert chk.summary.startswith("All 1 measured tailnet peers")
    assert "(1 not measured)" in chk.summary

    # Nothing measured is not a pass: an idle tailnet proves nothing.
    _fake_tailscale(monkeypatch, _ts_status(_peer("phone", None)))
    idle = crypto_cmd.check_tailnet_pq_handshake()
    assert idle.status == "SKIP"
    assert "--probe-tailnet" in idle.summary

    _fake_tailscale(monkeypatch, _ts_status())
    assert crypto_cmd.check_tailnet_pq_handshake().summary == "No tailnet peers"


def test_tailnet_check_warns_when_this_node_predates_the_hybrid(monkeypatch) -> None:
    # Its peers may all be current: every tunnel FROM this node is classical anyway.
    _fake_tailscale(monkeypatch, _ts_status(_peer("laptop", None), version="1.104.7-t1"))
    chk = crypto_cmd.check_tailnet_pq_handshake()
    assert chk.status == "WARN"
    assert "Tailscale 1.104.7 on this node predates" in chk.summary
    assert "1.106" in chk.summary


def test_tailnet_probe_pings_online_unmeasured_peers_then_reads_again(monkeypatch) -> None:
    before = _ts_status(
        _peer("laptop", HYBRID),
        _peer("phone", None),
        _peer("tablet", None, online=False),
        {"HostName": "--exit-node=evil", "Protocol": None, "Online": True},
    )
    after = _ts_status(
        _peer("laptop", HYBRID),
        _peer("phone", CLASSICAL),
        _peer("tablet", None, online=False),
    )
    pings = _fake_tailscale(monkeypatch, before, after)
    chk = crypto_cmd.check_tailnet_pq_handshake(probe=True)
    # Only the online peer with a clean name is pinged: not the offline one, and a
    # hostile host name is never handed to the tailscale command line.
    assert pings == ["phone"]
    assert chk.status == "WARN"
    assert "classical: phone (wg-v1)" in chk.detail

    # --skip-network wins over --probe-tailnet.
    pings = _fake_tailscale(monkeypatch, before, after)
    crypto_cmd.check_tailnet_pq_handshake(probe=True, skip_network=True)
    assert pings == []


def test_tailnet_ping_goes_through_the_tunnel(monkeypatch) -> None:
    """The default disco ping can succeed over a relay with no tunnel: it must be --tsmp."""
    seen: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        seen.append(list(argv))

    monkeypatch.setattr(crypto_cmd.subprocess, "run", fake_run)
    crypto_cmd._tailscale_tunnel_ping("/fake/tailscale", "phone")
    assert seen == [["/fake/tailscale", "ping", "--tsmp", "--c", "1", "--timeout", "3s", "phone"]]


def _audit_with_tailnet(monkeypatch, tmp_path: Path, tailnet_status: str) -> dict:
    def stub(check_id: str, status: str):
        return lambda *_a, **_k: crypto_cmd.CryptoCheck(
            id=check_id, category="x", status=status, summary=""
        )

    monkeypatch.setattr(crypto_cmd, "check_live_tls_pq_kex", stub("tls_pq_kex", "PASS"))
    monkeypatch.setattr(crypto_cmd, "check_ssh_pq_posture", stub("ssh_pq_posture", "PASS"))
    monkeypatch.setattr(
        crypto_cmd, "check_tailnet_pq_handshake", stub("tailnet_pq_handshake", tailnet_status)
    )
    sdir = tmp_path / ".sanctum"
    haus_cmd.mint_local_pki(sdir / "certs")
    return crypto_cmd.run_crypto_audit(sanctum_dir=sdir, home_dir=tmp_path, skip_network=True)


def test_classical_tailnet_peer_keeps_the_ecc_scenario_off_pass(monkeypatch, tmp_path) -> None:
    assert _audit_with_tailnet(monkeypatch, tmp_path, "WARN")["scenarios"]["S2_ECC_broken"] == (
        "WARN"
    )
    for harmless in ("PASS", "SKIP"):
        report = _audit_with_tailnet(monkeypatch, tmp_path, harmless)
        assert report["scenarios"]["S2_ECC_broken"] == "PASS", harmless


def test_probe_tailnet_flag_reaches_the_check(monkeypatch, tmp_path: Path) -> None:
    seen: dict[str, bool] = {}

    def recorder(*, skip_network: bool = False, probe: bool = False):
        seen.update(skip_network=skip_network, probe=probe)
        return crypto_cmd.CryptoCheck(
            id="tailnet_pq_handshake", category="Tailnet", status="SKIP", summary="stub"
        )

    monkeypatch.setattr(crypto_cmd, "check_tailnet_pq_handshake", recorder)
    sdir = tmp_path / ".sanctum"
    haus_cmd.mint_local_pki(sdir / "certs")
    res = runner.invoke(
        app,
        [
            "crypto",
            "audit",
            "--json",
            "--skip-network",
            "--probe-tailnet",
            "--sanctum-dir",
            str(sdir),
        ],
    )
    assert res.exit_code == 0, res.output
    assert seen == {"skip_network": True, "probe": True}

    res = runner.invoke(
        app, ["crypto", "audit", "--json", "--skip-network", "--sanctum-dir", str(sdir)]
    )
    assert res.exit_code == 0, res.output
    assert seen == {"skip_network": True, "probe": False}
