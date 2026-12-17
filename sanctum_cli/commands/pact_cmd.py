"""``sanctum pact`` — Constitutional Ulysses Pacts CLI (Art. I s3, V s2, VI s6, IX s5)."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import pacts as pact_engine
from sanctum_cli.errors import ExitCode, SanctumError

pact_app = typer.Typer(
    help=(
        "Constitutional Ulysses Pacts — self-authored, expiring transition scaffolding "
        "gated by Lean 4 (Art. VI s6 air-gapped from health data)."
    ),
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


def _fail(exc: SanctumError) -> None:
    err_console.print(f"[bold red]error:[/bold red] {exc}")
    if exc.fix:
        err_console.print(f"[dim]fix:[/dim] {exc.fix}")
    raise typer.Exit(code=int(exc.exit_code)) from exc


@pact_app.command("templates", help="List built-in starter Ulysses Pact templates.")
def pact_templates(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    if json_output:
        typer.echo(json.dumps([asdict(t) for t in pact_engine.BUILT_IN_TEMPLATES], indent=2))
        return
    tbl = Table(title="Ulysses Pact Templates (Adult Opt-In · 30d Max TTL)")
    tbl.add_column("#", justify="right", style="dim")
    tbl.add_column("Template", style="bold cyan")
    tbl.add_column("Actuator")
    tbl.add_column("Duration")
    tbl.add_column("Purpose")
    for idx, tmpl in enumerate(pact_engine.BUILT_IN_TEMPLATES, start=1):
        tbl.add_row(
            str(idx),
            tmpl.template_id,
            tmpl.actuator_kind,
            f"{tmpl.duration_minutes}m",
            tmpl.title,
        )
    console.print(tbl)


@pact_app.command("create", help="Sign and store a new recurring Ulysses Pact.")
def pact_create(
    pact_id: Annotated[str, typer.Argument(help="Short slug (e.g. evening-social-dimmer).")],
    title: Annotated[str, typer.Option("--title", help="Plain human title.")],
    kind: Annotated[
        str,
        typer.Option(
            "--kind",
            help="Reversible actuator kind: network_slow_lane | ha_light_chime | focus_sprint_cue.",
        ),
    ],
    duration_minutes: Annotated[
        int,
        typer.Option("--duration-minutes", help="Single firing window in minutes (1..480)."),
    ] = 60,
    ttl_days: Annotated[
        int,
        typer.Option("--ttl-days", help="Mandatory expiry in days (1..30, Art. V s2)."),
    ] = 30,
    schedule: Annotated[
        str,
        typer.Option("--schedule", help="Human-readable schedule note (e.g. Daily 22:00)."),
    ] = "",
    target: Annotated[
        str,
        typer.Option("--target", help="Screen-time target slug for network_slow_lane."),
    ] = "",
    mbit: Annotated[
        float,
        typer.Option("--mbit", help="Slow Lane throttle speed in Mbps (1..50)."),
    ] = 1.0,
    entity: Annotated[
        str,
        typer.Option("--entity", help="Home Assistant light.*, scene.*, or media_player.* entity."),
    ] = "",
    chime_entity: Annotated[
        str,
        typer.Option("--chime-entity", help="Optional Home Assistant media_player.* chime entity."),
    ] = "",
    warm_kelvin: Annotated[
        int,
        typer.Option("--warm-kelvin", help="Starting warm light temperature in Kelvin."),
    ] = 2700,
    cool_kelvin: Annotated[
        int,
        typer.Option("--cool-kelvin", help="Target cool transition light temperature in Kelvin."),
    ] = 5500,
    sign: Annotated[
        bool,
        typer.Option("--sign", help="Record explicit adult consent signature (required)."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        pact, verdict = pact_engine.create_pact(
            pact_id=pact_id,
            title=title,
            actuator_kind=kind,
            duration_minutes=duration_minutes,
            ttl_days=ttl_days,
            schedule_hint=schedule,
            target=target,
            mbit=mbit,
            ha_entity_id=entity,
            ha_chime_entity_id=chime_entity,
            warm_kelvin=warm_kelvin,
            cool_kelvin=cool_kelvin,
            signed=sign,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps({"pact": asdict(pact), "verdict": asdict(verdict)}, indent=2))
        return
    console.print(
        f"[bold green]SIGNED[/bold green] {pact.pact_id} ({pact.actuator_kind}) · "
        f"expires {pact.expires_at[:10]} · Lean 4: {verdict.verdict}"
    )


@pact_app.command("list", help="List all local Ulysses Pacts with live Lean 4 status.")
def pact_list(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    now = int(time.time())
    all_pacts = pact_engine.load_pacts()
    rows: list[dict[str, Any]] = []
    for _pid, pact in sorted(all_pacts.items()):
        verdict = pact_engine.verify_pact_with_lean(pact, now_epoch=now)
        rows.append({"pact": asdict(pact), "verdict": verdict.verdict, "reason": verdict.reason})
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "kill_switch_active": pact_engine.is_killswitch_active(),
                    "pacts": rows,
                },
                indent=2,
            )
        )
        return
    if pact_engine.is_killswitch_active():
        console.print("[bold red]KILL-SWITCH ACTIVE[/bold red] (run `sanctum pact arm` to re-arm)")
    if not rows:
        console.print("No Ulysses Pacts signed yet. Run `sanctum pact templates` to see starters.")
        return
    tbl = Table(title="Local Ulysses Pacts (0600 · Lean 4 Verified)")
    tbl.add_column("#", justify="right", style="dim")
    tbl.add_column("ID", style="bold cyan")
    tbl.add_column("Actuator")
    tbl.add_column("Expires")
    tbl.add_column("Lean 4 Verdict")
    for idx, row in enumerate(rows, start=1):
        p = row["pact"]
        v = str(row["verdict"])
        style = "green" if v == "ALLOW" else ("yellow" if v == "ABORT_TO_BASELINE" else "red")
        tbl.add_row(
            str(idx),
            str(p["pact_id"]),
            str(p["actuator_kind"]),
            str(p["expires_at"])[:10],
            f"[{style}]{v}[/{style}]",
        )
    console.print(tbl)


@pact_app.command("verify", help="Verify one pact against the compiled Lean 4 kernel.")
def pact_verify(
    pact_id: Annotated[str, typer.Argument(help="Pact slug to verify.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    pacts = pact_engine.load_pacts()
    pact = pacts.get(pact_id)
    if pact is None:
        err_console.print(f"[bold red]error:[/bold red] Unknown pact id {pact_id!r}.")
        raise typer.Exit(code=int(ExitCode.USER_ERROR))
    verdict = pact_engine.verify_pact_with_lean(pact)
    if json_output:
        typer.echo(json.dumps(asdict(verdict), indent=2))
    else:
        style = "green" if verdict.ok else "red"
        console.print(f"[{style}]{verdict.verdict}[/{style}] {pact_id}: {verdict.reason}")
    if not verdict.ok:
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))


@pact_app.command("fire", help="Lean-verify and trigger one safe reversible Ulysses Pact.")
def pact_fire(
    pact_id: Annotated[str, typer.Argument(help="Pact slug to fire.")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Verify and preview without firing.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        out = pact_engine.fire_pact(pact_id, dry_run=dry_run)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(out, indent=2))
        return
    mode = "DRY-RUN" if dry_run else "FIRED"
    console.print(f"[bold green]{mode}[/bold green] {pact_id} · Lean 4: {out['verdict']}")


@pact_app.command("pause", help="Instant 1-step owner override (Art. IV s5); restores baseline now.")
def pact_pause(
    pact_id: Annotated[str, typer.Argument(help="Pact slug to pause.")],
    minutes: Annotated[int, typer.Option("--minutes", help="Override duration (1..1440).")] = 60,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Skip live actuator restore.")] = False,
) -> None:
    try:
        pact, _ = pact_engine.pause_pact(pact_id, minutes=minutes, dry_run=dry_run)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(
        f"[yellow]PAUSED[/yellow] {pact.pact_id} for {minutes}m · baseline restored immediately."
    )


@pact_app.command("revoke", help="Permanently revoke a pact and restore baseline.")
def pact_revoke(
    pact_id: Annotated[str, typer.Argument(help="Pact slug to revoke.")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Skip live actuator restore.")] = False,
) -> None:
    try:
        pact, _ = pact_engine.revoke_pact(pact_id, dry_run=dry_run)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"[red]REVOKED[/red] {pact.pact_id} · baseline restored.")


@pact_app.command("kill", help="Art. IX s5 kill-switch: disarm all pacts and restore baseline now.")
def pact_kill(
    reason: Annotated[str, typer.Option("--reason", help="Optional note for local ledger.")] = "owner_kill_switch",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Skip live actuator restore.")] = False,
) -> None:
    restored = pact_engine.kill_all_pacts(reason=reason, dry_run=dry_run)
    console.print(
        f"[bold red]KILL-SWITCH ENGAGED[/bold red] · restored {len(restored)} pact(s) to baseline."
    )


@pact_app.command("arm", help="Clear the Art. IX s5 kill-switch after explicit owner verification.")
def pact_arm() -> None:
    pact_engine.set_killswitch(active=False)
    console.print("[bold green]ARMED[/bold green] · kill-switch cleared; signed pacts active.")


@pact_app.command("log-transition", help="Log a transition duration to the local 0600 pilot ledger.")
def pact_log_transition(
    pact_id: Annotated[str, typer.Argument(help="Pact slug.")],
    minutes: Annotated[int, typer.Option("--minutes", help="Minutes taken to transition (0..360).")],
    note: Annotated[str, typer.Option("--note", help="Short optional note.")] = "",
) -> None:
    try:
        pact_engine.log_transition(pact_id, minutes=minutes, note=note)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"Logged {minutes}m transition for {pact_id}.")


@pact_app.command("pilot", help="Show the 3 honest local pilot metrics (0600 disk only).")
def pact_pilot(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    summary = pact_engine.pilot_summary()
    if json_output:
        typer.echo(json.dumps(summary, indent=2))
        return
    tbl = Table(title="Ulysses Pact Local Pilot Metrics (0600)")
    tbl.add_column("#", justify="right", style="dim")
    tbl.add_column("Metric")
    tbl.add_column("Value")
    rows = [
        ("Kill-switch", "ACTIVE" if summary["kill_switch_active"] else "Disarmed"),
        ("Pacts created / renewed", f"{summary['pacts_created']} / {summary['pacts_renewed']}"),
        ("Pacts fired", str(summary["pacts_fired"])),
        ("Owner overrides (pauses)", str(summary["owner_overrides"])),
        (
            "Avg transition minutes",
            f"{summary['avg_transition_minutes']}m ({summary['transition_samples']} samples)"
            if summary["avg_transition_minutes"] is not None
            else "No samples yet",
        ),
    ]
    for idx, (k, v) in enumerate(rows, start=1):
        tbl.add_row(str(idx), k, v)
    console.print(tbl)
