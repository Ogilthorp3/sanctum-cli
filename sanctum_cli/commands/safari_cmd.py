"""``sanctum safari`` CLI: cast and co-work in Safari on the best present screen."""

from __future__ import annotations

import json
import sys
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import safari_cowork
from sanctum_cli.errors import SanctumError, UserError

safari_app = typer.Typer(
    help="Cast and drive live Safari co-working sessions on the best co-located Mac screen."
)

console = Console()
err_console = Console(stderr=True)


def _fail(exc: SanctumError) -> None:
    err_console.print(f"[red]error:[/red] {exc.message}")
    if exc.fix:
        err_console.print(f"[yellow]fix:[/yellow] {exc.fix}")
    raise typer.Exit(code=int(exc.exit_code)) from exc


@safari_app.command(
    "screens",
    help="Probe local and hive screens, co-location (TB5/LAN), lock state, and Safari readiness.",
)
def screens_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        nodes = safari_cowork.probe_screens()
        choice = safari_cowork.pick_best_screen(nodes)
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(choice.to_dict(), indent=2))
        return

    table = Table(title="Sanctum Safari Co-Work Screens")
    table.add_column("#", justify="right")
    table.add_column("Node")
    table.add_column("Display")
    table.add_column("Link / Lock")
    table.add_column("Safari")
    for idx, n in enumerate(choice.nodes, start=1):
        best_mark = " (BEST)" if n.node == choice.chosen.node else ""
        if n.display:
            disp = n.display.label
        elif n.reachable:
            disp = "headless (no display)"
        else:
            disp = n.error or "unreachable"
        lock_str = "locked" if n.locked is True else ("unlocked" if n.locked is False else "unknown")
        link_str = f"{n.colocation_label} / {lock_str}" if n.reachable else "offline"
        if not n.reachable:
            saf_str = "offline"
        elif n.safari_js_ready:
            saf_str = f"JS ready ({n.safari_tabs} tabs)"
        elif n.safari_running:
            saf_str = f"running, JS off ({n.safari_tabs} tabs)"
        else:
            saf_str = "not running"
        table.add_row(str(idx), f"{n.node}{best_mark}", disp, link_str, saf_str)
    console.print(table)
    console.print(choice.reason)


@safari_app.command("status", help="Show the currently pinned Safari co-working target.")
def status_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = safari_cowork.load_cowork_state()
    me = safari_cowork.local_node_id()
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "local_node": me,
                    "pinned": state is not None,
                    "state": state.to_dict() if state else None,
                    "state_path": str(safari_cowork.default_state_path()),
                },
                indent=2,
            )
        )
        return
    if state is None:
        console.print(f"No remote Safari target pinned (defaulting to local node '{me}').")
        return
    console.print(
        f"Pinned co-work target: {state.node} ({state.display}, {state.colocation}) "
        f"window {state.window} tab {state.tab}"
    )
    if state.url:
        console.print(f"URL: {state.url}")


