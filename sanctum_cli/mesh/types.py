"""Core value types for the Sanctum mesh.

These are pure, dependency-free dataclasses and enums shared across the mesh
package (identity, artifact, discovery, adopt-pipeline). Every external
dependency lives behind an injected Protocol elsewhere; this module holds only
data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "ALLOWED_MESH_DATA_CLASSES",
    "ArtifactKind",
    "ArtifactRef",
    "ChampionManifest",
    "ExternalityGateError",
    "FORBIDDEN_MESH_TARGET_DOMAINS",
    "MeshAnalyticsSummary",
    "MeshIdentity",
    "NodeMacroMetrics",
    "PROTECTED_DATA_CLASSES",
    "Verdict",
    "validate_externality_gate",
]

PROTECTED_DATA_CLASSES: frozenset[str] = frozenset(
    {
        "child",
        "child_data",
        "health",
        "health_phi",
        "genomic",
        "financial",
        "financial_record",
        "family_traffic",
    }
)
ALLOWED_MESH_DATA_CLASSES: frozenset[str] = frozenset(
    {"public_doc", "code_artifact", "operational_metric"}
)
FORBIDDEN_MESH_TARGET_DOMAINS: frozenset[str] = frozenset(
    {
        "child_protection",
        "screen_time",
        "cilghal_health",
        "mundi_finance",
        "security_boundary",
    }
)


class ExternalityGateError(ValueError):
    """Raised when a mesh packet violates the Constitutional Externality Gate (Art. II §2, VI §4, VII §4, VIII §3–6)."""


def validate_externality_gate(
    data: Mapping[str, Any],
    *,
    require_explicit_classes: bool = False,
    require_joule_line: bool = False,
    now_utc: datetime | None = None,
) -> tuple[str, ...]:
    """Validate declared data classes, target domain, signed joule line, and schema sunset at parse time."""
    raw_classes = data.get("data_classes")
    if raw_classes is None:
        if require_explicit_classes:
            msg = "Art. VIII §3 Externality Gate: packet missing mandatory 'data_classes' declaration"
            raise ExternalityGateError(msg)
        classes: tuple[str, ...] = ("code_artifact",)
    else:
        if not isinstance(raw_classes, (list, tuple)) or len(raw_classes) == 0:
            msg = "Art. VIII §3 Externality Gate: 'data_classes' must be a non-empty list"
            raise ExternalityGateError(msg)
        normalized: list[str] = []
        for item in raw_classes:
            cls_name = str(item).strip().lower()
            if cls_name in PROTECTED_DATA_CLASSES:
                msg = f"Art. II §2 & VIII §5: protected data class '{cls_name}' rejected at mesh parse boundary"
                raise ExternalityGateError(msg)
            if cls_name not in ALLOWED_MESH_DATA_CLASSES:
                msg = f"Art. VIII §3 Externality Gate: unapproved data class '{cls_name}'"
                raise ExternalityGateError(msg)
            normalized.append(cls_name)
        classes = tuple(normalized)

    target_domain = str(data.get("target_domain", "model_weights")).strip().lower()
    if target_domain in FORBIDDEN_MESH_TARGET_DOMAINS:
        msg = f"Art. VI §4: federation packet targeting '{target_domain}' rejected at schema boundary"
        raise ExternalityGateError(msg)

    sunset_raw = data.get("schema_sunset_at")
    if sunset_raw is not None:
        s_str = str(sunset_raw).strip()
        if s_str.endswith("Z"):
            s_str = s_str[:-1] + "+00:00"
        try:
            sunset_dt = datetime.fromisoformat(s_str)
        except ValueError as exc:
            msg = f"Art. VIII §6: malformed schema_sunset_at '{sunset_raw}'"
            raise ExternalityGateError(msg) from exc
        if sunset_dt.tzinfo is None:
            sunset_dt = sunset_dt.replace(tzinfo=timezone.utc)
        ref_now = now_utc or datetime.now(tz=timezone.utc)
        if ref_now >= sunset_dt:
            msg = f"Art. VIII §6: packet schema extension sunset expired ({sunset_raw})"
            raise ExternalityGateError(msg)

    joule_line = data.get("joule_line")
    if require_joule_line and joule_line is None:
        msg = "Art. VII §4: mesh packet missing mandatory signed 'joule_line'"
        raise ExternalityGateError(msg)
    if joule_line is not None:
        if not isinstance(joule_line, dict):
            msg = "Art. VII §4: 'joule_line' must be a mapping"
            raise ExternalityGateError(msg)
        est = joule_line.get("estimated_joules")
        sig = str(joule_line.get("hmac_sha256") or joule_line.get("signature") or "").strip()
        if not isinstance(est, (int, float)) or float(est) <= 0 or not sig:
            msg = "Art. VII §4: 'joule_line' requires positive estimated_joules and cryptographic signature"
            raise ExternalityGateError(msg)

    return classes


class ArtifactKind(StrEnum):
    """What a shared artifact actually is.

    Layer 1 ships LoRA adapters; ``FULL_WEIGHTS`` reserves the seam so Phase 2
    can admit whole-model checkpoints without a schema break.
    """

    LORA_ADAPTER = "lora_adapter"
    FULL_WEIGHTS = "full_weights"


@dataclass(frozen=True)
class MeshIdentity:
    """A haus's public presence on the mesh.

    ``pubkey`` is the ML-DSA public key (opaque string form); ``created`` is an
    ISO-8601 timestamp string. The private key never appears here.
    """

    pubkey: str
    label: str
    created: str


@dataclass(frozen=True)
class ChampionManifest:
    """Signed, content-addressed description of a shareable champion artifact."""

    content_hash: str
    kind: ArtifactKind
    base_model: str
    eval_scores: Mapping[str, float]
    size_bytes: int
    producer_pubkey: str
    signature: str
    data_classes: tuple[str, ...] = ("code_artifact",)
    target_domain: str = "model_weights"
    joule_line: Mapping[str, Any] | None = None
    schema_sunset_at: str | None = None

    def __post_init__(self) -> None:
        validate_externality_gate(
            {
                "data_classes": list(self.data_classes),
                "target_domain": self.target_domain,
                "joule_line": dict(self.joule_line) if self.joule_line is not None else None,
                "schema_sunset_at": self.schema_sunset_at,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-native dict (enum -> str, scores copied)."""
        out: dict[str, Any] = {
            "content_hash": self.content_hash,
            "kind": self.kind.value,
            "base_model": self.base_model,
            "eval_scores": dict(self.eval_scores),
            "size_bytes": self.size_bytes,
            "producer_pubkey": self.producer_pubkey,
            "signature": self.signature,
        }
        if self.data_classes != ("code_artifact",):
            out["data_classes"] = list(self.data_classes)
        if self.target_domain != "model_weights":
            out["target_domain"] = self.target_domain
        if self.joule_line is not None:
            out["joule_line"] = dict(self.joule_line)
        if self.schema_sunset_at is not None:
            out["schema_sunset_at"] = self.schema_sunset_at
        return out

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        require_explicit_classes: bool = False,
        require_joule_line: bool = False,
    ) -> ChampionManifest:
        """Rebuild a manifest from :meth:`to_dict` output, enforcing the Constitutional Externality Gate."""
        classes = validate_externality_gate(
            data,
            require_explicit_classes=require_explicit_classes,
            require_joule_line=require_joule_line,
        )
        jl = data.get("joule_line")
        return cls(
            content_hash=data["content_hash"],
            kind=ArtifactKind(data["kind"]),
            base_model=data["base_model"],
            eval_scores=dict(data["eval_scores"]),
            size_bytes=data["size_bytes"],
            producer_pubkey=data["producer_pubkey"],
            signature=data["signature"],
            data_classes=classes,
            target_domain=str(data.get("target_domain", "model_weights")),
            joule_line=dict(jl) if isinstance(jl, dict) else None,
            schema_sunset_at=str(data["schema_sunset_at"]) if data.get("schema_sunset_at") is not None else None,
        )


