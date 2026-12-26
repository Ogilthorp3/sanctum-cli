"""``sanctum schedule`` — show when the household's screens close and open.

Read-only view. Mutations are still through the screen-time API endpoints
(``POST /screen/override`` for one-off extensions) — that path has its
own audit trail.
"""

from __future__ import annotations

from typing import Any

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from sanctum_cli.commands.devices import _load_devices
from sanctum_cli.haus import haus_required

console = Console()

# The layers that screen-time knows, in its order: a named day beats the weekend.
_NIGHTS = (
    ("weekday", "Sunday to Thursday"),
    ("friday", "Friday"),
    ("saturday", "Saturday"),
    ("sunday", "Sunday"),
    ("weekend", "Friday and Saturday"),
    ("holiday", "Holidays"),
    ("study_mode", "Study period"),
)


def _clock(value: object) -> str:
    """``HH:MM``. YAML reads an unquoted 21:00 as 1260, the minutes since midnight."""
    if isinstance(value, int):
        return f"{value // 60:02d}:{value % 60:02d}"
    return str(value) if value else "—"


def _nights(info: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The nights that are written down for one person or screen."""
    schedule = info.get("schedule")
    if not isinstance(schedule, dict):
        return [("Every night", info)] if info.get("curfew") else []
    return [(label, schedule[key]) for key, label in _NIGHTS if isinstance(schedule.get(key), dict)]


def schedule_command() -> None:
    """Show when the household's screens close and open."""
    haus_required("screen-time")
    data = _load_devices()
    if data is None:
        console.print("[yellow]No devices.yaml found — no schedule to show.[/]")
        raise typer.Exit(code=2)

    table = Table(title="Household schedule", show_header=True, header_style="bold cyan")
    for column in ("Who", "Nights", "Closes", "Opens"):
        table.add_column(column)
    for section in ("family", "screens"):
        for key, info in (data.get(section) or {}).items():
            for label, night in _nights(info or {}):
                table.add_row(
                    Text(str(info.get("name", key))), label, _clock(night.get("curfew")), _clock(night.get("wake"))
                )
    if table.row_count:
        console.print(table)
        if data.get("shared_devices"):
            console.print("Shared devices close with the first child and open with the last one.")
    else:
        console.print("No schedule is written in devices.yaml.")
    console.print()

    console.print(
        "[dim]To give a child more time once (e.g., for a school event):[/]\n"
        "  curl -X POST http://127.0.0.1:4077/screen/override -d '{\"target\":\"NAME\",\"minutes\":30}'"
    )
