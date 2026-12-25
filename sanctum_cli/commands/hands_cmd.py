"""``sanctum hands`` CLI (Door 2: Sanctum Hands native Accessibility actuator)."""

from __future__ import annotations

import json
import sys
from pathlib import Path  # noqa: TC003 - Typer evaluates annotations at decoration time
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import hands_client
from sanctum_cli.errors import SanctumError, UserError

hands_app = typer.Typer(
    help="Touch ID leased macOS Accessibility actuator over Unix domain socket (zero FDA)."
)

console = Console()
err_console = Console(stderr=True)


def _fail(exc: SanctumError) -> None:
    err_console.print(f"[red]error:[/red] {exc.message}")
    if exc.fix:
        err_console.print(f"[yellow]fix:[/yellow] {exc.fix}")
    raise typer.Exit(code=int(exc.exit_code)) from exc


@hands_app.command("doctor", help="Audit Sanctum Hands install state, socket permissions, and health.")
def doctor_cmd(
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    token_path: Annotated[
        Path | None, typer.Option("--token-file", help="Override Bearer token path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    report = hands_client.hands_doctor(socket_path=socket_path, token_path=token_path)
    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return

    health = report.get("health") or {}
    table = Table(title="Sanctum Hands Doctor (Door 2)")
    table.add_column("#", justify="right")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    rows = [
        (
            "Signed App Install",
            "OK" if report["installed_app_exists"] else "STAGED",
            str(report["installed_app_path"]),
        ),
        (
            "Unix Socket",
            "OK" if report["socket_exists"] and report["socket_mode_safe"] else "OFFLINE",
            str(report["socket_path"]),
        ),
        (
            "Bearer Token",
            "OK" if report["token_ok"] else "MISSING",
            str(report["token_detail"]),
        ),
        (
            "Daemon Reachable",
            "OK" if report["daemon_reachable"] else "STOPPED",
            (
                f"lease={health.get('lease_state', '?')}, "
                f"ax_trusted={health.get('ax_trusted', '?')}, "
                f"policy={str(health.get('policy_sha256', ''))[:12]}"
                if report["daemon_reachable"]
                else str(report["health_error"] or "not running")
            ),
        ),
        (
            "Fail-Closed Audit",
            "OK" if report["audit_log_exists"] else "READY",
            str(report["audit_log_path"]),
        ),
    ]
    for idx, (label, status_str, detail) in enumerate(rows, start=1):
        table.add_row(str(idx), label, status_str, detail)
    console.print(table)


@hands_app.command("status", help="Show live lease state and policy hash from Sanctum Hands.")
def status_cmd(
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = hands_client.hands_health(socket_path=socket_path)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    lease_state = data.get("lease_state", "unknown")
    rem = data.get("remaining_seconds", 0)
    policy = str(data.get("policy_sha256", ""))[:12]
    ax_trusted = data.get("ax_trusted", False)
    console.print(
        f"Sanctum Hands: lease_state={lease_state} remaining={rem}s "
        f"ax_trusted={ax_trusted} policy={policy}"
    )
    active = data.get("active_lease")
    if isinstance(active, dict):
        host_part = f" host={active['allowed_host']}" if active.get("allowed_host") else ""
        chat_part = f" chat={active['allowed_chat']!r}" if active.get("allowed_chat") else ""
        console.print(
            f"Active lease: id={active.get('lease_id')} target={active.get('target_bundle')} "
            f"pid={active.get('target_pid')}{host_part}{chat_part} cdhash={active.get('target_cdhash_prefix')}"
        )


@hands_app.command("arm", help="Request a Touch ID biometric lease for one allowlisted app.")
def arm_cmd(
    bundle_id: Annotated[str, typer.Argument(help="Allowlisted bundle ID (e.g. com.apple.Safari, net.whatsapp.WhatsApp).")],
    ttl: Annotated[
        int, typer.Option("--ttl", help="Lease duration in seconds (10 to 180, default 60).")
    ] = 60,
    host: Annotated[
        str | None,
        typer.Option("--host", help="Exact HTTPS host required when arming com.apple.Safari."),
    ] = None,
    chat: Annotated[
        str | None,
        typer.Option("--chat", help="Exact chat name required when arming net.whatsapp.WhatsApp."),
    ] = None,
    pid: Annotated[int | None, typer.Option("--pid", help="Optional exact target PID.")] = None,
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    token_path: Annotated[
        Path | None, typer.Option("--token-file", help="Override Bearer token path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = hands_client.hands_arm(
            bundle_id,
            ttl_seconds=ttl,
            pid=pid,
            host=host,
            chat=chat,
            socket_path=socket_path,
            token_path=token_path,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    host_part = f", host={data['allowed_host']}" if data.get("allowed_host") else ""
    chat_part = f", chat={data['allowed_chat']!r}" if data.get("allowed_chat") else ""
    console.print(
        f"Armed lease {data.get('lease_id')} on {data.get('target_bundle')} "
        f"(pid={data.get('target_pid')}{host_part}{chat_part}, ttl={data.get('ttl_seconds')}s)"
    )


@hands_app.command("disarm", help="Immediately revoke any active Sanctum Hands lease.")
def disarm_cmd(
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    token_path: Annotated[
        Path | None, typer.Option("--token-file", help="Override Bearer token path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = hands_client.hands_disarm(socket_path=socket_path, token_path=token_path)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"Disarmed Sanctum Hands (state={data.get('lease_state')}).")


@hands_app.command("tree", help="Read the Accessibility UI tree of the currently armed target app.")
def tree_cmd(
    max_nodes: Annotated[
        int, typer.Option("--max-nodes", help="Maximum AX nodes to return (1 to 400).")
    ] = 120,
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    token_path: Annotated[
        Path | None, typer.Option("--token-file", help="Override Bearer token path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = hands_client.hands_tree(
            max_nodes=max_nodes,
            socket_path=socket_path,
            token_path=token_path,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    nodes = data.get("nodes") or []
    table = Table(title=f"AX Tree ({data.get('target_bundle')}, pid={data.get('target_pid')})")
    table.add_column("#", justify="right")
    table.add_column("Ref")
    table.add_column("Role")
    table.add_column("Title")
    table.add_column("Value")
    for idx, node in enumerate(nodes, start=1):
        if isinstance(node, dict):
            table.add_row(
                str(idx),
                str(node.get("ref", "")),
                str(node.get("role", "")),
                str(node.get("title", "")),
                str(node.get("value", "")),
            )
    console.print(table)


@hands_app.command("act", help="Perform an allowlisted AX action (click, set_value, focus) on a ref.")
def act_cmd(
    ref: Annotated[str, typer.Argument(help="AX element ref from sanctum hands tree.")],
    action: Annotated[str, typer.Argument(help="Action: click, press, set_value, focus, or select.")],
    value: Annotated[str | None, typer.Option("--value", help="Value for set_value.")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read value from stdin.")] = False,
    system_machine: Annotated[
        bool, typer.Option("--system-machine", help="Declare non-human system/machine payload (required with --skip-turing).")
    ] = False,
    skip_turing: Annotated[
        bool,
        typer.Option(
            "--skip-turing",
            help="Skip the check of the writing style (only valid with --system-machine).",
        ),
    ] = False,
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    token_path: Annotated[
        Path | None, typer.Option("--token-file", help="Override Bearer token path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        resolved_val = sys.stdin.read().rstrip("\r\n") if use_stdin else value
        if action == "set_value" and resolved_val is None:
            raise UserError("set_value requires --value or --stdin.")
        data = hands_client.hands_act(
            ref,
            action,
            value=resolved_val,
            message_kind="system_machine" if system_machine else "human_voice",
            explicit_skip=skip_turing,
            socket_path=socket_path,
            token_path=token_path,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"OK: {data.get('detail', action)} (lease={data.get('lease_id')})")


@hands_app.command("audit", help="Inspect recent Door 2 fail-closed JSONL audit records and policy hashes.")
def audit_cmd(
    tail: Annotated[int, typer.Option("--tail", help="Number of recent entries to display.")] = 20,
    refusals: Annotated[
        bool, typer.Option("--refusals", help="Show only denied/refused events.")
    ] = False,
    audit_log: Annotated[
        Path | None, typer.Option("--audit-log", help="Override audit log path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    rows = hands_client.read_hands_audit(
        tail=tail, refusals_only=refusals, audit_log=audit_log
    )
    if json_output:
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print("No matching Door 2 audit records.")
        return
    table = Table(title="Sanctum Hands Audit Log")
    table.add_column("#", justify="right")
    table.add_column("Timestamp")
    table.add_column("Action")
    table.add_column("Target")
    table.add_column("Decision / Policy")
    for idx, r in enumerate(rows, start=1):
        pol = str(r.get("policySha256", ""))[:8]
        dec = str(r.get("decision", ""))
        table.add_row(
            str(idx),
            str(r.get("ts", ""))[:19],
            str(r.get("action", "")),
            str(r.get("targetBundle", "") or "-"),
            f"{dec} ({pol})" if pol else dec,
        )
    console.print(table)


@hands_app.command(
    "safari-off",
    help="Config-flag kill switch: immediately block Safari leases without code changes or sudo.",
)
def safari_off_cmd(
    flag_path: Annotated[
        Path | None, typer.Option("--flag-path", help="Override kill-switch flag path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hands_client.set_safari_enabled(enabled=False, flag_path=flag_path)
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"Safari disabled via config flag: {res['flag_path']}")


@hands_app.command(
    "safari-on",
    help="Remove the Safari config-flag kill switch so origin-locked Safari leases can be armed.",
)
def safari_on_cmd(
    flag_path: Annotated[
        Path | None, typer.Option("--flag-path", help="Override kill-switch flag path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hands_client.set_safari_enabled(enabled=True, flag_path=flag_path)
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"Safari enabled (removed flag {res['flag_path']}).")


@hands_app.command(
    "whatsapp-off",
    help="Config-flag kill switch: immediately block WhatsApp leases without code changes or sudo.",
)
def whatsapp_off_cmd(
    flag_path: Annotated[
        Path | None, typer.Option("--flag-path", help="Override kill-switch flag path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hands_client.set_whatsapp_enabled(enabled=False, flag_path=flag_path)
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"WhatsApp disabled via config flag: {res['flag_path']}")


@hands_app.command(
    "whatsapp-on",
    help="Remove the WhatsApp config-flag kill switch so chat-locked WhatsApp leases can be armed.",
)
def whatsapp_on_cmd(
    flag_path: Annotated[
        Path | None, typer.Option("--flag-path", help="Override kill-switch flag path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    res = hands_client.set_whatsapp_enabled(enabled=True, flag_path=flag_path)
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"WhatsApp enabled (removed flag {res['flag_path']}).")


@hands_app.command(
    "kill",
    help="Stop Sanctum Hands at once: unload its LaunchAgent, end the process, reset Accessibility, "
    "remove the socket.",
)
def kill_cmd(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print kill steps without executing them.")
    ] = False,
    socket_path: Annotated[
        Path | None, typer.Option("--socket", help="Override Unix domain socket path.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    result = hands_client.hands_kill(socket_path=socket_path, dry_run=dry_run)
    if json_output:
        typer.echo(json.dumps(result, indent=2))
        return
    prefix = "[DRY RUN] " if dry_run else ""
    for step in result["steps"]:
        console.print(f"{prefix}{step['command']} -> {step['status']}")
