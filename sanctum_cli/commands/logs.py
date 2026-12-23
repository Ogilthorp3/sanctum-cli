"""``sanctum logs <service>`` — tail the right log file for a service.

Beta-tester-friendly: they don't need to know that R2D2's audit log is
``~/.sanctum/logs/r2d2-audit.jsonl`` or that proxyd's stderr lands at
``~/.sanctum/logs/proxyd.log``. They run ``sanctum logs r2d2`` and the
right tail-with-follow stream comes through.

Defaults to ``--follow`` and ``--lines 50``. ``--once`` for a snapshot.
"""

from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

console = Console()

# `sanctum haus install` writes to the first folder. An older haus still writes to the second one.
LOG_DIRS = (Path.home() / ".sanctum/logs", Path.home() / ".openclaw/logs")

LOG_MAP: dict[str, list[str | Path]] = {
    "r2d2":             ["r2d2-audit.jsonl", "r2d2-heartbeat.log"],
    "kitchen-loop":     ["kitchen-loop.log"],
    "proxyd":           ["proxyd.log"],
    "yoda":             ["sanctum-mlx.log"],
    "coder":            ["sanctum-mlx-coder.log"],
    "cathedral":        ["sanctum-mlx.log", "sanctum-mlx-coder.log"],
    "bridge":           ["sanctum-bridge.log"],
    "force-flow":       ["force-flow.log"],
    "watchdog":         ["watchdog.log", "watchdog-rust.log"],
    "agent-trace":      ["agent-trace.log"],
    "ram-sentinel":     ["ram-sentinel.log"],
    "launchd-health":   ["launchd-health.log"],
    "signal":           ["signal-health.log", "yoda-signal.log"],
    "backup":           ["daily-backup.log", "backup.log"],
    "self-test":        ["self-test.log"],
    "log-rotate":       ["log-rotate.log"],
    "memory-vault":     ["memory-vault.log"],
    "presidio":         ["presidio.log"],
    "msg-bus":          ["msg-bus.log"],
    "chitti":           ["chitti.log"],
    "castellan":        ["castellan.log"],
    "thalamus":         ["thalamus.log"],
    "triage":           ["triage.log"],
    "pressure-valve":   ["pressure-valve.log"],
    "endocrine-gland":  ["endocrine-gland.log"],
    "chi":              ["chi.log"],
    "dragon":           ["dragon.log"],
}


def _log_path(name: str | Path) -> Path:
    """This log in the folder where it was written last."""
    found = [d / name for d in LOG_DIRS if (d / name).is_file()]
    return max(found, key=lambda p: p.stat().st_mtime) if found else LOG_DIRS[0] / name


def paths_for(service: str) -> list[Path]:
    """The log files of a service. Empty when nobody knows the service."""
    return [_log_path(name) for name in LOG_MAP.get(service.lower(), [])]


def logs_command(
    service: Annotated[
        str | None,
        typer.Argument(help="Service name. `sanctum logs --list` to see all known services."),
    ] = None,
    follow: Annotated[
        bool, typer.Option("--follow/--once", "-f", help="Stream (default) or one-shot snapshot."),
    ] = True,
    lines: Annotated[
        int, typer.Option("--lines", "-n", help="How many lines of history to show first."),
    ] = 50,
    list_services: Annotated[
        bool, typer.Option("--list", help="List known services + their log file paths."),
    ] = False,
) -> None:
    if list_services or service == "list":
        console.print("[bold]Known services:[/]")
        for name in sorted(LOG_MAP):
            for p in paths_for(name):
                marker = "✓" if p.is_file() else "·"
                console.print(f"  {marker}  {name:18s}  {p}")
        return

    if not service:
        console.print("[red]missing service name.[/]")
        console.print("Run `sanctum logs --list` to see known services.")
        raise typer.Exit(code=2)

    paths = paths_for(service)
    if not paths:
        console.print(f"[red]unknown service:[/] {service}")
        console.print("Run `sanctum logs --list` to see what's known.")
        raise typer.Exit(code=2)

    # Filter to paths that actually exist.
    extant = [p for p in paths if p.is_file()]
    if not extant:
        console.print(f"[yellow]no log files exist yet for {service}.[/]")
        console.print("Expected locations:")
        for p in paths:
            console.print(f"  {p}")
        raise typer.Exit(code=2)

    args = ["tail", f"-n{lines}"]
    if follow:
        args.append("-f")
    args.extend(str(p) for p in extant)

    # exec replaces this process with tail so Ctrl-C is clean.
    with contextlib.suppress(KeyboardInterrupt):
        subprocess.run(args, check=False)
