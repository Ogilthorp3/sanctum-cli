"""``sanctum schedule`` shows the hours that screen-time uses.

It works them out as ``house_schedule.py`` in sanctum-haus/sanctum-screen-time does, day by day. The rows of
devices.yaml are hard to read by hand: the hours of a Friday count from midnight to midnight, the hours of the
weekend and of the weekdays from noon to noon.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import schedule

if TYPE_CHECKING:
    from pathlib import Path

# The shape of devices.example.yaml in sanctum-haus/sanctum-screen-time.
EXAMPLE = """
family:
  alex:
    role: child
    schedule:
      weekday: { curfew: "21:00", wake: "07:00" }
      friday: { curfew: 22:45, wake: 08:15 }
      holiday: { curfew: "22:30", wake: "08:30" }
  sam:
    name: "Sam [the small one]"
    role: child
    curfew: "20:00"
    wake: "06:45"
  parent1:
    role: parent
    curfew: "23:30"
    personal_devices: []
shared_devices:
  console1:
    name: "Game Console"
    mac: "02:00:00:00:0A:30"
screens:
  living_room_tv:
    name: "Living Room TV"
    schedule:
      weekend: { curfew: "23:00", wake: "09:00" }
"""


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, *, code: int = 0) -> str:
    devices = tmp_path / "devices.yaml"
    devices.write_text(text, encoding="utf-8")
    monkeypatch.setenv("SANCTUM_DEVICES_FILE", str(devices))
    result = CliRunner().invoke(app, ["schedule"])
    assert result.exit_code == code, result.output
    return result.output


def _rows(output: str) -> list[list[str]]:
    return [[cell.strip() for cell in line.split("│")[1:-1]] for line in output.splitlines() if "│" in line]


def _week(**layers: dict[str, object]) -> list[tuple[str, str, str]]:
    return schedule.rows({"schedule": layers}, datetime(2026, 12, 26, 10, 0))


def test_each_day_shows_when_the_screens_open_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run(tmp_path, monkeypatch, EXAMPLE)
    assert _rows(out) == [
        ["alex", "Monday to Thursday", "07:00", "21:00"],
        ["", "Friday", "08:15", "22:45"],  # not quoted: YAML gives the minutes
        ["", "Saturday and Sunday", "07:00", "21:00"],
        ["", "Before a day off", "as usual", "22:30"],
        ["", "On a day off", "08:30", "as usual"],
        ["Sam [the small one]", "Every day", "06:45", "20:00"],
        ["Living Room TV", "Monday to Thursday", "07:00", "21:30"],
        ["", "Friday", "07:00", "23:00"],
        ["", "Saturday", "09:00", "23:00"],
        ["", "Sunday", "09:00", "21:30"],
    ]
    assert "Shared devices close with the first child and open with the last one." in out


def test_a_child_without_hours_gets_those_of_screen_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``sanctum onboard`` writes a child like this one."""
    out = _run(tmp_path, monkeypatch, "family:\n  alex: { role: child, personal_devices: [] }\n")
    assert _rows(out) == [["alex", "Every day", "07:00", "22:00"]]


def test_an_hour_that_is_not_written_has_a_default() -> None:
    assert _week(weekday={"curfew": "20:00"}, weekend={"wake": "10:00"}, holiday={}) == [
        ("Monday to Thursday", "07:00", "20:00"),
        ("Friday", "07:00", "23:00"),
        ("Saturday", "10:00", "23:00"),
        ("Sunday", "10:00", "20:00"),
        ("Before a day off", "as usual", "23:00"),
        ("On a day off", "09:00", "as usual"),
    ]


def test_a_named_day_counts_from_midnight_to_midnight() -> None:
    """The wake of a Friday is its own morning, not the one of Saturday."""
    week = {"weekday": {"curfew": "21:00", "wake": "07:00"}, "weekend": {"curfew": "22:30", "wake": "08:30"}}
    assert _week(**week, friday={"curfew": "22:15", "wake": "15:00"})[1:] == [
        ("Friday", "15:00", "22:15"),
        ("Saturday", "08:30", "22:30"),
        ("Sunday", "08:30", "21:00"),
    ]