@dataclass(frozen=True)
class ArtifactRef:
    """A discovery hit: a content hash, who is seeding it, and its manifest."""

    content_hash: str
    seeders: list[str]
    manifest: ChampionManifest


@dataclass(frozen=True)
class Verdict:
    """Outcome of the adopt pipeline.

    ``stage`` names the pipeline stage that decided the outcome
    (``hash`` / ``signature`` / ``eval`` / ``sandbox`` / ``promote``);
    ``promoted`` is the single source of truth for whether the local champion
    was replaced.
    """

    promoted: bool
    reason: str
    stage: str


@dataclass(frozen=True)
class NodeMacroMetrics:
    """Anonymized, privacy-preserving macro metrics emitted by a mesh node."""

    node_id: str
    country: str
    chip: str
    memory_gb: int
    os_version: str
    offline_ratio: float
    eval_baseline: float
    champions_seeded: int
    champions_adopted: int
    timestamp: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "country": self.country,
            "chip": self.chip,
            "memory_gb": self.memory_gb,
            "os_version": self.os_version,
            "offline_ratio": self.offline_ratio,
            "eval_baseline": self.eval_baseline,
            "champions_seeded": self.champions_seeded,
            "champions_adopted": self.champions_adopted,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NodeMacroMetrics:
        if "data_classes" in data or "target_domain" in data:
            validate_externality_gate(data)
        return cls(
            node_id=str(data.get("node_id", "")),
            country=str(data.get("country", "ZZ")),
            chip=str(data.get("chip", "Unknown")),
            memory_gb=int(data.get("memory_gb", 0)),
            os_version=str(data.get("os_version", "")),
            offline_ratio=float(data.get("offline_ratio", 1.0)),
            eval_baseline=float(data.get("eval_baseline", 0.0)),
            champions_seeded=int(data.get("champions_seeded", 0)),
            champions_adopted=int(data.get("champions_adopted", 0)),
            timestamp=str(data.get("timestamp", "")),
        )


@dataclass(frozen=True)
class MeshAnalyticsSummary:
    """Swarm-level aggregated analytics visible to all mesh nodes."""

    total_nodes: int
    countries: dict[str, int]
    chips: dict[str, int]
    memory_tiers_gb: dict[str, int]
    mean_offline_ratio: float
    max_eval_baseline: float
    total_champions: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_nodes": self.total_nodes,
            "countries": dict(self.countries),
            "chips": dict(self.chips),
            "memory_tiers_gb": dict(self.memory_tiers_gb),
            "mean_offline_ratio": self.mean_offline_ratio,
            "max_eval_baseline": self.max_eval_baseline,
            "total_champions": self.total_champions,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MeshAnalyticsSummary:
        return cls(
            total_nodes=int(data.get("total_nodes", 0)),
            countries=dict(data.get("countries", {})),
            chips=dict(data.get("chips", {})),
            memory_tiers_gb=dict(data.get("memory_tiers_gb", {})),
            mean_offline_ratio=float(data.get("mean_offline_ratio", 0.0)),
            max_eval_baseline=float(data.get("max_eval_baseline", 0.0)),
            total_champions=int(data.get("total_champions", 0)),
        )
