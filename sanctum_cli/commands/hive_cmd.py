"""``sanctum hive`` — opt-in Sovereign Hive Pulse & public Hive statistics."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from sanctum_cli import hive_pulse
from sanctum_cli.commands.hive_swarm_cmd import swarm_app
from sanctum_cli.commands.hive_tb5_cmd import tb5_app

console = Console()
app = typer.Typer(
    name="hive",
    help="Opt-in Sovereign Hive counter, Seals, Compute Grid, and TB5 Cluster Mode.",
    no_args_is_help=True,
)
app.add_typer(swarm_app, name="swarm")
app.add_typer(tb5_app, name="tb5")


def _should_auto_open_crest() -> bool:
    """True only on an interactive local macOS desktop (never SSH, CI, or pytest)."""
    if platform.system() != "Darwin" or not shutil.which("open"):
        return False
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS") or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    return sys.stdout.isatty()


def _open_crest_svg(svg_path: str) -> bool:
    """Open the rendered Gold SVG Sovereign Crest cleanly on macOS (Safari renders SVG + fonts out of the box)."""
    if not svg_path or not Path(svg_path).is_file():
        return False
    open_bin = shutil.which("open")
    if not open_bin:
        return False
    cmd = (
        [open_bin, "-a", "Safari", svg_path]
        if Path("/Applications/Safari.app").exists() or Path("/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app").exists()
        else [open_bin, svg_path]
    )
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def _print_seal_panel(
    seal: dict[str, Any],
    *,
    svg_path: str = "",
    newly_minted: bool = False,
) -> None:
    tier = str(seal.get("tier") or "sovereign")
    title = str(seal.get("title") or "Sovereign Node")
    motto = str(seal.get("motto") or "Local silicon, zero cloud leash.")
    claim_code = str(seal.get("claim_code") or "")
    minted = str(seal.get("minted_at") or "")[:10]
    pub_hash = str(seal.get("public_hash") or "")[:16].upper()
    verify_url = str(seal.get("verify_url") or "")
    seat_number = int(seal.get("seat_number") or 0)

    border = "yellow" if tier in ("seed-1", "founding-circle", "seed-0") else "cyan"
    icon = "★" if tier == "seed-1" else ("◆" if tier in ("founding-circle", "seed-0") else "◇")
    lines: list[str] = []
    if tier == "seed-1":
        lines.append("[bold yellow]★ YOU ARE SEED #1 — FIRST BEYOND THE WALLS ★[/]")
        lines.append("[italic white]First sovereign Mac outside the founder's house to cross the wall.[/]")
        lines.append("[dim]Your seat is permanently etched in the Sanctum Hive.[/]")
    elif tier == "founding-circle":
        lines.append(f"[bold yellow]◆ FOUNDING CIRCLE — SEAT #{seat_number} OF 10 ◆[/]")
        lines.append(f"[dim]{motto}[/]")
    else:
        lines.append(f"[bold yellow]{icon} {title}[/]" if border == "yellow" else f"[bold cyan]{icon} {title}[/]")
        lines.append(f"[dim]{motto}[/]")
    lines.extend(
        [
            "",
            f"Claim Code:  [bold]{claim_code}[/]  [dim](keep private unless claiming publicly)[/]",
            f"Minted:      {minted}   ·   Seal Hash: {pub_hash}",
        ]
    )
    if svg_path:
        lines.append(f"SVG Crest:   [cyan]{svg_path}[/]")
    if verify_url:
        lines.append(f"Verify:      [dim]{verify_url}[/]")
    if tier == "seed-1" and newly_minted:
        lines.append(
            "[bold yellow]Screenshot your Gold Crest or say hi with `sanctum ui` / `sanctum bug-report`![/]"
        )
    else:
        lines.append("[dim]View anytime with `sanctum hive seal` · Gold crest auto-unlocked in `sanctum ui`.[/]")
    panel_title = (
        "[bold yellow]Sanctum Sovereign Seal · Historic First Node[/]"
        if tier == "seed-1"
        else "Sanctum Sovereign Seal"
    )
    console.print(Panel.fit("\n".join(lines), title=panel_title, border_style=border))


@app.command("join", help="Opt into the anonymous Sanctum Hive counter and mint your Sovereign Seal.")
def hive_join(
    invite: Annotated[
        str,
        typer.Option(
            "--invite",
            envvar="SANCTUM_HIVE_INVITE",
            help="Founder invite token required while Seed #1 and Founding Circle seats (#1-#10) are reserved.",
        ),
    ] = "",
    no_open: Annotated[
        bool,
        typer.Option("--no-open", help="Do not auto-open the Gold SVG Sovereign Crest for Seed #1 / Founding Circle."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hive_pulse.join_hive(event="join", invite_token=invite or None)
    if json_output:
        print(json.dumps(res, indent=2))
        return

    payload = res.get("payload") or {}
    if res.get("ok"):
        console.print(
            f"[green]✓[/] Joined the Sanctum Hive "
            f"([bold]{res.get('hive_nodes', 1)}[/] Macs total · "
            f"[bold]{res.get('active_7d', 1)}[/] active this week)"
        )
        seal = res.get("seal")
        svg_path = str(res.get("seal_svg_path") or "")
        newly_minted = bool(res.get("newly_minted"))
        if isinstance(seal, dict) and seal.get("tier"):
            _print_seal_panel(seal, svg_path=svg_path, newly_minted=newly_minted)
            tier = str(seal.get("tier") or "")
            if (
                not no_open
                and svg_path
                and tier in ("seed-1", "founding-circle")
                and _should_auto_open_crest()
                and _open_crest_svg(svg_path)
            ):
                console.print("  [bold yellow]★[/] Opened your Gold Sovereign Crest SVG.")
    elif res.get("error") == "invite_required":
        seat_num = res.get("reserved_seat") or 1
        console.print(
            f"[yellow]![/] Seat #{seat_num} (Seed #1 / Founding Circle) is protected against bot squatters.\n"
            f"  Pass your founder invite token: [bold]sanctum hive join --invite <token>[/]"
        )
        return
    else:
        console.print(
            f"[yellow]![/] Opt-in saved locally, but could not reach {res.get('endpoint')}: "
            f"{res.get('error', 'offline')} — will retry on your next `sanctum status`."
        )
    console.print(
        f"  [dim]Sent (zero PII): chip={payload.get('chip')}, ram={payload.get('memory_gb')}GB, "
        f"os={payload.get('os_version')}, country={payload.get('country')}, "
        f"cli={payload.get('cli_version')}, modules={payload.get('modules')}[/]"
    )
    console.print("  [dim]Leave and erase anytime: `sanctum hive leave`[/]")


@app.command("seal", help="Display your local cryptographic Sovereign Seal, export SVG crest, or verify any claim code.")
def hive_seal(
    verify: Annotated[
        str,
        typer.Option("--verify", help="Verify a Sovereign Seal claim code (e.g. SEED1-XXXX-XXXX) online with zero PII."),
    ] = "",
    open_svg: Annotated[
        bool,
        typer.Option("--open", help="Open your locally rendered SVG Sovereign Crest."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    if verify.strip():
        try:
            res = hive_pulse.verify_seal_remote(verify.strip())
        except Exception as exc:
            if json_output:
                print(json.dumps({"ok": False, "valid": False, "error": str(exc)}, indent=2))
                raise typer.Exit(code=1) from exc
            console.print(f"[red]Could not verify seal:[/] {exc}")
            raise typer.Exit(code=1) from exc

        if json_output:
            print(json.dumps(res, indent=2))
            return
        if res.get("valid"):
            console.print(
                Panel.fit(
                    f"[bold green]✓ AUTHENTIC SOVEREIGN SEAL[/]\n"
                    f"Seat:     [bold yellow]{res.get('title')}[/]\n"
                    f"Hardware: {res.get('chip')} · {res.get('memory_gb')} GB · {res.get('country')}\n"
                    f"Minted:   {res.get('minted_date')} · Hash: {str(res.get('public_hash') or '').upper()}\n"
                    f"[dim]Verified zero-PII against hive.sanctum.run[/]",
                    border_style="yellow",
                )
            )
            return
        console.print(f"[red]✗ Seal code not recognized:[/] {verify.strip().upper()}")
        raise typer.Exit(code=1)

    seal = hive_pulse.load_seal()
    if not seal:
        if json_output:
            print(json.dumps({"ok": False, "error": "no_local_seal"}, indent=2))
            raise typer.Exit(code=1)
        console.print("[yellow]No local Sovereign Seal yet.[/] Run [bold]sanctum hive join[/] to mint yours.")
        raise typer.Exit(code=1)

    svg_path = hive_pulse.seal_svg_path()
    if not svg_path.is_file():
        _, svg_path = hive_pulse.save_seal(seal)

    if json_output:
        print(json.dumps({**seal, "svg_path": str(svg_path)}, indent=2))
        return

    _print_seal_panel(seal, svg_path=str(svg_path))
    if open_svg and shutil.which("open"):
        subprocess.run(["open", str(svg_path)], check=False)


@app.command("leave", help="Opt out and erase your anonymous node from hive.sanctum.run.")
def hive_leave(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hive_pulse.leave_hive()
    if json_output:
        print(json.dumps(res, indent=2))
        return
    if res.get("ok"):
        msg = "erased from hive.sanctum.run" if res.get("removed") else "not present on server"
        console.print(f"[green]✓[/] Opted out of Sanctum Hive Pulse ({msg}).")
    else:
        console.print(
            f"[yellow]![/] Opted out locally; remote delete failed ({res.get('error')})."
        )


@app.command("status", help="Show local Hive Pulse opt-in status and exact anonymous payload.")
def hive_status(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = hive_pulse.load_state()
    enabled = bool(state.get("enabled"))
    node_id = str(state.get("node_id") or "(not generated yet)")
    preview = hive_pulse.build_pulse_payload(
        node_id=node_id if len(node_id) >= 16 else "0" * 32,
        event="heartbeat",
        onboard_completed=bool(state.get("onboard_completed")),
    )
    out = {
        "enabled": enabled,
        "endpoint": state.get("endpoint") or hive_pulse.DEFAULT_HIVE_ENDPOINT,
        "node_id": node_id if enabled else None,
        "last_pulse_iso": state.get("last_pulse_iso"),
        "payload_preview": preview,
    }
    if json_output:
        print(json.dumps(out, indent=2))
        return

    badge = "[bold green]OPTED IN[/]" if enabled else "[dim]OPTED OUT[/]"
    console.print(
        Panel.fit(
            f"Hive Pulse: {badge}\n"
            f"Endpoint:   {out['endpoint']}\n"
            f"Last pulse: {out['last_pulse_iso'] or 'never'}\n"
            f"Payload:    chip={preview['chip']} · {preview['memory_gb']} GB · "
            f"{preview['country']} · v{preview['cli_version']} · modules={preview['modules']}\n"
            f"[dim]Zero IP · Zero hostname · Zero files. Toggle with `sanctum hive join|leave`.[/]",
            title="Sanctum Hive Pulse",
            border_style="cyan",
        )
    )


@app.command("stats", help="Show public aggregate Sanctum Hive statistics from hive.sanctum.run.")
def hive_stats(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = hive_pulse.fetch_hive_analytics()
    except Exception as exc:
        if json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            raise typer.Exit(code=1) from exc
        console.print(f"[red]Could not fetch Hive stats:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        print(json.dumps(data, indent=2))
        return

    total_ram = int(data.get("total_ram_gb") or 0)
    ram_str = f"{total_ram / 1024:.2f} TB" if total_ram >= 1024 else f"{total_ram} GB"

    t = Table(title="The Sanctum Hive (zero-PII aggregate)", show_header=True, header_style="bold")
    t.add_column("Metric")
    t.add_column("Value", justify="right")
    t.add_row("Total Hive Macs", str(data.get("total_nodes", 0)))
    t.add_row("Completed Onboard", str(data.get("onboard_completed", 0)))
    t.add_row("Active (24h / 7d / 30d)", f"{data.get('active_24h', 0)} / {data.get('active_7d', 0)} / {data.get('active_30d', 0)}")
    t.add_row("Collective Silicon RAM", ram_str)
    t.add_row("Version checks (24h / 7d)", f"{data.get('version_checks_24h', 0)} / {data.get('version_checks_7d', 0)}")
    console.print(t)

    chips = data.get("by_chip") or {}
    countries = data.get("by_country") or {}
    if chips:
        console.print(
            "[dim]Chips:[/] " + ", ".join(f"{k} ({v})" for k, v in list(chips.items())[:6])
        )
    if countries:
        console.print(
            "[dim]Countries:[/] " + ", ".join(f"{k} ({v})" for k, v in list(countries.items())[:10])
        )
