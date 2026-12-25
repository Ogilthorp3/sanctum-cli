"""Tests for ``sanctum screen-time holidays`` (list, add, remove, import)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import holidays as hol
from sanctum_cli.errors import UserError

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


_SAMPLE_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//School District//Calendar 2026-2027//EN
BEGIN:VEVENT
SUMMARY:Winter Break
DTSTART;VALUE=DATE:20261223
DTEND;VALUE=DATE:20270107
END:VEVENT
BEGIN:VEVENT
SUMMARY:Pedagogical Day - No Classes
DTSTART;VALUE=DATE:20270107
DTEND;VALUE=DATE:20270108
END:VEVENT
BEGIN:VEVENT
SUMMARY:First Day of School After Break
DTSTART;VALUE=DATE:20270108
DTEND;VALUE=DATE:20270109
END:VEVENT
BEGIN:VEVENT
SUMMARY:Midterm Exam Period
DTSTART;VALUE=DATE:20270119
DTEND;VALUE=DATE:20270122
END:VEVENT
BEGIN:VEVENT
SUMMARY:Basketball Practice
DTSTART:20270106T160000
DTEND:20270106T173000
END:VEVENT
END:VCALENDAR
"""

_SAMPLE_TEXT = """School Year 2026-2027 Important Dates
* December 23 to January 6: Winter Break (school closed)
* January 7: Pedagogical Day - no classes for students
* January 8: First day of school following Winter Break
* 12 février: Journée pédagogique (rencontres parents)
* 2027-06-07 to 2027-06-11: Exam period
"""


class TestParsers:
    def test_ics_parses_exclusive_dtend_and_filters_school_days(self) -> None:
        entries = hol.parse_ics(_SAMPLE_ICS)
        names = [e.name for e in entries]
        assert names == [
            "Winter Break",
            "Pedagogical Day - No Classes",
            "Midterm Exam Period",
        ]
        assert entries[0].start == date(2026, 12, 23)
        assert entries[0].end == date(2027, 1, 6)  # exclusive DTEND 20270107 -> inclusive Jan 6
        assert entries[0].kind == "holiday"
        assert entries[1].start == date(2027, 1, 7)
        assert entries[1].end == date(2027, 1, 7)
        assert entries[2].start == date(2027, 1, 19)
        assert entries[2].end == date(2027, 1, 21)
        assert entries[2].kind == "exam"

    def test_ics_include_all_keeps_regular_events(self) -> None:
        entries = hol.parse_ics(_SAMPLE_ICS, include_all=True)
        assert any(e.name == "Basketball Practice" for e in entries)

    def test_text_calendar_parses_en_fr_and_iso_across_year_boundary(self) -> None:
        entries = hol.parse_text_calendar(_SAMPLE_TEXT)
        by_name = {e.name: e for e in entries}
        wb = by_name["Winter Break (school closed)"]
        assert wb.start == date(2026, 12, 23)
        assert wb.end == date(2027, 1, 6)
        ped = by_name["Pedagogical Day - no classes for students"]
        assert ped.start == date(2027, 1, 7)
        assert ped.end == date(2027, 1, 7)
        fr_ped = by_name["Journée pédagogique (rencontres parents)"]
        assert fr_ped.start == date(2027, 2, 12)
        exam = by_name["Exam period"]
        assert exam.start == date(2027, 6, 7)
        assert exam.end == date(2027, 6, 11)
        assert exam.kind == "exam"
        # "First day of school" excluded by default.
        assert not any("First day of school" in n for n in by_name)

    def test_make_entry_rejects_bad_dates_and_inverted_ranges(self) -> None:
        with pytest.raises(UserError):
            hol.make_entry("Bad", "2027-02-30")
        with pytest.raises(UserError):
            hol.make_entry("Inverted", "2027-03-10", "2027-03-01")
        with pytest.raises(UserError):
            hol.make_entry("Bad kind", "2027-03-01", kind="other")


class TestHolidaysCliOfflineFile:
    def test_import_preview_then_apply_works_without_haus(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Offline --file mode works for EVERY Sanctum user, even without a haus.
        monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _c: False)
        ics = tmp_path / "school.ics"
        ics.write_text(_SAMPLE_ICS, encoding="utf-8")
        target = tmp_path / "holidays.yaml"

        # Preview does not create or modify target.
        res_prev = runner.invoke(
            app, ["screen-time", "holidays", "import", str(ics), "--file", str(target)]
        )
        assert res_prev.exit_code == 0, res_prev.output
        assert "Preview" in res_prev.output
        assert "Winter Break" in res_prev.output
        assert not target.exists()

        # Apply writes validated YAML.
        res_apply = runner.invoke(
            app,
            ["screen-time", "holidays", "import", str(ics), "--file", str(target), "--apply"],
        )
        assert res_apply.exit_code == 0, res_apply.output
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert len(data["holidays"]) == 3
        assert data["holidays"][2]["kind"] == "exam"

        # Second import is idempotent (0 changes).
        res_again = runner.invoke(
            app,
            ["screen-time", "holidays", "import", str(ics), "--file", str(target), "--apply"],
        )
        assert res_again.exit_code == 0, res_again.output
        assert "Already up to date" in res_again.output

    def test_add_list_remove_with_apostrophe_and_literal_rendering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _c: False)
        target = tmp_path / "holidays.yaml"

        res_add = runner.invoke(
            app,
            [
                "screen-time",
                "holidays",
                "add",
                "--name",
                "Vacances d'été [red]test[/]",
                "--start",
                "2027-07-01",
                "--end",
                "2027-08-20",
                "--file",
                str(target),
                "--apply",
            ],
        )
        assert res_add.exit_code == 0, res_add.output

        res_list = runner.invoke(
            app, ["screen-time", "holidays", "list", "--file", str(target)]
        )
        assert res_list.exit_code == 0, res_list.output
        assert "Vacances d'été" in res_list.output
        assert "[red]test[/]" in res_list.output  # Rich markup NOT interpreted

        res_rm = runner.invoke(
            app,
            [
                "screen-time",
                "holidays",
                "remove",
                "Vacances d'été [red]test[/]",
                "--file",
                str(target),
                "--apply",
            ],
        )
        assert res_rm.exit_code == 0, res_rm.output
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert data["holidays"] == []

    def test_non_https_url_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _c: False)
        target = tmp_path / "holidays.yaml"
        res = runner.invoke(
            app,
            [
                "screen-time",
                "holidays",
                "import",
                "http://example.com/cal.ics",
                "--file",
                str(target),
            ],
        )
        assert res.exit_code != 0
        assert "non-HTTPS" in res.output
