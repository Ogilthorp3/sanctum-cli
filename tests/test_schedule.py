"""``sanctum schedule`` reads the devices.yaml that screen-time reads.

It looked for ``person.curfew.weekday`` (the real key is
``person.schedule.weekday.curfew``), so each time was a dash. It went through
``shared_devices`` as a list, so one shared device stopped it with an
``AttributeError``. And it did not know ``SANCTUM_DEVICES_FILE``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from typer.testing import CliRunner

from sanctum_cli.cli import app

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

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


def _show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> str:
    devices = tmp_path / "devices.yaml"
    devices.write_text(text, encoding="utf-8")
    monkeypatch.setenv("SANCTUM_DEVICES_FILE", str(devices))
    result = CliRunner().invoke(app, ["schedule"])
    assert result.exit_code == 0, result.output
    return result.output


def _row(output: str, *words: str) -> bool:
    return any(all(word in line for word in words) for line in output.splitlines())


def test_the_times_of_each_child_and_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _show(tmp_path, monkeypatch, EXAMPLE)
    assert _row(out, "alex", "Sunday to Thursday", "21:00", "07:00")
    assert _row(out, "alex", "Friday", "22:45", "08:15")  # not quoted: YAML gives minutes
    assert _row(out, "alex", "Holidays", "22:30", "08:30")
    assert _row(out, "Sam [the small one]", "Every night", "20:00", "06:45")
    assert _row(out, "Living Room TV", "Friday and Saturday", "23:00", "09:00")
    assert "parent1" not in out


def test_a_shared_device_follows_the_children(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "Shared devices close with the first child" in _show(tmp_path, monkeypatch, EXAMPLE)


def test_a_file_without_a_schedule_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _show(tmp_path, monkeypatch, "family:\n  alex: { role: child }\n")
    assert "No schedule is written in devices.yaml." in out
