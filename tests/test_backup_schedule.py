"""The backup that runs by itself: when it runs, how it proves itself, and how it says that it failed."""

from __future__ import annotations

import fcntl
import json
import os
import plistlib
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import backup, logs, onboard, self_test
from sanctum_cli.commands import backup_schedule as daily
from sanctum_cli.commands.onboard import _offer_daily_backup as offer_daily_backup
from sanctum_cli.errors import LocalError, UserError
from sanctum_cli.keychain import KeychainLockedError

if TYPE_CHECKING:
    from collections.abc import Callable

NOON = datetime(2026, 12, 23, 12, 0).astimezone()
HOST = "Test-Mac.local"

# A stand-in for restic. It writes down each call, and gives back what the test put in its folder.
FAKE_RESTIC = """#!/bin/sh
[ "$1" != version ] || { cat "$FAKE/version" 2>/dev/null; exit; }
shift 4
echo "$@" >> "$FAKE/calls"
case "$1" in
  backup) cat "$FAKE/backup.out" 2>/dev/null; exit "$(cat "$FAKE/backup.rc" 2>/dev/null || echo 0)" ;;
  ls) cat "$FAKE/ls.out" ;;
  dump) cat "$FAKE/store$3" ;;
  *) [ ! -f "$FAKE/$1.err" ] || { cat "$FAKE/$1.err" >&2; exit 1; } ;;
esac
"""


