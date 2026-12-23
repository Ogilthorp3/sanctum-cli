"""What the daily backup does to the data in the store, over months.

The stand-in for restic keeps its backups in 1 JSON file. It follows restic 0.20:
* a lock of a killed process stays, and every command that needs a lock then ends with code 11;
* ``unlock`` removes such a lock;
* ``forget`` keeps per group the newest backup of a day, a week and a month, and the oldest one while
  a count is left.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import backup
from sanctum_cli.commands import backup_schedule as daily

RESTIC = f"#!{sys.executable}\n" + r'''
import datetime as dt, json, os, pathlib, signal, sys

fake = pathlib.Path(os.environ["FAKE"])
db = fake / "repo.json"
repo = json.loads(db.read_text()) if db.exists() else {"lock": False, "snapshots": []}
now = (fake / "now").read_text().strip()
args = sys.argv[3:]  # without "-r REPO"
if args[0] == "--retry-lock":
    args = args[2:]
cmd, args = args[0], args[1:]
with (fake / "calls").open("a") as fh:
    fh.write(" ".join([cmd, *args]) + "\n")

flags = {"--json", "--prune", "--exclude-caches", "--dry-run", "--no-lock"}
opts, rest = {}, []
while args:
    word = args.pop(0)
    if word in flags:
        opts[word] = True
    elif "=" in word:
        opts.setdefault(word.split("=")[0], []).append(word.split("=")[1])
    elif word.startswith("--"):
        opts.setdefault(word, []).append(args.pop(0))
    else:
        rest.append(word)


def save():
    db.write_text(json.dumps(repo))


def lock_or_stop():
    if repo["lock"] and "--no-lock" not in opts:
        sys.stderr.write(
            "unable to create lock in backend: repository is already locked exclusively by PID 4711 "
            "on Test-Mac.local by anna (UID 501, GID 20)\n"
            "the `unlock` command can be used to remove stale locks\n"
        )
        sys.exit(11)


def mine(snap):
    hosts = opts.get("--host")
    lists = [t.split(",") for t in opts.get("--tag", [])]
    return (not hosts or snap["host"] in hosts) and (
        not lists or any(set(one) <= set(snap["tags"]) for one in lists)
    )


def newest():
    found = sorted((s for s in repo["snapshots"] if mine(s)), key=lambda s: s["time"])
    if not found:
        sys.exit(1)
    return found[-1]


if cmd == "unlock":
    repo["lock"] = False
    save()
elif cmd == "backup":
    lock_or_stop()
    files = {}
    for source in map(pathlib.Path, rest):
        for path in [source] if source.is_file() else sorted(source.rglob("*")):
            if path.is_file():
                info = path.stat()
                when = dt.datetime.fromtimestamp(info.st_mtime).astimezone().isoformat()
                files[str(path)] = {"text": path.read_text(), "size": info.st_size, "mtime": when}
    repo["snapshots"].append(
        {"time": now, "host": opts["--host"][0], "tags": opts["--tag"], "paths": rest, "files": files}
    )
    save()
elif cmd in ("check", "forget"):
    lock_or_stop()
    if (fake / f"dies-in-{cmd}").exists():
        (fake / f"dies-in-{cmd}").unlink()
        repo["lock"] = True
        save()
        os.kill(os.getpid(), signal.SIGKILL)
    if cmd == "forget":
        keep = {rule: int(opts[rule][0]) for rule in ("--keep-daily", "--keep-weekly", "--keep-monthly")}
        bucket = {
            "--keep-daily": lambda t: t.strftime("%Y%m%d"),
            "--keep-weekly": lambda t: "%d%02d" % t.isocalendar()[:2],
            "--keep-monthly": lambda t: t.strftime("%Y%m"),
        }
        groups = {}
        for snap in repo["snapshots"]:
            if mine(snap):
                key = [sorted(snap[k]) if k in ("tags", "paths") else snap[k]
                       for k in opts["--group-by"][0].split(",")]
                groups.setdefault(json.dumps(key), []).append(snap)
        gone = []
        for group in groups.values():
            group.sort(key=lambda s: s["time"], reverse=True)
            left, last = dict(keep), dict.fromkeys(keep)
            for number, snap in enumerate(group):
                stays = False
                for rule in keep:
                    if left[rule] > 0:
                        value = bucket[rule](dt.datetime.fromisoformat(snap["time"]))
                        if value != last[rule] or number == len(group) - 1:
                            stays, last[rule], left[rule] = True, value, left[rule] - 1
                if not stays:
                    gone.append(snap)
        repo["snapshots"] = [s for s in repo["snapshots"] if s not in gone]
        save()
elif cmd == "ls":
    lock_or_stop()
    print(json.dumps({"struct_type": "snapshot"}))
    for path, file in newest()["files"].items():
        print(json.dumps({"type": "file", "path": path, "size": file["size"], "mtime": file["mtime"]}))
elif cmd == "dump":
    lock_or_stop()
    sys.stdout.write(newest()["files"][rest[1]]["text"])
elif cmd == "restore":
    lock_or_stop()
else:
    sys.exit(f"the stand-in does not know {cmd}")
'''

MONDAY = datetime(2027, 1, 4, 2, 0).astimezone()


class Haus:
    """A Mac, a store that remembers, and a clock that the test moves."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.fake = tmp_path / "fake-restic"
        self.docs = tmp_path / "home" / "Documents"
        self.disk = tmp_path / "Volumes" / "Photos"
        self.docs.mkdir(parents=True)
        self.disk.mkdir(parents=True)
        self.told: list[str] = []
        restic = self.fake / "bin" / "restic"
        restic.parent.mkdir(parents=True)
        restic.write_text(RESTIC, encoding="utf-8")
        restic.chmod(0o755)
        monkeypatch.setenv("PATH", f"{restic.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE", str(self.fake))
        monkeypatch.setattr(backup, "restic_env_for_repo", lambda _repo: dict(os.environ))
        monkeypatch.setattr(backup, "host_name", lambda: "Test-Mac.local")
        monkeypatch.setattr("sanctum_cli.hive_pulse.maybe_heartbeat", lambda _what: None)
        monkeypatch.setattr(daily, "_keep_awake", lambda: None)
        monkeypatch.setattr(daily, "_tell", self.told.append)
        self.on_mac("this")
        self.sources(self.docs)
        self.at(MONDAY)
        (self.docs / "letter.txt").write_text("dear all", encoding="utf-8")

    def on_mac(self, name: str) -> None:
        self.monkeypatch.setattr(daily, "_own_tag", lambda: f"scheduled:{name}")

    def sources(self, *folders: Path) -> None:
        Path(os.environ["SANCTUM_INSTANCE_FILE"]).write_text(
            "instance:\n  name: Test\n  slug: test\n  timezone: UTC\n"
            "cli:\n  recipes:\n    family:\n      description: test\n"
            f"      sources: {json.dumps([str(f) for f in folders])}\n      target: primary\n"
            "  cloud_backup:\n    primary:\n      kind: restic\n      repo: /store\n"
            "      keychain: {service: sanctum-backup-key, account: sanctum-backup}\n",
            encoding="utf-8",
        )

    def at(self, moment: datetime) -> None:
        self.now = moment
        self.monkeypatch.setattr(daily, "_now", lambda: self.now)
        (self.fake / "now").write_text(moment.isoformat(), encoding="utf-8")

    def tick(self, **more: Any) -> bool:
        return daily.tick(recipe="family", at="02:00", **more)

    def by_hand(self) -> None:
        backup.backup_run(recipe="family", script=None, dry_run=False)

    def store(self) -> list[dict[str, Any]]:
        backups: list[dict[str, Any]] = json.loads((self.fake / "repo.json").read_text())["snapshots"]
        return backups

    def has(self, path: Path, text: str) -> bool:
        """Can the user get this text of this file back?"""
        return any(s["files"].get(str(path), {}).get("text") == text for s in self.store())


