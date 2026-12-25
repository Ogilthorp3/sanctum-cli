"""``sanctum browser`` CLI (Door 1: Sanctum Portal Browser, zero macOS TCC)."""

from __future__ import annotations

import json
import sys
from pathlib import Path  # noqa: TC003 — Typer resolves Path at runtime
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import browser_lane
from sanctum_cli.errors import SanctumError, UserError

browser_app = typer.Typer(
    help="Isolated, allowlisted Portal Browser lanes backed by agent-browser (zero macOS TCC)."
)

console = Console()
err_console = Console(stderr=True)


def _fail(exc: SanctumError) -> None:
    err_console.print(f"[red]error:[/red] {exc.message}")
    if exc.fix:
        err_console.print(f"[yellow]fix:[/yellow] {exc.fix}")
    raise typer.Exit(code=int(exc.exit_code)) from exc


@browser_app.command("doctor", help="Audit agent-browser readiness, quarantine dir, and audit log.")
def doctor_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    report = browser_lane.browser_doctor()
    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return
    table = Table(title="Sanctum Portal Browser Doctor (Door 1)")
    table.add_column("#", justify="right")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    rows = [
        ("macOS TCC Grants", "OK", "0 required (isolated Chromium via agent-browser)"),
        (
            "agent-browser CLI",
            "OK" if report["agent_browser_ok"] else "MISSING",
            str(report["agent_browser_bin"] or "not found"),
        ),
        ("Built-in Lanes", "OK", ", ".join(sorted(report["builtin_lanes"].keys()))),
        ("Quarantine Root", "OK", str(report["browser_root"])),
        (
            "Fail-Closed Audit",
            "OK" if report["audit_log_exists"] else "READY",
            str(report["audit_log"]),
        ),
    ]
    for idx, (label, status_str, detail) in enumerate(rows, start=1):
        table.add_row(str(idx), label, status_str, detail)
    console.print(table)


@browser_app.command("lanes", help="List the lanes and their allowed domains: the built-in ones and yours.")
def lanes_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        own = browser_lane.own_lanes()
    except SanctumError as exc:
        _fail(exc)
        return
    every = {**browser_lane.LANE_POLICIES, **own}
    if json_output:
        typer.echo(json.dumps({k: list(v) for k, v in every.items()}, indent=2))
        return
    table = Table(title="Sanctum Portal Browser Lanes")
    table.add_column("#", justify="right")
    table.add_column("Lane")
    table.add_column("Allowed Domains")
    for idx, (lane, domains) in enumerate(sorted(every.items()), start=1):
        table.add_row(str(idx), lane, ", ".join(domains))
    console.print(table)
    if not own:
        console.print(f"Name your own lanes in {browser_lane.own_lanes_file()}", soft_wrap=True)


@browser_app.command("open", help="Open an allowlisted HTTPS URL inside an isolated lane.")
def open_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name (e.g. apple-dev, github, cloudflare).")],
    url: Annotated[str, typer.Argument(help="Target https:// URL inside the lane allowlist.")],
    headed: Annotated[
        bool, typer.Option("--headed/--headless", help="Show Chromium window for human 2FA.")
    ] = True,
    persist: Annotated[
        bool,
        typer.Option("--persist/--ephemeral", help="Keep profile on disk (default: ephemeral)."),
    ] = False,
    allow_domain: Annotated[
        list[str] | None,
        typer.Option("--allow-domain", help="Extra allowed domain (repeatable)."),
    ] = None,
    idle_seconds: Annotated[
        int, typer.Option("--idle-seconds", help="Auto-shutdown idle timeout in seconds.")
    ] = browser_lane.DEFAULT_IDLE_TIMEOUT_SECONDS,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = browser_lane.open_lane_url(
            lane,
            url,
            extra_domains=allow_domain,
            headed=headed,
            ephemeral=not persist,
            idle_seconds=idle_seconds,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(browser_lane.result_to_dict(res), indent=2))
        return
    console.print(
        f"Opened lane '{res.lane}' (session={res.session}, ephemeral={res.ephemeral}, "
        f"downloads={res.download_dir})"
    )


@browser_app.command("snapshot", help="Capture accessibility refs (@eN) from an open lane.")
def snapshot_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    interactive: Annotated[
        bool, typer.Option("--interactive/--full", help="Interactive elements only (-i).")
    ] = True,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["snapshot", "-i"] if interactive else ["snapshot"]
    if json_output:
        argv.append("--json")
    try:
        res = browser_lane.run_lane_action(
            lane, "snapshot", argv, audit_detail={"interactive": interactive}
        )
    except SanctumError as exc:
        _fail(exc)
        return
    typer.echo(res.stdout)