@safari_app.command(
    "cast",
    help="Cast the active local Safari tab (or an explicit URL) to the best present screen and pin it.",
)
def cast_cmd(
    url: Annotated[
        str | None,
        typer.Argument(help="Optional https:// URL (omit to cast your active local Safari tab)."),
    ] = None,
    to: Annotated[
        str,
        typer.Option("--to", help="Destination node: 'auto' (best co-located screen), 'local', or a hive node."),
    ] = "auto",
    from_tab: Annotated[
        int | None,
        typer.Option("--from-tab", help="Explicit local Safari tab index to cast when URL is omitted."),
    ] = None,
    new_tab: Annotated[
        bool,
        typer.Option("--new-tab", help="Always open a new tab instead of focusing a matching open tab."),
    ] = False,
    move: Annotated[
        bool,
        typer.Option("--move", help="Close the source local tab after confirming it opened on the target."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.cast_session(
            url=url,
            to=to,
            from_tab=from_tab,
            new_tab=new_tab,
            move=move,
        )
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return

    st = res["state"]
    verb = "Focused existing tab" if res["reused"] else "Cast tab"
    console.print(
        f"{verb} on {st['node']} ({st['display']}) window {st['window']} tab {st['tab']}"
    )
    console.print(f"URL: {st['url']}")
    console.print(res["reason"])
    if res["source_closed"]:
        console.print("Closed source tab on local Mac.")


@safari_app.command(
    "pull",
    help="Pull the pinned remote Safari co-working tab back to this Mac and re-pin locally.",
)
def pull_cmd(
    close_remote: Annotated[
        bool,
        typer.Option("--close-remote", help="Close the remote tab after opening it locally."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.pull_session(close_remote=close_remote)
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    st = res["state"]
    console.print(
        f"Pulled co-work tab from {res['from_node']} to local {st['node']} "
        f"(window {st['window']} tab {st['tab']}): {st['url']}"
    )


@safari_app.command(
    "target",
    help="Pin a target node (auto, local, or hive node) and optional window/tab without opening a URL.",
)
def target_cmd(
    node: Annotated[str, typer.Argument(help="Target node: auto, local, or hive node name.")] = "auto",
    window: Annotated[int, typer.Option("--window", "-w", help="Safari window index.")] = 1,
    tab: Annotated[int | None, typer.Option("--tab", "-t", help="Safari tab index (default: active tab).")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.pin_target(node=node, window=window, tab=tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    st = res["state"]
    console.print(f"Pinned Safari co-work target to {st['node']} window {st['window']} tab {st['tab']}")
    if st["url"]:
        console.print(f"URL: {st['url']}")


@safari_app.command("tabs", help="List open Safari tabs on the pinned (or requested) node.")
def tabs_cmd(
    node: Annotated[str | None, typer.Option("--node", help="Override target node.")] = None,
    window: Annotated[int | None, typer.Option("--window", "-w", help="Safari window index.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.list_tabs(node=node, window=window)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    table = Table(title=f"Safari Tabs on {res['node']} (Window {res['window']})")
    table.add_column("#", justify="right")
    table.add_column("Flag")
    table.add_column("Title")
    table.add_column("URL")
    pinned = res["pinned_tab"]
    for t in res["tabs"]:
        flags: list[str] = []
        if t["tab"] == pinned:
            flags.append("pinned")
        if t["active"]:
            flags.append("active")
        table.add_row(str(t["tab"]), ",".join(flags), str(t["title"])[:60], str(t["url"])[:90])
    console.print(table)


@safari_app.command("open", help="Open or focus a URL on the pinned (or best) Safari screen.")
def open_cmd(
    url: Annotated[str, typer.Argument(help="Target https:// or http:// URL.")],
    node: Annotated[str | None, typer.Option("--node", help="Override target node (default: pinned or auto).")] = None,
    new_tab: Annotated[bool, typer.Option("--new-tab", help="Open a new tab even if URL is already open.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    state = safari_cowork.load_cowork_state()
    dest = node or (state.node if state else "auto")
    try:
        res = safari_cowork.cast_session(url=url, to=dest, new_tab=new_tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    st = res["state"]
    console.print(f"Opened on {st['node']} window {st['window']} tab {st['tab']}: {st['url']}")


@safari_app.command("goto", help="Navigate the pinned Safari tab to a new URL.")
def goto_cmd(
    url: Annotated[str, typer.Argument(help="Target https:// or http:// URL.")],
    node: Annotated[str | None, typer.Option("--node", help="Override target node.")] = None,
    window: Annotated[int | None, typer.Option("--window", "-w", help="Override Safari window.")] = None,
    tab: Annotated[int | None, typer.Option("--tab", "-t", help="Override Safari tab.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.navigate_pinned(url, node=node, window=window, tab=tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"Navigated {res['node']} window {res['window']} tab {res['tab']} to {res['url']}")


@safari_app.command("focus", help="Bring Safari and the pinned tab to the front on the target screen.")
def focus_cmd(
    node: Annotated[str | None, typer.Option("--node", help="Override target node.")] = None,
    window: Annotated[int | None, typer.Option("--window", "-w", help="Override Safari window.")] = None,
    tab: Annotated[int | None, typer.Option("--tab", "-t", help="Override Safari tab.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.focus_pinned(node=node, window=window, tab=tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"Focused {res['node']} window {res['window']} tab {res['tab']}: {res['title'] or res['url']}")


@safari_app.command("js", help="Evaluate JavaScript in the pinned Safari tab (local or remote over stdin).")
def js_cmd(
    expr: Annotated[str | None, typer.Argument(help="JavaScript expression (or pass --stdin).")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read JavaScript expression from stdin.")] = False,
    node: Annotated[str | None, typer.Option("--node", help="Override target node.")] = None,
    window: Annotated[int | None, typer.Option("--window", "-w", help="Override Safari window.")] = None,
    tab: Annotated[int | None, typer.Option("--tab", "-t", help="Override Safari tab.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        src = sys.stdin.read() if use_stdin else (expr or "")
        if not src.strip():
            raise UserError("Provide a JavaScript expression or pipe one via --stdin.")
        res = safari_cowork.eval_js(src, node=node, window=window, tab=tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    typer.echo(res["result"])


@safari_app.command("wait", help="Poll a JavaScript expression in the pinned Safari tab until truthy.")
def wait_cmd(
    expr: Annotated[str, typer.Argument(help="JavaScript expression expected to become truthy.")],
    timeout: Annotated[float, typer.Option("--timeout", help="Maximum wait in seconds.")] = 30.0,
    node: Annotated[str | None, typer.Option("--node", help="Override target node.")] = None,
    window: Annotated[int | None, typer.Option("--window", "-w", help="Override Safari window.")] = None,
    tab: Annotated[int | None, typer.Option("--tab", "-t", help="Override Safari tab.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = safari_cowork.wait_js(expr, timeout=timeout, node=node, window=window, tab=tab)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"Condition truthy on {res['node']} after {res['elapsed_sec']}s.")


@safari_app.command("reset", help="Clear any pinned remote Safari target and return to local mode.")
def reset_cmd() -> None:
    try:
        cleared = safari_cowork.clear_cowork_state()
    except SanctumError as exc:
        _fail(exc)
        return
    if cleared:
        console.print("Cleared pinned Safari co-working target; commands now target local Safari.")
    else:
        console.print("No pinned Safari co-working target was active.")
