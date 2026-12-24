"""Thunderbolt 5 192 GB Apple Silicon Cluster Mode (``sanctum hive tb5``).

Pure, testable orchestration over injected seams plus live macOS TB5 discovery:
- Auto-discovers Thunderbolt 5 ``bridge0`` links (80/120 Gb/s), Apple ``rdma_ctl``
  status (``jaccl`` <10 us RDMA vs ``ring`` over TB5 IP), and remote Apple Silicon
  RAM/chip inventory.
- Plans optimal sharding for **asymmetric** Mac pairs (e.g. 64 GB M4 Pro + 128 GB
  M4 Max = 192 GB):
  - ``pipeline``: proportional layer split (e.g. 1/3 + 2/3) unlocking full ~154 GB
    usable GPU VRAM for 235B 4-bit MoE / 120B-253B models.
  - ``tensor``: 50/50 split capped by ``2 x smallest_usable_gb`` (~100 GB) at full
    combined memory bandwidth (~819 GB/s) for blazing 70B-123B interactive speed.
- Safe RAM handoff with Castellan/LaunchAgents: parks local ``haus.sanctum.mlx``
  when requested, persists exact parked state atomically to
  ``~/.sanctum/state/tb5-cluster.json``, and unconditionally wakes Yoda back up on
  ``down`` or launch failure (zero-orphan deadman guarantee).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

__all__ = [
    "DEFAULT_CLUSTER_PORT",
    "DEFAULT_DS4_CTX",
    "DEFAULT_DS4_MODEL",
    "DEFAULT_DS4_STEERING_FFN",
    "DEFAULT_DS4_STEERING_FILE",
    "DEFAULT_DS4_VISION_MODEL",
    "DEFAULT_OMLX_MODEL",
    "DEFAULT_TB5_LOCAL_IP",
    "DEFAULT_TB5_PEER_HOST",
    "DEFAULT_TB5_PEER_IP",
    "DEFAULT_TB5_RING_PORT",
    "ClusterBackend",
    "ClusterEngine",
    "ClusterMode",
    "ClusterNode",
    "ClusterPlan",
    "ModelRecommendation",
    "Tb5LinkStatus",
    "build_mlx_hostfile",
    "build_omlx_runner_script",
    "build_sanctum_mlx_peer_guard_script",
    "current_boot_id",
    "detect_active_heavy_builds",
    "detect_local_tb5",
    "detect_rdma_status",
    "heartbeat_cluster_lease",
    "list_loaded_local_park_labels",
    "load_cluster_state",
    "park_local_mlx_services",
    "pick_omlx_coordinator",
    "plan_cluster_sharding",
    "plan_sanctum_mlx_pipeline",
    "probe_tb5_tcp",
    "reap_remote_tb5_workers",
    "recommended_models_for_vram",
    "resolve_ds4_server_bin",
    "resolve_omlx_python",
    "resolve_sanctum_mlx_bin",
    "run_live_tb5_bench",
    "save_cluster_state",
    "stop_tb5_cluster",
    "tb5_cluster_lock",
    "tb5_state_path",
    "unpark_local_mlx_services",
    "validate_tb5_peer_host",
    "wait_for_heavy_builds",
]

DEFAULT_TB5_LOCAL_IP = "10.0.5.1"
DEFAULT_TB5_PEER_IP = "10.0.5.2"
DEFAULT_TB5_PEER_HOST = "mbp"
DEFAULT_CLUSTER_PORT = 31337
DEFAULT_TB5_RING_PORT = 32323
DEFAULT_OMLX_MODEL = "~/.omlx/models/GLM-5.3-Flash-oQ3e-mtp"
DEFAULT_DS4_MODEL = "~/Projects/ds4/gguf/DeepSeek-V4.1-Flash-1214-IQ2_XXS-Q2_K-imatrix.gguf"
DEFAULT_DS4_VISION_MODEL = "~/Projects/ds4/gguf/DeepSeek-V4.1-Flash-1214-Vision.gguf"
DEFAULT_DS4_STEERING_FILE = "~/Projects/ds4/gguf/steering/v41-flash-1214.f32"
DEFAULT_DS4_STEERING_FFN = 0.65
DEFAULT_DS4_CTX = 131072
_DEFAULT_USABLE_FRACTION = 0.80
_OS_RESERVE_GB = 4
_SAFE_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9._@-]+$")


def validate_tb5_peer_host(host: str) -> str:
    """Validate an SSH host/user@host target against option- and shell-injection."""
    cleaned = host.strip() if isinstance(host, str) else ""
    if (
        not cleaned
        or cleaned != host
        or cleaned.startswith("-")
        or ".." in cleaned
        or cleaned.count("@") > 1
        or not _SAFE_SSH_TARGET_RE.fullmatch(cleaned)
    ):
        msg = f"invalid TB5 SSH target: {host!r}"
        raise ValueError(msg)
    if "@" in cleaned:
        user_part, host_part = cleaned.split("@", 1)
        if not user_part or not host_part or host_part.startswith("-"):
            msg = f"invalid TB5 SSH target: {host!r}"
            raise ValueError(msg)
    return cleaned
# Default interactive / Auto-Dock park set: ONLY local LLM model servers replaced by
# TB5 Sovereign :31337 (proxyd automatically fails council-mlx AND council-code/forge
# over to council-sovereign). Voice (:8008 TTS), Reflex (:1989 Laya), and CI runners
# stay 100% live unless `--park-all` is requested for unattended batch distillation.
_LOCAL_MLX_LABELS: tuple[str, ...] = (
    "haus.sanctum.mlx",
    "haus.sanctum.quigon-seat",
    "haus.sanctum.omlx-quigon",
    "haus.sanctum.mlx-coder",
)
_BATCH_ISOLATION_LABELS: tuple[str, ...] = (
    "haus.sanctum.tts",
    "haus.sanctum.laya",
)
# Self-hosted GitHub Actions runners (only parked when `include_batch_isolation=True`).
_LOCAL_RUNNER_GLOB = "actions.runner.*.plist"
_HEAVY_BUILD_PATTERNS: tuple[str, ...] = (
    "air-lld",
    "Metal.xctoolchain",
    "cargo test --release -p sanctum-mlx",
    "cargo build --release -p sanctum-mlx",
)


class ClusterMode(StrEnum):
    """Sharding strategy across connected Apple Silicon Macs."""

    PIPELINE = "pipeline"
    TENSOR = "tensor"


class ClusterBackend(StrEnum):
    """MLX distributed collective transport over Thunderbolt 5."""

    JACCL = "jaccl"
    RING = "ring"


class ClusterEngine(StrEnum):
    """Inference server runtime driven by ``sanctum hive tb5``."""

    DS4 = "ds4"
    MLX_LM = "mlx-lm"
    OMLX = "omlx"
    SANCTUM_MLX = "sanctum-mlx"


@dataclass(frozen=True)
class ClusterNode:
    """One Apple Silicon Mac participating in a Thunderbolt 5 cluster."""

    name: str
    ssh_target: str
    tb5_ip: str
    chip: str
    memory_gb: int
    rdma_enabled: bool = False
    is_local: bool = False

    @property
    def usable_vram_gb(self) -> int:
        return max(8, int(self.memory_gb * _DEFAULT_USABLE_FRACTION) - _OS_RESERVE_GB)

    @property
    def est_bandwidth_gbps(self) -> int:
        chip_l = self.chip.lower()
        if "ultra" in chip_l:
            return 819
        if "m4 max" in chip_l or "m5 max" in chip_l:
            return 546
        if "max" in chip_l:
            return 400
        if "m4 pro" in chip_l or "m5 pro" in chip_l:
            return 273
        if "pro" in chip_l:
            return 200
        return 120

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ssh_target": self.ssh_target,
            "tb5_ip": self.tb5_ip,
            "chip": self.chip,
            "memory_gb": self.memory_gb,
            "usable_vram_gb": self.usable_vram_gb,
            "est_bandwidth_gbps": self.est_bandwidth_gbps,
            "rdma_enabled": self.rdma_enabled,
            "is_local": self.is_local,
        }


@dataclass(frozen=True)
class Tb5LinkStatus:
    """Measured physical and L3 status of the Thunderbolt 5 bridge."""

    bridge_up: bool
    local_ip: str
    peer_ip: str
    link_speed_gbps: int
    peer_mac_visible: bool
    rdma_local: bool
    rdma_peer: bool
    recommended_backend: ClusterBackend

    def to_dict(self) -> dict[str, Any]:
        return {
            "bridge_up": self.bridge_up,
            "local_ip": self.local_ip,
            "peer_ip": self.peer_ip,
            "link_speed_gbps": self.link_speed_gbps,
            "peer_mac_visible": self.peer_mac_visible,
            "rdma_local": self.rdma_local,
            "rdma_peer": self.rdma_peer,
            "recommended_backend": self.recommended_backend.value,
        }


@dataclass(frozen=True)
class ModelRecommendation:
    """Verified Apple Silicon giant model fit for a given pooled VRAM budget."""

    hf_id: str
    params: str
    est_vram_gb: int
    recommended_mode: ClusterMode
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "hf_id": self.hf_id,
            "params": self.params,
            "est_vram_gb": self.est_vram_gb,
            "recommended_mode": self.recommended_mode.value,
            "notes": self.notes,
        }


_MODEL_CATALOG: tuple[ModelRecommendation, ...] = (
    ModelRecommendation(
        hf_id="Jundot/GLM-5.3-Flash-oQ3e-mtp",
        params="320B MoE (18B active, 3.69 bpw + MTP)",
        est_vram_gb=135,
        recommended_mode=ClusterMode.PIPELINE,
        notes="Flagship 320B MoE — unequal TB5 pipeline + Lightning MTP via `--engine sanctum-mlx`",
    ),
    ModelRecommendation(
        hf_id="Jundot/GLM-5.3-Flash-oQ2.5e-mtp",
        params="320B MoE (18B active, 2.5-bit + MTP)",
        est_vram_gb=119,
        recommended_mode=ClusterMode.PIPELINE,
        notes="Lighter 320B MoE (-20 GiB SSD/RAM, ~22 tok/s; trades -8.5% Carmack direct vs oQ3e)",
    ),
    ModelRecommendation(
        hf_id="mlx-community/Qwen3-235B-A22B-4bit",
        params="235B MoE (22B active)",
        est_vram_gb=132,
        recommended_mode=ClusterMode.PIPELINE,
        notes="Flagship 235B MoE — fits full 192 GB pool via asymmetric 1/3+2/3 pipeline at 20-35 tok/s",
    ),
    ModelRecommendation(
        hf_id="mlx-community/Mistral-Large-Instruct-2411-4bit",
        params="123B Dense",
        est_vram_gb=70,
        recommended_mode=ClusterMode.TENSOR,
        notes="123B dense powerhouse — fits 50/50 tensor-parallel at full ~819 GB/s combined bandwidth",
    ),
    ModelRecommendation(
        hf_id="mlx-community/Qwen3-Next-80B-A3B-Instruct-4bit",
        params="80B MoE (3B active)",
        est_vram_gb=46,
        recommended_mode=ClusterMode.TENSOR,
        notes="Ultra-fast reasoning & coding MoE with generous KV headroom for 128k context",
    ),
    ModelRecommendation(
        hf_id="mlx-community/DeepSeek-R1-0528-3bit",
        params="671B MoE (37B active, 3-bit)",
        est_vram_gb=148,
        recommended_mode=ClusterMode.PIPELINE,
        notes="Frontier 671B reasoner (3-bit quant) — tight fit on dedicated 192 GB pipeline pool",
    ),
    ModelRecommendation(
        hf_id="mlx-community/Llama-3.3-70B-Instruct-4bit",
        params="70B Dense",
        est_vram_gb=40,
        recommended_mode=ClusterMode.TENSOR,
        notes="Fast 70B dense baseline — fits with Yoda still warm on hub or full tensor speed",
    ),
)


@dataclass(frozen=True)
class ClusterPlan:
    """Computed memory, bandwidth, backend, and layer-sharding plan for a TB5 cluster."""

    nodes: tuple[ClusterNode, ...]
    mode: ClusterMode
    backend: ClusterBackend
    total_ram_gb: int
    usable_vram_gb: int
    combined_bandwidth_gbps: int
    layer_split_ratios: tuple[float, ...]
    asymmetric: bool
    recommendations: tuple[ModelRecommendation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "mode": self.mode.value,
            "backend": self.backend.value,
            "total_ram_gb": self.total_ram_gb,
            "usable_vram_gb": self.usable_vram_gb,
            "combined_bandwidth_gbps": self.combined_bandwidth_gbps,
            "layer_split_ratios": [round(r, 4) for r in self.layer_split_ratios],
            "asymmetric": self.asymmetric,
            "recommendations": [m.to_dict() for m in self.recommendations],
        }


def recommended_models_for_vram(
    usable_vram_gb: int,
    *,
    mode: ClusterMode | None = None,
) -> tuple[ModelRecommendation, ...]:
    """Return models from the verified catalog that fit safely inside ``usable_vram_gb``."""
    out: list[ModelRecommendation] = []
    for item in _MODEL_CATALOG:
        if item.est_vram_gb > usable_vram_gb:
            continue
        if mode is not None and item.recommended_mode != mode and mode == ClusterMode.TENSOR:
            # Pipeline models still fit if est_vram_gb <= tensor cap
            pass
        out.append(item)
    return tuple(sorted(out, key=lambda m: -m.est_vram_gb))


def plan_cluster_sharding(
    nodes: Sequence[ClusterNode],
    *,
    mode: ClusterMode | None = None,
    backend: ClusterBackend | None = None,
) -> ClusterPlan:
    """Compute exact VRAM capacity, asymmetry ratio, and transport backend for ``nodes``."""
    if len(nodes) < 2:
        msg = "TB5 cluster requires at least 2 Apple Silicon nodes"
        raise ValueError(msg)

    node_tuple = tuple(nodes)
    rams = [n.memory_gb for n in node_tuple]
    asymmetric = min(rams) != max(rams)
    chosen_mode = mode or (ClusterMode.PIPELINE if asymmetric else ClusterMode.TENSOR)

    all_rdma = all(n.rdma_enabled for n in node_tuple)
    chosen_backend = backend or (ClusterBackend.JACCL if all_rdma else ClusterBackend.RING)

    total_ram = sum(rams)
    usables = [n.usable_vram_gb for n in node_tuple]
    if chosen_mode == ClusterMode.TENSOR:
        # Symmetric tensor sharding is bounded by N * smallest node's usable VRAM
        usable_vram = min(usables) * len(node_tuple)
        ratios = tuple(1.0 / len(node_tuple) for _ in node_tuple)
    else:
        # Pipeline sharding allocates transformer layers proportionally to each Mac's VRAM
        usable_vram = sum(usables)
        ratios = tuple(u / usable_vram for u in usables)

    combined_bw = sum(n.est_bandwidth_gbps for n in node_tuple)
    recs = recommended_models_for_vram(usable_vram, mode=chosen_mode)

    return ClusterPlan(
        nodes=node_tuple,
        mode=chosen_mode,
        backend=chosen_backend,
        total_ram_gb=total_ram,
        usable_vram_gb=usable_vram,
        combined_bandwidth_gbps=combined_bw,
        layer_split_ratios=ratios,
        asymmetric=asymmetric,
        recommendations=recs,
    )


def build_mlx_hostfile(nodes: Sequence[ClusterNode]) -> list[dict[str, Any]]:
    """Build the canonical ``mlx.launch --hostfile`` JSON list (Rank 0 local first)."""
    ordered = sorted(nodes, key=lambda n: (0 if n.is_local else 1, n.name))
    return [
        {
            "ssh": "127.0.0.1" if n.is_local else validate_tb5_peer_host(n.ssh_target),
            "ips": [n.tb5_ip],
        }
        for n in ordered
    ]


def pick_omlx_coordinator(nodes: Sequence[ClusterNode]) -> tuple[ClusterNode, list[ClusterNode]]:
    """Select the highest-RAM node as Rank 0 coordinator (holds MTP head & larger stage).

    Returns ``(coordinator, ordered_nodes)`` where ``ordered_nodes[0]`` is the coordinator
    and the remaining nodes follow in descending RAM order.
    """
    if len(nodes) < 2:
        msg = "TB5 pipeline cluster requires at least 2 Apple Silicon nodes"
        raise ValueError(msg)
    ordered = sorted(nodes, key=lambda n: (-n.memory_gb, 0 if n.is_local else 1, n.name))
    return ordered[0], ordered


def resolve_sanctum_mlx_bin(peer_host: str | None = None) -> str:
    """Return the canonical ``sanctum-mlx`` binary path locally or on ``peer_host``."""
    if peer_host:
        validate_tb5_peer_host(peer_host)
        return "$HOME/.sanctum/bin/sanctum-mlx"
    return str(Path.home() / ".sanctum" / "bin" / "sanctum-mlx")


def resolve_ds4_server_bin(peer_host: str | None = None) -> str:
    """Return the canonical DwarfStar ``ds4-server`` binary path locally or on ``peer_host``."""
    if peer_host:
        validate_tb5_peer_host(peer_host)
        return "$HOME/Projects/ds4/ds4-server"
    return str(Path.home() / "Projects" / "ds4" / "ds4-server")


def _read_model_num_layers(model_path: str, default: int = 45) -> int:
    """Read ``num_hidden_layers`` from a local checkpoint ``config.json`` when available."""
    try:
        cfg_file = Path(model_path).expanduser() / "config.json"
        if cfg_file.is_file():
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            tc = raw.get("text_config") if isinstance(raw.get("text_config"), dict) else raw
            val = tc.get("num_hidden_layers") or raw.get("num_hidden_layers")
            if isinstance(val, int) and val >= 2:
                return val
    except (OSError, ValueError, TypeError):
        pass
    return default


def plan_sanctum_mlx_pipeline(
    nodes: Sequence[ClusterNode],
    *,
    model_path: str = DEFAULT_OMLX_MODEL,
    total_layers: int | None = None,
    ring_base_port: int = DEFAULT_TB5_RING_PORT,
) -> dict[str, Any]:
    """Compute unequal 2-stage ``sanctum-mlx`` TB5 pipeline assignments and ``MLX_HOSTFILE``.

    Matches the verified zero-swap 128 GB MBP + 64 GB Mini split:
    - Rank 0 Coordinator (``mbp``, 128 GB): layers ``14..45`` + ``norm`` + ``lm_head`` + ``mtp.0``
    - Rank 1 Worker (``hub-mini``, 64 GB): ``embed_tokens`` + layers ``0..14``
    """
    coordinator, ordered = pick_omlx_coordinator(nodes)
    worker = ordered[1]
    n_layers = total_layers if (total_layers is not None and total_layers >= 2) else _read_model_num_layers(model_path)

    if n_layers == 45 and coordinator.memory_gb >= 96 and worker.memory_gb <= 72:
        split_layer = 14
    else:
        coord_cap = max(16, int(coordinator.memory_gb * (0.93 if coordinator.memory_gb >= 96 else 0.80)))
        work_cap = max(16, int(worker.memory_gb * (0.93 if worker.memory_gb >= 96 else 0.80)))
        split_layer = max(1, min(n_layers - 1, round(n_layers * work_cap / (coord_cap + work_cap))))

    coord_range = f"{split_layer}..{n_layers}"
    worker_range = f"0..{split_layer}"
    # Bind MLX ring listeners strictly to 127.0.0.1 loopback on both Macs and carry
    # both ring directions + the HTTP API over the authenticated SSH tunnel anchored
    # to the 80 Gb/s Thunderbolt 5 peer IP (`10.0.5.x`). This avoids exposing raw
    # unauthenticated ring ports on the bridge interface and never triggers macOS
    # Application Firewall (`socketfilterfw`) prompts on rebuilt binaries.
    ring_hostfile = [
        [f"127.0.0.1:{ring_base_port}"],
        [f"127.0.0.1:{ring_base_port + 1}"],
    ]
    return {
        "coordinator": coordinator,
        "worker": worker,
        "ordered_nodes": [coordinator, worker],
        "total_layers": n_layers,
        "split_layer": split_layer,
        "coord_layer_range": coord_range,
        "worker_layer_range": worker_range,
        "ring_base_port": ring_base_port,
        "ring_hostfile": ring_hostfile,
        "assignments": [
            {"node_id": coordinator.name, "rank": 0, "layers": f"[{split_layer}..{n_layers})"},
            {"node_id": worker.name, "rank": 1, "layers": f"[0..{split_layer})"},
        ],
    }


def resolve_omlx_python(peer_host: str | None = None) -> str:
    """Resolve the Homebrew oMLX virtualenv Python executable locally or on ``peer_host``."""
    clean_peer = validate_tb5_peer_host(peer_host) if peer_host else None
    probe = (
        'for p in /opt/homebrew/Cellar/omlx/*/libexec/bin/python3.*; do '
        '[ -x "$p" ] && echo "$p"; done | sort -V | tail -n 1'
    )
    try:
        if clean_peer:
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", clean_peer, probe],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            found = res.stdout.strip()
            if found:
                return found
        else:
            candidates = sorted(Path("/opt/homebrew/Cellar/omlx").glob("*/libexec/bin/python3.*"))
            exes = [p for p in candidates if p.is_file() and os.access(p, os.X_OK) and not p.name.endswith("-config")]
            if exes:
                return str(exes[-1])
    except (OSError, subprocess.SubprocessError):
        pass
    return "/opt/homebrew/Cellar/omlx/0.8.4/libexec/bin/python3.11"


def build_omlx_runner_script(
    *,
    model_path: str,
    coordinator: ClusterNode,
    ordered_nodes: Sequence[ClusterNode],
    omlx_python_map: dict[str, str],
    backend: ClusterBackend = ClusterBackend.RING,
    mtp: bool = True,
    mtp_depth: int = 3,
    context_tokens: int = 8192,
    reserve_gb: int = 8,
    memory_guard_tier: str = "aggressive",
    local_node_ssh_from_coord: str | None = None,
) -> str:
    """Generate a self-contained oMLX DistributedJobSupervisor runner script for Rank 0."""
    node_specs: list[dict[str, Any]] = []
    host_specs: list[dict[str, Any]] = []
    for rank, node in enumerate(ordered_nodes):
        # Verified 23.9 tok/s zero-swap split on 128 GB + 64 GB: 119 GB (0.93) / 51 GB (0.80) -> peer [14..45) (102 GiB) + hub [0..14) (40.5 GiB).
        # Shifting even 1 layer onto 128 GB peer ([13..45) = 112 GiB) trips Metal paging and collapses decode from 23.9 to 1.1 tok/s.
        cap_gb = max(16, int(node.memory_gb * (0.93 if node.memory_gb >= 96 else 0.80)))
        node_specs.append(
            {
                "node_id": node.name,
                "rank": rank,
                "capacity_gb": cap_gb,
                "reserve_gb": reserve_gb,
            }
        )
        if node.name == coordinator.name:
            ssh_target = "127.0.0.1"
        elif node.is_local:
            ssh_target = validate_tb5_peer_host(local_node_ssh_from_coord or node.name)
        else:
            ssh_target = validate_tb5_peer_host(node.ssh_target)
        host_specs.append(
            {
                "node_id": node.name,
                "ssh": ssh_target,
                "ips": [node.tb5_ip],
                "rdma": [],
                "python_executable": omlx_python_map.get(node.name, omlx_python_map.get("default", "")),
            }
        )

    cfg = {
        "model_path": model_path,
        "backend": backend.value,
        "mtp": mtp,
        "mtp_depth": mtp_depth if mtp else 0,
        "context_tokens": context_tokens,
        "memory_guard_tier": memory_guard_tier,
        "nodes": node_specs,
        "hosts": host_specs,
        "coord_py": omlx_python_map.get(coordinator.name, ""),
    }
    cfg_json = json.dumps(cfg, indent=2)
    return f"""#!/usr/bin/env python3