@browser_app.command("click", help="Click an element ref (@eN) in an open lane.")
def click_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Element ref or selector (e.g. @e3).")],
) -> None:
    try:
        res = browser_lane.run_lane_action(lane, "click", ["click", ref], audit_detail={"ref": ref})
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("fill", help="Fill an input ref (@eN) without logging the value.")
def fill_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Element ref or selector (e.g. @e2).")],
    value: Annotated[str | None, typer.Argument(help="Text to enter (or use --stdin).")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read text from stdin.")] = False,
) -> None:
    try:
        text = sys.stdin.read().rstrip("\r\n") if use_stdin else (value or "")
        if not text:
            raise UserError("Provide a value or pipe text with --stdin.")
        res = browser_lane.run_lane_action(
            lane, "fill", ["fill", ref, text], audit_detail={"ref": ref, "value_len": len(text)}
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("type", help="Type into an input ref (@eN) with real keystrokes without logging the value.")
def type_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Element ref or selector (e.g. @e2).")],
    value: Annotated[str | None, typer.Argument(help="Text to type (or use --stdin).")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read text from stdin.")] = False,
) -> None:
    try:
        text = sys.stdin.read().rstrip("\r\n") if use_stdin else (value or "")
        if not text:
            raise UserError("Provide a value or pipe text with --stdin.")
        res = browser_lane.run_lane_action(
            lane, "type", ["type", ref, text], audit_detail={"ref": ref, "value_len": len(text)}
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("press", help="Send a keyboard key (e.g. Enter, Tab, Escape) in an open lane.")
def press_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    key: Annotated[str, typer.Argument(help="Key name (e.g. Enter, Tab, Escape).")],
) -> None:
    try:
        res = browser_lane.run_lane_action(lane, "press", ["press", key], audit_detail={"key": key})
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("wait", help="Wait for an element, text, load state, or milliseconds in an open lane.")
def wait_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    target: Annotated[str | None, typer.Argument(help="Selector/ref or milliseconds (e.g. 1500).")] = None,
    text: Annotated[str | None, typer.Option("--text", help="Wait until visible text appears.")] = None,
    load: Annotated[str | None, typer.Option("--load", help="Wait for load state (load|domcontentloaded|networkidle).")] = None,
) -> None:
    try:
        if text:
            argv = ["wait", "--text", text]
            detail = {"mode": "text"}
        elif load:
            argv = ["wait", "--load", load]
            detail = {"mode": "load", "state": load}
        elif target:
            argv = ["wait", target]
            detail = {"mode": "target", "target": target}
        else:
            raise UserError("Provide a selector/milliseconds target, --text, or --load.")
        res = browser_lane.run_lane_action(lane, "wait", argv, audit_detail=detail)
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("get", help="Read page metadata (url, title, text, value) from an open lane.")
def get_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    what: Annotated[str, typer.Argument(help="Property: url, title, text, or value.")],
    ref: Annotated[str | None, typer.Argument(help="Optional element ref/selector (required for text/value).")] = None,
) -> None:
    allowed_whats = {"url", "title", "text", "value"}
    prop = what.strip().lower()
    try:
        if prop not in allowed_whats:
            raise UserError(f"Unsupported get property {what!r}; expected one of: {', '.join(sorted(allowed_whats))}.")
        argv = ["get", prop] + ([ref] if ref else [])
        res = browser_lane.run_lane_action(lane, "get", argv, audit_detail={"what": prop, "ref": ref or ""})
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("screenshot", help="Capture a screenshot inside the lane's quarantined download directory.")
def screenshot_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    filename: Annotated[str, typer.Argument(help="Safe target PNG/JPG filename inside lane quarantine.")],
    full_page: Annotated[bool, typer.Option("--full/--viewport", help="Capture full scrollable page.")] = False,
) -> None:
    try:
        _res, dest = browser_lane.screenshot_in_lane(lane, filename, full_page=full_page)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"Screenshot saved to quarantine: {dest}")


@browser_app.command("pdf", help="Save the current page as PDF inside the lane's quarantined download directory.")
def pdf_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    filename: Annotated[str, typer.Argument(help="Safe target PDF filename inside lane quarantine.")],
) -> None:
    try:
        _res, dest = browser_lane.pdf_in_lane(lane, filename)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"PDF saved to quarantine: {dest}")


