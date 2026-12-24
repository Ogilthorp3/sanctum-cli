"""``sanctum agent`` — manage haus.sanctum.* LaunchAgents.

Wraps ``launchctl bootstrap``/``bootout``/``list`` with typed errors and
an HTTP-quality status table. ``logs`` follows the StandardOutPath /
StandardErrorPath declared in the plist (parsed via ``plutil -convert
json``), avoiding hardcoded log locations.
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from sanctum_cli.errors import LocalError, UserError

console = Console()

LAUNCHCTL_BIN = "/bin/launchctl"
PLUTIL_BIN = "/usr/bin/plutil"
LAUNCHCTL_TIMEOUT_S = 5
PLIST_LOCATIONS = [
    Path("~/Library/LaunchAgents").expanduser(),
    Path("/Library/LaunchAgents"),
]
SANCTUM_PREFIX = "haus.sanctum."

Status = Literal["RUNNING", "LOADED", "FAILED", "STOPPED"]


@dataclass(frozen=True, slots=True)
class AgentRow:
    label: str
    pid: str
    last_exit: str
    status: Status


def stopped_path() -> Path:
    return Path.home() / ".sanctum" / "state" / "stopped-services.json"


def _this_start() -> str:
    """A name for the time since the last start of the Mac. After a restart it is another one."""
    done = subprocess.run(
        ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
        capture_output=True,
        text=True,
        timeout=LAUNCHCTL_TIMEOUT_S,
        check=False,
    )
    return done.stdout.strip()


def stopped_by_user() -> set[str]:
    """The services that the user stopped. The daily upkeep does not start them again.

    A stop holds until the Mac restarts, because macOS starts every service then.
    """
    try:
        note = json.loads(stopped_path().read_text(encoding="utf-8"))
        return set(note["services"]) if note["start"] == _this_start() else set()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return set()


def save_stopped(labels: set[str]) -> None:
    path = stopped_path()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if not labels:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        note = {"start": _this_start(), "services": sorted(labels)}
        path.write_text(json.dumps(note) + "\n", encoding="utf-8")


def _launchctl_list() -> list[AgentRow]:
    if not shutil.which(LAUNCHCTL_BIN):
        return []
    try:
        out = subprocess.run(
            [LAUNCHCTL_BIN, "list"],
            capture_output=True,
            text=True,
            timeout=LAUNCHCTL_TIMEOUT_S,
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return []
    rows: list[AgentRow] = []
    for raw in out.stdout.splitlines()[1:]:
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        pid, last_exit, label = parts[0], parts[1], parts[2]
        if not label.startswith(SANCTUM_PREFIX):
            continue
        rows.append(
            AgentRow(label=label, pid=pid, last_exit=last_exit, status=_compute_status(pid, last_exit))
        )
    rows.sort(key=lambda r: r.label)
    return rows


def _compute_status(pid: str, last_exit: str) -> Status:
    if pid not in ("-", "0"):
        return "RUNNING"
    try:
        rc = int(last_exit)
    except ValueError:
        return "LOADED"
    if rc == 0:
        return "LOADED"
    return "FAILED"


def _color(status: str) -> str:
    return {
        "RUNNING": "[green]RUNNING[/]",
        "LOADED": "[cyan]LOADED[/]",
        "FAILED": "[red]FAILED[/]",
        "STOPPED": "[dim]STOPPED[/]",
    }.get(status, status)


def _file_of(label: str) -> Path | None:
    """The plist of a service. For the disk of a Mac, ``MLX`` is ``mlx``. For launchd it is not."""
    wanted = f"{label}.plist".casefold()
    for base in PLIST_LOCATIONS:
        with contextlib.suppress(OSError):
            for path in base.iterdir():
                if path.name.casefold() == wanted:
                    return path
    return None


def full_label(name: str) -> str:
    """``mlx``, or ``sanctum-mlx`` as in ``sanctum haus status``, for ``haus.sanctum.mlx``."""
    short = name.lower().removeprefix("sanctum-")
    short = "memory-vault" if short == "memory" else short
    labels = [name] if "." in name else [f"{SANCTUM_PREFIX}{name}", f"{SANCTUM_PREFIX}{short}"]
    for label in labels:
        if file := _file_of(label):
            return file.stem
    return labels[-1]


def _resolve_plist(label: str) -> Path:
    if file := _file_of(label):
        return file
    msg = f"plist not found for {label} in {[str(p) for p in PLIST_LOCATIONS]}"
    raise UserError(msg, fix="`sanctum agent list` names the services of this Mac")


def _read_plist(plist: Path) -> dict[str, object]:
    if shutil.which(PLUTIL_BIN):
        proc = subprocess.run(
            [PLUTIL_BIN, "-convert", "json", "-o", "-", str(plist)],
            capture_output=True,
            text=True,
            timeout=LAUNCHCTL_TIMEOUT_S,
            check=False,
        )
        if proc.returncode == 0:
            parsed: dict[str, object] = json.loads(proc.stdout)
            return parsed
    # Fallback for Linux / when plutil isn't present
    fallback: dict[str, object] = dict(plistlib.loads(plist.read_bytes()))
    return fallback


def _gui_target() -> str:
    return f"gui/{os.getuid()}"


# ─── public commands ───────────────────────────────────────────────


def agent_list(json_output: bool = False) -> None:
    from sanctum_cli.commands import haus_cmd

    rows = _launchctl_list()
    files = {file.stem for base in PLIST_LOCATIONS for file in base.glob(f"{SANCTUM_PREFIX}*.plist")}
    for label in files - {row.label for row in rows}:
        if haus_cmd._launchctl("print", f"{_gui_target()}/{label}") == 113:
            rows.append(AgentRow(label=label, pid="-", last_exit="-", status="STOPPED"))
    rows.sort(key=lambda r: r.label)
    if json_output:
        print(
            json.dumps(
                [
                    {"label": r.label, "pid": r.pid, "last_exit": r.last_exit, "status": r.status}
                    for r in rows
                ],
                indent=2,
            )
        )
        return
    if not rows:
        console.print("[dim]no haus.sanctum.* agents loaded[/]")
        return
    t = Table(title=f"haus.sanctum.* LaunchAgents ({len(rows)})", show_header=True, header_style="bold")
    t.add_column("label")
    t.add_column("pid", justify="right")
    t.add_column("last exit", justify="right")
    t.add_column("status", justify="right")
    for r in rows:
        t.add_row(r.label, r.pid, r.last_exit, _color(r.status))
    console.print(t)


def agent_status(label: str) -> None:
    label = full_label(label)
    rows = _launchctl_list()
    row = next((r for r in rows if r.label == label), None)
    if row is None:
        console.print(f"[red]{label}[/] not loaded")
        msg = f"{label} not in launchctl list"
        raise UserError(msg, fix=f"sanctum agent start {label}")
    console.print(f"[bold]{row.label}[/]")
    console.print(f"  pid:       {row.pid}")
    console.print(f"  last_exit: {row.last_exit}")
    console.print(f"  status:    {_color(row.status)}")
    plist = _resolve_plist(label)
    console.print(f"  plist:     {plist}")
    info = _read_plist(plist)
    out_path = info.get("StandardOutPath")
    err_path = info.get("StandardErrorPath")
    if out_path:
        console.print(f"  stdout →   {out_path}")
    if err_path and err_path != out_path:
        console.print(f"  stderr →   {err_path}")


def _run_launchctl(args: list[str]) -> None:
    proc = subprocess.run(
        [LAUNCHCTL_BIN, *args],
        capture_output=True,
        text=True,
        timeout=LAUNCHCTL_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        msg = f"launchctl {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()[:160]}"
        raise LocalError(msg)


def agent_start(label: str) -> None:
    label = full_label(label)
    plist = _resolve_plist(label)
    save_stopped(stopped_by_user() - {label})
    _run_launchctl(["bootstrap", _gui_target(), str(plist)])
    console.print(f"[green]✓[/] bootstrapped {label}")


def agent_stop(label: str) -> None:
    from sanctum_cli.commands import haus_cmd

    label = full_label(label)
    code = haus_cmd._launchctl("bootout", f"{_gui_target()}/{label}")
    was_away = code in (3, 113)
    if was_away:
        _resolve_plist(label)  # a name that is no service is an error
    elif code not in (0, haus_cmd.STILL_ENDING, haus_cmd.NO_REPLY):
        raise LocalError(f"launchctl bootout {_gui_target()}/{label} failed (rc={code})")
    # The note also keeps a service away that was away already, or that ends slowly.
    save_stopped(stopped_by_user() | {label})
    if was_away:
        console.print(f"[green]✓[/] {label} was stopped already")
    elif code and not haus_cmd.has_ended(label):
        console.print(f"[yellow]{label} is still ending[/]")
    else:
        console.print(f"[green]✓[/] booted out {label}")


def agent_restart(label: str) -> None:
    from sanctum_cli.commands.haus_cmd import load_job

    label = full_label(label)
    plist = _resolve_plist(label)
    save_stopped(stopped_by_user() - {label})
    if not load_job(plist, label):
        msg = f"macOS did not start {label}"
        raise LocalError(msg, fix="sanctum haus start")
    console.print(f"[green]✓[/] restarted {label}")


def agent_logs(
    label: str,
    *,
    follow: bool = False,
    lines: int = 50,
) -> None:
    label = full_label(label)
    plist = _resolve_plist(label)
    info = _read_plist(plist)
    out_path = info.get("StandardOutPath")
    err_path = info.get("StandardErrorPath")
    log_paths: list[Path] = []
    if out_path:
        log_paths.append(Path(str(out_path)).expanduser())
    if err_path and err_path != out_path:
        log_paths.append(Path(str(err_path)).expanduser())
    if not log_paths:
        msg = f"{label} has no StandardOutPath / StandardErrorPath in its plist"
        raise UserError(msg, fix="add a StandardOutPath to the plist or check `agent status`")

    existing = [p for p in log_paths if p.exists()]
    if not existing:
        console.print("[dim]no log files exist yet (the agent may not have run)[/]")
        if not follow:
            return

    if not follow:
        for p in existing:
            console.print(f"[bold cyan]── {p} ──[/]")
            with p.open(encoding="utf-8", errors="replace") as fh:
                tail = _tail_lines(fh, lines)
                for line in tail:
                    console.print(line.rstrip(), markup=False)
        return

    # Follow mode: open all paths, seek to end, poll
    handles = [p.open(encoding="utf-8", errors="replace") for p in existing]
    try:
        for h in handles:
            h.seek(0, os.SEEK_END)
        console.print("[dim](following — Ctrl-C to stop)[/]")
        while True:
            wrote = False
            for p, h in zip(existing, handles, strict=False):
                line = h.readline()
                if line:
                    console.print(f"[dim]{p.name}[/] {escape(line.rstrip())}")
                    wrote = True
            if not wrote:
                time.sleep(0.5)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped[/]")
    finally:
        for h in handles:
            h.close()


def _tail_lines(fh, n: int) -> list[str]:  # type: ignore[no-untyped-def]
    """Return the last ``n`` lines of an open text file. Memory-bounded."""
    if n <= 0:
        return []
    lines: list[str] = []
    for line in fh:
        lines.append(line)
        if len(lines) > n:
            lines.pop(0)
    return lines


# Tiny re-export so other modules can use the typed Annotated cleanly
__all__ = [
    "AgentRow",
    "_color",
    "_launchctl_list",
    "agent_list",
    "agent_logs",
    "agent_restart",
    "agent_start",
    "agent_status",
    "agent_stop",
]
