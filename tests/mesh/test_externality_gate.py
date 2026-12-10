"""Constitutional Externality Gate tests for sanctum_cli.mesh (Art. II §2, VI §4, VII §4, VIII §3–6)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sanctum_cli.mesh.types import (
    ArtifactKind,
    ArtifactRef,
    ChampionManifest,
    ExternalityGateError,
    NodeMacroMetrics,
    validate_externality_gate,
)
from sanctum_cli.mesh.verify import SandboxResult, adopt


def _base_manifest_dict() -> dict:
    return {
        "content_hash": "sha256:abc123",
        "kind": "lora_adapter",
        "base_model": "qwen4-35b",
        "eval_scores": {"tiered": 0.92},
        "size_bytes": 1024,
        "producer_pubkey": "mldsa:PUB",
        "signature": "sig:OK",
    }


@pytest.mark.parametrize(
    "protected_cls",
    [
        "child",
        "child_data",
        "health",
        "health_phi",
        "genomic",
        "financial",
        "financial_record",
        "family_traffic",
    ],
)
def test_manifest_from_dict_rejects_all_protected_data_classes(protected_cls: str) -> None:
    payload = {**_base_manifest_dict(), "data_classes": [protected_cls]}
    with pytest.raises(ExternalityGateError, match="protected data class"):
        ChampionManifest.from_dict(payload)


def test_strict_externality_gate_rejects_missing_or_empty_data_classes() -> None:
    with pytest.raises(ExternalityGateError, match="missing mandatory 'data_classes'"):
        ChampionManifest.from_dict(_base_manifest_dict(), require_explicit_classes=True)
    with pytest.raises(ExternalityGateError, match="non-empty list"):
        ChampionManifest.from_dict({**_base_manifest_dict(), "data_classes": []})


@pytest.mark.parametrize(
    "forbidden_domain",
    ["child_protection", "screen_time", "cilghal_health", "mundi_finance", "security_boundary"],
)
def test_externality_gate_rejects_child_protection_and_security_targets(forbidden_domain: str) -> None:
    payload = {**_base_manifest_dict(), "data_classes": ["code_artifact"], "target_domain": forbidden_domain}
    with pytest.raises(ExternalityGateError, match="Art. VI §4"):
        ChampionManifest.from_dict(payload)


def test_externality_gate_enforces_signed_joule_line_and_schema_sunset() -> None:
    with pytest.raises(ExternalityGateError, match="joule_line"):
        ChampionManifest.from_dict(
            {**_base_manifest_dict(), "data_classes": ["code_artifact"]},
            require_joule_line=True,
        )
    with pytest.raises(ExternalityGateError, match="positive estimated_joules"):
        ChampionManifest.from_dict(
            {
                **_base_manifest_dict(),
                "data_classes": ["code_artifact"],
                "joule_line": {"estimated_joules": 0, "hmac_sha256": ""},
            }
        )
    with pytest.raises(ExternalityGateError, match="sunset expired"):
        validate_externality_gate(
            {"data_classes": ["operational_metric"], "schema_sunset_at": "2026-11-01T00:00:00Z"},
            now_utc=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )

    valid = ChampionManifest.from_dict(
        {
            **_base_manifest_dict(),
            "data_classes": ["code_artifact", "operational_metric"],
            "joule_line": {"estimated_joules": 42.5, "measured_watts": 17.0, "duration_s": 2.5, "hmac_sha256": "deadbeef"},
            "schema_sunset_at": "2027-03-01T00:00:00Z",
        },
        require_explicit_classes=True,
        require_joule_line=True,
    )
    assert valid.data_classes == ("code_artifact", "operational_metric")
    assert NodeMacroMetrics.from_dict({"node_id": "manoir", "data_classes": ["operational_metric"]}).node_id == "manoir"


def test_adopt_short_circuits_at_stage_0_when_joule_line_required_but_missing() -> None:
    manifest = ChampionManifest(
        content_hash="sha256:champ",
        kind=ArtifactKind.LORA_ADAPTER,
        base_model="qwen4-35b",
        eval_scores={"tiered": 0.95},
        size_bytes=1024,
        producer_pubkey="mldsa:PUB",
        signature="sig:XYZ",
    )
    ref = ArtifactRef(content_hash="sha256:champ", seeders=["100.64.0.7"], manifest=manifest)
    hash_called = False

    class _NeverCalledVerifier:
        def verify_hash(self, _ref: ArtifactRef) -> bool:
            nonlocal hash_called
            hash_called = True
            return True

        def verify_signature(self, _ref: ArtifactRef) -> bool:
            return True

    class _DummySandbox:
        def probe(self, _ref: ArtifactRef) -> SandboxResult:
            return SandboxResult(ok=True, egress_attempted=False)

    class _DummyEval:
        def score(self, _ref: ArtifactRef) -> float:
            return 0.99

    verdict = adopt(
        ref,
        verify_manifest=_NeverCalledVerifier(),
        eval_gate=_DummyEval(),
        sandbox=_DummySandbox(),
        promote=lambda _r: None,
        baseline=0.90,
        require_joule_line=True,
    )
    assert verdict.promoted is False
    assert verdict.stage == "externality"
    assert hash_called is False