@browser_app.command("check", help="Check a checkbox ref (@eN) in an open lane.")
def check_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Checkbox ref (e.g. @e5).")],
) -> None:
    try:
        res = browser_lane.run_lane_action(lane, "check", ["check", ref], audit_detail={"ref": ref})
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("select", help="Select a dropdown option in an open lane.")
def select_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Select element ref.")],
    option: Annotated[str, typer.Argument(help="Option value or label.")],
) -> None:
    try:
        res = browser_lane.run_lane_action(
            lane, "select", ["select", ref, option], audit_detail={"ref": ref}
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command(
    "pick",
    help="Open an ARIA/Angular Material custom listbox (e.g. md-select) and click an exact option.",
)
def pick_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Listbox element ref (e.g. @e9).")],
    option: Annotated[str, typer.Argument(help="Exact visible option text to pick.")],
    wait_ms: Annotated[int, typer.Option("--wait-ms", help="Delay after opening menu (ms).")] = 400,
) -> None:
    try:
        res = browser_lane.pick_listbox_option(lane, ref, option, wait_ms=wait_ms)
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("scrollintoview", help="Scroll an element ref/selector into view in an open lane.")
def scrollintoview_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Element ref or selector.")],
) -> None:
    try:
        res = browser_lane.run_lane_action(
            lane, "scrollintoview", ["scrollintoview", ref], audit_detail={"ref": ref}
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if res.stdout:
        typer.echo(res.stdout)


@browser_app.command("upload", help="Attach a validated non-secret file (e.g. CSR) to a file input.")
def upload_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="File input ref or selector (e.g. input[type='file']).")],
    file_path: Annotated[Path, typer.Argument(help="Path to non-secret regular file (e.g. .certSigningRequest).")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res, resolved = browser_lane.upload_in_lane(lane, ref, file_path)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        payload = browser_lane.result_to_dict(res)
        payload["uploaded_file"] = str(resolved)
        typer.echo(json.dumps(payload, indent=2))
        return
    console.print(f"Uploaded {resolved.name} into lane '{lane}' ({ref}).")


@browser_app.command("download", help="Click a download ref and quarantine the file inside the lane.")
def download_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    ref: Annotated[str, typer.Argument(help="Download link/button ref.")],
    filename: Annotated[str, typer.Argument(help="Safe target filename inside lane quarantine.")],
) -> None:
    try:
        _res, dest = browser_lane.download_in_lane(lane, ref, filename)
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"Downloaded to quarantine: {dest}")


@browser_app.command("downloads", help="List quarantined downloads for a lane.")
def downloads_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        items = browser_lane.list_lane_downloads(lane)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(items, indent=2))
        return
    if not items:
        console.print(f"No quarantined downloads in lane '{lane}'.")
        return
    table = Table(title=f"Quarantined Downloads ({lane})")
    table.add_column("#", justify="right")
    table.add_column("File")
    table.add_column("Bytes", justify="right")
    table.add_column("Path")
    for idx, item in enumerate(items, start=1):
        table.add_row(str(idx), str(item["name"]), str(item["size"]), str(item["path"]))
    console.print(table)


@browser_app.command("close", help="Close an open lane browser and discard ephemeral session state.")
def close_cmd(
    lane: Annotated[str, typer.Argument(help="Lane name.")],
) -> None:
    try:
        browser_lane.run_lane_action(lane, "close", ["close"])
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"Closed lane '{lane}'.")


@browser_app.command("status", help="Show recorded Portal Browser lanes, downloads, and audit counts.")
def status_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    data = browser_lane.browser_status()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"Portal Browser: lanes={len(data['lanes'])} "
        f"audit_events={data['audit_total']} refusals={data['audit_refusals']}"
    )
    lanes = data["lanes"]
    if not lanes:
        return
    table = Table(title="Recorded Portal Browser Lanes")
    table.add_column("#", justify="right")
    table.add_column("Lane")
    table.add_column("Ephemeral")
    table.add_column("Downloads", justify="right")
    table.add_column("Updated")
    for idx, item in enumerate(lanes, start=1):
        table.add_row(
            str(idx),
            str(item["lane"]),
            "yes" if item["ephemeral"] else "no",
            str(item["downloads"]),
            str(item["updated_at"])[:19],
        )
    console.print(table)


@browser_app.command("audit", help="Inspect recent Door 1 fail-closed JSONL audit entries.")
def audit_cmd(
    tail: Annotated[int, typer.Option("--tail", help="Number of recent entries to display.")] = 20,
    refusals: Annotated[
        bool, typer.Option("--refusals", help="Show only refused/denied events.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    rows = browser_lane.read_browser_audit(tail=tail, refusals_only=refusals)
    if json_output:
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print("No matching Door 1 audit records.")
        return
    table = Table(title="Sanctum Portal Browser Audit Log")
    table.add_column("#", justify="right")
    table.add_column("Timestamp")
    table.add_column("Lane")
    table.add_column("Action")
    table.add_column("Decision")
    for idx, r in enumerate(rows, start=1):
        table.add_row(
            str(idx),
            str(r.get("ts", ""))[:19],
            str(r.get("lane", "")),
            str(r.get("action", "")),
            str(r.get("decision", "")),
        )
    console.print(table)


@browser_app.command(
    "clean", help="Delete quarantined downloads, lane state, and saved profiles for one or all lanes."
)
def clean_cmd(
    lane: Annotated[
        str | None, typer.Argument(help="Optional lane name (omit to clean all lanes).")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = browser_lane.clean_browser_lane(lane)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    lanes_str = ", ".join(data["cleaned_lanes"]) or "none"
    console.print(
        f"Cleaned lanes ({lanes_str}); removed {data['removed_files']} file(s) inside {data['browser_root']}."
    )