from __future__ import annotations
import json, os, signal, sys, time
from pathlib import Path
from omlx.cluster.deployment import ClusterDeployment
from omlx.cluster.launch import DistributedJobSupervisor
from omlx.cluster.performance import execution_profile
from omlx.cluster.planner import NodeBudget, inspect_safetensors_layout, plan_unequal_pipeline

CFG = json.loads({cfg_json!r})
GiB = 1024**3
model_dir = str(Path(CFG["model_path"]).expanduser())
layout = inspect_safetensors_layout(model_dir)
budgets = tuple(
    NodeBudget(
        node_id=n["node_id"],
        rank=n["rank"],
        capacity_bytes=n["capacity_gb"] * GiB,
        reserve_bytes=n["reserve_gb"] * GiB,
        role="headless",
        memory_guard_tier=CFG["memory_guard_tier"],
    )
    for n in CFG["nodes"]
)
shard_plan = plan_unequal_pipeline(
    layout,
    budgets,
    workload_profile="interactive",
    context_tokens=CFG["context_tokens"],
)
plan = shard_plan.to_dict()
exec_dict = execution_profile("interactive", auto_tune=False, sampling_rank_only=True).to_dict()
# Hard-cap prompt cache RAM + disable 20 GiB SSD cache to prevent unbounded 13+ GiB KV hoarding
# across long 500-prompt batch distillation runs (observed 9.0 GiB peer + 4.0 GiB hub -> Metal timeout).
exec_dict["prompt_cache_size"] = 1
exec_dict["prompt_cache_bytes"] = 256 * 1024 * 1024
exec_dict["prompt_cache_ssd"] = False
exec_dict["prefill_step_size"] = 512
exec_dict["decode_concurrency"] = 1
exec_dict["prompt_concurrency"] = 1
exec_dict["pipeline_microbatch_size"] = 1
if CFG["mtp"]:
    exec_dict["mtp"] = True
    exec_dict["mtp_depth"] = int(CFG["mtp_depth"])