@pytest.fixture
def haus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Haus:
    return Haus(tmp_path, monkeypatch)


def test_old_backups_go_and_the_files_stay(haus: Haus) -> None:
    for day in range(60):
        haus.at(MONDAY + timedelta(days=day))
        assert haus.tick(), daily.load_state()
    assert haus.has(haus.docs / "letter.txt", "dear all")
    assert 7 <= len(haus.store()) <= 7 + 4 + 12 + 7  # the check is weekly


@pytest.mark.parametrize("phase", ["check", "forget"])
def test_a_lock_that_a_stopped_mac_left_does_not_stop_the_backups(haus: Haus, phase: str) -> None:
    """The power fails in the weekly check. Its lock stays in the store."""
    (haus.fake / f"dies-in-{phase}").touch()
    assert not haus.tick()
    for day in range(1, 4):
        haus.at(MONDAY + timedelta(days=day))
        assert haus.tick(), daily.load_state().problem


def test_a_restore_works_while_such_a_lock_is_there(haus: Haus, tmp_path: Path) -> None:
    (haus.fake / "dies-in-check").touch()
    assert not haus.tick()
    letter = str(haus.docs / "letter.txt")
    command = ["backup", "restore", "latest", str(tmp_path / "back"), "--include", letter]
    done = CliRunner().invoke(app, command)
    assert "does not have" in done.output  # the stand-in brings nothing back
    calls = (haus.fake / "calls").read_text(encoding="utf-8").splitlines()
    assert calls[-1].endswith(f"--no-lock --include {letter}")


