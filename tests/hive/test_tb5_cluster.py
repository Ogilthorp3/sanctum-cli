"""Unit and CLI tests for Thunderbolt 5 192 GB Apple Silicon Cluster Mode."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app as cli_app
from sanctum_cli.hive.tb5_cluster import (
    ClusterBackend,
    ClusterEngine,
    ClusterMode,
    ClusterNode,
    Tb5LinkStatus,
    build_mlx_hostfile,
    build_omlx_runner_script,
    detect_active_heavy_builds,
    pick_omlx_coordinator,
    plan_cluster_sharding,
    recommended_models_for_vram,
    wait_for_heavy_builds,
)

if TYPE_CHECKING:
    import subprocess as sp
    from pathlib import Path


def _hub_and_peer(*, rdma: bool = False) -> list[ClusterNode]:
    return [
        ClusterNode(
            name="hub-mac",
            ssh_target="127.0.0.1",
            tb5_ip="10.0.5.1",
            chip="Apple M4 Pro",
            memory_gb=64,
            rdma_enabled=rdma,
            is_local=True,
        ),
        ClusterNode(
            name="peer-mac",
            ssh_target="peer-mac",
            tb5_ip="10.0.5.2",
            chip="Apple M4 Max",
            memory_gb=128,
            rdma_enabled=rdma,
            is_local=False,
        ),
    ]


def test_asymmetric_64g_128g_defaults_to_pipeline_and_unlocks_full_vram() -> None:
    nodes = _hub_and_peer(rdma=False)
    plan = plan_cluster_sharding(nodes)

    assert plan.asymmetric is True
    assert plan.mode == ClusterMode.PIPELINE
    assert plan.backend == ClusterBackend.RING
    assert plan.total_ram_gb == 192
    # 47 GB (hub) + 98 GB (peer) = 145 GB usable VRAM -> fits Qwen3-235B-A22B-4bit (132 GB)!
    assert plan.usable_vram_gb == 145
    assert plan.combined_bandwidth_gbps == 273 + 546
    assert plan.layer_split_ratios[1] > plan.layer_split_ratios[0] * 1.9
    model_ids = [m.hf_id for m in plan.recommendations]
    assert "mlx-community/Qwen3-235B-A22B-4bit" in model_ids


def test_tensor_mode_caps_vram_at_2x_smallest_node_and_rdma_selects_jaccl() -> None:
    nodes = _hub_and_peer(rdma=True)
    plan = plan_cluster_sharding(nodes, mode=ClusterMode.TENSOR)

    assert plan.mode == ClusterMode.TENSOR
    assert plan.backend == ClusterBackend.JACCL
    assert plan.usable_vram_gb == 47 * 2
    assert plan.layer_split_ratios == (0.5, 0.5)
    model_ids = [m.hf_id for m in plan.recommendations]
    assert "mlx-community/Mistral-Large-Instruct-2411-4bit" in model_ids
    assert "mlx-community/Qwen3-235B-A22B-4bit" not in model_ids


def test_build_mlx_hostfile_places_local_rank0_first() -> None:
    nodes = list(reversed(_hub_and_peer()))
    hf = build_mlx_hostfile(nodes)
    assert hf == [
        {"ssh": "127.0.0.1", "ips": ["10.0.5.1"]},
        {"ssh": "peer-mac", "ips": ["10.0.5.2"]},
    ]


def test_single_node_rejected_by_planner() -> None:
    with pytest.raises(ValueError, match="at least 2"):
        plan_cluster_sharding([_hub_and_peer()[0]])


def test_recommended_models_filter_honestly_by_vram() -> None:
    small = recommended_models_for_vram(48)
    assert all(m.est_vram_gb <= 48 for m in small)
    assert any("80B" in m.hf_id for m in small)


def test_tb5_cli_status_and_up_dry_run_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    nodes = _hub_and_peer(rdma=False)
    link = Tb5LinkStatus(
        bridge_up=True,
        local_ip="10.0.5.1",
        peer_ip="10.0.5.2",
        link_speed_gbps=80,
        peer_mac_visible=True,
        rdma_local=False,
        rdma_peer=False,
        recommended_backend=ClusterBackend.RING,
    )
    monkeypatch.setattr("sanctum_cli.commands.hive_tb5_cmd.detect_local_tb5", lambda **_: (link, nodes))

    runner = CliRunner()
    res = runner.invoke(cli_app, ["hive", "tb5", "status", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["plan"]["total_ram_gb"] == 192
    assert data["plan"]["mode"] == "pipeline"

    dry = runner.invoke(
        cli_app,
        ["hive", "tb5", "up", "--model", "mlx-community/Qwen3-235B-A22B-4bit", "--dry-run", "--json"],
    )
    assert dry.exit_code == 0, dry.output
    dry_data = json.loads(dry.output)
    assert dry_data["dry_run"] is True
    assert "--pipeline" in dry_data["command"]
    assert "ring" in dry_data["command"]


def test_tb5_cli_probe_tcp_firewall_diagnostic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    nodes = _hub_and_peer(rdma=False)
    link = Tb5LinkStatus(
        bridge_up=True,
        local_ip="10.0.5.1",
        peer_ip="10.0.5.2",
        link_speed_gbps=80,
        peer_mac_visible=True,
        rdma_local=False,
        rdma_peer=False,
        recommended_backend=ClusterBackend.RING,
    )
    monkeypatch.setattr("sanctum_cli.commands.hive_tb5_cmd.detect_local_tb5", lambda **_: (link, nodes))
    monkeypatch.setattr(
        "sanctum_cli.commands.hive_tb5_cmd.probe_tb5_tcp",
        lambda *_a, **_kw: {
            "ok": False,
            "local_to_peer_ok": False,
            "peer_to_local_ok": True,
            "peer_ip": "10.0.5.2",
            "local_ip": "10.0.5.1",
            "rtt_ms": None,
            "firewall_blocked_on_peer": True,
            "firewall_fix": "Run on mbp: sudo socketfilterfw --unblockapp ...",
        },
    )

    runner = CliRunner()
    res = runner.invoke(cli_app, ["hive", "tb5", "status", "--probe-tcp"])
    assert res.exit_code == 0, res.output
    assert "macOS Firewall Diagnostic" in res.output
    assert "socketfilterfw" in res.output


def test_omlx_coordinator_picks_largest_ram_node_and_builds_runner() -> None:
    nodes = _hub_and_peer(rdma=False)
    coord, ordered = pick_omlx_coordinator(nodes)
    assert coord.name == "peer-mac"
    assert coord.memory_gb == 128
    assert [n.name for n in ordered] == ["peer-mac", "hub-mac"]

    script = build_omlx_runner_script(
        model_path="~/.omlx/models/GLM-5.3-Flash-oQ3e-mtp",
        coordinator=coord,
        ordered_nodes=ordered,
        omlx_python_map={"peer-mac": "/opt/omlx/py", "hub-mac": "/opt/omlx/py"},
        mtp=True,
        mtp_depth=3,
        local_node_ssh_from_coord="hub-mac",
    )
    assert "plan_unequal_pipeline" in script
    assert "OMLX_TB5_READY:" in script
    assert '"mtp": true' in script
    assert '"mtp_depth": 3' in script
    assert '"ssh": "127.0.0.1"' in script
    assert '"ssh": "hub-mac"' in script


def test_tb5_cli_up_omlx_dry_run_defaults_to_glm53_and_mtp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    nodes = _hub_and_peer(rdma=False)
    link = Tb5LinkStatus(
        bridge_up=True,
        local_ip="10.0.5.1",
        peer_ip="10.0.5.2",
        link_speed_gbps=80,
        peer_mac_visible=True,
        rdma_local=False,
        rdma_peer=False,
        recommended_backend=ClusterBackend.RING,
    )
    monkeypatch.setattr("sanctum_cli.commands.hive_tb5_cmd.detect_local_tb5", lambda **_: (link, nodes))
    monkeypatch.setattr("sanctum_cli.commands.hive_tb5_cmd.resolve_omlx_python", lambda _p=None: "/opt/omlx/py311")

    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        ["hive", "tb5", "up", "--engine", ClusterEngine.OMLX.value, "--dry-run", "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["engine"] == "omlx"
    assert data["coordinator"] == "peer-mac"
    assert data["ordered_ranks"] == ["peer-mac", "hub-mac"]
    assert data["mtp"] is True
    assert data["mtp_depth"] == 3
    assert "GLM-5.3-Flash-oQ3e-mtp" in data["model"]
    assert data["local_tunnel_port"] == 31337
    assert any("Jundot/GLM-5.3-Flash-oQ2.5e-mtp" in m["hf_id"] for m in data["plan"]["recommendations"])


def test_tb5_up_refuses_when_cluster_pid_already_alive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    state_file = tmp_path / "state" / "tb5-cluster.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"active": True, "pid": os.getpid(), "endpoint": "http://127.0.0.1:31337/v1"}),
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(cli_app, ["hive", "tb5", "up", "--engine", "omlx"])
    assert res.exit_code != 0
    assert "already active" in res.output


def test_detect_and_wait_for_heavy_ci_builds() -> None:
    sample_ps = (
        "123 140000 cargo test --release -p sanctum-mlx --lib --no-run\n"
        "456 5871904 /private/var/run/Metal.xctoolchain/usr/metal/current/bin/air-lld\n"
        "789 12000 /usr/bin/python3 helper.py\n"
    )
    hits = detect_active_heavy_builds(ps_output=sample_ps)
    assert len(hits) == 2
    assert any("air-lld" in h for h in hits)
    assert detect_active_heavy_builds(ps_output="789 12000 /usr/bin/python3 helper.py\n") == []

    # Clears on second poll
    seq = [["456 air-lld"], []]
    cleared, rem = wait_for_heavy_builds(
        timeout_sec=10, poll_sec=0.01, detect_fn=lambda: seq.pop(0) if seq else [], sleep_fn=lambda _s: None
    )
    assert cleared is True
    assert rem == []

    # Fails fast when timeout_sec=0
    cleared0, rem0 = wait_for_heavy_builds(
        timeout_sec=0, detect_fn=lambda: ["456 air-lld"], sleep_fn=lambda _s: None
    )
    assert cleared0 is False
    assert rem0 == ["456 air-lld"]


def test_tb5_up_refuses_during_heavy_ci_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    monkeypatch.setattr(
        "sanctum_cli.commands.hive_tb5_cmd.detect_active_heavy_builds",
        lambda: ["1923 5871904 air-lld"],
    )
    monkeypatch.setattr(
        "sanctum_cli.commands.hive_tb5_cmd.wait_for_heavy_builds",
        lambda **_kw: (False, ["1923 5871904 air-lld"]),
    )
    runner = CliRunner()
    res = runner.invoke(cli_app, ["hive", "tb5", "up", "--engine", "omlx", "--wait-ci", "0"])
    assert res.exit_code != 0
    assert "Refusing TB5 launch" in res.output


def test_local_park_labels_keep_tts_laya_and_runners_alive_by_default(tmp_path: Path) -> None:
    from sanctum_cli.hive.tb5_cluster import _LOCAL_MLX_LABELS, _discover_local_park_labels

    # Default interactive / Auto-Dock mode ONLY parks local LLM seats (leaves TTS, Laya, and runners live)
    assert "haus.sanctum.mlx" in _LOCAL_MLX_LABELS
    assert "haus.sanctum.omlx-quigon" in _LOCAL_MLX_LABELS
    assert "haus.sanctum.tts" not in _LOCAL_MLX_LABELS
    assert "haus.sanctum.laya" not in _LOCAL_MLX_LABELS

    la_dir = tmp_path / "LaunchAgents"
    la_dir.mkdir()
    (la_dir / "actions.runner.example-org-repo.hub-runner.plist").write_text("<plist/>", encoding="utf-8")
    default_discovered = _discover_local_park_labels(agents_dir=la_dir)
    assert "actions.runner.example-org-repo.hub-runner" not in default_discovered
    assert "haus.sanctum.tts" not in default_discovered

    # Batch isolation mode (--park-all) includes TTS, Laya, and self-hosted runners
    batch_discovered = _discover_local_park_labels(agents_dir=la_dir, include_batch_isolation=True)
    assert "haus.sanctum.tts" in batch_discovered
    assert "haus.sanctum.laya" in batch_discovered
    assert "actions.runner.example-org-repo.hub-runner" in batch_discovered


def test_save_cluster_state_enforces_0600_for_castellan_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import stat

    from sanctum_cli.hive.tb5_cluster import save_cluster_state

    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    p = save_cluster_state({"active": True, "pid": 12345, "parked_services": ["haus.sanctum.mlx"]})
    mode = stat.S_IMODE(p.stat().st_mode)
    # 0640: group-readable by sanctum daemons (proxyd), non-group/world-writable for Castellan
    assert mode == 0o640
    assert (mode & 0o022) == 0
    assert (mode & 0o007) == 0


@pytest.mark.parametrize(
    "bad_peer",
    [
        "",
        "   ",
        "-oProxyCommand=id",
        "--option",
        "user@-evil",
        "host;id",
        "host name",
        "host\nnewline",
        "a@b@c",
        "host..bad",
    ],
)
def test_h13_tb5_rejects_hostile_peer_host_before_ssh(
    monkeypatch: pytest.MonkeyPatch, bad_peer: str
) -> None:
    from sanctum_cli.hive.tb5_cluster import (
        detect_local_tb5,
        probe_tb5_tcp,
        resolve_omlx_python,
        validate_tb5_peer_host,
    )

    with pytest.raises(ValueError, match="invalid TB5 SSH target"):
        validate_tb5_peer_host(bad_peer)

    called = False

    def boom(*_a: object, **_kw: object) -> sp.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("subprocess must never run for invalid peer_host")

    monkeypatch.setattr("sanctum_cli.hive.tb5_cluster.subprocess.run", boom)
    with pytest.raises(ValueError, match="invalid TB5 SSH target"):
        detect_local_tb5(peer_host=bad_peer)
    with pytest.raises(ValueError, match="invalid TB5 SSH target"):
        probe_tb5_tcp(bad_peer, "10.0.5.2")
    if bad_peer:
        with pytest.raises(ValueError, match="invalid TB5 SSH target"):
            resolve_omlx_python(bad_peer)
    assert called is False

    runner = CliRunner()
    res = runner.invoke(cli_app, ["hive", "tb5", "status", f"--peer={bad_peer}"])
    assert res.exit_code != 0


def test_h13_omlx_staging_uses_0700_sanctum_run_never_tmp_and_ssh_double_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import stat
    import subprocess as sp

    from sanctum_cli.commands import hive_tb5_cmd

    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path / ".sanctum"))
    # Pre-create shared ~/.sanctum/run with 0770 (matching Force Flow socket dir) and prove it is preserved
    shared_run = tmp_path / ".sanctum" / "run"
    shared_run.mkdir(parents=True, exist_ok=True)
    shared_run.chmod(0o770)

    local_runner = hive_tb5_cmd._stage_local_runner("#!/usr/bin/env python3\nprint('ok')\n")
    assert local_runner == tmp_path / ".sanctum" / "run" / "tb5" / "omlx_tb5_runner.py"
    assert "/tmp/" not in str(local_runner)
    assert stat.S_IMODE(shared_run.stat().st_mode) == 0o770
    assert stat.S_IMODE(local_runner.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(local_runner.stat().st_mode) == 0o600

    # Refuses symlinked runner target
    evil_target = tmp_path / "victim.py"
    evil_target.write_text("keep", encoding="utf-8")
    local_runner.unlink()
    local_runner.symlink_to(evil_target)
    with pytest.raises(RuntimeError, match="symlink"):
        hive_tb5_cmd._stage_local_runner("overwrite")
    assert evil_target.read_text(encoding="utf-8") == "keep"

    # Remote staging uses ssh `-- <host>` into $HOME/.sanctum/run (0700/0600), NEVER /tmp
    captured: list[tuple[list[str], str | None]] = []

    def fake_run(
        cmd: list[str], *, input: str | None = None, **_kw: object
    ) -> sp.CompletedProcess[str]:
        captured.append((list(cmd), input))
        return sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(hive_tb5_cmd.subprocess, "run", fake_run)
    hive_tb5_cmd._stage_remote_runner("operator@peer-mac", "print('runner')\n")
    assert len(captured) == 1
    ssh_cmd, stdin_src = captured[0]
    assert ssh_cmd[0] == "ssh"
    assert "--" in ssh_cmd
    dash_idx = ssh_cmd.index("--")
    assert ssh_cmd[dash_idx + 1] == "operator@peer-mac"
    assert "$HOME/.sanctum/run" in ssh_cmd[dash_idx + 2]
    assert 'd="$p/tb5"' in ssh_cmd[dash_idx + 2]
    assert "/tmp" not in ssh_cmd[dash_idx + 2]
    assert stdin_src == "print('runner')\n"


def test_sanctum_mlx_pipeline_plan_and_default_dry_run_and_reap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess as sp

    from sanctum_cli.hive.tb5_cluster import (
        ClusterBackend,
        ClusterEngine,
        ClusterNode,
        Tb5LinkStatus,
        plan_sanctum_mlx_pipeline,
        save_cluster_state,
        stop_tb5_cluster,
    )

    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path / ".sanctum"))
    hub = ClusterNode(
        name="hub-mini",
        ssh_target="127.0.0.1",
        tb5_ip="10.0.5.1",
        chip="Apple M4 Pro",
        memory_gb=64,
        rdma_enabled=False,
        is_local=True,
    )
    peer = ClusterNode(
        name="mbp",
        ssh_target="mbp",
        tb5_ip="10.0.5.2",
        chip="Apple M4 Max",
        memory_gb=128,
        rdma_enabled=False,
        is_local=False,
    )
    splan = plan_sanctum_mlx_pipeline([hub, peer], total_layers=45)
    assert splan["coordinator"].name == "mbp"
    assert splan["worker"].name == "hub-mini"
    assert splan["coord_layer_range"] == "14..45"
    assert splan["worker_layer_range"] == "0..14"
    assert splan["ring_hostfile"] == [["127.0.0.1:32323"], ["127.0.0.1:32324"]]

    fake_link = Tb5LinkStatus(
        bridge_up=True,
        local_ip="10.0.5.1",
        peer_ip="10.0.5.2",
        link_speed_gbps=80,
        peer_mac_visible=True,
        rdma_local=False,
        rdma_peer=False,
        recommended_backend=ClusterBackend.RING,
    )
    monkeypatch.setattr(
        "sanctum_cli.commands.hive_tb5_cmd.detect_local_tb5",
        lambda peer_host="mbp": (fake_link, [hub, peer]),
    )

    runner = CliRunner()
    # Bare `tb5 up --dry-run --json` defaults to native Rust `sanctum-mlx` + GLM-5.3-Flash-oQ3e-mtp
    res = runner.invoke(cli_app, ["hive", "tb5", "up", "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["engine"] == ClusterEngine.SANCTUM_MLX.value
    assert "GLM-5.3-Flash-oQ3e-mtp" in data["model"]
    assert data["coordinator"] == "mbp"
    assert data["worker"] == "hub-mini"
    assert data["ring_hostfile"] == [["127.0.0.1:32323"], ["127.0.0.1:32324"]]
    assert data["mtp"] is True and data["mtp_depth"] == 3
    assert data["coord_command"][0] == "ssh"
    assert "--" in data["coord_command"]
    assert "--layer-range 14..45" in data["coord_command"][-1]
    assert "--layer-range" in data["worker_command"]
    assert "0..14" in data["worker_command"]

    # Non-GLM HF models preserve backward-compatible `mlx-lm` default when --engine is omitted
    res_qwen = runner.invoke(
        cli_app,
        ["hive", "tb5", "up", "--model", "mlx-community/Qwen3-235B-A22B-4bit", "--dry-run", "--json"],
    )
    assert res_qwen.exit_code == 0, res_qwen.output
    assert json.loads(res_qwen.output)["engine"] == ClusterEngine.MLX_LM.value

    # `stop_tb5_cluster` reaps `sanctum-mlx.*--layer-range` locally and on peer_host
    reaped_local: list[str] = []
    ssh_calls: list[list[str]] = []
    monkeypatch.setattr(
        "sanctum_cli.hive.tb5_cluster._reap_local_pattern",
        lambda pat, wait_sec=5.0: reaped_local.append(pat),
    )
    monkeypatch.setattr(
        "sanctum_cli.hive.tb5_cluster.subprocess.run",
        lambda cmd, **_kw: (ssh_calls.append(list(cmd)) or sp.CompletedProcess(cmd, 0, "", "")),
    )
    save_cluster_state(
        {
            "active": True,
            "phase": "running",
            "engine": "sanctum-mlx",
            "pid": 999991,
            "worker_pid": 999992,
            "peer_host": "mbp",
            "parked_services": [],
        }
    )
    stop_res = stop_tb5_cluster(unpark_local=False)
    assert stop_res["ok"] is True
    assert stop_res["engine"] == "sanctum-mlx"
    assert any("sanctum-mlx.*--layer-range" in p for p in reaped_local)
    assert any("sanctum-mlx.*--layer-range" in c[-1] for c in ssh_calls if c and c[0] == "ssh")