deployment = ClusterDeployment.from_dict({{
    "schema_version": 2,
    "deployment_id": f"sanctum-tb5-{{plan['plan_hash'][:12]}}",
    "model": model_dir,
    "backend": CFG["backend"],
    "hosts": CFG["hosts"],
    "assignments": plan["assignments"],
    "plan_hash": plan["plan_hash"],
    "trust_remote_code": False,
    "execution": exec_dict,
    "performance_profiles": [],
    "tensor_parallel_size": 1,
    "target_context_tokens": CFG["context_tokens"],
    "path_map": {{}},
}})

sup = DistributedJobSupervisor(
    deployment,
    python_executable=CFG["coord_py"] or sys.executable,
    preflight=True,
    load_timeout=900.0,
    stop_timeout=20.0,
)
stopping = False
def _handle_sig(_signum, _frame):
    global stopping
    stopping = True
signal.signal(signal.SIGTERM, _handle_sig)
signal.signal(signal.SIGINT, _handle_sig)
if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, _handle_sig)

t0 = time.perf_counter()
try:
    ready = sup.start()
    boot_s = round(time.perf_counter() - t0, 1)
    payload = {{
        "ok": True,
        "port": sup.port,
        "endpoint": sup.endpoint,
        "deployment_id": deployment.deployment_id,
        "model": model_dir,
        "boot_sec": boot_s,
        "lightning_mtp": (ready or {{}}).get("optimizations", {{}}).get("lightning_mtp", {{}}),
        "assignments": [
            {{"node_id": a["node_id"], "rank": a["rank"], "layers": f"[{{a['start_layer']}}..{{a['end_layer']}})"}}
            for a in plan["assignments"]
        ],
    }}
    print("OMLX_TB5_READY:" + json.dumps(payload), flush=True)
    while not stopping:
        if sup.process is not None and sup.process.poll() is not None:
            print("OMLX_TB5_EXITED:" + str(sup.process.returncode), flush=True)
            break
        time.sleep(0.5)