def test_backups_made_by_hand_stay_for_good(haus: Haus) -> None:
    diary = haus.docs / "diary.txt"
    for month in range(36, 0, -1):
        haus.at(MONDAY - timedelta(days=30 * month))
        diary.write_text(f"month {month}", encoding="utf-8")
        haus.by_hand()
    for day in range(15):
        haus.at(MONDAY + timedelta(days=day))
        assert haus.tick(), daily.load_state()
    assert all(haus.has(diary, f"month {month}") for month in range(1, 37))


def test_two_macs_with_one_name_leave_each_other_alone(
    haus: Haus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migration Assistant copied the home folder to a new Mac, and the old Mac stays in use."""
    letter = haus.docs / "letter.txt"
    for day in range(9):
        for minutes, mac in enumerate(("old", "new")):
            monkeypatch.setenv("HOME", str(tmp_path / mac))
            haus.on_mac(mac)
            haus.at(MONDAY + timedelta(days=day, minutes=30 * minutes))
            letter.write_text(f"{mac} Mac, day {day}", encoding="utf-8")
            assert haus.tick(), daily.load_state()
        assert haus.has(letter, f"old Mac, day {day}")


def test_a_disk_that_is_away_keeps_its_backups_and_is_named(haus: Haus) -> None:
    """A disk with photos, connected on weekdays. After 6 weeks it breaks on a Friday."""
    haus.sources(haus.docs, haus.disk)
    photo, away, broken_on = haus.disk / "photo.jpg", haus.disk.with_name("away"), 39
    for day in range(broken_on + 60):
        moment = MONDAY + timedelta(days=day)
        here = moment.weekday() < 5 and day <= broken_on
        if here and away.exists():
            away.rename(haus.disk)
        if not here and haus.disk.exists():
            haus.disk.rename(away)
        if day == 24:  # a Thursday
            photo.write_text("the wedding", encoding="utf-8")
        haus.at(moment)
        assert haus.tick() is here
        assert day < 24 or haus.has(photo, "the wedding"), f"gone on day {day}"
        if day == broken_on:
            assert haus.told == []  # a weekend is no reason for a message
    assert f"saved without {haus.disk}, because this folder is not there" in haus.told[0]
    assert "Its last backup is 7 days ago" in haus.told[0]
    assert len(haus.told) == 8  # 1 a week
