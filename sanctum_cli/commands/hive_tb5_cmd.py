"""``sanctum hive tb5`` — Thunderbolt 5 192 GB Apple Silicon Cluster Mode CLI.

Apple-simple commands over real 80 Gb/s Thunderbolt 5 links:
- ``status`` — inspect live TB5 link speed, RDMA/JACCL status, pooled RAM & model fit
- ``bench``  — run a real 2-Mac GPU ``all_sum`` latency + bandwidth benchmark over TB5
- ``up``     — park local Yoda MLX cleanly (optional), launch 2-Mac pipeline/tensor cluster
- ``down``   — cleanly stop distributed ranks and wake Yoda (``haus.sanctum.mlx``) back up
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from sanctum_cli.errors import ExitCode
from sanctum_cli.hive.tb5_cluster import (
    _LOCAL_MLX_LABELS,
    DEFAULT_CLUSTER_PORT,
    DEFAULT_OMLX_MODEL,
    DEFAULT_TB5_PEER_HOST,
    ClusterBackend,
    ClusterEngine,
    ClusterMode,
    build_mlx_hostfile,
    build_omlx_runner_script,
    detect_active_heavy_builds,
    detect_local_tb5,
    load_cluster_state,
    park_local_mlx_services,
    pick_omlx_coordinator,
    plan_cluster_sharding,
    probe_tb5_tcp,
    resolve_omlx_python,
    run_live_tb5_bench,
    save_cluster_state,
    stop_tb5_cluster,
    unpark_local_mlx_services,
    validate_tb5_peer_host,
    wait_for_heavy_builds,
)

console = Console()
tb5_app = typer.Typer(
    name="tb5",
    help="Thunderbolt 5 Apple Silicon Cluster Mode (pool 64 GB + 128 GB = 192 GB for giant models).",
    no_args_is_help=True,
)


def _sanctum_home() -> Path:
    return Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))


def _require_valid_peer(peer: str) -> str:
    try:
        return validate_tb5_peer_host(peer)
    except ValueError as exc:
        console.print(f"[red]Invalid --peer host:[/] {exc}")
        raise typer.Exit(code=int(ExitCode.USER_ERROR)) from exc


def _stage_local_runner(runner_src: str) -> Path:
    """Atomically stage ``omlx_tb5_runner.py`` inside a ``0700`` operator-owned run dir."""
    run_dir = _sanctum_home() / "run"
    if run_dir.is_symlink():
        msg = f"refusing symlinked TB5 run directory: {run_dir}"
        raise RuntimeError(msg)
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_dir.chmod(0o700)

    local_runner = run_dir / "omlx_tb5_runner.py"
    if local_runner.is_symlink():
        msg = f"refusing symlinked TB5 runner target: {local_runner}"
        raise RuntimeError(msg)

    tmp_runner = run_dir / f".omlx_tb5_runner.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_runner, flags, 0o600)
    try:
        data = runner_src.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp_runner.unlink(missing_ok=True)
        raise
    os.close(fd)
    tmp_runner.replace(local_runner)
    return local_runner


def _stage_remote_runner(coord_target: str, runner_src: str) -> None:
    """Atomically stage ``~/.sanctum/run/omlx_tb5_runner.py`` on ``coord_target`` (0700/0600)."""
    clean_target = validate_tb5_peer_host(coord_target)
    stage_script = (
        'set -eu; umask 077; '
        'd="$HOME/.sanctum/run"; '
        '[ ! -L "$d" ] || exit 1; '
        'mkdir -m 700 -p "$d"; chmod 700 "$d"; '
        'f="$d/omlx_tb5_runner.py"; '
        '[ ! -L "$f" ] || exit 1; '
        't="$d/.omlx_tb5_runner.$$.tmp"; '
        '[ ! -e "$t" ] && [ ! -L "$t" ] || exit 1; '
        'cat > "$t"; chmod 600 "$t"; mv -f "$t" "$f"'
    )
    subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "--",
            clean_target,
            stage_script,
        ],
        input=runner_src,
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )


@tb5_app.command("status", help="Inspect live Thunderbolt 5 link, RDMA status, pooled VRAM, and model fit.")
def tb5_status(
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    mode: Annotated[ClusterMode | None, typer.Option("--mode", help="Force pipeline or tensor plan.")] = None,
    probe_tcp: Annotated[bool, typer.Option("--probe-tcp/--no-probe-tcp", help="Verify live TCP over TB5.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    peer = _require_valid_peer(peer)
    link, nodes = detect_local_tb5(peer_host=peer)
    plan_dict: dict[str, Any] | None = None
    if len(nodes) >= 2:
        plan = plan_cluster_sharding(nodes, mode=mode)
        plan_dict = plan.to_dict()
    tcp_res = (
        probe_tb5_tcp(peer, link.peer_ip, local_ip=link.local_ip) if (probe_tcp and len(nodes) >= 2) else None
    )
    state = load_cluster_state()

    out: dict[str, Any] = {
        "ok": link.bridge_up and len(nodes) >= 2,
        "link": link.to_dict(),
        "nodes": [n.to_dict() for n in nodes],
        "plan": plan_dict,
        "tcp_probe": tcp_res,
        "cluster_state": state,
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return

    rdma_str = (
        "[bold green]ENABLED (JACCL <10us RDMA)[/]"
        if (link.rdma_local and link.rdma_peer)
        else "[yellow]DISABLED (using ring over TB5 IP — run `rdma_ctl enable` in Recovery for JACCL)[/]"
    )
    active_line = "[dim]idle[/]"
    if state.get("active"):
        eng = state.get("engine") or "mlx-lm"
        ep = state.get("endpoint") or f"http://127.0.0.1:{state.get('port', DEFAULT_CLUSTER_PORT)}/v1"
        mtp_s = " · MTP=ON" if (state.get("lightning_mtp") or {}).get("active") else ""
        active_line = f"[bold green]RUNNING[/] ({state.get('model')} · engine={eng}{mtp_s} · {ep})"
    console.print(
        Panel.fit(
            f"Bridge:      {'[green]ACTIVE[/]' if link.bridge_up else '[red]DOWN[/]'} · "
            f"{link.local_ip} <-> {link.peer_ip} · [bold]{link.link_speed_gbps} Gb/s[/]\n"
            f"RDMA/JACCL:  {rdma_str}\n"
            f"Active Run:  {active_line}",
            title="Sanctum Thunderbolt 5 Cluster",
            border_style="cyan",
        )
    )

    nt = Table(title="Connected Apple Silicon Nodes", header_style="bold")
    nt.add_column("Node")
    nt.add_column("Chip")
    nt.add_column("Unified RAM", justify="right")
    nt.add_column("Usable VRAM", justify="right")
    nt.add_column("Est. BW", justify="right")
    nt.add_column("TB5 IP")
    for n in nodes:
        nt.add_row(
            f"{n.name} {'(local)' if n.is_local else ''}",
            n.chip,
            f"{n.memory_gb} GB",
            f"~{n.usable_vram_gb} GB",
            f"~{n.est_bandwidth_gbps} GB/s",
            n.tb5_ip,
        )
    console.print(nt)

    if plan_dict is not None:
        ratios = " / ".join(f"{round(r * 100)}%" for r in plan_dict["layer_split_ratios"])
        console.print(
            f"[bold]Pooled Pool:[/] {plan_dict['total_ram_gb']} GB total · "
            f"[bold green]~{plan_dict['usable_vram_gb']} GB usable VRAM[/] · "
            f"~{plan_dict['combined_bandwidth_gbps']} GB/s combined · "
            f"mode=[bold]{plan_dict['mode']}[/] ({ratios}) · backend=[bold]{plan_dict['backend']}[/]"
        )
        mt = Table(title="Recommended Giant Models Fitting This TB5 Pool", header_style="bold")
        mt.add_column("Model (HF ID)")
        mt.add_column("Params")
        mt.add_column("VRAM", justify="right")
        mt.add_column("Mode")
        for m in plan_dict["recommendations"]:
            mt.add_row(m["hf_id"], m["params"], f"~{m['est_vram_gb']} GB", m["recommended_mode"])
        console.print(mt)

    if tcp_res is not None:
        if tcp_res.get("ok"):
            console.print(
                f"[bold green]✓ Bidirectional TB5 TCP verified[/] "
                f"({tcp_res['local_ip']} <-> {tcp_res['peer_ip']} · {tcp_res.get('rtt_ms')} ms)"
            )
        elif tcp_res.get("firewall_fix"):
            l2p_s = "[green]OK[/]" if tcp_res.get("local_to_peer_ok") else "[red]BLOCKED[/]"
            p2l_s = "[green]OK[/]" if tcp_res.get("peer_to_local_ok") else "[red]BLOCKED[/]"
            console.print(
                Panel.fit(
                    f"[yellow]Inbound TB5 TCP to mlx-lm Python is blocked by macOS Application Firewall[/]\n"
                    f"({link.local_ip} -> {peer}: {l2p_s} · {peer} -> {link.local_ip}: {p2l_s})\n\n"
                    f"[bold]One-time fix:[/]\n  {tcp_res.get('firewall_fix')}",
                    title="macOS Firewall Diagnostic",
                    border_style="yellow",
                )
            )
        else:
            console.print(
                f"[red]TB5 TCP probe failed:[/] l2p={tcp_res.get('local_to_peer_ok')} "
                f"p2l={tcp_res.get('peer_to_local_ok')} ({tcp_res.get('local_to_peer_error') or tcp_res.get('peer_to_local_error')})"
            )


@tb5_app.command("bench", help="Run a live distributed MLX GPU all_sum latency & bandwidth test across TB5.")
def tb5_bench(
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    backend: Annotated[ClusterBackend | None, typer.Option("--backend", help="ring or jaccl.")] = None,
    iters: Annotated[int, typer.Option("--iters", help="Latency iterations.")] = 30,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    peer = _require_valid_peer(peer)
    link, nodes = detect_local_tb5(peer_host=peer)
    if len(nodes) < 2:
        console.print(f"[red]Peer {peer!r} unreachable or missing TB5 link.[/]")
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
    chosen = backend or link.recommended_backend
    res = run_live_tb5_bench(nodes, backend=chosen, iters=iters)
    if json_output:
        print(json.dumps(res, indent=2))
        if not res.get("ok"):
            raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
        return
    if not res.get("ok"):
        console.print(f"[red]TB5 MLX benchmark failed:[/] {res.get('error')}")
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
    console.print(
        Panel.fit(
            f"[bold green]✓ LIVE 2-MAC TB5 METAL GPU COLLECTIVES VERIFIED[/]\n"
            f"World Size:       {res['world_size']} Macs · backend={res['backend']}\n"
            f"16 KB Hop (all):  [bold yellow]{res['hop_16kb_ms']} ms[/]\n"
            f"64 MB Bulk BW:    [bold cyan]{res['bulk_64mb_gbps']} Gbps[/]",
            title="Thunderbolt 5 MLX Benchmark",
            border_style="green",
        )
    )


def _ensure_temp_omlx_settings(peer_host: str, tier: str) -> list[str]:
    """Write temporary ~/.omlx/settings.json only where none exists; return managed host keys."""
    clean_peer = validate_tb5_peer_host(peer_host)
    managed: list[str] = []
    payload = json.dumps({"memory": {"memory_guard_tier": tier}}) + "\n"
    local_cfg = Path.home() / ".omlx" / "settings.json"
    if not local_cfg.exists():
        local_cfg.parent.mkdir(parents=True, exist_ok=True)
        local_cfg.write_text(payload, encoding="utf-8")
        managed.append("local")
    chk = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "--",
            clean_peer,
            f'if [ ! -f "$HOME/.omlx/settings.json" ]; then mkdir -p "$HOME/.omlx" && printf %s {shlex.quote(payload)} > "$HOME/.omlx/settings.json" && echo CREATED; fi',
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if "CREATED" in chk.stdout:
        managed.append("peer")
    return managed


@tb5_app.command("up", help="Start a 2-Mac Thunderbolt 5 distributed model server (with safe Yoda RAM handoff).")
def tb5_up(
    model: Annotated[
        str | None,
        typer.Option("--model", help="HuggingFace model ID or local path (defaults to GLM-5.3-Flash for --engine omlx)."),
    ] = None,
    engine: Annotated[
        ClusterEngine,
        typer.Option("--engine", help="Runtime engine: mlx-lm (default) or omlx (unequal pipeline + Lightning MTP)."),
    ] = ClusterEngine.MLX_LM,
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    mode: Annotated[ClusterMode | None, typer.Option("--mode", help="pipeline (full 192 GB) or tensor.")] = None,
    backend: Annotated[ClusterBackend | None, typer.Option("--backend", help="ring or jaccl.")] = None,
    port: Annotated[int, typer.Option("--port", help="Local OpenAI server port.")] = DEFAULT_CLUSTER_PORT,
    mtp: Annotated[
        bool,
        typer.Option("--mtp/--no-mtp", help="Enable Lightning MTP speculative decoding (--engine omlx)."),
    ] = True,
    mtp_depth: Annotated[
        int,
        typer.Option("--mtp-depth", help="Lightning MTP draft depth (1-4, --engine omlx)."),
    ] = 3,
    memory_guard_tier: Annotated[
        str,
        typer.Option("--memory-guard-tier", help="oMLX memory guard tier (balanced or aggressive)."),
    ] = "aggressive",
    park_local_mlx: Annotated[
        bool,
        typer.Option("--park-local-mlx/--keep-local-mlx", help="Park local MLX/TTS daemons to free ~52 GB."),
    ] = True,
    wait_ci: Annotated[
        int,
        typer.Option("--wait-ci", help="Seconds to wait for active Metal/sanctum-mlx CI builds before launching (0=fail fast)."),
    ] = 120,
    ignore_ci: Annotated[
        bool,
        typer.Option("--ignore-ci", help="Bypass the active Metal/CI build contention guard."),
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print launch command and plan without starting.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    peer = _require_valid_peer(peer)
    resolved_model = model or (DEFAULT_OMLX_MODEL if engine == ClusterEngine.OMLX else None)
    if not resolved_model:
        console.print("[red]--model is required for --engine mlx-lm (or pass --engine omlx for default GLM-5.3-Flash).[/]")
        raise typer.Exit(code=int(ExitCode.USER_ERROR))

    if not dry_run:
        existing = load_cluster_state()
        existing_pid = int(existing.get("pid") or 0)
        if existing.get("active") and existing_pid > 0:
            try:
                os.kill(existing_pid, 0)
                ep = existing.get("endpoint") or f"http://127.0.0.1:{existing.get('port', DEFAULT_CLUSTER_PORT)}/v1"
                console.print(
                    f"[yellow]TB5 cluster already active (PID {existing_pid}) at {ep}. "
                    f"Run `sanctum hive tb5 down` first.[/]"
                )
                raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
            except OSError:
                pass
        if not ignore_ci:
            hits = detect_active_heavy_builds()
            if hits:
                if not json_output:
                    console.print(
                        f"[yellow]Active Metal/CI build detected ({len(hits)} proc) — "
                        f"waiting up to {wait_ci}s before parking Yoda...[/]"
                    )
                cleared, remaining = wait_for_heavy_builds(timeout_sec=wait_ci)
                if not cleared:
                    console.print(
                        f"[red]Refusing TB5 launch while heavy CI build holds hub RAM:[/] {remaining[0]} "
                        "(retry later or pass --ignore-ci)"
                    )
                    raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))

    link, nodes = detect_local_tb5(peer_host=peer)
    if len(nodes) < 2:
        console.print(f"[red]Peer {peer!r} unreachable over SSH/TB5.[/]")
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))

    plan = plan_cluster_sharding(nodes, mode=mode, backend=backend or link.recommended_backend)
    state_dir = Path.home() / ".sanctum" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    if engine == ClusterEngine.OMLX:
        _run_omlx_up(
            model=resolved_model,
            peer=peer,
            nodes=nodes,
            plan=plan,
            port=port,
            mtp=mtp,
            mtp_depth=mtp_depth,
            memory_guard_tier=memory_guard_tier,
            park_local_mlx=park_local_mlx,
            dry_run=dry_run,
            json_output=json_output,
        )
        return

    hostfile = build_mlx_hostfile(nodes)
    uv_bin = Path.home() / ".local" / "share" / "uv" / "tools" / "mlx-lm" / "bin"
    launch_bin = uv_bin / "mlx.launch"
    server_bin = uv_bin / "mlx_lm.server"
    hf_path = state_dir / "tb5-hostfile.json"

    cmd = [
        str(launch_bin),
        "--backend",
        plan.backend.value,
        "--hostfile",
        str(hf_path),
        "--",
        str(server_bin),
        "--model",
        resolved_model,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    if plan.mode == ClusterMode.PIPELINE:
        cmd.append("--pipeline")

    if dry_run:
        payload = {
            "ok": True,
            "dry_run": True,
            "engine": engine.value,
            "plan": plan.to_dict(),
            "hostfile": hostfile,
            "command": cmd,
            "park_local_mlx": park_local_mlx,
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            console.print(f"[cyan]Dry-run command:[/] {' '.join(cmd)}")
        return

    hf_path.write_text(json.dumps(hostfile, indent=2) + "\n", encoding="utf-8")
    if park_local_mlx:
        # Write pre-park lease BEFORE bootout so Castellan's 2s loop never races to resurrect Yoda.
        save_cluster_state(
            {
                "active": True,
                "phase": "booting",
                "engine": engine.value,
                "pid": os.getpid(),
                "peer_host": peer,
                "parked_services": list(_LOCAL_MLX_LABELS),
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
    parked = park_local_mlx_services() if park_local_mlx else []
    log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
        save_cluster_state(
            {
                "active": True,
                "phase": "running",
                "engine": engine.value,
                "pid": proc.pid,
                "model": resolved_model,
                "mode": plan.mode.value,
                "backend": plan.backend.value,
                "port": port,
                "endpoint": f"http://127.0.0.1:{port}/v1",
                "peer_host": peer,
                "parked_services": parked,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_path),
            }
        )
        ready = False
        for _ in range(30):
            if proc.poll() is not None:
                break
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/v1/models", timeout=2.0)
                if r.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(2.0)
        if proc.poll() is not None and parked:
            save_cluster_state({"active": False, "engine": engine.value, "stopped_at": datetime.now(UTC).isoformat()})
            unpark_local_mlx_services(parked)
            parked = []
    except Exception:
        save_cluster_state({"active": False, "engine": engine.value, "stopped_at": datetime.now(UTC).isoformat()})
        if parked:
            unpark_local_mlx_services(parked)
        raise

    out = {
        "ok": proc.poll() is None,
        "ready": ready,
        "engine": engine.value,
        "pid": proc.pid,
        "endpoint": f"http://127.0.0.1:{port}/v1",
        "model": resolved_model,
        "mode": plan.mode.value,
        "backend": plan.backend.value,
        "parked_services": parked,
        "log_path": str(log_path),
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return
    console.print(
        f"[green]✓[/] TB5 Cluster launched (PID {proc.pid}, engine={engine.value}, mode={plan.mode.value}, "
        f"backend={plan.backend.value}) → [bold]http://127.0.0.1:{port}/v1[/] (ready={ready}; logs: {log_path})"
    )


def _run_omlx_up(
    *,
    model: str,
    peer: str,
    nodes: list[Any],
    plan: Any,
    port: int,
    mtp: bool,
    mtp_depth: int,
    memory_guard_tier: str,
    park_local_mlx: bool,
    dry_run: bool,
    json_output: bool,
) -> None:
    """Launch an unequal-pipeline oMLX 0.8.4+ cluster with Lightning MTP and local :port tunnel."""
    coordinator, ordered = pick_omlx_coordinator(nodes)
    local_node = next((n for n in nodes if n.is_local), ordered[-1])
    local_py = resolve_omlx_python(None)
    peer_py = local_py if dry_run else resolve_omlx_python(peer)
    py_map = {n.name: (local_py if n.is_local else peer_py) for n in ordered}
    py_map["default"] = local_py

    runner_src = build_omlx_runner_script(
        model_path=model,
        coordinator=coordinator,
        ordered_nodes=ordered,
        omlx_python_map=py_map,
        backend=plan.backend,
        mtp=mtp,
        mtp_depth=mtp_depth,
        memory_guard_tier=memory_guard_tier,
        local_node_ssh_from_coord=local_node.name,
    )
    local_runner_path = _sanctum_home() / "run" / "omlx_tb5_runner.py"
    remote_runner = "$HOME/.sanctum/run/omlx_tb5_runner.py"
    coord_py = py_map[coordinator.name]
    coord_target = "127.0.0.1" if coordinator.is_local else validate_tb5_peer_host(coordinator.ssh_target)
    launch_cmd = (
        [coord_py, "-u", str(local_runner_path)]
        if coordinator.is_local
        else [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "--",
            coord_target,
            f'{shlex.quote(coord_py)} -u "{remote_runner}"',
        ]
    )

    if dry_run:
        payload = {
            "ok": True,
            "dry_run": True,
            "engine": ClusterEngine.OMLX.value,
            "model": model,
            "coordinator": coordinator.name,
            "ordered_ranks": [n.name for n in ordered],
            "mtp": mtp,
            "mtp_depth": mtp_depth if mtp else 0,
            "memory_guard_tier": memory_guard_tier,
            "local_tunnel_port": port,
            "plan": plan.to_dict(),
            "command": launch_cmd,
            "park_local_mlx": park_local_mlx,
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            console.print(
                f"[cyan]Dry-run oMLX TB5:[/] coordinator={coordinator.name} ranks={[n.name for n in ordered]} "
                f"mtp={mtp} (depth={mtp_depth}) → http://127.0.0.1:{port}/v1"
            )
        return

    _stage_local_runner(runner_src)
    if not coordinator.is_local:
        _stage_remote_runner(coord_target, runner_src)

    if park_local_mlx:
        # Write pre-park lease BEFORE bootout so Castellan's 2s loop never races to resurrect Yoda.
        save_cluster_state(
            {
                "active": True,
                "phase": "booting",
                "engine": ClusterEngine.OMLX.value,
                "pid": os.getpid(),
                "peer_host": peer,
                "parked_services": list(_LOCAL_MLX_LABELS),
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
    parked = park_local_mlx_services() if park_local_mlx else []
    if parked:
        time.sleep(2.0)

    managed_settings = _ensure_temp_omlx_settings(peer, memory_guard_tier)
    log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_offset = log_path.stat().st_size if log_path.exists() else 0

    proc: subprocess.Popen[Any] | None = None
    tunnel_proc: subprocess.Popen[Any] | None = None
    ready_payload: dict[str, Any] | None = None
    try:
        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(launch_cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)

        # Wait up to 240s for OMLX_TB5_READY:<json>
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            if log_path.exists():
                with log_path.open("r", encoding="utf-8", errors="replace") as rf:
                    rf.seek(log_offset)
                    chunk = rf.read()
                for line in chunk.splitlines():
                    if "OMLX_TB5_READY:" in line:
                        ready_payload = json.loads(line.split("OMLX_TB5_READY:", 1)[1].strip())
                        break
            if ready_payload is not None or proc.poll() is not None:
                break
            time.sleep(1.5)

        if ready_payload is None or proc.poll() is not None:
            raise RuntimeError(f"oMLX TB5 cluster did not reach READY (see {log_path})")

        remote_port = int(ready_payload["port"])
        if not coordinator.is_local:
            tunnel_cmd = [
                "ssh",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=15",
                "-L",
                f"127.0.0.1:{port}:127.0.0.1:{remote_port}",
                "--",
                coord_target,
            ]
            tunnel_proc = subprocess.Popen(
                tunnel_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            local_endpoint = f"http://127.0.0.1:{port}/v1"
        else:
            local_endpoint = f"http://127.0.0.1:{remote_port}/v1"
            port = remote_port

        endpoint_ready = False
        for _ in range(15):
            try:
                r = httpx.get(f"{local_endpoint}/models", timeout=2.0)
                if r.status_code == 200:
                    endpoint_ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)

        save_cluster_state(
            {
                "active": True,
                "engine": ClusterEngine.OMLX.value,
                "pid": proc.pid,
                "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                "coordinator": coordinator.name,
                "remote_port": remote_port,
                "port": port,
                "endpoint": local_endpoint,
                "model": ready_payload.get("model") or model,
                "deployment_id": ready_payload.get("deployment_id"),
                "boot_sec": ready_payload.get("boot_sec"),
                "lightning_mtp": ready_payload.get("lightning_mtp"),
                "assignments": ready_payload.get("assignments"),
                "mode": plan.mode.value,
                "backend": plan.backend.value,
                "peer_host": peer,
                "parked_services": parked,
                "omlx_temp_settings_hosts": managed_settings,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_path),
            }
        )
    except Exception:
        save_cluster_state(
            {
                "active": False,
                "engine": ClusterEngine.OMLX.value,
                "pid": proc.pid if proc else None,
                "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                "peer_host": peer,
                "parked_services": parked,
                "omlx_temp_settings_hosts": managed_settings,
            }
        )
        stop_tb5_cluster(unpark_local=bool(parked))
        raise

    out = {
        "ok": True,
        "ready": endpoint_ready,
        "engine": ClusterEngine.OMLX.value,
        "pid": proc.pid,
        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
        "coordinator": coordinator.name,
        "endpoint": local_endpoint,
        "model": ready_payload.get("model") or model,
        "boot_sec": ready_payload.get("boot_sec"),
        "lightning_mtp": ready_payload.get("lightning_mtp"),
        "assignments": ready_payload.get("assignments"),
        "parked_services": parked,
        "log_path": str(log_path),
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return
    mtp_active = bool((ready_payload.get("lightning_mtp") or {}).get("active"))
    console.print(
        f"[green]✓[/] oMLX TB5 Cluster LIVE in [bold]{ready_payload.get('boot_sec')}s[/] "
        f"(coordinator={coordinator.name}, MTP={'ON' if mtp_active else 'OFF'}) "
        f"→ [bold]{local_endpoint}[/] (ready={endpoint_ready}; logs: {log_path})"
    )


@tb5_app.command("down", help="Stop the Thunderbolt 5 cluster cleanly and wake parked local Yoda MLX.")
def tb5_down(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = stop_tb5_cluster(unpark_local=True)
    if json_output:
        print(json.dumps(res, indent=2))
        return
    woken = ", ".join(res.get("woken_services") or []) or "none needed"
    console.print(f"[green]✓[/] TB5 cluster stopped · woken local services: [bold]{woken}[/]")