except BaseException as exc:
    print(f"OMLX_TB5_ERROR:{{type(exc).__name__}}:{{exc}}", flush=True)
    try:
        snap = sup.snapshot().to_dict()
        for line in (snap.get("stderr_tail") or [])[-40:]:
            print("  [STDERR] " + line, flush=True)
    except Exception:
        pass
    raise
finally:
    try:
        sup.stop()
    except Exception:
        pass
"""


# ─── Live macOS TB5 & RDMA Probes ────────────────────────────────────────────


def detect_rdma_status() -> bool:
    """Return True when Apple macOS ``rdma_ctl status`` reports RDMA enabled."""
    rdma_bin = Path("/usr/bin/rdma_ctl")
    if not rdma_bin.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(rdma_bin), "status"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        return "enabled" in (proc.stdout + proc.stderr).lower()
    except (OSError, subprocess.SubprocessError):
        return False


def detect_local_tb5(
    *,
    peer_host: str = DEFAULT_TB5_PEER_HOST,
    default_local_ip: str = DEFAULT_TB5_LOCAL_IP,
    default_peer_ip: str = DEFAULT_TB5_PEER_IP,
) -> tuple[Tb5LinkStatus, list[ClusterNode]]:
    """Probe local ``bridge0`` TB5 IP, link speed (Gb/s), RDMA, and remote peer specs."""
    peer_host = validate_tb5_peer_host(peer_host)
    local_ip = default_local_ip
    bridge_up = False
    peer_mac_visible = False
    try:
        ifc = subprocess.run(["ifconfig", "bridge0"], capture_output=True, text=True, timeout=4, check=False)
        out = ifc.stdout
        bridge_up = "status: active" in out
        m = re.search(r"inet\s+(10\.0\.5\.\d+|169\.254\.\d+\.\d+)", out)
        if m:
            local_ip = m.group(1)
        peer_mac_visible = "Address cache:" in out and bool(
            re.search(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}\s+Vlan", out)
        )
    except (OSError, subprocess.SubprocessError):
        pass

    link_speed = 0
    try:
        sp = subprocess.run(
            ["system_profiler", "SPThunderboltDataType"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        speeds = [int(s) for s in re.findall(r"Speed:\s*(\d+)\s*Gb/s", sp.stdout)]
        if speeds:
            link_speed = max(speeds)
    except (OSError, subprocess.SubprocessError):
        pass

    local_rdma = detect_rdma_status()
    local_chip = _sysctl_str("machdep.cpu.brand_string", "Apple Silicon")
    local_ram = _sysctl_ram_gb()
    local_name = _read_node_id("hub")

    peer_ip = default_peer_ip
    peer_chip = "Apple Silicon"
    peer_ram = 0
    peer_rdma = False
    try:
        probe_cmd = (
            'printf "%s\\n%s\\n%s\\n%s\\n" '
            '"$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo Unknown)" '
            '"$(sysctl -n hw.memsize 2>/dev/null || echo 0)" '
            '"$(/usr/bin/rdma_ctl status 2>/dev/null || echo disabled)" '
            '"$(ifconfig bridge0 2>/dev/null | awk \'/inet /{print $2; exit}\')"'
        )
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", peer_host, probe_cmd],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if res.returncode == 0:
            lines = [ln.strip() for ln in res.stdout.splitlines()]
            if len(lines) >= 2:
                peer_chip = lines[0] or peer_chip
                peer_ram = max(0, int(lines[1] or "0") // (1024**3))
            if len(lines) >= 3:
                peer_rdma = "enabled" in lines[2].lower()
            if len(lines) >= 4 and lines[3]:
                peer_ip = lines[3]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    nodes: list[ClusterNode] = [
        ClusterNode(
            name=local_name,
            ssh_target="127.0.0.1",
            tb5_ip=local_ip,
            chip=local_chip,
            memory_gb=local_ram,
            rdma_enabled=local_rdma,
            is_local=True,
        )
    ]
    if peer_ram > 0:
        nodes.append(
            ClusterNode(
                name=peer_host,
                ssh_target=peer_host,
                tb5_ip=peer_ip,
                chip=peer_chip,
                memory_gb=peer_ram,
                rdma_enabled=peer_rdma,
                is_local=False,
            )
        )

    rec_backend = ClusterBackend.JACCL if (local_rdma and peer_rdma) else ClusterBackend.RING
    link = Tb5LinkStatus(
        bridge_up=bridge_up,
        local_ip=local_ip,
        peer_ip=peer_ip,
        link_speed_gbps=link_speed,
        peer_mac_visible=peer_mac_visible,
        rdma_local=local_rdma,
        rdma_peer=peer_rdma,
        recommended_backend=rec_backend,
    )
    return link, nodes


def _sysctl_str(key: str, default: str) -> str:
    try:
        p = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True, timeout=3, check=False)
        return p.stdout.strip() or default
    except (OSError, subprocess.SubprocessError):
        return default


def _sysctl_ram_gb() -> int:
    try:
        p = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3, check=False)
        return max(8, int(p.stdout.strip() or "0") // (1024**3))
    except (OSError, subprocess.SubprocessError, ValueError):
        return 16


def _read_node_id(default: str) -> str:
    root = Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))
    nid = root / ".node_id"
    if nid.is_file():
        val = nid.read_text(encoding="utf-8").strip()
        if val:
            return val
    return default


def _peer_mlx_python_expr() -> str:
    return "$HOME/.local/share/uv/tools/mlx-lm/bin/python3"


def _firewall_fix_cmd(py_expr: str = "$HOME/.local/share/uv/tools/mlx-lm/bin/python3") -> str:
    return (
        f'PY="$(readlink -f {py_expr})" && '
        'sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add "$PY" --unblockapp "$PY"'
    )


def probe_tb5_tcp(
    peer_host: str,
    peer_ip: str,
    *,
    local_ip: str = DEFAULT_TB5_LOCAL_IP,
    port: int = 19557,
) -> dict[str, Any]:
    """Verify bidirectional TCP over Thunderbolt 5 using the actual ``mlx-lm`` runtime binary.

    Tests both ``local -> peer`` and ``peer -> local`` using each Mac's ``mlx-lm`` Python binary
    so asymmetric macOS Application Firewall blocks are detected with exact per-host fixes.
    """
    peer_host = validate_tb5_peer_host(peer_host)
    peer_py = _peer_mlx_python_expr()
    remote_bind = (
        f"import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); "
        f"s.bind(({peer_ip!r},{port})); s.listen(1); s.settimeout(5); "
        f"c,a=s.accept(); c.sendall(b'TB5_OK'); c.close(); s.close()"
    )
    remote_cmd = f'PY="{peer_py}"; [ -x "$PY" ] || PY="$(which python3)"; "$PY" -c {json.dumps(remote_bind)}'
    srv = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", peer_host, remote_cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    l2p_ok = False
    l2p_rtt_ms: float | None = None
    l2p_err: str | None = None
    try:
        time.sleep(1.0)
        t0 = time.perf_counter()
        with socket.create_connection((peer_ip, port), timeout=3.5) as sock:
            reply = sock.recv(16)
        l2p_rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        l2p_ok = reply == b"TB5_OK"
    except OSError as exc:
        l2p_err = str(exc)
    finally:
        try:
            srv.wait(timeout=3)
        except subprocess.TimeoutExpired:
            srv.kill()

    # Reverse direction: peer -> local using local mlx-lm Python binary (exact ring listener binary)
    p2l_ok = False
    p2l_err: str | None = None
    rev_port = port + 1
    _, local_py = _resolve_mlx_launch_bins()
    local_exec = local_py if Path(local_py).is_file() else "python3"
    local_bind = (
        f"import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); "
        f"s.bind(({local_ip!r},{rev_port})); s.listen(1); s.settimeout(6); "
        f"c,a=s.accept(); data=c.recv(16); c.sendall(b'TB5_REV_OK' if data==b'TB5_REV' else b'ERR'); "
        f"c.close(); s.close()"
    )
    local_srv = subprocess.Popen(
        [local_exec, "-c", local_bind],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(0.5)
        client_code = (
            f"import socket; s=socket.create_connection(({local_ip!r},{rev_port}),timeout=3.5); "
            f"s.sendall(b'TB5_REV'); print(s.recv(16).decode()); s.close()"
        )
        cli = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "--",
                peer_host,
                f"python3 -c {shlex.quote(client_code)}",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if cli.returncode == 0 and "TB5_REV_OK" in cli.stdout:
            p2l_ok = True
        else:
            p2l_err = (cli.stderr or cli.stdout or f"exit {cli.returncode}").strip()[-180:]
    except (OSError, subprocess.SubprocessError) as exc:
        p2l_err = str(exc)
    finally:
        try:
            local_srv.wait(timeout=3)
        except subprocess.TimeoutExpired:
            local_srv.kill()

    firewall_blocked_on_peer = not l2p_ok
    firewall_blocked_on_local = not p2l_ok
    fixes: list[str] = []
    if firewall_blocked_on_local:
        fixes.append(f"Run locally: {_firewall_fix_cmd()}")
    if firewall_blocked_on_peer:
        fixes.append(f"Run on {peer_host}: {_firewall_fix_cmd()}")

    result: dict[str, Any] = {
        "ok": l2p_ok and p2l_ok,
        "local_to_peer_ok": l2p_ok,
        "peer_to_local_ok": p2l_ok,
        "peer_ip": peer_ip,
        "local_ip": local_ip,
        "rtt_ms": l2p_rtt_ms,
        "firewall_blocked_on_local": firewall_blocked_on_local,
        "firewall_blocked_on_peer": firewall_blocked_on_peer,
    }
    if l2p_err:
        result["local_to_peer_error"] = l2p_err
    if p2l_err:
        result["peer_to_local_error"] = p2l_err
    if fixes:
        result["firewall_fix"] = " ; ".join(fixes)
    return result


# ─── State Persistence & Safe Yoda RAM Handoff ───────────────────────────────


def tb5_state_path() -> Path:
    root = Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))
    return root / "state" / "tb5-cluster.json"


def tb5_cluster_lock_path() -> Path:
    root = Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))
    return root / "state" / "tb5-cluster.lock"


@contextlib.contextmanager
def tb5_cluster_lock() -> Iterator[None]:
    """Serialize TB5 cluster state transitions across CLI, Auto-Dock, and heartbeats."""
    lock_path = tb5_cluster_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        msg = f"refusing symlinked TB5 lock file: {lock_path}"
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


def _atomic_write_0600(path: Path, text: str, mode: int = 0o600) -> None:
    """Write ``text`` atomically with explicit ``mode`` and O_NOFOLLOW (never exposes 0644 window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        msg = f"refusing symlinked state target: {path}"
        raise RuntimeError(msg)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, mode)
    try:
        os.fchmod(fd, mode)
        data = text.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    tmp.replace(path)


