"""``sanctum schedule``: when the screens of the household open and close in a usual week.

Read-only. It follows ``house_schedule.py`` in sanctum-haus/sanctum-screen-time: the hours of a Friday, a
Saturday or a Sunday count from midnight to midnight, those of the weekend and of the weekdays from noon to
noon, and an hour that is not written has a default. More time for once is ``POST /screen/override``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from sanctum_cli.commands.devices import _load_devices
from sanctum_cli.haus import haus_required

console = Console()

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_NAMED = {4: "friday", 5: "saturday", 6: "sunday"}
_NOON = 12 * 60
_DAY = 24 * 60
_WEEK = 7 * _DAY
_ALWAYS_OPEN = ("always open", "")


def _minutes(value: object) -> int | None:
    """The minutes since midnight. None: no curfew. YAML reads an unquoted 21:00 as 1260, and ``off`` as False."""
    if not value:
        return None
    if isinstance(value, int) and value is not True and value < _DAY:
        return value
    hour, colon, minute = str(value).partition(":")
    if colon and hour.isdecimal() and minute.isdecimal() and int(hour) < 24 and int(minute) < 60:
        return int(hour) * 60 + int(minute)
    raise ValueError(f"{value!r} is not an hour. Write it like \"21:00\".")


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _pair(row: dict[str, Any], curfew: str, wake: str) -> tuple[int, int] | None:
    """The curfew and the wake of a row, with their defaults. None: this row closes nothing."""
    closes, opens = _minutes(row.get("curfew", curfew)), _minutes(row.get("wake", wake))
    return None if closes is None or opens is None else (closes, opens)


def _hours(info: dict[str, Any], day: int, *, morning: bool) -> tuple[int, int] | None:
    """The curfew and the wake that count in the morning or in the rest of a day (0 is Monday)."""
    layers = info.get("schedule")
    if not layers:
        return _pair(info, "22:00", "07:00")
    named = layers.get(_NAMED.get(day)) or {}
    if named.get("curfew") and named.get("wake"):
        return _pair(named, "", "")
    if (day - 1 if morning else day) in (4, 5) and "weekend" in layers:
        return _pair(layers["weekend"] or {}, "23:00", "09:00")
    return _pair(layers.get("weekday", layers) or {}, "21:30", "07:00")


def _usual_week(info: dict[str, Any]) -> list[bool]:
    """For each minute from Monday at midnight on: are the screens closed?"""
    week = []
    for half in range(14):
        curfew, wake = _hours(info, half // 2, morning=half % 2 == 0) or (0, 0)
        for minute in range(half % 2 * _NOON, half % 2 * _NOON + _NOON):
            if curfew > wake:  # over midnight
                week.append(minute >= curfew or minute < wake)
            else:
                week.append(curfew <= minute < wake)
    return week


def _usual_rows(info: dict[str, Any]) -> list[tuple[str, str, str]]:
    """The days, when the screens open, and when they close after that. 1 row for days with the same hours."""
    closed = _usual_week(info)
    if not any(closed):
        return [("Every day", *_ALWAYS_OPEN)]
    found: list[tuple[int, int, str, str]] = []  # the first day, the last day, opens, closes
    for at in range(_WEEK):
        if closed[at] or not closed[at - 1]:
            continue
        end = next(minute for minute in range(at, at + _WEEK) if closed[minute % _WEEK])
        day, opens, closes = at // _DAY, _clock(at % _DAY), _clock(end % _DAY)
        if end % _DAY == 0 and end // _DAY == day + 1:
            closes = "midnight"
        elif end // _DAY == day + 1:
            closes += " (next day)"
        elif end // _DAY > day:
            closes += f" ({_DAYS[end // _DAY % 7]})"
        first = day
        if found and found[-1][1:] == (day - 1, opens, closes):
            first = found.pop()[0]
        found.append((first, day, opens, closes))
    return [(_days(first, last), opens, closes) for first, last, opens, closes in found]


def _days(first: int, last: int) -> str:
    if last - first == 6:
        return "Every day"
    if first == last:
        return _DAYS[first]
    return f"{_DAYS[first]} {'and' if last - first == 1 else 'to'} {_DAYS[last]}"


def _study_runs(study: dict[str, Any], now: datetime) -> bool:
    """A night begins at noon. An end that cannot be read does not end the period."""
    if not study.get("enabled"):
        return False
    try:
        until = datetime.strptime(str(study.get("until")), "%Y-%m-%d").date()
    except ValueError:
        return True
    return (now - timedelta(hours=12)).date() <= until


def rows(info: dict[str, Any], now: datetime) -> list[tuple[str, str, str]]:
    """What the table shows for 1 child or 1 screen: the days, when it opens, when it closes."""
    layers = info.get("schedule") or {}
    found = _usual_rows(info)
    if "holiday" in layers:
        if hours := _pair(layers["holiday"] or {}, "23:00", "09:00"):
            found.append(("Before a day off", "as usual", _clock(hours[0])))
            found.append(("On a day off", _clock(hours[1]), "as usual"))
        else:
            found.append(("Before a day off", *_ALWAYS_OPEN))
    study = layers.get("study_mode") or {}
    if _study_runs(study, now):
        days = f"Study period, until {study['until']}" if study.get("until") else "Study period"
        hours = _pair(study, "20:00", "07:00")
        found.insert(0, (days, _clock(hours[1]), _clock(hours[0])) if hours else (days, *_ALWAYS_OPEN))
    return found


def _targets(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Each child and each screen. Screen-time closes nothing for a parent."""
    people = (data.get("family") or {}).items()
    children = [(key, info) for key, info in people if not isinstance(info, dict) or info.get("role") == "child"]
    return [(str(key), info or {}) for key, info in [*children, *(data.get("screens") or {}).items()]]


def schedule_command() -> None:
    """Show when the household's screens open and close."""
    haus_required("screen-time")
    data = _load_devices()
    if data is None:
        console.print("[yellow]No devices.yaml found — no schedule to show.[/]")
        raise typer.Exit(code=2)

    table = Table(title="Household schedule", show_header=True, header_style="bold cyan")
    for column in ("Who", "Days", "Opens", "Closes"):
        table.add_column(column)
    problems, study = [], False
    for key, info in _targets(data):
        try:
            found = rows(info, datetime.now())
        except ValueError as exc:
            problems.append(f"{key}: {exc}")
            continue
        except (AttributeError, TypeError):
            problems.append(f"{key}: this is not a schedule that screen-time knows.")
            continue
        for i, cells in enumerate(found):
            table.add_row(Text("" if i else str(info.get("name", key))), *cells)
            study = study or cells[0].startswith("Study")
    if table.row_count:
        console.print(table)
        if study:
            console.print("A study period counts in place of the rows below it.")
        if data.get("shared_devices"):
            console.print("Shared devices close with the first child and open with the last one.")
    elif not problems:
        console.print("No child and no screen is written in devices.yaml.")
    for problem in problems:
        console.print(Text(problem, style="yellow"))
    console.print()

    console.print(
        "[dim]To give a child more time once (e.g., for a school event):[/]\n"
        "  curl -X POST http://127.0.0.1:4077/screen/override -d '{\"target\":\"NAME\",\"minutes\":30}'"
    )
    if problems:
        raise typer.Exit(code=1)
