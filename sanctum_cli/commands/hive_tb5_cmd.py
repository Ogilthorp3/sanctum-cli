"""``sanctum hive tb5`` — Thunderbolt 5 Apple Silicon Cluster Mode CLI.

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
import signal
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
from sanctum_cli.hive.tb5_autodock import (
    AUTODOCK_AGENT_LABEL,
    DEFAULT_DEBOUNCE_TICKS,
    DEFAULT_POLL_SEC,
    clear_manual_pause,
    is_cluster_process_alive,
    latch_manual_down,
    load_autodock_state,
    probe_bridge_carrier,
    probe_mbp_preflight,
    run_autodock_loop,
    set_autodock_enabled,
)
from sanctum_cli.hive.tb5_cluster import (
    DEFAULT_CLUSTER_PORT,
    DEFAULT_DS4_CTX,
    DEFAULT_DS4_MODEL,
    DEFAULT_DS4_STEERING_FFN,
    DEFAULT_DS4_STEERING_FILE,
    DEFAULT_DS4_VISION_MODEL,
    DEFAULT_OMLX_MODEL,
    DEFAULT_TB5_PEER_HOST,
    DEFAULT_TB5_PEER_IP,
    ClusterBackend,
    ClusterEngine,
    ClusterMode,
    build_mlx_hostfile,
    build_omlx_runner_script,
    build_sanctum_mlx_peer_guard_script,
    detect_active_heavy_builds,
    detect_local_tb5,
    list_loaded_local_park_labels,
    load_cluster_state,
    park_local_mlx_services,
    pick_omlx_coordinator,
    plan_cluster_sharding,
    plan_sanctum_mlx_pipeline,
    probe_tb5_tcp,
    resolve_ds4_server_bin,
    resolve_omlx_python,
    resolve_sanctum_mlx_bin,
    run_live_tb5_bench,
    save_cluster_state,
    stop_tb5_cluster,
    tb5_cluster_lock,
    unpark_local_mlx_services,
    validate_tb5_peer_host,
    wait_for_heavy_builds,
)

console = Console()
tb5_app = typer.Typer(
    name="tb5",
    help="Thunderbolt 5 Cluster Mode: 2 Macs with one cable share their memory for a large model.",
    no_args_is_help=True,
)
tb5_auto_app = typer.Typer(
    name="auto",
    help="Background job: start the shared model (:31337) when the Thunderbolt 5 cable connects.",
    no_args_is_help=True,
)
tb5_app.add_typer(tb5_auto_app, name="auto")


def _sanctum_home() -> Path:
    return Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))


def _require_valid_peer(peer: str) -> str:
    try:
        return validate_tb5_peer_host(peer)
    except ValueError as exc:
        console.print(f"[red]Invalid --peer host:[/] {exc}")
        raise typer.Exit(code=int(ExitCode.USER_ERROR)) from exc


def _stage_local_run_file(filename: str, content: str) -> Path:
    """Atomically stage ``filename`` inside a private ``0700`` ``run/tb5`` subdir (mode ``0600``).

    Never ``chmod`` the parent ``~/.sanctum/run`` directory because shared daemons such as
    ``sanctum-force-flow`` (UID ``sanctum``) depend on its ``0770`` group permissions.
    """
    if "/" in filename or filename in ("", ".", ".."):
        msg = f"invalid TB5 run filename: {filename!r}"
        raise ValueError(msg)
    run_parent = _sanctum_home() / "run"
    if run_parent.is_symlink():
        msg = f"refusing symlinked TB5 run parent directory: {run_parent}"
        raise RuntimeError(msg)
    run_parent.mkdir(parents=True, exist_ok=True)

    run_dir = run_parent / "tb5"
    if run_dir.is_symlink():
        msg = f"refusing symlinked TB5 run directory: {run_dir}"
        raise RuntimeError(msg)
    run_dir.mkdir(mode=0o700, exist_ok=True)
    run_dir.chmod(0o700)

    target = run_dir / filename
    if target.is_symlink():
        msg = f"refusing symlinked TB5 run target: {target}"
        raise RuntimeError(msg)

    tmp_file = run_dir / f".{filename}.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_file, flags, 0o600)
    try:
        data = content.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp_file.unlink(missing_ok=True)
        raise
    os.close(fd)
    tmp_file.replace(target)
    return target


def _stage_local_runner(runner_src: str) -> Path:
    """Atomically stage ``omlx_tb5_runner.py`` inside ``~/.sanctum/run/tb5``."""
    return _stage_local_run_file("omlx_tb5_runner.py", runner_src)


def _stage_remote_run_file(coord_target: str, filename: str, content: str) -> None:
    """Atomically stage ``~/.sanctum/run/tb5/<filename>`` on ``coord_target`` (0700/0600)."""
    if "/" in filename or filename in ("", ".", "..") or not all(
        c.isalnum() or c in "._-" for c in filename
    ):
        msg = f"invalid TB5 remote run filename: {filename!r}"
        raise ValueError(msg)
    clean_target = validate_tb5_peer_host(coord_target)
    stage_script = (
        'set -eu; umask 077; '
        'p="$HOME/.sanctum/run"; '
        '[ ! -L "$p" ] || exit 1; '
        'mkdir -p "$p"; '
        'd="$p/tb5"; '
        '[ ! -L "$d" ] || exit 1; '
        'mkdir -m 700 -p "$d"; chmod 700 "$d"; '
        f'f="$d/{filename}"; '
        '[ ! -L "$f" ] || exit 1; '
        f't="$d/.{filename}.$$.tmp"; '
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
        input=content,
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )


def _stage_remote_runner(coord_target: str, runner_src: str) -> None:
    """Atomically stage ``~/.sanctum/run/tb5/omlx_tb5_runner.py`` on ``coord_target`` (0700/0600)."""
    _stage_remote_run_file(coord_target, "omlx_tb5_runner.py", runner_src)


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
    autodock = load_autodock_state()

    out: dict[str, Any] = {
        "ok": link.bridge_up and len(nodes) >= 2,
        "link": link.to_dict(),
        "nodes": [n.to_dict() for n in nodes],
        "plan": plan_dict,
        "tcp_probe": tcp_res,
        "cluster_state": state,
        "autodock": autodock,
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
    ad_enabled = bool(autodock.get("enabled", True))
    ad_phase = str(autodock.get("phase") or "idle")
    ad_reason = str(autodock.get("last_reason") or "")
    ad_line = (
        f"[bold green]ON[/] (phase={ad_phase}" + (f" · {ad_reason}" if ad_reason else "") + ")"
        if ad_enabled
        else "[dim]OFF[/]"
    )
    console.print(
        Panel.fit(
            f"Bridge:      {'[green]ACTIVE[/]' if link.bridge_up else '[red]DOWN[/]'} · "
            f"{link.local_ip} <-> {link.peer_ip} · [bold]{link.link_speed_gbps} Gb/s[/]\n"
            f"RDMA/JACCL:  {rdma_str}\n"
            f"Active Run:  {active_line}\n"
            f"Auto-Dock:   {ad_line}",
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


@tb5_app.command("up", help="Start the shared model (:31337) on the other Mac (ds4) or on both Macs.")
def tb5_up(
    model: Annotated[
        str | None,
        typer.Option("--model", help="GGUF/HF model path (defaults to DeepSeek-V4.1-Flash-1214 Q2 for ds4, GLM-5.3-Flash for sanctum-mlx/omlx)."),
    ] = None,
    engine: Annotated[
        ClusterEngine | None,
        typer.Option(
            "--engine",
            help="Runtime engine: ds4 (the model runs on the other Mac only), sanctum-mlx (on both "
            "Macs), omlx, or mlx-lm.",
        ),
    ] = None,
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    mode: Annotated[
        ClusterMode | None,
        typer.Option("--mode", help="pipeline (uses the memory of both Macs) or tensor."),
    ] = None,
    backend: Annotated[ClusterBackend | None, typer.Option("--backend", help="ring or jaccl.")] = None,
    port: Annotated[int, typer.Option("--port", help="Local OpenAI server port.")] = DEFAULT_CLUSTER_PORT,
    ctx: Annotated[
        int,
        typer.Option("--ctx", help="Context window tokens (--engine ds4)."),
    ] = DEFAULT_DS4_CTX,
    ssd_streaming: Annotated[
        bool,
        typer.Option("--ssd-streaming/--no-ssd-streaming", help="Enable bounded SSD expert streaming (--engine ds4)."),
    ] = True,
    vision: Annotated[
        str | None,
        typer.Option("--vision", help="Optional vision encoder GGUF path (--engine ds4; auto-uses 1214 Vision if present)."),
    ] = None,
    steering_file: Annotated[
        str | None,
        typer.Option(
            "--steering-file",
            help="Directional steering .f32 file (--engine ds4; auto-uses 1214 Heretic vector if present, 'none' disables).",
        ),
    ] = None,
    steering_ffn: Annotated[
        float,
        typer.Option("--steering-ffn", help="FFN steering weight when --steering-file is active (--engine ds4)."),
    ] = DEFAULT_DS4_STEERING_FFN,
    mtp: Annotated[
        bool,
        typer.Option("--mtp/--no-mtp", help="Enable Lightning MTP speculative decoding (--engine sanctum-mlx/omlx)."),
    ] = True,
    mtp_depth: Annotated[
        int,
        typer.Option("--mtp-depth", help="Lightning MTP draft depth (1-4, --engine sanctum-mlx/omlx)."),
    ] = 3,
    memory_guard_tier: Annotated[
        str,
        typer.Option("--memory-guard-tier", help="oMLX memory guard tier (balanced or aggressive)."),
    ] = "aggressive",
    park_local_mlx: Annotated[
        bool | None,
        typer.Option("--park-local-mlx/--keep-local-mlx", help="Park local hub MLX daemons (defaults to off for ds4 tandem, on for 2-Mac engines)."),
    ] = None,
    park_all: Annotated[
        bool,
        typer.Option(
            "--park-all",
            help="Also stop speech, the small helper model and the GitHub Actions runners of this Mac.",
        ),
    ] = False,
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
    if engine is None:
        if model is None or model.endswith(".gguf") or "deepseek-v4.1" in model.lower():
            engine = ClusterEngine.DS4
        elif "GLM-5.3" in model or "glm5" in model.lower():
            engine = ClusterEngine.SANCTUM_MLX
        else:
            engine = ClusterEngine.MLX_LM
    effective_park_local = (engine != ClusterEngine.DS4) if park_local_mlx is None else park_local_mlx
    if engine == ClusterEngine.DS4:
        resolved_model: str | None = model or DEFAULT_DS4_MODEL
    elif engine in (ClusterEngine.SANCTUM_MLX, ClusterEngine.OMLX):
        resolved_model = model or DEFAULT_OMLX_MODEL
    else:
        resolved_model = model
    if not resolved_model:
        console.print("[red]--model is required for --engine mlx-lm (or pass --engine ds4 / sanctum-mlx).[/]")
        raise typer.Exit(code=int(ExitCode.USER_ERROR))

    if not dry_run:
        existing = load_cluster_state()
        if is_cluster_process_alive(existing):
            existing_pid = int(existing.get("pid") or 0)
            ep = existing.get("endpoint") or f"http://127.0.0.1:{existing.get('port', DEFAULT_CLUSTER_PORT)}/v1"
            console.print(
                f"[yellow]TB5 cluster already active (PID {existing_pid}) at {ep}. "
                f"Run `sanctum hive tb5 down` first.[/]"
            )
            raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
        if not ignore_ci and engine != ClusterEngine.DS4:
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
    if not dry_run and not link.bridge_up:
        console.print(
            "[red]Thunderbolt 5 bridge (bridge0) is inactive — refusing cluster launch over Tailscale.[/]"
        )
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))

    plan = plan_cluster_sharding(nodes, mode=mode, backend=backend or link.recommended_backend)
    state_dir = Path.home() / ".sanctum" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    if engine == ClusterEngine.DS4:
        _run_ds4_up(
            model=resolved_model,
            peer=peer,
            nodes=nodes,
            plan=plan,
            port=port,
            ctx=ctx,
            ssd_streaming=ssd_streaming,
            vision=vision,
            steering_file=steering_file,
            steering_ffn=steering_ffn,
            park_local_mlx=effective_park_local,
            park_all=park_all,
            dry_run=dry_run,
            json_output=json_output,
        )
        return

    if engine == ClusterEngine.SANCTUM_MLX:
        _run_sanctum_mlx_up(
            model=resolved_model,
            peer=peer,
            nodes=nodes,
            plan=plan,
            port=port,
            mtp=mtp,
            mtp_depth=mtp_depth,
            park_local_mlx=effective_park_local,
            park_all=park_all,
            dry_run=dry_run,
            json_output=json_output,
        )
        return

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
            park_local_mlx=effective_park_local,
            park_all=park_all,
            dry_run=dry_run,
            json_output=json_output,
        )
        return

    park_local_mlx = effective_park_local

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
    clear_manual_pause()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    loaded_labels: list[str] = []
    parked: list[str] = []
    lease_acquired = False
    try:
        with tb5_cluster_lock():
            existing = load_cluster_state()
            if is_cluster_process_alive(existing):
                existing_pid = int(existing.get("pid") or 0)
                console.print(
                    f"[yellow]TB5 cluster already active (PID {existing_pid}). "
                    f"Run `sanctum hive tb5 down` first.[/]"
                )
                raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
            loaded_labels = (
                list_loaded_local_park_labels(include_batch_isolation=park_all) if park_local_mlx else []
            )
            if park_local_mlx:
                # Write pre-park lease BEFORE bootout (only currently-loaded jobs) so Castellan never races.
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": engine.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": loaded_labels,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
                lease_acquired = True
            parked = park_local_mlx_services(loaded_labels) if park_local_mlx else []
            if park_local_mlx:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": engine.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": parked,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )

        log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
        with tb5_cluster_lock():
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
            lease_acquired = True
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
        if proc.poll() is not None:
            with tb5_cluster_lock():
                save_cluster_state({"active": False, "engine": engine.value, "stopped_at": datetime.now(UTC).isoformat()})
            if parked:
                unpark_local_mlx_services(parked)
                parked = []
    except typer.Exit:
        raise
    except BaseException:
        if lease_acquired:
            with tb5_cluster_lock():
                save_cluster_state({"active": False, "engine": engine.value, "stopped_at": datetime.now(UTC).isoformat()})
            to_wake = parked or loaded_labels
            if to_wake:
                unpark_local_mlx_services(to_wake)
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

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


def _remote_safe_model_expr(model: str) -> str:
    """Quote ``model`` safely for POSIX SSH execution while preserving ``~/`` expansion."""
    if model.startswith("~/"):
        return '"$HOME"/' + shlex.quote(model[2:])
    if model == "~":
        return '"$HOME"'
    return shlex.quote(model)


def _direct_tb5_ssh_opts(ssh_target: str, tb5_ip: str) -> list[str]:
    """Return SSH overrides anchoring a loopback tunnel directly to the 80 Gb/s TB5 ``10.0.5.x`` IP."""
    if not tb5_ip or tb5_ip.startswith("127."):
        return []
    res_g = subprocess.run(
        ["ssh", "-G", "--", ssh_target],
        capture_output=True,
        text=True,
        check=False,
    )
    if res_g.returncode != 0:
        return []
    ssh_host = ""
    for raw_line in res_g.stdout.splitlines():
        if raw_line.startswith("hostname "):
            ssh_host = raw_line.split(" ", 1)[1].strip()
            break
    if not ssh_host:
        return []
    return [
        "-o",
        "ProxyCommand=none",
        "-o",
        f"HostName={tb5_ip}",
        "-o",
        f"HostKeyAlias={ssh_host}",
    ]


def _run_ds4_up(
    *,
    model: str,
    peer: str,
    nodes: list[Any],
    plan: Any,
    port: int,
    ctx: int,
    ssd_streaming: bool,
    vision: str | None,
    steering_file: str | None,
    steering_ffn: float,
    park_local_mlx: bool,
    park_all: bool = False,
    dry_run: bool = False,
    json_output: bool = False,
) -> None:
    """Launch DwarfStar ``ds4-server`` solely on the largest-RAM TB5 peer in tandem mode.

    Uses zero hub RAM so local ``:1337`` (Arete/Cilghal) and ``:3301`` (Qui-Gon/Forge) stay
    live 24/7 while ``:31337`` serves DeepSeek-V4.1-Flash-1214 over a loopback-only TB5 SSH tunnel.
    """
    if port < 1024 or port > 65535:
        console.print(f"[red]Invalid --port {port} (expected 1024..65535).[/]")
        raise typer.Exit(code=int(ExitCode.USER_ERROR))
    clean_ctx = max(4096, int(ctx))

    coordinator, _ordered = pick_omlx_coordinator(nodes)
    local_bin = resolve_ds4_server_bin(None)
    peer_bin = resolve_ds4_server_bin(peer)
    remote_guard_expr = '"$HOME"/.sanctum/run/tb5/sanctum_mlx_peer_guard.sh'
    local_model = str(Path(model).expanduser())
    remote_model_expr = _remote_safe_model_expr(model)
    vision_candidate = vision if vision is not None else DEFAULT_DS4_VISION_MODEL
    if steering_file is None:
        steering_candidate: str | None = DEFAULT_DS4_STEERING_FILE
    elif steering_file.strip().lower() in ("", "none", "off", "false"):
        steering_candidate = None
    else:
        steering_candidate = steering_file.strip()
    coord_target = "127.0.0.1" if coordinator.is_local else validate_tb5_peer_host(coordinator.ssh_target)

    ssh_keepalive = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        "--",
    ]

    if coordinator.is_local:
        server_cmd = [
            local_bin,
            "-m",
            local_model,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--ctx",
            str(clean_ctx),
            "--kv-disk-dir",
            str(Path.home() / ".ds4" / "server-kv"),
            "--kv-disk-space-mb",
            "8192",
        ]
        if ssd_streaming:
            server_cmd.append("--ssd-streaming")
        if vision_candidate and Path(vision_candidate).expanduser().is_file():
            server_cmd.extend(["--vision", str(Path(vision_candidate).expanduser())])
        if steering_candidate and Path(steering_candidate).expanduser().is_file():
            server_cmd.extend(
                [
                    "--dir-steering-file",
                    str(Path(steering_candidate).expanduser()),
                    "--dir-steering-ffn",
                    f"{steering_ffn:g}",
                ]
            )
    else:
        ds4_args = [
            f'"{peer_bin}"',
            "-m",
            remote_model_expr,
            "--host",
            "127.0.0.1",
            "--port",
            str(int(port)),
            "--ctx",
            str(clean_ctx),
            "--kv-disk-dir",
            '"$HOME"/.ds4/server-kv',
            "--kv-disk-space-mb",
            "8192",
        ]
        if ssd_streaming:
            ds4_args.append("--ssd-streaming")
        optional_clauses: list[str] = []
        if vision_candidate:
            vision_expr = _remote_safe_model_expr(vision_candidate)
            optional_clauses.append(f'if [ -f {vision_expr} ]; then set -- "$@" --vision {vision_expr}; fi')
        if steering_candidate:
            steering_expr = _remote_safe_model_expr(steering_candidate)
            optional_clauses.append(
                f'if [ -f {steering_expr} ]; then set -- "$@" --dir-steering-file {steering_expr} '
                f"--dir-steering-ffn {shlex.quote(f'{steering_ffn:g}')}; fi"
            )
        base_set = (
            f"set -- /bin/sh {remote_guard_expr} --bridge bridge0 "
            f'--lock-file "$HOME"/.sanctum/state/cathedral-tb5-ds4.lock -- '
            f"{' '.join(ds4_args)}"
        )
        clause_chain = "; ".join([base_set, *optional_clauses, 'exec "$@"'])
        remote_server_script = f'mkdir -p "$HOME"/.ds4/server-kv && {clause_chain}'
        server_cmd = [*ssh_keepalive, coord_target, remote_server_script]

    if dry_run:
        payload = {
            "ok": True,
            "dry_run": True,
            "engine": ClusterEngine.DS4.value,
            "mode": "single-peer",
            "model": model,
            "vision": vision_candidate,
            "ctx": clean_ctx,
            "ssd_streaming": ssd_streaming,
            "steering_file": steering_candidate,
            "steering_ffn": steering_ffn if steering_candidate else None,
            "coordinator": coordinator.name,
            "local_tunnel_port": port,
            "plan": plan.to_dict(),
            "server_command": server_cmd,
            "park_local_mlx": park_local_mlx,
            "parked_services": [],
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            console.print(
                f"[cyan]Dry-run ds4 TB5 tandem:[/] host={coordinator.name} model={model} "
                f"ctx={clean_ctx} ssd_streaming={ssd_streaming} park_local_mlx={park_local_mlx} "
                f"→ http://127.0.0.1:{port}/v1"
            )
        return

    if not coordinator.is_local:
        _stage_remote_run_file(coord_target, "sanctum_mlx_peer_guard.sh", build_sanctum_mlx_peer_guard_script())

    clear_manual_pause()
    t0 = time.monotonic()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    loaded_labels: list[str] = []
    parked: list[str] = []
    server_proc: subprocess.Popen[Any] | None = None
    tunnel_proc: subprocess.Popen[Any] | None = None
    lease_acquired = False
    try:
        with tb5_cluster_lock():
            existing = load_cluster_state()
            if is_cluster_process_alive(existing):
                existing_pid = int(existing.get("pid") or 0)
                console.print(
                    f"[yellow]TB5 cluster already active (PID {existing_pid}). "
                    f"Run `sanctum hive tb5 down` first.[/]"
                )
                raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
            loaded_labels = (
                list_loaded_local_park_labels(include_batch_isolation=park_all) if park_local_mlx else []
            )
            if park_local_mlx:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.DS4.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": loaded_labels,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
                lease_acquired = True
                parked = park_local_mlx_services(loaded_labels)
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.DS4.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": parked,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
            else:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.DS4.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": [],
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
                lease_acquired = True

        log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log_fh:
            server_proc = subprocess.Popen(
                server_cmd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        if not coordinator.is_local:
            tunnel_cmd = [
                "ssh",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "IPQoS=lowdelay",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=4",
                *_direct_tb5_ssh_opts(coord_target, coordinator.tb5_ip),
                "-L",
                f"127.0.0.1:{port}:127.0.0.1:{port}",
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
        endpoint_ready = False
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            if server_proc.poll() is not None:
                break
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                break
            try:
                r = httpx.get(f"{local_endpoint}/models", timeout=2.0, follow_redirects=False)
                if r.status_code == 200:
                    endpoint_ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1.5)

        if server_proc.poll() is not None:
            raise RuntimeError(f"ds4-server TB5 process exited early (rc={server_proc.returncode}; see {log_path})")
        if tunnel_proc is not None and tunnel_proc.poll() is not None:
            raise RuntimeError(f"ds4-server TB5 SSH tunnel to :{port} exited early (rc={tunnel_proc.returncode})")
        if not endpoint_ready:
            raise RuntimeError(f"ds4-server TB5 endpoint {local_endpoint}/models did not respond 200 within 240s")

        boot_sec = round(time.monotonic() - t0, 2)
        with tb5_cluster_lock():
            save_cluster_state(
                {
                    "active": True,
                    "phase": "running",
                    "engine": ClusterEngine.DS4.value,
                    "mode": "single-peer",
                    "backend": "tb5-ssh",
                    "pid": server_proc.pid,
                    "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                    "coordinator": coordinator.name,
                    "remote_port": port,
                    "port": port,
                    "endpoint": local_endpoint,
                    "model": model,
                    "vision": vision_candidate,
                    "steering_file": steering_candidate,
                    "steering_ffn": steering_ffn if steering_candidate else None,
                    "ctx": clean_ctx,
                    "ssd_streaming": ssd_streaming,
                    "boot_sec": boot_sec,
                    "peer_host": peer,
                    "parked_services": parked,
                    "started_at": datetime.now(UTC).isoformat(),
                    "log_path": str(log_path),
                }
            )
    except typer.Exit:
        raise
    except BaseException:
        if lease_acquired:
            to_wake = parked or loaded_labels
            with tb5_cluster_lock():
                save_cluster_state(
                    {
                        "active": False,
                        "engine": ClusterEngine.DS4.value,
                        "pid": server_proc.pid if server_proc else None,
                        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                        "peer_host": peer,
                        "parked_services": to_wake,
                    }
                )
            stop_tb5_cluster(unpark_local=bool(to_wake))
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

    out = {
        "ok": True,
        "ready": endpoint_ready,
        "engine": ClusterEngine.DS4.value,
        "mode": "single-peer",
        "pid": server_proc.pid,
        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
        "coordinator": coordinator.name,
        "endpoint": local_endpoint,
        "model": model,
        "vision": vision_candidate,
        "steering_file": steering_candidate,
        "steering_ffn": steering_ffn if steering_candidate else None,
        "ctx": clean_ctx,
        "ssd_streaming": ssd_streaming,
        "boot_sec": boot_sec,
        "parked_services": parked,
        "log_path": str(log_path),
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return
    console.print(
        f"[green]✓[/] ds4 TB5 Tandem LIVE in [bold]{boot_sec}s[/] "
        f"(host={coordinator.name}, ctx={clean_ctx}, ssd_streaming={ssd_streaming}, "
        f"parked={len(parked)}) → [bold]{local_endpoint}[/] (logs: {log_path})"
    )


def _run_sanctum_mlx_up(
    *,
    model: str,
    peer: str,
    nodes: list[Any],
    plan: Any,
    port: int,
    mtp: bool,
    mtp_depth: int,
    park_local_mlx: bool,
    park_all: bool = False,
    dry_run: bool = False,
    json_output: bool = False,
) -> None:
    """Launch a 2-Mac native Rust ``sanctum-mlx`` unequal pipeline with Lightning MTP."""
    if port < 1024 or port > 65535:
        console.print(f"[red]Invalid --port {port} (expected 1024..65535).[/]")
        raise typer.Exit(code=int(ExitCode.USER_ERROR))
    clean_mtp_depth = max(1, min(4, int(mtp_depth)))

    splan = plan_sanctum_mlx_pipeline(nodes, model_path=model)
    coordinator = splan["coordinator"]
    worker = splan["worker"]
    ordered = splan["ordered_nodes"]
    coord_range = str(splan["coord_layer_range"])
    worker_range = str(splan["worker_layer_range"])
    ring_hostfile = splan["ring_hostfile"]

    local_bin = resolve_sanctum_mlx_bin(None)
    peer_bin = resolve_sanctum_mlx_bin(peer)
    ring_port = int(splan.get("ring_base_port") or 32323)
    ring_ports_arg = f"{ring_port},{ring_port + 1}"
    local_hf_path = _sanctum_home() / "run" / "tb5" / "sanctum_mlx_hostfile.json"
    remote_hf_expr = '"$HOME"/.sanctum/run/tb5/sanctum_mlx_hostfile.json'
    remote_guard_expr = '"$HOME"/.sanctum/run/tb5/sanctum_mlx_peer_guard.sh'
    local_model = str(Path(model).expanduser())
    remote_model_expr = _remote_safe_model_expr(model)

    coord_target = "127.0.0.1" if coordinator.is_local else validate_tb5_peer_host(coordinator.ssh_target)
    worker_target = "127.0.0.1" if worker.is_local else validate_tb5_peer_host(worker.ssh_target)

    ssh_keepalive = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        "--",
    ]

    if coordinator.is_local:
        coord_cmd = [
            local_bin,
            "--model",
            local_model,
            "--layer-range",
            coord_range,
            "--distributed-backend",
            "ring",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--temp",
            "0.4",
            "--top-p",
            "1.0",
            "--metal-cache-limit-mb",
            "1024",
            "--prompt-cache-slots",
            "2",
        ]
        coord_env: dict[str, str] | None = {
            **os.environ,
            "MLX_RANK": "0",
            "MLX_HOSTFILE": str(local_hf_path),
            "SANCTUM_MLX_LABEL": "tb5",
            "SANCTUM_MLX_NATIVE_MTP": "1" if mtp else "0",
            "SANCTUM_MLX_MTP_DEPTH": str(clean_mtp_depth),
        }
    else:
        remote_coord_script = (
            f"MLX_RANK=0 MLX_HOSTFILE={remote_hf_expr} "
            f"SANCTUM_MLX_LABEL=tb5 "
            f"SANCTUM_MLX_NATIVE_MTP={'1' if mtp else '0'} "
            f"SANCTUM_MLX_MTP_DEPTH={clean_mtp_depth} "
            f"exec /bin/sh {remote_guard_expr} "
            f"--bridge bridge0 "
            f"--ring-ports {ring_ports_arg} "
            f'--lock-file "$HOME"/.sanctum/state/cathedral-tb5.lock '
            f"-- "
            f'"{peer_bin}" '
            f"--model {remote_model_expr} "
            f"--layer-range {shlex.quote(coord_range)} "
            f"--distributed-backend ring "
            f"--host 127.0.0.1 --port {int(port)} "
            f"--temp 0.4 --top-p 1.0 "
            f"--metal-cache-limit-mb 1024 --prompt-cache-slots 2"
        )
        coord_cmd = [*ssh_keepalive, coord_target, remote_coord_script]
        coord_env = None

    if worker.is_local:
        worker_cmd = [
            local_bin,
            "--model",
            local_model,
            "--layer-range",
            worker_range,
            "--distributed-backend",
            "ring",
            "--metal-cache-limit-mb",
            "512",
        ]
        worker_env: dict[str, str] | None = {
            **os.environ,
            "MLX_RANK": "1",
            "MLX_HOSTFILE": str(local_hf_path),
            "SANCTUM_MLX_LABEL": "tb5",
        }
    else:
        remote_worker_script = (
            f"MLX_RANK=1 MLX_HOSTFILE={remote_hf_expr} "
            f"SANCTUM_MLX_LABEL=tb5 "
            f"exec /bin/sh {remote_guard_expr} "
            f"--bridge bridge0 "
            f"--ring-ports {ring_ports_arg} "
            f'--lock-file "$HOME"/.sanctum/state/cathedral-tb5-rank1.lock '
            f"-- "
            f'"{peer_bin}" '
            f"--model {remote_model_expr} "
            f"--layer-range {shlex.quote(worker_range)} "
            f"--distributed-backend ring "
            f"--metal-cache-limit-mb 512"
        )
        worker_cmd = [*ssh_keepalive, worker_target, remote_worker_script]
        worker_env = None

    if dry_run:
        payload = {
            "ok": True,
            "dry_run": True,
            "engine": ClusterEngine.SANCTUM_MLX.value,
            "model": model,
            "coordinator": coordinator.name,
            "worker": worker.name,
            "ordered_ranks": [n.name for n in ordered],
            "assignments": splan["assignments"],
            "ring_hostfile": ring_hostfile,
            "mtp": mtp,
            "mtp_depth": clean_mtp_depth if mtp else 0,
            "local_tunnel_port": port,
            "plan": plan.to_dict(),
            "coord_command": coord_cmd,
            "worker_command": worker_cmd,
            "park_local_mlx": park_local_mlx,
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        else:
            console.print(
                f"[cyan]Dry-run sanctum-mlx TB5:[/] coordinator={coordinator.name} ({coord_range}) + "
                f"worker={worker.name} ({worker_range}) · mtp={mtp} (depth={clean_mtp_depth}) "
                f"→ http://127.0.0.1:{port}/v1"
            )
        return

    hostfile_src = json.dumps(ring_hostfile, indent=2) + "\n"
    _stage_local_run_file("sanctum_mlx_hostfile.json", hostfile_src)
    _stage_remote_run_file(peer, "sanctum_mlx_hostfile.json", hostfile_src)
    if not coordinator.is_local or not worker.is_local:
        _stage_remote_run_file(peer, "sanctum_mlx_peer_guard.sh", build_sanctum_mlx_peer_guard_script())

    clear_manual_pause()
    t0 = time.monotonic()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    loaded_labels: list[str] = []
    parked: list[str] = []
    coord_proc: subprocess.Popen[Any] | None = None
    worker_proc: subprocess.Popen[Any] | None = None
    tunnel_proc: subprocess.Popen[Any] | None = None
    lease_acquired = False
    try:
        with tb5_cluster_lock():
            existing = load_cluster_state()
            if is_cluster_process_alive(existing):
                existing_pid = int(existing.get("pid") or 0)
                console.print(
                    f"[yellow]TB5 cluster already active (PID {existing_pid}). "
                    f"Run `sanctum hive tb5 down` first.[/]"
                )
                raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
            loaded_labels = (
                list_loaded_local_park_labels(include_batch_isolation=park_all) if park_local_mlx else []
            )
            if park_local_mlx:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.SANCTUM_MLX.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": loaded_labels,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
                lease_acquired = True
            parked = park_local_mlx_services(loaded_labels) if park_local_mlx else []
            if park_local_mlx:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.SANCTUM_MLX.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": parked,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
        if parked:
            time.sleep(2.0)

        log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log_fh:
            # 1. Start Rank 0 (coordinator) first: MLX `RingGroup` Rank 0 blocks in
            #    `accept(127.0.0.1:ring_port)` with no timeout before dialing Rank 1.
            coord_proc = subprocess.Popen(
                coord_cmd,
                env=coord_env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            lease_acquired = True

        # Wait until Rank 0's loopback ring listener is bound (via `lsof` — never a
        # TCP probe, which would consume MLX's single-shot `accept()`).
        listen_deadline = time.monotonic() + 20.0
        while time.monotonic() < listen_deadline:
            if coord_proc.poll() is not None:
                break
            probe_listen_cmd = (
                ["/usr/sbin/lsof", "-nP", f"-iTCP:{ring_port}", "-sTCP:LISTEN"]
                if coordinator.is_local
                else [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    "--",
                    coord_target,
                    f"/usr/sbin/lsof -nP -iTCP:{ring_port} -sTCP:LISTEN",
                ]
            )
            res_listen = subprocess.run(probe_listen_cmd, capture_output=True, text=True, check=False)
            if res_listen.returncode == 0 and f":{ring_port}" in res_listen.stdout:
                break
            time.sleep(0.25)

        # 2. Bridge loopback ring + HTTP ports directly over the 80 Gb/s TB5 kernel
        #    socket (`10.0.5.x`, `IPQoS=lowdelay` -> `TCP_NODELAY=1`, bypassing any
        #    `ProxyCommand` `nc` pipe while preserving strict `HostKeyAlias` verification)
        #    so neither Mac exposes non-loopback ports or hits macOS `socketfilterfw`.
        if not coordinator.is_local:
            tunnel_cmd = [
                "ssh",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "IPQoS=lowdelay",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=4",
                *_direct_tb5_ssh_opts(coord_target, coordinator.tb5_ip),
                "-L",
                f"127.0.0.1:{port}:127.0.0.1:{port}",
                "-L",
                f"127.0.0.1:{ring_port}:127.0.0.1:{ring_port}",
                "-R",
                f"127.0.0.1:{ring_port + 1}:127.0.0.1:{ring_port + 1}",
                "--",
                coord_target,
            ]
        elif not worker.is_local:
            tunnel_cmd = [
                "ssh",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "IPQoS=lowdelay",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=4",
                *_direct_tb5_ssh_opts(worker_target, worker.tb5_ip),
                "-R",
                f"127.0.0.1:{ring_port}:127.0.0.1:{ring_port}",
                "-L",
                f"127.0.0.1:{ring_port + 1}:127.0.0.1:{ring_port + 1}",
                "--",
                worker_target,
            ]
        else:
            tunnel_cmd = []

        if tunnel_cmd:
            tunnel_proc = subprocess.Popen(
                tunnel_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            local_fwd_port = ring_port if not coordinator.is_local else (ring_port + 1)
            fwd_deadline = time.monotonic() + 10.0
            while time.monotonic() < fwd_deadline:
                if tunnel_proc.poll() is not None:
                    break
                res_fwd = subprocess.run(
                    ["/usr/sbin/lsof", "-nP", f"-iTCP:{local_fwd_port}", "-sTCP:LISTEN"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if res_fwd.returncode == 0 and f":{local_fwd_port}" in res_fwd.stdout:
                    break
                time.sleep(0.15)

        # 3. Start Rank 1 (worker): connects `127.0.0.1:ring_port` -> Rank 0 and accepts
        #    `127.0.0.1:(ring_port + 1)` <- Rank 0 immediately.
        with log_path.open("a", encoding="utf-8") as log_fh:
            worker_proc = subprocess.Popen(
                worker_cmd,
                env=worker_env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        lease_acquired = True

        local_endpoint = f"http://127.0.0.1:{port}/v1"
        endpoint_ready = False
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            if coord_proc.poll() is not None or worker_proc.poll() is not None:
                break
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                break
            try:
                r = httpx.get(f"{local_endpoint}/models", timeout=2.0, follow_redirects=False)
                if r.status_code == 200:
                    endpoint_ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1.5)

        if coord_proc.poll() is not None:
            raise RuntimeError(f"sanctum-mlx TB5 coordinator exited early (rc={coord_proc.returncode}; see {log_path})")
        if worker_proc.poll() is not None:
            raise RuntimeError(f"sanctum-mlx TB5 worker exited early (rc={worker_proc.returncode}; see {log_path})")
        if tunnel_proc is not None and tunnel_proc.poll() is not None:
            raise RuntimeError(f"sanctum-mlx TB5 SSH tunnel to :{port} exited early (rc={tunnel_proc.returncode})")
        if not endpoint_ready:
            raise RuntimeError(f"sanctum-mlx TB5 endpoint {local_endpoint}/models did not respond 200 within 240s")

        boot_sec = round(time.monotonic() - t0, 2)
        mtp_info = {"active": bool(mtp), "depth": clean_mtp_depth if mtp else 0, "engine": "sanctum-mlx"}
        with tb5_cluster_lock():
            save_cluster_state(
                {
                    "active": True,
                    "phase": "running",
                    "engine": ClusterEngine.SANCTUM_MLX.value,
                    "pid": coord_proc.pid,
                    "worker_pid": worker_proc.pid,
                    "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                    "coordinator": coordinator.name,
                    "worker": worker.name,
                    "remote_port": port,
                    "port": port,
                    "endpoint": local_endpoint,
                    "model": model,
                    "boot_sec": boot_sec,
                    "lightning_mtp": mtp_info,
                    "assignments": splan["assignments"],
                    "mode": ClusterMode.PIPELINE.value,
                    "backend": "ring",
                    "peer_host": peer,
                    "parked_services": parked,
                    "started_at": datetime.now(UTC).isoformat(),
                    "log_path": str(log_path),
                }
            )
    except typer.Exit:
        raise
    except BaseException:
        if lease_acquired:
            to_wake = parked or loaded_labels
            with tb5_cluster_lock():
                save_cluster_state(
                    {
                        "active": False,
                        "engine": ClusterEngine.SANCTUM_MLX.value,
                        "pid": coord_proc.pid if coord_proc else None,
                        "worker_pid": worker_proc.pid if worker_proc else None,
                        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                        "peer_host": peer,
                        "parked_services": to_wake,
                    }
                )
            stop_tb5_cluster(unpark_local=bool(to_wake))
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

    out = {
        "ok": True,
        "ready": endpoint_ready,
        "engine": ClusterEngine.SANCTUM_MLX.value,
        "pid": coord_proc.pid,
        "worker_pid": worker_proc.pid,
        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
        "coordinator": coordinator.name,
        "worker": worker.name,
        "endpoint": local_endpoint,
        "model": model,
        "boot_sec": boot_sec,
        "lightning_mtp": mtp_info,
        "assignments": splan["assignments"],
        "parked_services": parked,
        "log_path": str(log_path),
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return
    console.print(
        f"[green]✓[/] sanctum-mlx TB5 Cluster LIVE in [bold]{boot_sec}s[/] "
        f"(coordinator={coordinator.name} [{coord_range}], worker={worker.name} [{worker_range}], "
        f"MTP={'ON' if mtp else 'OFF'}) → [bold]{local_endpoint}[/] (logs: {log_path})"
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
    park_all: bool = False,
    dry_run: bool = False,
    json_output: bool = False,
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
    local_runner_path = _sanctum_home() / "run" / "tb5" / "omlx_tb5_runner.py"
    remote_runner = "$HOME/.sanctum/run/tb5/omlx_tb5_runner.py"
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
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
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

    clear_manual_pause()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise SystemExit(143)

    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    loaded_labels: list[str] = []
    parked: list[str] = []
    managed_settings: list[str] = []
    proc: subprocess.Popen[Any] | None = None
    tunnel_proc: subprocess.Popen[Any] | None = None
    ready_payload: dict[str, Any] | None = None
    lease_acquired = False
    try:
        with tb5_cluster_lock():
            existing = load_cluster_state()
            if is_cluster_process_alive(existing):
                existing_pid = int(existing.get("pid") or 0)
                console.print(
                    f"[yellow]TB5 cluster already active (PID {existing_pid}). "
                    f"Run `sanctum hive tb5 down` first.[/]"
                )
                raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))
            loaded_labels = (
                list_loaded_local_park_labels(include_batch_isolation=park_all) if park_local_mlx else []
            )
            if park_local_mlx:
                # Write pre-park lease BEFORE bootout (only currently-loaded jobs) so Castellan never races.
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.OMLX.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": loaded_labels,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
                lease_acquired = True
            parked = park_local_mlx_services(loaded_labels) if park_local_mlx else []
            if park_local_mlx:
                save_cluster_state(
                    {
                        "active": True,
                        "phase": "booting",
                        "engine": ClusterEngine.OMLX.value,
                        "pid": os.getpid(),
                        "peer_host": peer,
                        "parked_services": parked,
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                )
        if parked:
            time.sleep(2.0)

        managed_settings = _ensure_temp_omlx_settings(peer, memory_guard_tier)
        log_path = Path.home() / ".sanctum" / "logs" / "tb5-cluster.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_offset = log_path.stat().st_size if log_path.exists() else 0

        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(launch_cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
        lease_acquired = True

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
                "ServerAliveInterval=5",
                "-o",
                "ServerAliveCountMax=2",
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
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                break
            try:
                r = httpx.get(f"{local_endpoint}/models", timeout=2.0, follow_redirects=False)
                if r.status_code == 200:
                    endpoint_ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)

        if tunnel_proc is not None and tunnel_proc.poll() is not None:
            raise RuntimeError(f"oMLX TB5 SSH tunnel to :{port} exited early (rc={tunnel_proc.returncode})")
        if not endpoint_ready:
            raise RuntimeError(f"oMLX TB5 endpoint {local_endpoint}/models did not respond 200")

        with tb5_cluster_lock():
            save_cluster_state(
                {
                    "active": True,
                    "phase": "running",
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
    except typer.Exit:
        raise
    except BaseException:
        if lease_acquired:
            to_wake = parked or loaded_labels
            with tb5_cluster_lock():
                save_cluster_state(
                    {
                        "active": False,
                        "engine": ClusterEngine.OMLX.value,
                        "pid": proc.pid if proc else None,
                        "tunnel_pid": tunnel_proc.pid if tunnel_proc else None,
                        "peer_host": peer,
                        "parked_services": to_wake,
                        "omlx_temp_settings_hosts": managed_settings,
                    }
                )
            stop_tb5_cluster(unpark_local=bool(to_wake))
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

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
    from_autodock: Annotated[bool, typer.Option("--from-autodock", hidden=True)] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    # Latch manual-down pause BEFORE stopping so a concurrent Auto-Dock tick never races to reboot.
    if not from_autodock:
        latch_manual_down()
    res = stop_tb5_cluster(unpark_local=True)
    if json_output:
        print(json.dumps(res, indent=2))
        return
    woken = ", ".join(res.get("woken_services") or []) or "none needed"
    console.print(f"[green]✓[/] TB5 cluster stopped · woken local services: [bold]{woken}[/]")


def _kick_autodock_launchagent(enable: bool) -> str:
    plist = Path.home() / "Library" / "LaunchAgents" / f"{AUTODOCK_AGENT_LABEL}.plist"
    if not plist.is_file():
        return "plist_not_installed"
    domain = f"gui/{os.getuid()}"
    if enable:
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if boot.returncode != 0:
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"{domain}/{AUTODOCK_AGENT_LABEL}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        return "loaded"
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{AUTODOCK_AGENT_LABEL}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return "unloaded"


@tb5_auto_app.command(
    "on", help="Start the shared model when the cable connects (other Mac on power, its GPU idle)."
)
def tb5_auto_on(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = set_autodock_enabled(True)
    agent = _kick_autodock_launchagent(True)
    payload = {"ok": True, "enabled": True, "launchagent": agent, "state": state}
    if json_output:
        print(json.dumps(payload, indent=2))
        return
    console.print(f"[bold green]✓[/] TB5 Auto-Dock [bold]ON[/] (launchagent={agent}, port=:{DEFAULT_CLUSTER_PORT})")


@tb5_auto_app.command("off", help="Disable TB5 Auto-Dock (persists across reboots).")
def tb5_auto_off(
    stop: Annotated[bool, typer.Option("--stop", help="Also stop any currently running TB5 cluster.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = set_autodock_enabled(False)
    agent = _kick_autodock_launchagent(False)
    stopped: dict[str, Any] | None = None
    if stop:
        stopped = stop_tb5_cluster(unpark_local=True)
    payload = {"ok": True, "enabled": False, "launchagent": agent, "stopped": stopped, "state": state}
    if json_output:
        print(json.dumps(payload, indent=2))
        return
    console.print(f"[yellow]✓[/] TB5 Auto-Dock [bold]OFF[/] (launchagent={agent})")


@tb5_auto_app.command("resume", help="Clear manual-down pause latch and cooldown so Auto-Dock can engage now.")
def tb5_auto_resume(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = clear_manual_pause()
    payload = {"ok": True, "state": state}
    if json_output:
        print(json.dumps(payload, indent=2))
        return
    console.print("[green]✓[/] TB5 Auto-Dock pause latch cleared.")


@tb5_auto_app.command(
    "status", help="Show the state of Auto-Dock, the cable, and the check of the other Mac."
)
def tb5_auto_status(
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    peer_ip: Annotated[str, typer.Option("--peer-ip", help="TB5 IP of peer Mac.")] = DEFAULT_TB5_PEER_IP,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    peer = _require_valid_peer(peer)
    ad = load_autodock_state()
    cstate = load_cluster_state()
    carrier_up, peer_ping = probe_bridge_carrier(peer_ip=peer_ip)
    pre = probe_mbp_preflight(peer_host=peer) if (carrier_up and peer_ping) else None
    payload = {
        "autodock": ad,
        "cluster_state": cstate,
        "bridge_carrier": carrier_up,
        "peer_ping": peer_ping,
        "mbp_preflight": (
            {
                "ok": pre.ok,
                "reason": pre.reason,
                "ac_power": pre.ac_power,
                "awake": pre.awake,
                "wired_gib": pre.wired_gib,
                "avail_gib": pre.avail_gib,
                "busy_proc": pre.busy_proc,
            }
            if pre is not None
            else None
        ),
    }
    if json_output:
        print(json.dumps(payload, indent=2))
        return
    pre_str = (
        f"[green]READY[/] (AC={pre.ac_power}, awake={pre.awake}, wired={pre.wired_gib} GiB, avail={pre.avail_gib} GiB)"
        if (pre and pre.ok)
        else (f"[yellow]{pre.reason}[/]" if pre else "[dim]not probed (link down)[/]")
    )
    console.print(
        Panel.fit(
            f"Enabled:     {'[bold green]ON[/]' if ad.get('enabled', True) else '[dim]OFF[/]'}\n"
            f"Phase:       [bold]{ad.get('phase')}[/] ({ad.get('last_reason') or 'idle'})\n"
            f"Paused:      {ad.get('paused_until_undock', False)}\n"
            f"Bridge:      carrier={carrier_up} · tcp({peer_ip}:22)={peer_ping}\n"
            f"Other Mac:   {pre_str}\n"
            f"Cluster:     {'ACTIVE ' + str(cstate.get('endpoint')) if cstate.get('active') else 'idle'}",
            title="Sanctum TB5 Auto-Dock",
            border_style="cyan",
        )
    )


@tb5_auto_app.command("run", help="Run the TB5 Auto-Dock daemon loop (invoked by haus.sanctum.tb5-autodock).")
def tb5_auto_run(
    peer: Annotated[str, typer.Option("--peer", help="SSH host alias of TB5 peer Mac.")] = DEFAULT_TB5_PEER_HOST,
    peer_ip: Annotated[str, typer.Option("--peer-ip", help="TB5 IP of peer Mac.")] = DEFAULT_TB5_PEER_IP,
    port: Annotated[int, typer.Option("--port", help="Local port of the shared model.")] = DEFAULT_CLUSTER_PORT,
    poll_sec: Annotated[float, typer.Option("--poll-sec", help="Poll interval seconds.")] = DEFAULT_POLL_SEC,
    debounce_ticks: Annotated[
        int, typer.Option("--debounce-ticks", help="Consecutive ready ticks before launch.")
    ] = DEFAULT_DEBOUNCE_TICKS,
    once: Annotated[bool, typer.Option("--once", help="Run a single state-machine tick and exit.")] = False,
) -> None:
    peer = _require_valid_peer(peer)
    rc = run_autodock_loop(
        peer_host=peer,
        peer_ip=peer_ip,
        port=port,
        poll_sec=poll_sec,
        debounce_ticks=debounce_ticks,
        once=once,
    )
    raise typer.Exit(code=rc)