_BOOTTIME_SEC_RE = re.compile(r"sec\s*=\s*(\d+)")


def current_boot_id() -> int:
    """Return macOS ``kern.boottime`` epoch seconds to detect stale pre-reboot PIDs."""
    try:
        res = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        m = _BOOTTIME_SEC_RE.search(res.stdout)
        if m:
            return int(m.group(1))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0


def load_cluster_state() -> dict[str, Any]:
    path = tb5_state_path()
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_cluster_state(data: dict[str, Any]) -> Path:
    path = tb5_state_path()
    payload = dict(data)
    if payload.get("active") and "boot_id" not in payload:
        bid = current_boot_id()
        if bid > 0:
            payload["boot_id"] = bid
    # 0640: owner rw, sanctum group read-only (lets sanctum-proxy uid 502 read
    # parked seats), never group/world-writable (mode & 0o022 == 0) and never
    # world-readable. Contains no secrets (active/phase/pid/endpoint/labels).
    _atomic_write_0600(path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o640)
    return path


def heartbeat_cluster_lease() -> bool:
    """Refresh tb5-cluster.json heartbeat/mtime ONLY while running and cluster PID is alive.

    Refuses to extend ``phase == 'booting'`` or pre-reboot leases and acquires ``tb5_cluster_lock``
    so a concurrent ``tb5 down`` can never be overwritten back to ``active: True``.
    """
    with tb5_cluster_lock():
        state = load_cluster_state()
        if not state.get("active") or state.get("phase") == "booting":
            return False
        lease_bid = int(state.get("boot_id") or 0)
        cur_bid = current_boot_id()
        if lease_bid > 0 and cur_bid > 0 and lease_bid != cur_bid:
            return False
        pid = int(state.get("pid") or 0)
        if pid <= 1:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        worker_pid = int(state.get("worker_pid") or 0)
        if worker_pid > 1:
            try:
                os.kill(worker_pid, 0)
            except OSError:
                return False
        tunnel_pid = int(state.get("tunnel_pid") or 0)
        if tunnel_pid > 1:
            try:
                os.kill(tunnel_pid, 0)
            except OSError:
                return False
        state["heartbeat_at"] = datetime.now(UTC).isoformat()
        save_cluster_state(state)
        return True


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def detect_active_heavy_builds(
    *,
    ps_output: str | None = None,
) -> list[str]:
    """Detect active heavy Metal/Rust CI builds (e.g. gh-runner `air-lld` / `sanctum-mlx`).

    A concurrent Metal metallib link can claim 5-6 GiB RAM and 100% CPU on a 64 GB hub,
    pushing a 192 GB TB5 cluster into swap thrashing.
    """
    raw = ps_output
    if raw is None:
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,rss=,command="],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            raw = proc.stdout
        except (OSError, subprocess.SubprocessError):
            return []
    hits: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(pat in stripped for pat in _HEAVY_BUILD_PATTERNS):
            hits.append(stripped[:160])
    return hits


def wait_for_heavy_builds(
    *,
    timeout_sec: int = 120,
    poll_sec: float = 3.0,
    detect_fn: Any = None,
    sleep_fn: Any = None,
) -> tuple[bool, list[str]]:
    """Wait up to ``timeout_sec`` for active heavy CI Metal builds to clear.

    Returns ``(cleared, remaining_hits)``.
    """
    _detect = detect_fn or detect_active_heavy_builds
    _sleep = sleep_fn or time.sleep
    hits = _detect()
    if not hits:
        return True, []
    deadline = time.monotonic() + max(0, int(timeout_sec))
    while hits and time.monotonic() < deadline:
        _sleep(min(poll_sec, max(0.05, deadline - time.monotonic())))
        hits = _detect()
    return (not hits), hits


def _discover_local_park_labels(
    base_labels: Sequence[str] = _LOCAL_MLX_LABELS,
    *,
    agents_dir: Path | None = None,
    include_batch_isolation: bool = False,
) -> list[str]:
    """Return local LLM labels to park (plus TTS/Laya/CI runners only when ``include_batch_isolation=True``)."""
    resolved = list(base_labels)
    if include_batch_isolation:
        for extra in _BATCH_ISOLATION_LABELS:
            if extra not in resolved:
                resolved.append(extra)
        la_dir = agents_dir or (Path.home() / "Library" / "LaunchAgents")
        if la_dir.is_dir():
            for plist in sorted(la_dir.glob(_LOCAL_RUNNER_GLOB)):
                lbl = plist.stem
                if lbl not in resolved:
                    resolved.append(lbl)
    return resolved