class Haus:
    """A Mac with 1 folder to back up and a store behind the stand-in for restic."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.fake = tmp_path / "fake-restic"
        self.docs = tmp_path / "home" / "Documents"
        self.docs.mkdir(parents=True)
        self.told: list[str] = []
        self.fake.mkdir()
        restic = self.fake / "bin" / "restic"
        restic.parent.mkdir()
        restic.write_text(FAKE_RESTIC, encoding="utf-8")
        restic.chmod(0o755)
        monkeypatch.setenv("PATH", f"{restic.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE", str(self.fake))
        self.configure(tmp_path / "store")
        monkeypatch.setattr(backup, "restic_env_for_repo", lambda _repo: dict(os.environ))
        monkeypatch.setattr(backup, "host_name", lambda: HOST)
        monkeypatch.setattr("sanctum_cli.hive_pulse.maybe_heartbeat", lambda _what: None)
        monkeypatch.setattr(daily, "_keep_awake", lambda: None)
        monkeypatch.setattr(upkeep, "show_on_screen", self.on_screen)
        monkeypatch.setattr(daily, "_own_tag", lambda: "scheduled:this-mac")
        self.at(NOON)
        self.save("letter.txt", "dear all")

    def on_screen(self, text: str, title: str) -> None:
        assert title == "Sanctum backup"
        self.told.append(text)

    def configure(self, store: Path) -> None:
        file = Path(os.environ["SANCTUM_INSTANCE_FILE"])
        file.write_text(
            "instance:\n  name: Test\n  slug: test\n  timezone: UTC\n"
            "cli:\n"
            "  recipes:\n    family:\n      description: test\n"
            f"      sources: ['{self.docs}']\n      target: primary\n"
            "  cloud_backup:\n    primary:\n      kind: restic\n"
            f"      repo: '{store}'\n"
            "      keychain: {service: sanctum-backup-key, account: sanctum-backup}\n",
            encoding="utf-8",
        )

    def at(self, moment: datetime) -> None:
        self.now = moment
        self.monkeypatch.setattr(daily, "_now", lambda: self.now)

    def save(self, name: str, text: str) -> Path:
        """Put a file on this Mac and the same file in the store."""
        live = self.docs / name
        live.write_text(text, encoding="utf-8")
        stored = Path(f"{self.fake}/store{live}")
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_text(text, encoding="utf-8")
        node = {
            "type": "file",
            "path": str(live),
            "size": live.stat().st_size,
            "mtime": datetime.fromtimestamp(live.stat().st_mtime).astimezone().isoformat(),
        }
        with (self.fake / "ls.out").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"struct_type": "snapshot"}) + "\n" + json.dumps(node) + "\n")
        return stored

    def calls(self) -> list[str]:
        """The restic commands since the last look, 1 word each."""
        file = self.fake / "calls"
        lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
        file.unlink(missing_ok=True)
        self.lines = lines
        return [line.split()[0] for line in lines]

    def tick(self, **more: Any) -> bool:
        return daily.tick(recipe="family", at="02:00", **more)


@pytest.fixture
def haus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Haus:
    return Haus(tmp_path, monkeypatch)


# ─── When it runs ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("saved", "now", "due"),
    [
        ("", "2026-12-23T12:00", True),
        ("2026-12-23T02:01", "2026-12-23T12:00", False),
        ("2026-12-23T01:59", "2026-12-23T12:00", True),
        ("2026-12-22T02:01", "2026-12-23T01:59", False),
        ("2026-12-22T02:01", "2026-12-23T02:00", True),
        ("2027-12-23T02:01", "2026-12-23T12:00", True),  # saved while the clock was wrong
        ("not a date", "2026-12-23T12:00", True),
    ],
)
def test_a_backup_is_due_once_after_the_time_of_day(saved: str, now: str, due: bool) -> None:
    state = daily.State(last_saved=saved)
    assert daily.is_due(state, "02:00", datetime.fromisoformat(now).astimezone()) is due


def test_the_second_run_of_a_day_does_nothing(haus: Haus) -> None:
    assert haus.tick()
    assert "backup" in haus.calls()
    haus.at(NOON + timedelta(hours=1))
    assert haus.tick()
    assert haus.calls() == []


def test_a_run_that_failed_is_repeated_at_the_next_hour(haus: Haus) -> None:
    (haus.fake / "backup.rc").write_text("1", encoding="utf-8")
    assert not haus.tick()
    (haus.fake / "backup.rc").unlink()
    haus.at(NOON + timedelta(hours=1))
    haus.calls()
    assert haus.tick()
    assert "backup" in haus.calls()
    assert daily.load_state().problem == ""


def test_two_runs_do_not_work_at_the_same_time(haus: Haus) -> None:
    lock = daily.state_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert haus.tick()
    assert haus.calls() == []


def test_a_run_that_hangs_is_stopped(haus: Haus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily, "RUN_TIMEOUT_S", 1)
    monkeypatch.setattr(backup, "_backup_recipe", lambda *_, **__: time.sleep(30))
    began = time.monotonic()
    assert not haus.tick()
    assert time.monotonic() - began < 10
    assert "took longer" in daily.load_state().problem


# ─── The proof, and the old backups ─────────────────────────────────


def test_the_store_is_proven_before_old_backups_go(haus: Haus) -> None:
    assert haus.tick()
    assert haus.calls() == ["unlock", "backup", "check", "ls", "dump", "forget"]
    tags = "--tag daily --tag recipe:family --tag scheduled:this-mac"
    assert f"--host {HOST} {tags}" in haus.lines[1]
    assert haus.lines[-1] == (
        "forget --tag scheduled:this-mac,recipe:family --group-by paths "
        "--keep-daily=7 --keep-weekly=4 --keep-monthly=12 --prune"
    )


def test_the_proof_is_weekly(haus: Haus) -> None:
    haus.tick()
    haus.calls()
    seen = []
    for day in range(1, 8):
        haus.at(NOON + timedelta(days=day))
        assert haus.tick()
        seen.append("check" in haus.calls())
    assert seen == [False] * 6 + [True]


def test_with_keep_all_nothing_is_removed(haus: Haus) -> None:
    assert haus.tick(keep_all=True)
    assert "forget" not in haus.calls()


def test_the_numbers_of_the_settings_say_what_stays(haus: Haus, launchd: Callable[..., list[str]]) -> None:
    file = Path(os.environ["SANCTUM_INSTANCE_FILE"])
    numbers = "    retention: {keep_daily: 60, keep_weekly: 20, keep_monthly: 0}\n"
    file.write_text(
        file.read_text(encoding="utf-8").replace("    primary:\n", f"{numbers}    primary:\n"),
        encoding="utf-8",
    )
    code, out = _run("schedule", "--on")
    assert code == 0, out
    assert "The store keeps 60 daily, 20 weekly and 0 monthly backups" in out
    haus.calls()
    assert "--keep-daily=60 --keep-weekly=20 --keep-monthly=0" in haus.lines[-1]


@pytest.mark.parametrize("broken", ["check", "content", "size", "empty"])
def test_a_store_that_fails_the_proof_keeps_its_old_backups(haus: Haus, broken: str) -> None:
    stored = Path(f"{haus.fake}/store{haus.docs}/letter.txt")
    if broken == "check":
        (haus.fake / "check.err").write_text("Fatal: repository contains errors\n", encoding="utf-8")
    elif broken == "content":
        stored.write_text("dear ALL", encoding="utf-8")
    elif broken == "size":
        os.utime(haus.docs / "letter.txt", (1, 1))  # changed on this Mac: only the size can tell
        stored.write_text("dear", encoding="utf-8")
    else:
        (haus.fake / "ls.out").write_text("", encoding="utf-8")
    assert not haus.tick()
    assert "forget" not in haus.calls()
    state = daily.load_state()
    assert state.last_saved and not state.last_proof
    assert "the weekly check failed" in state.problem
    assert haus.told == [state.problem]
    assert daily.health() is None  # nothing is switched on in this test


def test_a_check_that_the_network_ends_is_no_alarm_at_first(haus: Haus) -> None:
    """The lid of a MacBook closes in the middle of the check. The next backup repeats it."""
    assert haus.tick()
    (haus.fake / "check.err").write_text("Fatal: no such host\n", encoding="utf-8")
    for day in range(7, 21):
        haus.at(NOON + timedelta(days=day))
        assert not haus.tick()
    assert "the weekly check did not end: restic check failed: no such host" in daily.load_state().problem
    assert haus.told == []
    haus.at(NOON + timedelta(days=22))
    assert not haus.tick()
    assert haus.told == [daily.load_state().problem]  # no proof for 3 weeks


def test_a_file_that_changed_since_the_backup_is_not_a_fault(haus: Haus) -> None:
    (haus.docs / "letter.txt").write_text("a new and longer letter", encoding="utf-8")
    assert haus.tick()


def test_a_file_that_is_gone_since_the_backup_is_not_a_fault(haus: Haus) -> None:
    (haus.docs / "letter.txt").unlink()
    haus.save("other.txt", "still here")
    assert haus.tick()


def test_the_proof_does_not_read_a_very_large_file(
    haus: Haus, monkeypatch: pytest.MonkeyPatch
) -> None:
    haus.save("film.mov", "x" * 100)
    monkeypatch.setattr(daily, "BIGGEST_FILE_TO_READ_BACK", 50)
    assert haus.tick()
    haus.calls()
    assert [line for line in haus.lines if line.startswith("dump")] != []
    assert not any("film.mov" in line for line in haus.lines)


# ─── What goes wrong, and who hears of it ───────────────────────────


def test_a_folder_that_macos_locks_stops_the_run(haus: Haus) -> None:
    haus.docs.chmod(0)
    try:
        assert not haus.tick()
    finally:
        haus.docs.chmod(0o755)
    assert haus.calls() == []
    state = daily.load_state()
    assert f"does not let the backup read {haus.docs}" in state.problem
    assert "Files & Folders" in state.problem
    assert haus.told == [state.problem]


def test_a_question_that_nobody_answers_stops_the_run(
    haus: Haus, monkeypatch: pytest.MonkeyPatch
) -> None:
    def wait(args: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(daily.subprocess, "run", wait)
    assert not haus.tick()
    assert "waits for your permission" in daily.load_state().problem


def test_an_error_in_the_log_hides_the_password_of_the_store(
    haus: Haus, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def wait(*_: object, **__: object) -> None:
        raise subprocess.TimeoutExpired(["restic", "-r", "rest:https://me:s3cret@example.com/"], 1)

    monkeypatch.setattr(backup, "_backup_recipe", wait)
    assert not haus.tick()
    log = "".join(capsys.readouterr())
    assert "Traceback" in log
    assert "rest:https://me:***@example.com/" in daily.load_state().problem
    assert "s3cret" not in log + daily.state_path().read_text(encoding="utf-8")


def _restic_says(haus: Haus, *reasons: str) -> None:
    lines = [f"error: open {haus.docs}/{n}.txt: {reason}" for n, reason in enumerate(reasons)]
    (haus.fake / "backup.out").write_text("\n".join([*lines, "snapshot 1a2b saved"]), encoding="utf-8")
    (haus.fake / "backup.rc").write_text("3", encoding="utf-8")


def test_files_that_macos_locks_are_named_and_the_old_backups_stay(haus: Haus) -> None:
    _restic_says(haus, "operation not permitted", "operation not permitted")
    assert not haus.tick()
    assert "forget" not in haus.calls()
    state = daily.load_state()
    assert "saved without 2 files" in state.problem
    assert f"{haus.docs}/0.txt" in state.problem
    assert state.problem.endswith("Files & Folders, and allow the folder")
    assert state.needs_you and state.last_saved and state.last_proof
    assert haus.told == [state.problem]


def test_files_that_only_icloud_has_are_told_without_an_alarm(haus: Haus) -> None:
    _restic_says(haus, "resource deadlock avoided")
    assert not haus.tick()
    state = daily.load_state()
    assert "in iCloud and not on this Mac" in state.problem
    assert not state.needs_you
    assert haus.told == []


def test_a_dry_run_names_the_files_and_does_not_fail(
    haus: Haus, capsys: pytest.CaptureFixture[str]
) -> None:
    """The setup makes 1 before the first backup, and must not end there."""
    _restic_says(haus, "resource deadlock avoided")
    backup.backup_run(recipe="family", script=None, dry_run=True)
    words = " ".join(capsys.readouterr().out.split())
    assert "a backup would leave out 1 file" in words
    assert "is saved" not in words


def test_a_file_that_disappeared_during_the_backup_is_no_problem(haus: Haus) -> None:
    _restic_says(haus, "no such file or directory")
    assert haus.tick()
    assert daily.load_state().problem == ""


def test_an_incomplete_backup_without_a_reason_is_a_problem(haus: Haus) -> None:
    _restic_says(haus)
    assert not haus.tick()
    assert daily.load_state().needs_you


def test_a_long_list_of_errors_is_cut(haus: Haus, capsys: pytest.CaptureFixture[str]) -> None:
    _restic_says(haus, *["operation not permitted"] * 40)
    assert not haus.tick()
    assert "saved without 40 files" in daily.load_state().problem
    out = " ".join(capsys.readouterr().out.split())  # a long folder name breaks the lines
    assert out.count("operation not permitted") == backup.ERROR_LINES_SHOWN
    assert "and 30 more files" in out


def test_a_problem_that_can_go_away_is_told_after_two_days_and_once_a_day(haus: Haus) -> None:
    assert haus.tick()
    (haus.fake / "backup.rc").write_text("1", encoding="utf-8")
    (haus.fake / "backup.out").write_text("Fatal: no such host", encoding="utf-8")
    for hours in (24, 25, 47):
        haus.at(NOON + timedelta(hours=hours))
        assert not haus.tick()
    assert haus.told == []
    for hours in (49, 50, 51):
        haus.at(NOON + timedelta(hours=hours))
        assert not haus.tick()
    assert haus.told == ["restic backup failed with rc=1: no such host"]
    haus.at(NOON + timedelta(hours=73))
    assert not haus.tick()
    assert len(haus.told) == 2


def test_a_locked_keychain_is_told_with_the_command_that_opens_it(
    haus: Haus, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(_repo: object) -> None:
        raise KeychainLockedError("Keychain is locked", fix="unlock it")

    assert haus.tick()
    monkeypatch.setattr(backup, "restic_env_for_repo", locked)
    haus.at(NOON + timedelta(hours=49))
    assert not haus.tick()
    assert haus.told == ["Keychain is locked. unlock it"]


def test_the_log_stays_small_and_a_user_can_open_it(
    haus: Haus, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = daily.log_path()
    assert log.name in logs.LOG_MAP["backup"]
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("a file that it cannot read\n" * 3, encoding="utf-8")
    assert haus.tick()
    assert log.stat().st_size > 0
    monkeypatch.setattr(upkeep, "LOG_BYTES", 40)
    haus.at(NOON + timedelta(days=1))
    assert haus.tick()
    assert log.stat().st_size == 0
    assert log.with_name("daily-backup.log.1").stat().st_size == 40


@pytest.mark.parametrize("option", [["--at", "21:30"], ["--recipe", "code"], ["--no-keep-all"]])
def test_an_option_that_would_do_nothing_is_refused(haus: Haus, option: list[str]) -> None:
    done = CliRunner().invoke(app, ["backup", "schedule", *option])
    assert done.exit_code == 1
    assert "only together with --on" in done.output


def test_an_unexpected_error_leaves_a_trace(haus: Haus, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_: Any, **__: Any) -> None:
        raise ZeroDivisionError("a fault in the program")

    monkeypatch.setattr(backup, "_backup_recipe", crash)
    assert not haus.tick()
    assert daily.load_state().problem == "ZeroDivisionError: a fault in the program"


@pytest.mark.parametrize("what", ["full disk", "lock of another user"])
def test_a_job_that_cannot_write_its_files_says_so_some_times_a_day(
    haus: Haus, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    if what == "full disk":

        def full(_state: daily.State) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(daily, "save_state", full)
    else:
        lock = daily.state_path().with_suffix(".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch(mode=0o000)
    for hour in range(24):
        haus.at(NOON + timedelta(hours=hour))
        with pytest.raises(OSError):
            haus.tick()
    assert len(haus.told) == 6
    assert "The daily backup cannot work" in haus.told[0]


@pytest.mark.parametrize("text", ["", "[]", '{"last_saved": null, "folders": 1, "problem": "p"}'])
def test_a_broken_state_file_does_not_stop_the_backup(haus: Haus, text: str) -> None:
    daily.state_path().parent.mkdir(parents=True, exist_ok=True)
    daily.state_path().write_text(text, encoding="utf-8")
    assert haus.tick()


# ─── On, off and show ───────────────────────────────────────────────


@pytest.fixture
def launchd(haus: Haus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., list[str]]:
    """launchd as the tests need it: a loaded job runs at once."""
    calls: list[str] = []
    program = tmp_path / "bin" / "sanctum"
    program.parent.mkdir()
    program.write_text("", encoding="utf-8")

    def launchctl(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args[0])
        if args[0] == "bootstrap" and not launchctl.refuses:  # type: ignore[attr-defined]
            job = plistlib.loads(Path(args[2]).read_bytes())
            options = job["ProgramArguments"]
            daily.tick(recipe=options[4], at=options[6], keep_all="--keep-all" in options)
        refused = args[0] == "print" or (args[0] == "bootstrap" and launchctl.refuses)  # type: ignore[attr-defined]
        return subprocess.CompletedProcess(args, 5 if refused else 0, "", "Bootstrap failed: 5\n")

    launchctl.refuses = False  # type: ignore[attr-defined]
    monkeypatch.setattr(daily, "_launchctl", launchctl)
    monkeypatch.setattr(daily, "_program", lambda: str(program))
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.is_operator_haus", lambda: False)

    def control(*, refuses: bool = False) -> list[str]:
        launchctl.refuses = refuses  # type: ignore[attr-defined]
        return calls

    return control


def _run(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["backup", *args])
    return result.exit_code, " ".join(result.output.split())


def test_an_old_restic_is_a_warning_and_no_end(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    version = haus.fake / "version"
    version.write_text("restic 0.16.4 compiled with go1.21.6 on darwin/arm64\n", encoding="utf-8")
    code, out = _run("schedule", "--on")
    assert code == 0, out
    assert (
        "this Mac has restic 0.16.4, and Sanctum needs 0.17.1 or newer. "
        "Update restic. With Homebrew: `brew upgrade restic`"
    ) in out
    assert "The daily backup is on" in out
    assert "files of yours came back the same" in out
    version.write_text("restic 0.17.1 compiled with go1.23.1 on darwin/arm64\n", encoding="utf-8")
    assert "brew upgrade" not in _run("schedule", "--on")[1]


def test_switched_on_it_runs_at_once_and_says_what_came_out(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    code, out = _run("schedule", "--on", "--at", "03:30")
    assert code == 0, out
    assert "every day at 03:30" in out
    assert "files of yours came back the same" in out
    assert launchd() == ["bootout", "print", "bootstrap"]
    job = plistlib.loads(daily.plist_path().read_bytes())
    assert job["ProgramArguments"][1:] == ["backup", "tick", "--recipe", "family", "--at", "03:30"]
    assert job["StartCalendarInterval"] == {"Minute": 30}
    assert job["RunAtLoad"] is True
    assert job["EnvironmentVariables"]["SANCTUM_INSTANCE_FILE"] == os.environ["SANCTUM_INSTANCE_FILE"]
    assert "/opt/homebrew/bin" in job["EnvironmentVariables"]["PATH"]
    assert daily.load_schedule() == daily.Schedule("family", "03:30", keep_all=False)
    assert "Recipe family, it saves:" in out


def test_a_second_on_changes_only_what_it_names(haus: Haus, launchd: Callable[..., list[str]]) -> None:
    _run("schedule", "--on", "--keep-all", "--at", "04:15")
    code, out = _run("schedule", "--on", "--at", "03:30")
    assert code == 0, out
    assert "Every backup stays in the store" in out
    assert daily.load_schedule() == daily.Schedule("family", "03:30", keep_all=True)
    _run("schedule", "--on", "--no-keep-all")
    assert daily.load_schedule() == daily.Schedule("family", "03:30", keep_all=False)


def test_the_recipe_comes_from_the_settings_and_does_not_change_without_a_word(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    file = Path(os.environ["SANCTUM_INSTANCE_FILE"])
    text = file.read_text(encoding="utf-8")
    recipe = f"    code: {{sources: ['{haus.docs}']}}\n"
    text = text.replace("  cloud_backup:\n", f"{recipe}  default_recipe: code\n  cloud_backup:\n")
    file.write_text(text, encoding="utf-8")
    assert "Recipe code, it saves:" in _run("schedule", "--on")[1]
    code, out = _run("schedule", "--on", "--recipe", "family")
    assert code != 0
    assert "the daily backup is on for the recipe code, and a Mac has only one" in out
    assert "sanctum backup schedule --off, then: sanctum backup schedule --on --recipe family" in out
    assert daily.load_schedule() == daily.Schedule("code", "02:00", keep_all=False)


def test_a_first_run_without_the_files_of_icloud_is_no_failure(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    _restic_says(haus, "resource deadlock avoided")
    code, out = _run("schedule", "--on")
    assert code == 0, out
    assert "The first run is done: the backup is saved without 1 file" in out
    assert "While files are missing from the newest backup, no old one goes away" in out


def test_keep_all_reaches_the_job(haus: Haus, launchd: Callable[..., list[str]]) -> None:
    code, out = _run("schedule", "--on", "--keep-all")
    assert code == 0, out
    assert "Every backup stays in the store" in out
    assert "forget" not in haus.calls()
    schedule = daily.load_schedule()
    assert schedule is not None
    assert schedule.keep_all


def test_a_first_run_that_fails_is_an_error_and_the_job_stays(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    (haus.fake / "backup.rc").write_text("1", encoding="utf-8")
    code, out = _run("schedule", "--on")
    assert code != 0
    assert "its first run failed" in out
    assert daily.plist_path().exists()
    assert _run("schedule")[0] == 1


def test_a_job_that_launchd_refuses_leaves_nothing_behind(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    launchd(refuses=True)
    code, out = _run("schedule", "--on")
    assert code != 0
    assert "launchd refused the daily job: Bootstrap failed: 5" in out
    assert not daily.plist_path().exists()


@pytest.mark.parametrize(
    ("options", "words"),
    [
        (["--on", "--at", "25:00"], "not a time of day"),
        (["--on", "--off"], "cannot be used together"),
        (["--on", "--recipe", "nobody"], "unknown recipe"),
    ],
)
def test_a_wrong_option_changes_nothing(
    haus: Haus, launchd: Callable[..., list[str]], options: list[str], words: str
) -> None:
    code, out = _run("schedule", *options)
    assert code != 0
    assert words in out
    assert launchd() == []


def test_a_mac_with_its_own_backup_job_is_left_alone(
    haus: Haus, launchd: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.is_operator_haus", lambda: True)
    with pytest.raises(UserError, match="already has a backup job"):
        daily.switch_on()
    assert launchd() == []


def test_switched_off_the_job_is_gone(haus: Haus, launchd: Callable[..., list[str]]) -> None:
    _run("schedule", "--on")
    code, out = _run("schedule", "--off")
    assert (code, "stay in the store" in out) == (0, True)
    assert not daily.plist_path().exists()
    assert "was not on" in _run("schedule", "--off")[1]
    assert "The daily backup is off" in _run("schedule")[1]


def test_the_command_shows_how_it_goes(haus: Haus, launchd: Callable[..., list[str]]) -> None:
    _run("schedule", "--on")
    haus.at(NOON + timedelta(hours=5))
    code, out = _run("schedule")
    assert code == 0
    assert "last backup 5 h ago, files read back 5 h ago" in out
    data = json.loads(CliRunner().invoke(app, ["backup", "schedule", "--json"]).output)
    assert (data["on"], data["ok"], data["at"], data["recipe"]) == (True, True, "02:00", "family")


@pytest.mark.parametrize(
    ("state", "good", "words"),
    [
        ({}, True, "did not end yet"),
        ({"problem": "no key"}, False, "has not worked yet: no key"),
        ({"last_saved": 5}, True, "last backup 5 h ago"),
        ({"last_saved": 5, "last_proof": None}, True, "last backup 5 h ago"),
        ({"last_saved": 5, "last_proof": None, "problem": "no network"}, False, "no network"),
        ({"last_saved": 5, "problem": "no network"}, True, "The last run: no network"),
        ({"last_saved": 5, "problem": "locked", "needs_you": True}, False, "locked"),
        ({"last_saved": 72, "problem": "no network"}, False, "last backup 3 days ago"),
        ({"last_saved": 72}, False, "Look at"),
        ({"last_saved": 5, "last_proof": 600, "problem": "no network"}, False, "25 days ago. no network"),
    ],
)
def test_health_in_one_line(
    haus: Haus, launchd: Callable[..., list[str]], state: dict[str, Any], good: bool, words: str
) -> None:
    _run("schedule", "--on")
    hours = {"last_proof": 5, **state} if "last_saved" in state else state
    ago = {
        name: "" if value is None else (NOON - timedelta(hours=value)).isoformat()
        for name, value in hours.items()
        if name.startswith("last_")
    }
    daily.save_state(daily.State(**{**state, **ago}))
    verdict = daily.health()
    assert verdict is not None
    assert verdict[0] is good
    assert words in verdict[1]
    probe = self_test.probe_backup_recent()
    assert (probe.passed, probe.detail) == verdict


def test_a_job_that_never_runs_does_not_look_healthy(
    haus: Haus, launchd: Callable[..., list[str]]
) -> None:
    _run("schedule", "--on")
    daily.save_state(daily.State())
    three_days_ago = time.time() - 3 * 86_400
    os.utime(daily.plist_path(), (three_days_ago, three_days_ago))
    verdict = daily.health()
    assert verdict is not None
    assert not verdict[0]
    assert "never ran" in verdict[1]


def test_status_names_the_daily_backup(
    haus: Haus, launchd: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sanctum_cli.commands.status.collect_backups", lambda _cfg: [])
    answer = CliRunner().invoke(app, ["status", "--json"])
    assert json.loads(answer.output)["daily_backup"] == {"on": False}
    _run("schedule", "--on")
    answer = CliRunner().invoke(app, ["status", "--json"])
    assert json.loads(answer.output)["daily_backup"]["ok"] is True


# ─── The offer at the end of the first setup ────────────────────────


@pytest.mark.parametrize(("answer", "on"), [(True, True), (False, False)])
def test_the_setup_offers_the_daily_backup(
    haus: Haus,
    launchd: Callable[..., list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: bool,
    on: bool,
) -> None:
    monkeypatch.setattr("sanctum_cli.commands.onboard.Confirm.ask", lambda *_, **__: answer)
    offer_daily_backup(recipe="family", yes=False)
    assert (daily.load_schedule() is not None) is on
    said = " ".join(capsys.readouterr().out.split())
    assert ("later: sanctum backup schedule --on --recipe family" in said) is not on


def test_the_setup_does_not_offer_it_on_a_mac_that_other_tools_look_after(
    haus: Haus, launchd: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.is_fleet_satellite_or_pinned", lambda: True)
    offer_daily_backup(recipe="family", yes=True)
    assert daily.load_schedule() is None


def test_the_setup_goes_on_when_the_daily_backup_cannot_start(
    haus: Haus, launchd: Callable[..., list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    launchd(refuses=True)
    offer_daily_backup(recipe="family", yes=True)
    assert "launchd refused the daily job" in " ".join(capsys.readouterr().out.split())


def test_the_setup_does_not_offer_it_twice(
    haus: Haus, launchd: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer_daily_backup(recipe="family", yes=True)
    monkeypatch.setattr(daily, "switch_on", lambda **_: pytest.fail("switched on twice"))
    offer_daily_backup(recipe="family", yes=True)


@pytest.mark.parametrize("on", [True, False])
def test_the_whole_setup_after_a_first_backup_that_misses_files(
    haus: Haus, launchd: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    here = "sanctum_cli.commands.onboard"
    monkeypatch.setattr(f"{here}._run_canary", lambda: onboard.CanaryOutcome.VERIFIED)
    monkeypatch.setattr("sanctum_cli.commands.screen_time._fetch_bridge_json", lambda _path: None)
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.is_operator_haus", lambda: False)
    if on:
        monkeypatch.setattr(f"{here}._offer_daily_backup", offer_daily_backup)
    _restic_says(haus, "resource deadlock avoided")
    answer = CliRunner().invoke(app, ["onboard", "--yes"])
    assert answer.exit_code == 0, answer.output
    words = " ".join(answer.output.replace("│", " ").split())  # without the frames
    assert "the backup is saved without 1 file" in words
    assert ("run by themselves, every day at 02:00" in words) is on
    assert ("sanctum backup schedule --on" in words) is not on
    assert ("do not run by themselves yet" in words) is not on


# ─── The pieces in backup.py ────────────────────────────────────────


def test_the_store_knows_this_mac_by_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def scutil(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, rc, "My-Mac\n", "")

    monkeypatch.setattr(backup.subprocess, "run", scutil)
    monkeypatch.setattr(backup.socket, "gethostname", lambda: "192-168-1-20.lan")
    rc = 0
    assert backup.host_name() == "My-Mac.local"
    rc = 1
    assert backup._network_name() == "192-168-1-20.lan"
    assert backup.host_name() == "My-Mac.local"  # the first name stays


@pytest.mark.parametrize(
    ("stderr", "words"),
    [
        ("retry 1\nFatal: wrong password or no key found\nsee the manual\n", "wrong password or no key found"),
        ("something else\n", "something else"),
        ("", "it gave no reason"),
    ],
)
def test_the_reason_of_restic_is_found(stderr: str, words: str) -> None:
    assert backup.last_words(stderr) == words


# ─── With the real restic ───────────────────────────────────────────


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_with_a_real_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands and options are the ones that restic knows, and its answers are read right."""
    real = shutil.which("restic")
    haus = Haus(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"{Path(str(real)).parent}{os.pathsep}{os.environ['PATH']}")
    store = tmp_path / "store"
    env = {
        **os.environ,
        "RESTIC_PASSWORD": "only for this test",
        "RESTIC_CACHE_DIR": str(tmp_path / "cache"),
    }
    monkeypatch.setattr(backup, "restic_env_for_repo", lambda _repo: env)

    def restic(*args: str) -> str:
        done = subprocess.run(
            ["restic", "-r", str(store), *args], capture_output=True, text=True, env=env, check=True
        )
        return done.stdout

    restic("init")
    (haus.docs / "a folder [with] odd names").mkdir()
    (haus.docs / "a folder [with] odd names" / "résumé *.txt").write_text("odd", encoding="utf-8")
    assert haus.tick(), daily.load_state()
    snapshots = json.loads(restic("snapshots", "--json"))
    assert [s["hostname"] for s in snapshots] == [HOST]
    assert daily.load_state().last_proof

    # A backup of another Mac with the same name, and one that the user made by hand, stay.
    def add(when: str, *more: str) -> None:
        tags = ["--tag", "daily", "--tag", "recipe:family", *more]
        restic("backup", "--host", HOST, *tags, "--time", when, str(haus.docs))

    add("2020-01-01 00:00:00", "--tag", "scheduled:other-mac")
    add("2020-01-01 00:00:00")
    for day in range(1, 9):
        add(f"{NOON - timedelta(days=day):%Y-%m-%d %H:%M:%S}", "--tag", "scheduled:this-mac")
    haus.at(NOON + timedelta(days=8))
    assert haus.tick(), daily.load_state()
    left = json.loads(restic("snapshots", "--json"))
    own = [s for s in left if "scheduled:this-mac" in s["tags"]]
    assert 7 <= len(own) < 10
    others = sorted(s["tags"] for s in left if s not in own)
    assert others == [["daily", "recipe:family"], ["daily", "recipe:family", "scheduled:other-mac"]]

    # Back come 1 file with an odd name, and nothing else. No lock can stop that.
    odd = haus.docs / "a folder [with] odd names" / "résumé *.txt"
    back = tmp_path / "back"
    backup.backup_restore(snapshot="latest", target=back, repo="primary", include=[str(odd)])
    assert [p.read_text(encoding="utf-8") for p in back.rglob("*") if p.is_file()] == ["odd"]
    with pytest.raises(LocalError, match="does not have"):
        backup.backup_restore(snapshot="latest", target=back, repo="primary", include=["/nothing"])

    # A store that lost its data does not pass, and says so.
    for pack in (store / "data").rglob("*"):
        if pack.is_file():
            pack.chmod(0o600)
            pack.unlink()
    haus.at(NOON + timedelta(days=16))
    (haus.docs / "letter.txt").write_text("a new letter", encoding="utf-8")
    assert not haus.tick()
    assert "the weekly check failed: repository contains errors" in haus.told[0]
    assert "Do not delete the store" in haus.told[0]


def test_locked_by_the_system_is_a_local_error() -> None:
    assert issubclass(backup.NoPermissionError, LocalError)
    assert issubclass(backup.IncompleteBackupError, LocalError)
