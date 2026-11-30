"""Tests for NIST FIPS 205 composite ``CompositeSlhDsaEd25519Signer``."""

from __future__ import annotations

import tempfile
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from sanctum_cli.commands.mesh import fingerprint
from sanctum_cli.errors import LocalError
from sanctum_cli.mesh.adapters import (
    CompositeSlhDsaEd25519Signer,
    DispatchingMeshSigner,
    Ed25519Signer,
    slh_dsa_available,
)


def test_fingerprint_names_composite_keys_and_keeps_the_legacy_label() -> None:
    legacy = fingerprint("ab" * 32)
    assert legacy.startswith("mldsa:")
    assert "ab" * 32 not in legacy
    composite = fingerprint("ed25519+slh-dsa-sha2-128s:aa:bb")
    assert composite.startswith("slh-dsa:")
    assert composite != legacy


def test_dispatching_signer_refuses_to_mint_without_slh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sanctum_cli.mesh.adapters.slh_dsa_available", lambda: False)
    with pytest.raises(LocalError):
        DispatchingMeshSigner().generate()


def test_dispatching_signer_verifies_legacy_ed25519_and_rejects_a_mix() -> None:
    ed = Ed25519Signer()
    pub, priv = ed.generate()
    message = b"legacy-manifest"
    signature = ed.sign(priv, message)
    gate = DispatchingMeshSigner()
    assert gate.verify(pub, message, signature) is True
    assert gate.verify(pub, message + b"!", signature) is False
    assert gate.verify("ed25519+slh-dsa-sha2-128s:aa:bb", message, signature) is False
    assert gate.verify(pub, message, "ed25519+slh-dsa-sha2-128s:aa:bb") is False


@pytest.mark.skipif(
    not slh_dsa_available(), reason="OpenSSL FIPS 205 SLH-DSA-SHA2-128s unavailable"
)
def test_composite_slh_dsa_ed25519_roundtrip_and_tamper_rejection() -> None:
    signer = CompositeSlhDsaEd25519Signer()
    pub, priv = signer.generate()
    assert pub.startswith("ed25519+slh-dsa-sha2-128s:")
    assert priv.startswith("ed25519+slh-dsa-sha2-128s:")

    msg = b"sanctum-mesh-champion-manifest-s4-proof"
    sig = signer.sign(priv, msg)
    assert signer.verify(pub, msg, sig) is True

    # Modified message fails closed.
    assert signer.verify(pub, msg + b"!", sig) is False

    # Tampered Ed25519 half fails closed even when SLH-DSA half is intact.
    prefix, ed_sig, slh_sig = sig.split(":")
    bad_ed = ("00" if not ed_sig.startswith("00") else "ff") + ed_sig[2:]
    assert signer.verify(pub, msg, f"{prefix}:{bad_ed}:{slh_sig}") is False

    # Tampered SLH-DSA half fails closed even when Ed25519 half is intact.
    bad_slh = ("00" if not slh_sig.startswith("00") else "ff") + slh_sig[2:]
    assert signer.verify(pub, msg, f"{prefix}:{ed_sig}:{bad_slh}") is False

    # Wrong key fails closed.
    pub2, _priv2 = signer.generate()
    assert signer.verify(pub2, msg, sig) is False

    # Malformed prefix / non-composite signature fails closed.
    assert signer.verify(pub, msg, "ed25519:deadbeef") is False

    gate = DispatchingMeshSigner()
    assert gate.verify(pub, msg, sig) is True
    # A composite key cannot be downgraded to an Ed25519-only signature.
    assert gate.sign(priv, msg).startswith("ed25519+slh-dsa-sha2-128s:")
    minted_pub, _minted_priv = gate.generate()
    assert minted_pub.startswith("ed25519+slh-dsa-sha2-128s:")


@pytest.mark.skipif(
    not slh_dsa_available(), reason="OpenSSL FIPS 205 SLH-DSA-SHA2-128s unavailable"
)
def test_composite_signer_binds_both_halves_against_key_substitution() -> None:
    """H-07 regression: splicing an attacker's Ed25519 half onto a victim's SLH-DSA half fails."""
    signer = CompositeSlhDsaEd25519Signer()
    pub_victim, priv_victim = signer.generate()
    pub_attacker, priv_attacker = signer.generate()

    msg = b"champion-manifest-payload"
    sig_victim = signer.sign(priv_victim, msg)
    sig_attacker = signer.sign(priv_attacker, msg)

    prefix, _ed_pub_v, slh_pub_v = pub_victim.split(":")
    _, ed_pub_a, _slh_pub_a = pub_attacker.split(":")
    hybrid_pub = f"{prefix}:{ed_pub_a}:{slh_pub_v}"

    _, _ed_sig_v, slh_sig_v = sig_victim.split(":")
    _, ed_sig_a, _slh_sig_a = sig_attacker.split(":")
    spliced_sig = f"{prefix}:{ed_sig_a}:{slh_sig_v}"

    assert signer.verify(hybrid_pub, msg, spliced_sig) is False


@pytest.mark.skipif(
    not slh_dsa_available(), reason="OpenSSL FIPS 205 SLH-DSA-SHA2-128s unavailable"
)
def test_composite_signer_writes_zero_private_key_files_under_tmpdir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """H-07 regression: generate() and sign() never write private key material to TMPDIR."""
    isolated_tmp = tmp_path / "isolated-tmp"
    isolated_tmp.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(isolated_tmp))

    signer = CompositeSlhDsaEd25519Signer()
    pub, priv = signer.generate()
    _, ed_priv_hex, slh_priv_hex = priv.split(":")
    sig = signer.sign(priv, b"in-memory-fd-sign-check")
    assert signer.verify(pub, b"in-memory-fd-sign-check", sig) is True

    # Zero residual files in isolated TMPDIR
    assert list(isolated_tmp.rglob("*")) == []
    assert ed_priv_hex not in pub
    assert slh_priv_hex not in sig