def list_loaded_local_park_labels(
    base_labels: Sequence[str] = _LOCAL_MLX_LABELS,
    *,
    agents_dir: Path | None = None,
    include_batch_isolation: bool = False,
) -> list[str]:
    """Return only currently-loaded local park labels (never records retired/unloaded plists)."""
    la_dir = agents_dir or (Path.home() / "Library" / "LaunchAgents")
    domain = _launchd_domain()
    loaded: list[str] = []
    for lbl in _discover_local_park_labels(
        base_labels,
        agents_dir=la_dir,
        include_batch_isolation=include_batch_isolation,
    ):
        if not (la_dir / f"{lbl}.plist").is_file():
            continue
        try:
            chk = subprocess.run(
                ["launchctl", "print", f"{domain}/{lbl}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if chk.returncode == 0:
                loaded.append(lbl)
        except (OSError, subprocess.SubprocessError):
            continue
    return loaded


def park_local_mlx_services(
    labels: Sequence[str] | None = None,
    *,
    unload_wait_sec: float = 15.0,
) -> list[str]:
    """Gracefully park local LaunchAgent MLX/TTS/CI services and wait for unload so wired Metal RAM frees."""
    from sanctum_cli.commands.haus_cmd import STILL_ENDING

    target_labels = _discover_local_park_labels() if labels is None else list(labels)
    parked: list[str] = []
    domain = _launchd_domain()
    for lbl in target_labels:
        plist = Path.home() / "Library" / "LaunchAgents" / f"{lbl}.plist"
        if not plist.is_file():
            continue
        res = subprocess.run(
            ["launchctl", "bootout", f"{domain}/{lbl}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        # Without the brain in this list, the daily upkeep takes it for lost, and starts it again
        # next to the model on 2 Macs.
        if res.returncode in (0, STILL_ENDING):
            parked.append(lbl)
    # Wait for launchd to finish tearing down parked jobs (especially sanctum-mlx draining
    # active connections) so wired GPU pages are released before oMLX allocates Metal buffers.
    if parked and unload_wait_sec > 0:
        deadline = time.monotonic() + unload_wait_sec
        remaining = list(parked)
        while remaining and time.monotonic() < deadline:
            still_up: list[str] = []
            for lbl in remaining:
                chk = subprocess.run(
                    ["launchctl", "print", f"{domain}/{lbl}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if chk.returncode != 113:  # launchd forgets a job when its process has ended
                    still_up.append(lbl)
            remaining = still_up
            if remaining:
                time.sleep(0.35)
    return parked


def unpark_local_mlx_services(labels: Sequence[str] | None = None) -> list[str]:
    """Wake previously parked local MLX LaunchAgents (deadman restoration for Yoda)."""
    target_labels = _discover_local_park_labels() if labels is None else list(labels)
    woken: list[str] = []
    domain = _launchd_domain()
    for lbl in target_labels:
        plist = Path.home() / "Library" / "LaunchAgents" / f"{lbl}.plist"
        if not plist.is_file():
            continue
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["launchctl", "enable", f"{domain}/{lbl}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        # Never `kickstart -k` SIGKILL a daemon that launchd already started at login!
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            already = subprocess.run(
                ["launchctl", "print", f"{domain}/{lbl}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if already.returncode == 0 and "state = running" in already.stdout:
                woken.append(lbl)
                continue
        boot_rc = -1
        try:
            res = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            boot_rc = res.returncode
        except (OSError, subprocess.SubprocessError):
            pass
        # Only kickstart if already bootstrapped (bootstrap starts RunAtLoad=true daemons).
        kick_rc = -1
        if boot_rc != 0:
            try:
                kres = subprocess.run(
                    ["launchctl", "kickstart", "-k", f"{domain}/{lbl}"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                kick_rc = kres.returncode
            except (OSError, subprocess.SubprocessError):
                pass
        if boot_rc == 0 or kick_rc == 0:
            woken.append(lbl)
    return woken


def _resolve_mlx_launch_bins() -> tuple[str, str]:
    uv_bin = Path.home() / ".local" / "share" / "uv" / "tools" / "mlx-lm" / "bin"
    launch = uv_bin / "mlx.launch"
    py = uv_bin / "python3"
    return (str(launch), str(py))


def run_live_tb5_bench(
    nodes: Sequence[ClusterNode],
    *,
    backend: ClusterBackend = ClusterBackend.RING,
    iters: int = 30,
) -> dict[str, Any]:
    """Run a real distributed MLX GPU ``all_sum`` latency + bandwidth benchmark across TB5."""
    launch_bin, py_bin = _resolve_mlx_launch_bins()
    if not Path(launch_bin).is_file():
        return {"ok": False, "error": f"mlx.launch not found at {launch_bin}"}

    hostfile = build_mlx_hostfile(nodes)
    peer_hosts = [validate_tb5_peer_host(n.ssh_target) for n in nodes if not n.is_local]

    bench_code = f"""
import json, platform, time
import mlx.core as mx

group = mx.distributed.init(strict=True, backend={backend.value!r})
rank = group.rank()
size = group.size()

x = mx.ones((512, 512), dtype=mx.float16) * (rank + 1)
y = mx.distributed.all_sum(x, group=group)
mx.eval(y)
expected = float(sum(range(1, size + 1)))
assert float(y[0, 0].item()) == expected

act = mx.ones((1, 1, 8192), dtype=mx.float16)
for _ in range(5):
    act = mx.distributed.all_sum(act, group=group)
    mx.eval(act)

t0 = time.perf_counter()
for _ in range({iters}):
    act = mx.distributed.all_sum(act, group=group)
    mx.eval(act)
hop_ms = ((time.perf_counter() - t0) / {iters}) * 1000.0

big = mx.ones((4096, 8192), dtype=mx.float16)
mx.eval(big)
t1 = time.perf_counter()
for _ in range(8):
    r = mx.distributed.all_sum(big, group=group)
    mx.eval(r)
bw_s = (time.perf_counter() - t1) / 8.0
gbps = (64.0 / 1024.0 * 8.0) / bw_s

if rank == 0:
    print("TB5_BENCH_JSON:" + json.dumps({{
        "ok": True,
        "world_size": size,
        "backend": {backend.value!r},
        "hop_16kb_ms": round(hop_ms, 3),
        "bulk_64mb_gbps": round(gbps, 2),
        "rank0_host": platform.node(),
    }}))
"""
    with tempfile.TemporaryDirectory(prefix="sanctum-tb5-bench-") as td:
        td_path = Path(td)
        hf_path = td_path / "hostfile.json"
        script_path = td_path / "bench.py"
        hf_path.write_text(json.dumps(hostfile, indent=2), encoding="utf-8")
        script_path.write_text(bench_code, encoding="utf-8")

        quoted_td = shlex.quote(td)
        for peer in peer_hosts:
            subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", peer, f"mkdir -m 700 -p {quoted_td}"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["scp", "-q", "-o", "BatchMode=yes", "--", str(script_path), f"{peer}:{script_path}"],
                check=True,
                capture_output=True,
            )
        try:
            proc = subprocess.run(
                [launch_bin, "--backend", backend.value, "--hostfile", str(hf_path), py_bin, str(script_path)],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            for line in (proc.stdout + "\n" + proc.stderr).splitlines():
                if "TB5_BENCH_JSON:" in line:
                    payload = line.split("TB5_BENCH_JSON:", 1)[1].strip()
                    result: dict[str, Any] = json.loads(payload)
                    return result
            return {
                "ok": False,
                "returncode": proc.returncode,
                "error": (proc.stderr or proc.stdout).strip()[-400:],
            }
        except subprocess.TimeoutExpired:
            peers_str = ", ".join(peer_hosts) or "peer"
            return {
                "ok": False,
                "error": (
                    f"Timed out waiting for MLX {backend.value} handshake across TB5. "
                    f"If macOS Application Firewall is blocking inbound TCP to mlx-lm Python on {peers_str}, run: "
                    f"{_firewall_fix_cmd()}"
                ),
            }
        finally:
            for peer in peer_hosts:
                subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", peer, f"rm -rf {quoted_td}"],
                    capture_output=True,
                    check=False,
                )


def build_sanctum_mlx_peer_guard_script() -> str:
    """Return a POSIX ``/bin/sh`` local deadman supervisor for remote ``sanctum-mlx`` TB5 ranks.

    Runs directly on the peer Mac (no network dependency back to the hub) and reaps its
    child ``sanctum-mlx`` process (``SIGTERM`` -> bounded wait -> ``SIGKILL`` + stale lock
    cleanup) if any of three failure conditions persist:
    1. Controlling SSH session exits (``PPID`` changes or becomes ``1``).
    2. Thunderbolt 5 bridge carrier reports ``status: inactive`` for ``miss_threshold`` polls.
    3. MLX distributed TCP ring sockets leave ``(ESTABLISHED)`` after handshake for
       ``miss_threshold`` polls.
    """
    return """#!/bin/sh
# Self-reaping local deadman supervisor for a remote TB5 sanctum-mlx rank.
set -u

BRIDGE="bridge0"
RING_PORTS=""
POLL_SECS=5
MISS_THRESHOLD=3
PPID_MISS_THRESHOLD=2
TERM_WAIT_SECS=5
LOCK_FILE=""
IFCONFIG_BIN="/sbin/ifconfig"
LSOF_BIN="/usr/sbin/lsof"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --bridge) BRIDGE="$2"; shift 2 ;;
        --ring-ports) RING_PORTS="$2"; shift 2 ;;
        --poll-secs) POLL_SECS="$2"; shift 2 ;;
        --miss-threshold) MISS_THRESHOLD="$2"; shift 2 ;;
        --ppid-miss-threshold) PPID_MISS_THRESHOLD="$2"; shift 2 ;;
        --term-wait-secs) TERM_WAIT_SECS="$2"; shift 2 ;;
        --lock-file) LOCK_FILE="$2"; shift 2 ;;
        --ifconfig-bin) IFCONFIG_BIN="$2"; shift 2 ;;
        --lsof-bin) LSOF_BIN="$2"; shift 2 ;;
        --) shift; break ;;
        *) echo "sanctum_mlx_peer_guard: unknown flag: $1" >&2; exit 2 ;;
    esac
done

[ "$#" -gt 0 ] || { echo "sanctum_mlx_peer_guard: missing command" >&2; exit 2; }

ORIG_PPID=$(/bin/ps -o ppid= -p $$ 2>/dev/null | /usr/bin/tr -d ' \t\r\n')
CHILD_PID=""
SLEEP_PID=""
REAPING=0

_cleanup_lock() {
    [ -n "$LOCK_FILE" ] || return 0
    [ -f "$LOCK_FILE" ] && [ ! -L "$LOCK_FILE" ] || return 0
    lock_pid=$(/bin/cat "$LOCK_FILE" 2>/dev/null | /usr/bin/tr -d ' \t\r\n')
    if [ -n "$CHILD_PID" ] && [ "$lock_pid" = "$CHILD_PID" ]; then
        /bin/rm -f "$LOCK_FILE" 2>/dev/null || true
    fi
}

_reap_child() {
    reason="$1"
    [ "$REAPING" -eq 0 ] || return 0
    REAPING=1
    if [ -n "$SLEEP_PID" ]; then
        kill "$SLEEP_PID" 2>/dev/null || true
        SLEEP_PID=""
    fi
    if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
        echo "sanctum_mlx_peer_guard: reaping child pid=$CHILD_PID reason=$reason" >&2
        kill -TERM "$CHILD_PID" 2>/dev/null || true
        ticks=$((TERM_WAIT_SECS * 5))
        [ "$ticks" -lt 1 ] && ticks=1
        i=0
        while [ "$i" -lt "$ticks" ]; do
            if ! kill -0 "$CHILD_PID" 2>/dev/null; then
                break
            fi
            /bin/sleep 0.2
            i=$((i + 1))
        done
        if kill -0 "$CHILD_PID" 2>/dev/null; then
            echo "sanctum_mlx_peer_guard: escalating SIGKILL child pid=$CHILD_PID reason=$reason" >&2
            kill -KILL "$CHILD_PID" 2>/dev/null || true
            /bin/sleep 0.2
        fi
    fi
    _cleanup_lock
}

_on_signal() {
    _reap_child "signal_$1"
    exit 143
}

trap '_on_signal TERM' TERM
trap '_on_signal INT' INT
trap '_on_signal HUP' HUP

"$@" &
CHILD_PID=$!

BRIDGE_MISS=0
PPID_MISS=0
RING_MISS=0
RING_SEEN_ESTABLISHED=0

while kill -0 "$CHILD_PID" 2>/dev/null; do
    /bin/sleep "$POLL_SECS" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
    kill -0 "$CHILD_PID" 2>/dev/null || break

    # 1. Controlling SSH session exited (reparented to PID 1 or original parent changed)
    if [ -n "$ORIG_PPID" ] && [ "$ORIG_PPID" -gt 1 ] 2>/dev/null; then
        CUR_PPID=$(/bin/ps -o ppid= -p $$ 2>/dev/null | /usr/bin/tr -d ' \t\r\n')
        if [ -z "$CUR_PPID" ] || [ "$CUR_PPID" = "1" ] || [ "$CUR_PPID" != "$ORIG_PPID" ]; then
            PPID_MISS=$((PPID_MISS + 1))
            if [ "$PPID_MISS" -ge "$PPID_MISS_THRESHOLD" ]; then
                _reap_child "ssh_parent_exited"
                exit 0
            fi
        else
            PPID_MISS=0
        fi
    fi

    # 2. Thunderbolt 5 bridge carrier down (works offline / asleep / after hub crash)
    if [ -n "$BRIDGE" ] && [ -x "$IFCONFIG_BIN" ]; then
        if_out=$("$IFCONFIG_BIN" "$BRIDGE" 2>/dev/null)
        if_rc=$?
        if [ "$if_rc" -eq 0 ]; then
            case "$if_out" in
                *"status: active"*)
                    BRIDGE_MISS=0
                    ;;
                *"status: inactive"*)
                    BRIDGE_MISS=$((BRIDGE_MISS + 1))
                    if [ "$BRIDGE_MISS" -ge "$MISS_THRESHOLD" ]; then
                        _reap_child "bridge_inactive"
                        exit 0
                    fi
                    ;;
            esac
        fi
    fi

    # 3. MLX distributed ring TCP sockets dropped after initial handshake established
    if [ -n "$RING_PORTS" ] && [ -x "$LSOF_BIN" ]; then
        lsof_out=$("$LSOF_BIN" -nP -a -p "$CHILD_PID" -iTCP:"$RING_PORTS" 2>/dev/null)
        case "$lsof_out" in
            *"(ESTABLISHED)"*)
                RING_SEEN_ESTABLISHED=1
                RING_MISS=0
                ;;
            *)
                if [ "$RING_SEEN_ESTABLISHED" -eq 1 ]; then
                    RING_MISS=$((RING_MISS + 1))
                    if [ "$RING_MISS" -ge "$MISS_THRESHOLD" ]; then
                        _reap_child "ring_sockets_closed"
                        exit 0
                    fi
                fi
                ;;
        esac
    fi
done

wait "$CHILD_PID"
child_rc=$?
_cleanup_lock
exit "$child_rc"
"""


def _remote_reap_patterns(*, engine: str, port: int) -> tuple[str, ...]:
    """Return bracketed ``pgrep``/``pkill`` patterns that never self-match the remote ``zsh -c`` shell."""
    ds4_pats = (
        "[s]anctum_mlx_peer_guard",
        f"[d]s4-server.*--port {int(port)}",
    )
    sanctum_pats = (
        "[s]anctum_mlx_peer_guard",
        "[s]anctum-mlx.*--layer-range",
    )
    omlx_pats = (
        "[o]mlx_tb5_runner\\.py",
        "[o]mlx\\.cluster\\.inference_worker",
    )
    mlx_lm_pats = (f"[m]lx_lm\\.server.*--port {int(port)}",)
    if engine == ClusterEngine.DS4.value:
        return ds4_pats
    if engine == ClusterEngine.SANCTUM_MLX.value:
        return sanctum_pats
    if engine == ClusterEngine.OMLX.value:
        return omlx_pats
    if engine == ClusterEngine.MLX_LM.value:
        return mlx_lm_pats
    return (*sanctum_pats, f"[d]s4-server.*--port {int(port)}", *omlx_pats, *mlx_lm_pats)


def reap_remote_tb5_workers(
    peer_host: str,
    *,
    engine: str = "all",
    port: int = DEFAULT_CLUSTER_PORT,
    connect_timeout: int = 4,
    total_timeout: int = 12,
) -> bool:
    """Bounded SSH reap of remote TB5 cluster workers (``SIGTERM`` -> 3s wait -> ``SIGKILL``).

    Uses bracketed ``pgrep``/``pkill`` patterns so the remote ``zsh -c`` command line never
    self-matches ``pgrep -f``, and allows enough headroom for TB5->Tailscale SSH fallback
    plus ``SIGKILL`` escalation when a rank is wedged with a dead ring peer.
    """
    clean_peer = validate_tb5_peer_host(peer_host)
    patterns = _remote_reap_patterns(engine=engine, port=port)
    term_cmds = "; ".join(f"pkill -TERM -f '{p}' || true" for p in patterns)
    alive_cond = " || ".join(f"pgrep -f '{p}' >/dev/null 2>&1" for p in patterns)
    kill_cmds = "; ".join(f"pkill -KILL -f '{p}' || true" for p in patterns)
    lock_cleanup = ""
    if engine in ("all", ClusterEngine.SANCTUM_MLX.value):
        lock_cleanup += (
            "; if ! pgrep -f '[s]anctum-mlx.*--layer-range' >/dev/null 2>&1; then "
            'for lf in "$HOME/.sanctum/state/cathedral-tb5.lock" "$HOME/.sanctum/state/cathedral-tb5-rank1.lock"; do '
            '[ -f "$lf" ] && [ ! -L "$lf" ] && rm -f "$lf" || true; '
            "done; fi"
        )
    if engine in ("all", ClusterEngine.DS4.value):
        lock_cleanup += (
            f"; if ! pgrep -f '[d]s4-server.*--port {int(port)}' >/dev/null 2>&1; then "
            'lf="$HOME/.sanctum/state/cathedral-tb5-ds4.lock"; '
            '[ -f "$lf" ] && [ ! -L "$lf" ] && rm -f "$lf" || true; fi'
        )
    reap_script = (
        f"{term_cmds}; "
        f"for _ in 1 2 3 4 5 6; do "
        f"{{ {alive_cond}; }} || break; "
        f"sleep 0.5; "
        f"done; "
        f"if {alive_cond}; then {kill_cmds}; sleep 0.2; fi"
        f"{lock_cleanup}"
    )
    ssh_cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout))}",
        "-o",
        "ServerAliveInterval=2",
        "-o",
        "ServerAliveCountMax=1",
        "--",
        clean_peer,
        reap_script,
    ]
    try:
        res = subprocess.run(
            ssh_cmd,
            capture_output=True,
            timeout=max(2, int(total_timeout)),
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _reap_local_pattern(pattern: str, *, wait_sec: float = 5.0) -> None:
    """SIGTERM matching local workers and wait up to ``wait_sec`` (SIGKILL fallback) so Metal RAM frees."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["pkill", "-TERM", "-f", pattern], capture_output=True, timeout=5, check=False)
    deadline = time.monotonic() + max(0.0, wait_sec)
    while time.monotonic() < deadline:
        try:
            chk = subprocess.run(["pgrep", "-f", pattern], capture_output=True, timeout=3, check=False)
            if chk.returncode != 0:
                return
        except (OSError, subprocess.SubprocessError):
            return
        time.sleep(0.25)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["pkill", "-KILL", "-f", pattern], capture_output=True, timeout=5, check=False)
    time.sleep(0.3)


def _restore_omlx_settings(peer_host: str | None, state: dict[str, Any]) -> None:
    """Restore or remove any temporary ~/.omlx/settings.json created for oMLX cluster runs."""
    managed = state.get("omlx_temp_settings_hosts")
    if not managed:
        return
    if "local" in managed:
        local_cfg = Path.home() / ".omlx" / "settings.json"
        local_cfg.unlink(missing_ok=True)
    if peer_host and "peer" in managed:
        with contextlib.suppress(ValueError, OSError, subprocess.SubprocessError):
            clean_peer = validate_tb5_peer_host(peer_host)
            subprocess.run(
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
                    'rm -f "$HOME/.omlx/settings.json"',
                ],
                capture_output=True,
                timeout=8,
                check=False,
            )


def _signal_cluster_pid(target_pid: int) -> bool:
    """Safely SIGTERM a recorded cluster PID without killing a shared caller process group."""
    if target_pid <= 1 or target_pid == os.getpid():
        return False
    try:
        pgid = os.getpgid(target_pid)
        if pgid == target_pid and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
            return True
    except OSError:
        pass
    try:
        os.kill(target_pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def stop_tb5_cluster(*, unpark_local: bool = True) -> dict[str, Any]:
    """Terminate any running TB5 cluster ranks cleanly and wake parked local MLX services."""
    with tb5_cluster_lock():
        state = load_cluster_state()
        engine = str(state.get("engine") or ClusterEngine.MLX_LM.value)
        pid = int(state.get("pid") or 0)
        worker_pid = int(state.get("worker_pid") or 0)
        tunnel_pid = int(state.get("tunnel_pid") or 0)
        lease_bid = int(state.get("boot_id") or 0)
        cur_bid = current_boot_id()
        same_boot = not (lease_bid > 0 and cur_bid > 0 and lease_bid != cur_bid)
        killed = False

        raw_peer = str(state.get("peer_host") or DEFAULT_TB5_PEER_HOST)
        peer_host: str | None = None
        with contextlib.suppress(ValueError):
            peer_host = validate_tb5_peer_host(raw_peer)
        port = int(state.get("port") or DEFAULT_CLUSTER_PORT)

        # CRITICAL-01: For native Rust `sanctum-mlx`, signal remote Rank 0 Coordinator FIRST
        # while local Rank 1 Worker is still alive on the TCP ring, so Rank 0 can send
        # `CMD_SHUTDOWN` cleanly and never strand ~103 GiB wired Metal RAM on the peer.
        # Bounded to 12s (4s connect + 3s TERM wait + KILL) so TB5->Tailscale fallback
        # completes cleanly without stalling local RAM recovery when the peer is offline.
        remote_reaped = False
        if engine == ClusterEngine.SANCTUM_MLX.value and peer_host:
            remote_reaped = reap_remote_tb5_workers(
                peer_host,
                engine=engine,
                port=port,
                connect_timeout=4,
                total_timeout=12,
            )

        # Never signal PIDs recorded on a previous macOS boot (guards against PID reuse).
        if same_boot:
            for target_pid in (tunnel_pid, pid, worker_pid):
                if _signal_cluster_pid(target_pid):
                    killed = True

        # 1. Reap local worker processes FIRST so wired Metal RAM (~40.5 GiB) is genuinely
        #    freed before waking Yoda/Qui-Gon/TTS/Laya, never blocked behind unreachable SSH.
        if engine == ClusterEngine.DS4.value:
            _reap_local_pattern(rf"ds4-server.*--port {port}", wait_sec=5.0)
        elif engine == ClusterEngine.SANCTUM_MLX.value:
            _reap_local_pattern(r"sanctum-mlx.*--layer-range", wait_sec=5.0)
        elif engine == ClusterEngine.OMLX.value:
            time.sleep(1.0)
            _reap_local_pattern(r"omlx\.cluster\.inference_worker", wait_sec=5.0)
            local_cfg = Path.home() / ".omlx" / "settings.json"
            if "local" in (state.get("omlx_temp_settings_hosts") or []):
                local_cfg.unlink(missing_ok=True)
        else:
            _reap_local_pattern(rf"mlx_lm\.server.*--port {port}", wait_sec=5.0)

        # 2. Release TB5 park lease and unconditionally unpark local services BEFORE
        #    best-effort remote SSH cleanup so cable-pull / MBP-offline never delays recovery.
        parked = list(state.get("parked_services") or [])
        stopped_payload: dict[str, Any] = {
            "active": False,
            "engine": engine,
            "stopped_at": datetime.now(UTC).isoformat(),
            "last_woken_services": [],
        }
        if peer_host and engine == ClusterEngine.SANCTUM_MLX.value and not remote_reaped:
            stopped_payload["pending_remote_reap"] = peer_host
        save_cluster_state(stopped_payload)
        woken: list[str] = []
        if unpark_local and parked:
            woken = unpark_local_mlx_services(parked)
            stopped_payload["last_woken_services"] = woken
            save_cluster_state(stopped_payload)

        # 3. Best-effort bounded remote peer cleanup for oMLX / mlx-lm engines
        if peer_host and engine != ClusterEngine.SANCTUM_MLX.value:
            remote_reaped = reap_remote_tb5_workers(
                peer_host,
                engine=engine,
                port=port,
                connect_timeout=4,
                total_timeout=12,
            )
            if engine == ClusterEngine.OMLX.value:
                _restore_omlx_settings(peer_host, state)
            if not remote_reaped:
                stopped_payload["pending_remote_reap"] = peer_host
                save_cluster_state(stopped_payload)

        return {
            "ok": True,
            "engine": engine,
            "stopped_pid": pid if killed else None,
            "woken_services": woken,
            "remote_reaped": remote_reaped,
        }