def test_a_curfew_after_midnight_is_the_one_of_the_day_before() -> None:
    assert _week(weekday={"curfew": "21:00", "wake": "07:00"}, weekend={"curfew": "00:30", "wake": "10:00"}) == [
        ("Monday to Thursday", "07:00", "21:00"),
        ("Friday", "07:00", "00:30 (next day)"),
        ("Saturday", "10:00", "00:30 (next day)"),
        ("Sunday", "10:00", "21:00"),
    ]
    assert _week(weekday={"curfew": "00:00", "wake": "07:00"}) == [("Every day", "07:00", "midnight")]


def test_off_is_no_curfew() -> None:
    assert _week(weekday={"curfew": False, "wake": "07:00"}) == [("Every day", "always open", "")]
    assert _week(weekday={"curfew": False}, weekend={"curfew": "23:00", "wake": "09:00"}) == [
        ("Saturday", "09:00", "23:00"),
        ("Sunday", "09:00", "23:00 (Friday)"),
    ]
    # A named day needs both hours. Else the rows below it count.
    assert _week(weekday={"curfew": "21:00", "wake": "07:00"}, friday={"curfew": False, "wake": False}) == [
        ("Every day", "07:00", "21:00")
    ]
    assert _week(holiday={"curfew": False}, study_mode={"enabled": True, "curfew": False}) == [
        ("Study period", "always open", ""),
        ("Every day", "07:00", "21:30"),
        ("Before a day off", "always open", ""),
    ]


@pytest.mark.parametrize(
    ("study", "runs"),
    [
        ({"enabled": True}, "Study period"),
        ({"enabled": True, "until": "2026-12-25"}, "Study period, until 2026-12-25"),
        ({"enabled": True, "until": "2026-12-24"}, None),
        ({"enabled": False, "until": "2027-06-20"}, None),
        ({}, None),
    ],
)
def test_a_study_period_shows_only_while_it_runs(study: dict[str, object], runs: str | None) -> None:
    """On December 26 at 10:00 the night of December 25 counts."""
    rows = _week(study_mode={**study, "curfew": "19:00", "wake": "07:30"})
    assert rows == [*([(runs, "07:30", "19:00")] if runs else []), ("Every day", "07:00", "21:30")]


@pytest.mark.parametrize(
    ("alex", "says"),
    [
        ("{ role: child, curfew: 9pm }", "alex: '9pm' is not an hour. Write it like \"21:00\"."),
        ("{ role: child, curfew: 24:00 }", "alex: 1440 is not an hour. Write it like \"21:00\"."),
        ("{ role: child, schedule: { friday: 22:00 } }", "alex: this is not a schedule that screen-time knows."),
        ("{ role: child, schedule: [21, 7] }", "alex: this is not a schedule that screen-time knows."),
        ("child", "alex: this is not a schedule that screen-time knows."),
    ],
)
def test_an_hour_that_cannot_be_read_does_not_hide_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alex: str, says: str
) -> None:
    out = _run(tmp_path, monkeypatch, f"family:\n  alex: {alex}\n  sam: {{ role: child }}\n", code=1)
    assert _rows(out) == [["sam", "Every day", "07:00", "22:00"]]
    assert says in out


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("family: {}\n", "No child and no screen is written in devices.yaml."),
        ("family:\n  parent1: { role: parent }\n", "No child and no screen is written in devices.yaml."),
    ],
)
def test_a_file_without_a_child_or_a_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, says: str
) -> None:
    assert says in _run(tmp_path, monkeypatch, text)


@pytest.mark.parametrize("command", ["schedule", "devices"])
@pytest.mark.parametrize(
    ("text", "says"),
    [
        ('family:\n  alex: { role: child, curfew: "21:00 }\n', "could not read"),
        ("", "is not a YAML mapping"),
        ("family: [alex, sam]\n", "`family` in devices.yaml needs a name for each entry"),
    ],
)
def test_a_file_that_cannot_be_read_is_not_a_lost_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, text: str, says: str
) -> None:
    devices = tmp_path / "devices.yaml"
    devices.write_text(text, encoding="utf-8")
    monkeypatch.setenv("SANCTUM_DEVICES_FILE", str(devices))
    result = CliRunner().invoke(app, [command])
    assert result.exit_code != 0
    assert says in " ".join(str(result.exception or "").split()) + " ".join(result.output.split())
    assert "No devices.yaml found" not in result.output
