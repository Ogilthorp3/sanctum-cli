"""The setup and the key file when something is missing: the whole Mac, its keys, or an account."""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from rich.prompt import Prompt
from typer.testing import CliRunner

from sanctum_cli import config, keychain, upkeep
from sanctum_cli.backends import b2, gdrive, r2
from sanctum_cli.cli import app
from sanctum_cli.commands import (
    backup,
    backup_schedule,
    council_tools,
    doctor,
    onboard,
    self_test,
    setup,
    setup_page,
    uninstall,
)
from sanctum_cli.commands import keys_backup as kb
from sanctum_cli.errors import ExitCode, LocalError, UserError
from sanctum_cli.restic import cloud_of, restic_env_for_repo

ACCOUNT = "0123456789abcdef" * 2
OLD_STORE = f"s3:https://{ACCOUNT}.r2.cloudflarestorage.com/sanctum-restic-old-mac-ab12"
CREDS = r2._R2Creds(ACCOUNT, "a" * 32, "b" * 64)
B2_KEY = ["c" * 25, "K000" + "d" * 27]
OLD_KEY = "the key of the old store"
BACKUP_KEY = ("sanctum-backup", "sanctum-backup-key")
KEYS = {
    ("sanctum", "r2-access-key-id"): CREDS.access_key,
    ("sanctum", "r2-secret-access-key"): CREDS.secret_key,
    BACKUP_KEY: OLD_KEY,
}

# A stand-in for restic. A store is a folder, and only its own key and its own token open it.
FAKE_RESTIC = """#!/bin/sh
[ "$1" != version ] || { echo "restic ${RESTIC_HERE:-0.18.0} compiled with go1.24.1 on darwin/arm64"; exit; }
if [ "$1" = -r ]; then address="$2"; shift 2; else address="$RESTIC_REPOSITORY"; fi
store="$STORES/$(printf %s "$address" | tr -c 'a-zA-Z0-9-' _)"
secrets="$RESTIC_PASSWORD $AWS_ACCESS_KEY_ID $AWS_SECRET_ACCESS_KEY"
[ "$1" != --retry-lock ] || shift 2
echo "$1" >> "$STORES/calls"
if [ "$1" = init ]; then
  [ ! -d "$store" ] || { echo "Fatal: config file already exists" >&2; exit 1; }
  mkdir -p "$store" && echo "$secrets" > "$store/key"; exit
fi
[ -d "$store" ] || { echo "Fatal: repository does not exist: $address" >&2; exit 10; }
[ "$(cat "$store/key")" = "$secrets" ] || { echo "Fatal: wrong password" >&2; exit ${WRONG_KEY:-12}; }
case "$1" in
  backup) for folder; do :; done
          mkdir -p "$store/files$folder" && cp -R "$folder/." "$store/files$folder" ;;
  snapshots) echo '[{"short_id": "1a2b3c4d", "time": "2026-12-22T02:00:00Z", "tags": ["daily"]}]' ;;
  restore) cp -R "$store/files/." "$4" ;;
esac
"""


class Mac:
    """A Mac with 1 folder to back up, a Keychain, and a restic that keeps the stores elsewhere."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.keychain: dict[tuple[str, str], str] = {}
        self.settings = Path(os.environ["SANCTUM_INSTANCE_FILE"])
        self.docs = tmp_path / "home" / "Documents"
        self.stores = tmp_path / "stores"
        self.stick = tmp_path / "stick.enc"
        self.stores.mkdir()
        restic = tmp_path / "bin" / "restic"
        restic.parent.mkdir()
        restic.write_text(FAKE_RESTIC, encoding="utf-8")
        restic.chmod(0o755)
        monkeypatch.setenv("PATH", f"{restic.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STORES", str(self.stores))
        monkeypatch.setattr(keychain, "read", self._read)
        monkeypatch.setattr(
            keychain, "exists", lambda account, service: (account, service) in self.keychain
        )
        monkeypatch.setattr(
            keychain,
            "write",
            lambda account, service, value, update=True: self.keychain.update(
                {(account, service): value}
            ),
        )
        monkeypatch.setattr(kb.getpass, "getpass", lambda *_a: "correct-horse-staple")
        monkeypatch.setattr(backup, "host_name", lambda: "Old-Mac.local")
        ask = Prompt.ask
        monkeypatch.setattr(  # Enter for each hidden answer
            Prompt, "ask", lambda *a, **kw: "" if kw.get("password") else ask(*a, **kw)
        )

    def _read(self, account: str, service: str) -> str:
        if (account, service) not in self.keychain:
            raise keychain.KeychainEntryMissingError(f"Keychain entry missing: {service}")
        return self.keychain[account, service]

    def uses(self, store: str, more: str = "") -> None:
        """The settings as the setup leaves them."""
        self.settings.write_text(
            "instance:\n  name: Test\n  slug: test\n"
            "cli:\n"
            f"  recipes:\n    family:\n      sources: ['{self.docs}']\n"
            f"  cloud_backup:\n    primary:\n      repo: '{store}'\n"
            f"      keychain: {{service: sanctum-backup-key, account: sanctum-backup}}\n{more}",
            encoding="utf-8",
        )

    def has_a_letter(self) -> None:
        self.docs.mkdir()
        (self.docs / "letter.txt").write_text("dear all", encoding="utf-8")

    def is_new(self) -> None:
        """Nothing of the old Mac is here."""
        self.keychain.clear()
        self.settings.unlink()
        shutil.rmtree(self.docs, ignore_errors=True)

    def sanctum(self, *args: str, answers: str | None = None) -> str:
        """Run a command that works. Returns its words, without the frames."""
        result = CliRunner().invoke(app, [*args], input=answers)
        assert result.exit_code == 0, f"{result.output}\n{result.exception}"
        return " ".join(result.output.replace("│", " ").split())


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mac:
    return Mac(tmp_path, monkeypatch)


@pytest.fixture
def old_mac(mac: Mac) -> Mac:
    """A Mac with 1 backup in its store, and the key file on a stick."""
    mac.uses(OLD_STORE, "    retention: {keep_daily: 30}\n")
    mac.keychain.update(KEYS)
    mac.has_a_letter()
    r2._restic_init(OLD_STORE, r2._restic_env(CREDS, OLD_KEY))
    mac.sanctum("backup", "run", "--recipe", "family")
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    return mac


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Somebody sits at the keyboard. The other tests give their answers through a pipe."""
    monkeypatch.setattr(b2, "_at_a_terminal", lambda: True)


# ─── The whole road ─────────────────────────────────────────────────


def test_the_files_come_back_with_only_the_key_file(old_mac: Mac, tmp_path: Path) -> None:
    before = config.load().cli.cloud_backup
    old_mac.is_new()

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert config.load().cli.cloud_backup == before
    # The words name the road, in the order that works: after a new backup, `latest` is another one.
    steps = ["sanctum backup snapshots", "sanctum backup restore latest ~/Restored", "sanctum onboard"]
    assert sorted(steps, key=said.index) == steps

    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")
    old_mac.sanctum("backup", "restore", "latest", str(tmp_path / "Restored"))
    letter = Path(f"{tmp_path}/Restored{old_mac.docs}/letter.txt")
    assert letter.read_text(encoding="utf-8") == "dear all"


# ─── The key file ───────────────────────────────────────────────────


def test_a_mac_with_a_store_of_its_own_keeps_it(old_mac: Mac) -> None:
    """Somebody found the stick after the setup of the new Mac."""
    old_mac.is_new()
    old_mac.uses(OLD_STORE.replace("old-mac-ab12", "new-mac-cd34"))
    old_mac.keychain[BACKUP_KEY] = "the key of the new store"
    before = old_mac.settings.read_text(encoding="utf-8")

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.settings.read_text(encoding="utf-8") == before
    assert old_mac.keychain[BACKUP_KEY] == "the key of the new store"
    assert "needs them: sanctum-backup-key" in said
    assert "Remove the part cloud_backup:" in said

    old_mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


@pytest.mark.parametrize("store", [None, {"primary": {"kind": "something new"}}])
def test_a_file_without_a_known_store_gives_the_keys_and_the_next_step(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch, store: object
) -> None:
    monkeypatch.setattr(kb, "_store_for_the_file", lambda: store)
    old_mac.stick.unlink()
    old_mac.sanctum("keys", "backup", str(old_mac.stick), "--yes")
    old_mac.is_new()

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert "sanctum onboard looks for one" in said
    assert "backup snapshots" not in said
    assert not old_mac.settings.exists()


def test_a_store_on_google_drive_needs_the_login_first(mac: Mac) -> None:
    mac.uses("rclone:gdrive-sanctum:sanctum-restic")
    mac.keychain[BACKUP_KEY] = OLD_KEY
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    mac.is_new()

    said = mac.sanctum("keys", "restore", str(mac.stick))
    steps = ["sanctum cloud setup --backend gdrive", "backup snapshots", "backup restore latest"]
    assert sorted(steps, key=said.index) == steps
    store = config.load().cli.cloud_backup
    assert store is not None
    assert store.primary is None  # else the setup says that everything is there


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_settings_that_nobody_can_read_stop_the_command(old_mac: Mac, command: str) -> None:
    """Without the settings nobody knows which store this Mac has, and which key it needs."""
    old_mac.settings.write_text("cli: [broken\n", encoding="utf-8")
    old_mac.keychain[BACKUP_KEY] = "the key of the new store"
    file = old_mac.stick if command == "restore" else old_mac.stick.with_name("second.enc")
    result = CliRunner().invoke(app, ["keys", command, str(file)], input="y\n")
    assert result.exit_code == ExitCode.CONFIG_ERROR, result.exception
    assert "error: YAML parse error in" in result.output
    assert "fix: fix the YAML syntax error noted above, then re-run" in result.output
    assert old_mac.keychain[BACKUP_KEY] == "the key of the new store"
    assert not old_mac.stick.with_name("second.enc").exists()


def test_settings_that_nobody_can_change_get_the_store_at_the_second_try(old_mac: Mac) -> None:
    old_mac.is_new()
    old_mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    old_mac.settings.chmod(0o444)
    result = CliRunner().invoke(app, ["keys", "restore", str(old_mac.stick)])
    assert result.exit_code == ExitCode.CONFIG_ERROR, result.exception
    assert "fix: make it writable (chmod u+w" in result.output
    old_mac.settings.chmod(0o644)
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


def test_the_right_key_file_says_how_to_use_it(old_mac: Mac, tmp_path: Path) -> None:
    """Somebody typed a new password before the key file turned up. That one opens nothing."""
    old_mac.keychain[BACKUP_KEY] = "another key"
    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert "Not changed, because this Mac has others: sanctum-backup-key" in said
    assert "The backup key of this Mac does not open this store:" in said
    # The 3 steps that it names.
    old_mac.sanctum("keys", "backup", str(tmp_path / "now.enc"), "--yes")
    settings = config.load_raw(old_mac.settings)
    del settings["cli"]["cloud_backup"]
    old_mac.settings.write_text(yaml.safe_dump(settings), encoding="utf-8")
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


@pytest.mark.parametrize("there", [True, False])
def test_the_key_file_names_a_store_that_it_cannot_open(mac: Mac, there: bool) -> None:
    mac.uses(OWN_SERVER)
    mac.keychain["sanctum", "anthropic-api-key"] = "sample"
    if there:
        mac.keychain[BACKUP_KEY] = OLD_KEY
    said = mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    assert (f"The file does not have the password of this store: {SHOWN}" in said) is not there


# ─── A password in the address of the store ─────────────────────────


OWN_SERVER = "rest:https://me:s3cret@example.com:8000/"
SHOWN = "rest:https://me:***@example.com:8000/"
SECOND = "sftp://me:s3cret@example.com//srv/restic"


@pytest.fixture
def own_server(mac: Mac) -> Mac:
    """A Mac with 1 backup on its own server. The address of the store has the password in it."""
    second = (
        f"    secondary:\n      repo: '{SECOND}'\n"
        "      keychain: {service: sanctum-backup-key, account: sanctum-backup}\n"
    )
    mac.uses(OWN_SERVER, second)
    mac.keychain[BACKUP_KEY] = OLD_KEY
    mac.has_a_letter()
    for store in (OWN_SERVER, SECOND):
        r2._restic_init(store, {**os.environ, "RESTIC_PASSWORD": OLD_KEY})
    mac.sanctum("backup", "run", "--recipe", "family")
    return mac


def test_the_password_of_the_store_comes_back_with_the_key_file(own_server: Mac) -> None:
    """Without it, nobody can open the store after the loss of the Mac."""
    before = config.load().cli.cloud_backup
    said = own_server.sanctum("keys", "backup", str(own_server.stick), "--yes")
    assert b"s3cret" not in own_server.stick.read_bytes()
    own_server.is_new()

    said += own_server.sanctum("keys", "restore", str(own_server.stick))
    assert config.load().cli.cloud_backup == before
    assert own_server.settings.stat().st_mode & 0o077 == 0, "other users of this Mac can read it"
    assert "1a2b3c4d" in own_server.sanctum("backup", "snapshots")
    assert "s3cret" not in said


def test_version_1_0_25_can_read_a_new_key_file(own_server: Mac) -> None:
    """It refuses a store with a name in it that it does not know."""
    own_server.sanctum("keys", "backup", str(own_server.stick), "--yes")
    bundle = kb._decrypt_v2(own_server.stick.read_bytes(), "correct-horse-staple")
    manifest = json.loads(kb._extract_in_memory_bundle(bundle)["MANIFEST.json"])
    assert sorted(manifest) == ["cloud_backup", "created", "host", "services"]
    assert sorted(manifest["cloud_backup"]) == ["primary", "retention", "secondary"]
    assert sorted(manifest["cloud_backup"]["primary"]) == ["keychain", "kind", "repo"]


def test_a_new_password_makes_no_other_store(own_server: Mac) -> None:
    own_server.sanctum("keys", "backup", str(own_server.stick), "--yes")
    own_server.uses(OWN_SERVER.replace("s3cret", "n3w-one"))
    said = own_server.sanctum("keys", "restore", str(own_server.stick))
    assert "This Mac has its own backup store" not in said
    own_server.uses("b2:another-store")
    said = own_server.sanctum("keys", "restore", str(own_server.stick))
    assert f"The file is for this one: {SHOWN} Do you want" in said


@pytest.mark.parametrize("works", [True, False])
def test_no_command_shows_the_password_of_the_store(
    own_server: Mac, capfd: pytest.CaptureFixture[str], tmp_path: Path, works: bool
) -> None:
    if not works:  # then the error of restic names the store too
        shutil.rmtree(own_server.stores)
        own_server.stores.mkdir()
    said = []
    for command in (
        "backup run --recipe family",
        "backup verify",
        "backup snapshots",
        f"backup restore latest {tmp_path}/Restored",
        f"backup restore 1a2b3c4d {tmp_path}/Restored",
        "status",
        "status --json",
        "doctor --full",
        "doctor --json",
    ):
        said.append(CliRunner().invoke(app, command.split()).output)
    said.append(council_tools._run_sanctum_doctor({}))
    said.append(json.dumps(setup._backup_state()))
    said.append(str(self_test.probe_backup_recent()))
    said.extend(capfd.readouterr())  # what restic writes there itself
    for output in said:
        assert "s3cret" not in output
    assert sum(SHOWN in " ".join(output.split()) for output in said) >= 6


def test_the_offer_of_a_new_store_hides_the_password_too(
    own_server: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    del own_server.keychain[BACKUP_KEY]
    command = ["cloud", "setup", "--backend", "r2", "--no-open"]
    said = CliRunner().invoke(app, command).output
    assert f"this Mac does not have the key to {SHOWN}, sftp://me:***@" in " ".join(said.split())
    monkeypatch.setattr(b2, "_at_a_terminal", lambda: True)
    said += CliRunner().invoke(app, command, input="\n\n").output
    assert f"This Mac does not have the key to: {SHOWN} sftp://me:***@" in " ".join(said.split())
    assert "s3cret" not in said


def test_the_test_restore_of_the_setup_hides_it_too(
    own_server: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("~/.zshrc").expanduser().write_text("alias ll='ls -l'\n", encoding="utf-8")
    shutil.rmtree(own_server.stores)
    own_server.stores.mkdir()
    assert onboard._run_canary() is onboard.CanaryOutcome.FAILED
    assert SHOWN in " ".join(capsys.readouterr().out.split())

    def too_slow(cmd: list[str], **_kw: object) -> None:
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr(subprocess, "run", too_slow)
    assert onboard._run_canary() is onboard.CanaryOutcome.FAILED
    assert "did not end within 120 seconds" in capsys.readouterr().out


@pytest.mark.parametrize(
    "line",
    [
        'repo: "rest:https://me:s3cret\\#@example.com/"',
        "repo: 'rest:https://me:s3cret'@example.com/'",
        "repo: rest:https://me:s3cret: @example.com/",
        "repo: rest:https://" + "y" * 60 + ":s3cret@example.com: 8000/",
    ],
)
def test_an_error_in_the_settings_does_not_quote_the_password(mac: Mac, line: str) -> None:
    text = f"cli:\n  cloud_backup:\n    primary:\n      {line}\n      kind: restic\n"
    mac.settings.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(app, ["backup", "snapshots"])
    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "YAML parse error" in result.output
    assert "line 4, column" in result.output
    assert "s3cret" not in result.output


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (OWN_SERVER, SHOWN),
        (f"Fatal: {OWN_SERVER}: no; Get \"https://me:s3cret@x/\"", f"Fatal: {SHOWN}: no; Get \"https://me:***@x/\""),
        ("sftp://me:p%40s@[::1]:2222//srv/store", "sftp://me:***@[::1]:2222//srv/store"),
        ("rest:http://me:p@ss:w@host/", "rest:http://me:***@host/"),
        ("rest:http://:token@host/", "rest:http://:***@host/"),
        ("rest:https://me:s3/cr@et@example.com:8000/", SHOWN),  # restic refuses it, and shows it
        ("rest:https://me:s3 cr@ et@example.com:8000/", SHOWN),
        ("rest:https://me:s3#cr@et@example.com:8000/", SHOWN),
        ("rest:https://me:s3 cr/et@example.com:8000/", SHOWN),
        ("rest:https://me:s3's cr/et@example.com:8000/", SHOWN),
        ("rclone:nas,pass=s3cret:backups", "rclone:nas,pass=***:backups"),
        (
            'rclone::sftp,host=nas,user=me,pass="s3,c:r""et",port=22:backups',
            "rclone::sftp,host=nas,user=me,pass=***,port=22:backups",
        ),
        (
            "rclone::s3,access_key_id=AK,secret_access_key='s3:cr et':bucket/a",
            "rclone::s3,access_key_id=***,secret_access_key=***:bucket/a",
        ),
        (
            'CRITICAL: Failed to create file system for "nas,pass=s3 cret:backups": no',
            'CRITICAL: Failed to create file system for "nas,pass=***:backups": no',
        ),
        ('rclone:nas,pass="s3cret:backups', "rclone:nas,pass=***:backups"),  # a quote is missing
        *[
            (plain, plain)
            for plain in (
                OLD_STORE,
                "/Volumes/MyDisk/a:b@c",
                "b2:bucket:folder",
                "sftp:me@example.com:/srv/store",
                "sftp://me@example.com:2222//srv/store",
                "rest:https://example.com:8000/me@home/",
                "rest:http://[::1]:8000/me@home/",
                "rest:http://me@[::1]:8000/ and me@example.com",
                "rclone:gdrive-sanctum:sanctum-restic",
                "rclone:nas,host=nas.local,user=me:backups",
                "see https://example.com: ask me@example.com",
                "https://example.com:443: ask me@example.com",
                "rest:https://example.com:8000 and me@example.com",
                "",
            )
        ],
    ],
)
def test_only_the_password_is_hidden(text: str, shown: str) -> None:
    assert config.redact_password(text) == shown


def _runs_in_the_test(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The daily job, without its messages and without `caffeinate`."""
    monkeypatch.setattr(backup_schedule, "_keep_awake", lambda: None)
    monkeypatch.setattr(upkeep, "show_on_screen", lambda *_a: None)
    return ["backup", "tick", "--recipe", "family", "--at", "02:00"]


def test_no_program_starts_with_the_password_of_the_store(
    own_server: Mac, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`ps` shows the words that a program starts with to all users of the Mac."""
    started: list[str] = []

    class Popen(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: list[str], *a: Any, **kw: Any) -> None:
            started.append(" ".join(map(str, args)))
            super().__init__(args, *a, **kw)

    tick = _runs_in_the_test(monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    Path("~/.zshrc").expanduser().write_text("alias ll='ls -l'\n", encoding="utf-8")
    for command in (
        "backup run --recipe family",
        "backup snapshots",
        f"backup restore latest {tmp_path}/Restored",
        "backup verify",
        "status",
        "doctor",
    ):
        CliRunner().invoke(app, command.split())
    CliRunner().invoke(app, tick)
    onboard._run_canary()
    assert {"backup", "snapshots", "restore", "check"} <= {
        word for line in started if line.startswith("restic ") for word in line.split()
    }
    assert [line for line in started if "s3cret" in line] == []


@pytest.mark.parametrize(("group", "mode"), [("own", "0o600"), ("of the service user", "0o640")])
def test_settings_that_are_there_show_the_password_to_nobody_else(
    mac: Mac, group: str, mode: str
) -> None:
    mac.keychain.update(KEYS)
    mac.uses(OWN_SERVER)
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    own = os.getgid()
    other = next(gid for gid in os.getgroups() if gid != own)
    os.chown(mac.settings, -1, own if group == "own" else other)
    mac.settings.chmod(0o644)
    mac.sanctum("keys", "restore", str(mac.stick))
    assert "s3cret" in mac.settings.read_text(encoding="utf-8")
    assert oct(mac.settings.stat().st_mode & 0o777) == mode


def test_the_next_run_hides_the_password_in_the_old_log(
    own_server: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = backup_schedule.log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(f"target=primary ({OWN_SERVER})\n".encode() + b"cannot read \xff.txt\n")
    CliRunner().invoke(app, _runs_in_the_test(monkeypatch))
    assert log.read_bytes() == f"target=primary ({SHOWN})\n".encode() + b"cannot read \xff.txt\n"


# ─── The Keychain does not answer ───────────────────────────────────


def _no_answer(**_kw: object) -> str:
    raise LocalError("security CLI timed out")


def test_no_answer_of_the_keychain_does_not_cost_this_mac_its_key(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = "the key that opens the store of this Mac"
    old_mac.keychain[BACKUP_KEY] = mine
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["keys", "restore", str(old_mac.stick)])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert old_mac.keychain[BACKUP_KEY] == mine


def test_a_file_with_only_some_of_the_keys_is_not_made(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["keys", "backup", str(tmp_path / "new.enc"), "--yes"])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert not (tmp_path / "new.enc").exists()


# ─── The setup finds the store of the old Mac ───────────────────────


class Cloud:
    """The account at Cloudflare or at Backblaze: which buckets it has, and which ones are new."""

    def __init__(self, backend: str, mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mac, self.backend, self.made = mac, backend, []
        self.wizard = r2 if backend == "r2" else b2
        self.address = OLD_STORE.removesuffix("sanctum-restic-old-mac-ab12") if backend == "r2" else "b2:"
        self.buckets = ["holiday-photos", "sanctum-restic-old-mac-ab12"]
        self.key = [CREDS.access_key, CREDS.secret_key] if backend == "r2" else B2_KEY
        self.typed = [ACCOUNT, *self.key] if backend == "r2" else self.key[:]
        monkeypatch.setattr(self.wizard, "_prompt_validated", lambda *_a, **_k: self.typed.pop(0))
        monkeypatch.setattr(b2, "_b2_authorize", lambda *_a: b2._B2AuthResult("me", "https://x"))
        monkeypatch.setattr(self.wizard, "_round_trip", lambda *_a: None)
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx, "put", self.make)
        monkeypatch.setattr(httpx, "post", self.post)

    def get(self, url: str, **_kw: object) -> httpx.Response:
        names = "".join(f"<Name>{name}</Name>" for name in self.buckets)
        return httpx.Response(
            200,
            content=names if self.backend == "r2" else b'{"authorizationToken": "token"}',
            request=httpx.Request("GET", url),
        )

    def make(self, url: str, **_kw: object) -> httpx.Response:
        self.made.append(url.rsplit("/", 1)[1])
        return httpx.Response(200, request=httpx.Request("PUT", url))

    def post(self, url: str, *, json: dict[str, str], **_kw: object) -> httpx.Response:
        if url.endswith("b2_create_bucket"):
            return self.make(f"/{json['bucketName']}")
        answer = {"buckets": [{"bucketName": name} for name in self.buckets]}
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    def has_the_store_of(self, key: str, name: str = "sanctum-restic-old-mac-ab12") -> str:
        """The old Mac made its store with this key. Returns the address."""
        self.buckets += [name] if name not in self.buckets else []
        store = f"{self.address}{name}"
        token = r2._restic_env(CREDS, key) if self.backend == "r2" else b2._restic_env(*B2_KEY, key)
        self.wizard._restic_init(store, token)
        (self.mac.stores / "calls").unlink()
        return store

    def setup(self, answers: str) -> str:
        return self.mac.sanctum("cloud", "setup", "--backend", self.backend, "--no-open", answers=answers)

    def store_in_the_settings(self) -> str | None:
        store = config.load().cli.cloud_backup
        return store.primary.repo if store and store.primary else None


@pytest.fixture(params=["r2", "b2"])
def cloud(request: pytest.FixtureRequest, mac: Mac, monkeypatch: pytest.MonkeyPatch) -> Cloud:
    mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    return Cloud(request.param, mac, monkeypatch)


def test_the_setup_uses_the_old_store_again(cloud: Cloud) -> None:
    store = cloud.has_the_store_of(OLD_KEY)
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    said = cloud.setup("\n\n")
    assert "Your account has a store from Sanctum: sanctum-restic-old-mac-ab12. Use it again?" in said
    assert "holiday-photos" not in said
    assert cloud.store_in_the_settings() == store
    assert cloud.made == []
    # It only looks: the store of the old Mac gets no test backup.
    assert (cloud.mac.stores / "calls").read_text(encoding="utf-8") == "cat\n"
    assert "1a2b3c4d" in cloud.mac.sanctum("backup", "snapshots")


def test_a_no_makes_a_new_store(cloud: Cloud) -> None:
    old = cloud.has_the_store_of(OLD_KEY)
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    cloud.setup("n\n\n")
    assert len(cloud.made) == 1
    assert cloud.store_in_the_settings() == f"{cloud.address}{cloud.made[0]}" != old


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("key", [None, "the key of another store"])
def test_without_its_key_the_old_store_cannot_be_used(cloud: Cloud, key: str | None) -> None:
    store = cloud.has_the_store_of(OLD_KEY)
    if key:
        cloud.mac.keychain[BACKUP_KEY] = key
    said = cloud.setup("y\n")
    assert f"This Mac does not have the key to: {store} Nobody can open a store without its key." in said
    assert "sanctum keys restore FILE" in said
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("key", [None, "the key of the empty one"])
@pytest.mark.parametrize("another", [False, True])
def test_an_empty_bucket_is_no_lost_store(cloud: Cloud, another: bool, key: str | None) -> None:
    """The first setup ended after it made the bucket, and before the store was in it."""
    cloud.buckets.append("sanctum-restic-empty-cd34")
    if key:
        cloud.mac.keychain[BACKUP_KEY] = key
    if another:
        cloud.has_the_store_of(OLD_KEY)
    said = cloud.setup("\ny\n\n" if another else "\n")
    assert "empty" not in said
    assert ("This Mac does not have the key to:" in said) is another
    assert cloud.store_in_the_settings() == f"{cloud.address}{cloud.made[0]}"


def test_a_store_that_does_not_answer_gets_no_second_one(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    monkeypatch.setattr(
        b2.subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, "", "no network")
    )
    result = CliRunner().invoke(app, ["cloud", "setup", "--backend", cloud.backend, "--no-open"])
    assert result.exit_code == 1
    assert "could not look into your store" in " ".join(result.output.split())
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


def test_a_locked_keychain_gets_no_new_store(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    cloud.has_the_store_of(OLD_KEY)
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["cloud", "setup", "--backend", cloud.backend, "--no-open"])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert "Its key is not on this Mac" not in result.output
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


def test_the_store_that_this_mac_uses_is_not_offered_as_a_second_one(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = Cloud("r2", mac, monkeypatch)
    mac.uses(cloud.has_the_store_of(OLD_KEY))
    mac.keychain[BACKUP_KEY] = OLD_KEY
    assert "Use it again?" not in cloud.setup("\n")
    assert len(cloud.made) == 1


# ─── The settings are here, and the keys are gone ───────────────────


@pytest.fixture
def after_uninstall(cloud: Cloud) -> Cloud:
    cloud.mac.has_a_letter()
    cloud.mac.uses(cloud.has_the_store_of(OLD_KEY))
    names = ("r2-access-key-id", "r2-secret-access-key", "b2-account-id", "b2-application-key")
    cloud.mac.keychain.update({("sanctum", name): "old" for name in names})
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    for service, account in uninstall.KEYCHAIN_SERVICES:
        cloud.mac.keychain.pop((account, service), None)
    assert cloud.mac.keychain == {BACKUP_KEY: OLD_KEY}
    return cloud


GONE = "Your backup store is in the settings, but its keys are not on this Mac any more."


def test_after_an_uninstall_the_setup_takes_a_new_key(after_uninstall: Cloud) -> None:
    cloud, mac = after_uninstall, after_uninstall.mac
    cloud.typed = cloud.key[:]  # nobody has to look for the account ID again
    said = mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert GONE in said
    assert sorted(mac.keychain.values()) == sorted([*cloud.key, OLD_KEY])
    assert "backup\n" in (mac.stores / "calls").read_text(encoding="utf-8")
    assert "No backup yet" not in said


def test_a_key_that_does_not_reach_the_store_is_not_saved(after_uninstall: Cloud) -> None:
    cloud = after_uninstall
    cloud.typed, cloud.buckets = cloud.key[:], ["holiday-photos"]
    result = CliRunner().invoke(app, ["onboard", "--no-open"], input="\n" * 60)
    assert result.exit_code == 1
    assert "the account of this key does not have your store" in " ".join(result.output.split())
    assert cloud.mac.keychain == {BACKUP_KEY: OLD_KEY}


@pytest.mark.parametrize("folder", ["", "/folder"])
def test_the_store_can_be_a_folder_in_its_bucket(folder: str) -> None:
    for repo in (OLD_STORE + folder, f"b2:sanctum-restic-old-mac-ab12{folder.replace('/', ':')}"):
        b2.check_the_store_is_there(repo, ["holiday-photos", "sanctum-restic-old-mac-ab12"])
        with pytest.raises(UserError, match="does not have your store"):
            b2.check_the_store_is_there(repo, ["holiday-photos", "sanctum-restic-old-mac"])


@pytest.mark.parametrize("options", [["--yes"], []], ids=["yes", "later"])
def test_without_a_new_key_the_setup_goes_on(
    after_uninstall: Cloud, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    def later(*_a: object, **_k: object) -> str:
        assert options == [], "--yes asks nothing"
        raise b2.NoAccountYetError("no backup yet")

    monkeypatch.setattr(after_uninstall.wizard, "_prompt_validated", later)
    said = after_uninstall.mac.sanctum("onboard", "--no-open", *options, answers="\n" * 60)
    assert GONE in said
    assert "Your Data no backup yet" in said
    # The key of the store itself is still here, and nobody needs the file for a new token.
    what = {"r2": "R2 token", "b2": "B2 key"}[after_uninstall.backend]
    assert (
        f"No backup yet, because the {what} of your backup store is not on this Mac. Run `sanctum "
        "onboard` again: it takes a new one. Or bring the old one back with `sanctum keys restore FILE`."
    ) in said


@pytest.mark.parametrize("start", ["s3:https://", "s3:", "s3://"])
def test_the_account_stands_in_every_address_that_restic_takes(start: str) -> None:
    assert r2._account_of(f"{start}{ACCOUNT}.r2.cloudflarestorage.com/sanctum-restic-1") == ACCOUNT


def _on_the_backup_page() -> dict[str, Any]:
    step: dict[str, Any] = setup.gather_state()["steps"]["backup"]
    return step


def _type_on_the_page(key_id: str, secret: str) -> dict[str, Any]:
    return setup.do_action("backup", "keys", {"id": key_id, "secret": secret})


def test_after_an_uninstall_the_page_takes_a_new_key_too(after_uninstall: Cloud) -> None:
    """`sanctum setup` showed a green dot and the address of the store. Its keys were gone."""
    cloud, mac = after_uninstall, after_uninstall.mac
    step = _on_the_backup_page()
    assert step["status"] == "attention"
    assert step["lost"] == {"slot": "primary", "needs": cloud.backend}

    said = _type_on_the_page(f" {cloud.key[0]}", f"{cloud.key[1]} ")  # as people copy it
    assert said["ok"] is True
    assert sorted(mac.keychain.values()) == sorted([*cloud.key, OLD_KEY])
    step = _on_the_backup_page()
    assert (step["status"], step["lost"]) == ("ok", None)
    assert "1a2b3c4d" in mac.sanctum("backup", "snapshots")


@pytest.mark.parametrize("wrong", ["cut off", "swapped", "of another account"])
def test_the_page_keeps_no_key_that_does_not_reach_the_store(
    after_uninstall: Cloud, monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    cloud = after_uninstall
    key_id, secret = cloud.key
    if wrong == "of another account":
        cloud.buckets = ["holiday-photos"]
    else:  # nothing goes out: a broken header would come back in the error, with the key in it
        monkeypatch.setattr(httpx, "get", lambda *_a, **_kw: pytest.fail("it sent the key"))
        key_id, secret = (key_id, secret[:-1]) if wrong == "cut off" else (secret, key_id)
    with pytest.raises(UserError) as said:
        _type_on_the_page(key_id, secret)
    problem = "does not have your store" if wrong == "of another account" else "not a whole"
    assert problem in said.value.words
    assert key_id not in said.value.words
    assert secret not in said.value.words
    assert cloud.mac.keychain == {BACKUP_KEY: OLD_KEY}


def test_the_page_asks_for_no_key_that_opens_nothing(after_uninstall: Cloud) -> None:
    after_uninstall.mac.keychain.clear()
    step = _on_the_backup_page()
    assert step["lost"] == {"slot": "primary", "needs": "own"}
    assert step["new_store"] == f"sanctum cloud setup --backend {after_uninstall.backend}"
    assert "${cmd(newStore)}" in setup_page.PAGE
    assert _type_on_the_page(*after_uninstall.key)["ok"] is False
    assert after_uninstall.mac.keychain == {}


@pytest.mark.parametrize("cloud", ["r2"], indirect=True)
def test_the_page_names_no_command_that_stops_at_the_second_store(after_uninstall: Cloud) -> None:
    slot = "\n    secondary: {repo: 'b2:mine', keychain: {service: sanctum-backup-key, account: sanctum-backup}}"
    after_uninstall.mac.uses(OLD_STORE, slot)
    said = _type_on_the_page(*after_uninstall.key)
    assert said == {"ok": True, "detail": "The new keys are in your Keychain."}


def test_the_page_names_the_second_store_too(old_mac: Mac) -> None:
    slot = "\n    secondary: {repo: 'b2:mine', keychain: {service: sanctum-backup-key, account: sanctum-backup}}"
    old_mac.uses(OLD_STORE, slot)
    assert _on_the_backup_page()["lost"] == {"slot": "secondary", "needs": "b2"}


def test_the_page_names_the_place_and_the_permission_that_the_terminal_names() -> None:
    page = html.unescape(setup_page.PAGE)
    for words in (r2.R2_DASHBOARD_URL, r2.TOKEN_PERMISSION, b2.APP_KEYS_URL):
        assert words in page


def test_the_key_file_brings_the_keys_back_after_an_uninstall(old_mac: Mac) -> None:
    del old_mac.keychain["sanctum", "r2-access-key-id"]
    said = old_mac.sanctum("onboard", "--no-open", answers="\ny\n")
    assert GONE in said
    assert "sanctum keys restore FILE" in said
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


# ─── The key and the key file are both lost ─────────────────────────


CLOSED = (
    "Without the key, the files in there stay closed for ever, for us too. "
    "They stay where they are. This Mac does not change or delete anything there."
)


@pytest.fixture
def lost(cloud: Cloud) -> Cloud:
    """The settings name the old store, and its key is nowhere."""
    cloud.mac.has_a_letter()
    cloud.mac.uses(cloud.has_the_store_of(OLD_KEY), "    retention: {keep_daily: 30}\n")
    return cloud


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != "calls"}


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("command", ["cloud setup", "onboard"])
def test_a_yes_by_hand_makes_a_new_store_with_a_new_key(lost: Cloud, command: str) -> None:
    lost.has_the_store_of("the key of the second Mac", "sanctum-restic-second-mac-ef56")
    mac, old, before = lost.mac, lost.store_in_the_settings(), _files(lost.mac.stores)
    if command == "onboard":  # it goes to the cloud where the old store is
        said = mac.sanctum("onboard", "--no-open", answers="\n\ny\n" + "\n" * 60)
    else:
        said = lost.setup("\ny\n\n")
    assert f"This Mac does not have the key to: {old} Nobody can open a store without its key." in said
    assert CLOSED in said
    assert said.count("Make a new store with a new key?") == 1
    # The settings: the new store takes the place of the old one, and the rest stays.
    store = config.load().cli.cloud_backup
    assert store is not None
    assert (store.primary and store.primary.repo) == f"{lost.address}{lost.made[0]}" != old
    assert (store.secondary, store.retention.keep_daily) == (None, 30)
    assert any(str(old) in p.read_text() for p in mac.settings.parent.glob("*.bak.*"))
    # The new key opens the new store. Nobody wrote into the old one.
    assert mac.keychain[BACKUP_KEY] != OLD_KEY
    mac.sanctum("backup", "run", "--recipe", "family")
    assert {name: data for name, data in _files(mac.stores).items() if name in before} == before


@pytest.mark.parametrize("command", ["cloud setup", "onboard"])
@pytest.mark.parametrize("in_the_settings", [True, False])
def test_a_script_gets_no_new_store(lost: Cloud, command: str, in_the_settings: bool) -> None:
    mac, old = lost.mac, lost.store_in_the_settings()
    if not in_the_settings:  # a new Mac: the setup finds the store in the account
        settings = config.load_raw(mac.settings)
        del settings["cli"]["cloud_backup"]
        mac.settings.write_text(yaml.safe_dump(settings), encoding="utf-8")
    before = _files(mac.settings.parent), _files(mac.stores)
    result = CliRunner().invoke(
        app, [*command.split(), "--backend", lost.backend, "--no-open"], input="\n" + "y\n" * 60
    )
    assert result.exit_code == 1, result.output
    said = " ".join(result.output.split())
    assert f"error: this Mac does not have the key to {old}" in said
    assert "fix: bring the key back with `sanctum keys restore FILE`. Is the file lost too?" in said
    assert (_files(mac.settings.parent), _files(mac.stores)) == before
    assert (mac.keychain, lost.made) == ({}, [])


@pytest.mark.parametrize("options", [["--yes"], []], ids=["--yes", "enter"])
def test_the_setup_goes_on_without_a_new_store(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    """Enter is a no. ``--yes`` is no yes by hand."""
    monkeypatch.setattr(b2, "_at_a_terminal", lambda: not options)
    before = config.load().cli.cloud_backup, _files(lost.mac.stores)
    said = lost.mac.sanctum("onboard", "--no-open", *options, answers="\n" * 60)
    assert (CLOSED in said) == (options == [])
    assert "Your Data no backup yet" in said
    assert "Bring them back with `sanctum keys restore FILE`, or run `sanctum onboard` again." in said
    assert (config.load().cli.cloud_backup, _files(lost.mac.stores)) == before
    assert (lost.mac.keychain, lost.made) == ({}, [])


@pytest.mark.usefixtures("terminal")
def test_a_setup_that_broke_off_can_be_repeated(lost: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new key is in the Keychain then. It must not hide that the old one is lost."""

    def no_network(*_a: object) -> None:
        raise UserError("canary backup failed: no network")

    typed = lost.typed[:]
    monkeypatch.setattr(lost.wizard, "_round_trip", no_network)
    command = ["cloud", "setup", "--backend", lost.backend, "--no-open"]
    assert "no network" in CliRunner().invoke(app, command, input="\ny\n\n").output

    lost.typed, lost.buckets = typed, [*lost.buckets, *lost.made]
    assert f"a store from Sanctum: {lost.made[0]}. Use it again?" in lost.setup("\n\n")
    assert lost.store_in_the_settings() == f"{lost.address}{lost.made[0]}"
    lost.mac.sanctum("backup", "run", "--recipe", "family")


@pytest.mark.usefixtures("terminal")
def test_the_new_store_takes_the_place_of_2_lost_ones(lost: Cloud) -> None:
    settings = config.load_raw(lost.mac.settings)
    stores = settings["cli"]["cloud_backup"]
    stores["secondary"] = {**stores["primary"], "repo": "rclone:gdrive-sanctum:sanctum-restic"}
    lost.mac.settings.write_text(yaml.safe_dump(settings), encoding="utf-8")
    said = lost.setup("\ny\n\n")
    assert f"the key to: {stores['primary']['repo']} rclone:gdrive-sanctum:sanctum-restic Nobody" in said
    assert "Your settings no longer name the old stores." in said
    after = config.load().cli.cloud_backup
    assert after is not None
    assert (after.primary and after.primary.repo) == f"{lost.address}{lost.made[0]}"
    assert after.secondary is None


def test_a_keychain_without_an_answer_is_no_lost_key(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert b2.lost_stores(config.load()) == {"primary": lost.store_in_the_settings()}
    monkeypatch.setattr(keychain, "read", _no_answer)
    assert b2.lost_stores(config.load()) == {}


def test_a_backup_without_its_key_names_the_way_back(lost: Cloud) -> None:
    """The words of the Keychain asked for a new password. That one opens nothing, and hides the loss."""
    result = CliRunner().invoke(app, ["backup", "run", "--recipe", "family"])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    (row,) = doctor._repos(config.load())
    for said in (" ".join(result.output.split()), str(row.detail)):
        assert "the key of your backup store is not on this Mac" in said
        assert "Bring it back with `sanctum keys restore FILE`" in said
        assert f"`sanctum cloud setup --backend {lost.backend}` offers a new store" in said
        assert "add-generic-password" not in said


@pytest.mark.usefixtures("terminal")
def test_the_daily_backup_does_not_count_the_old_store(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last backup went into the old store. The new one is empty, so the next run does not wait."""
    on = backup_schedule.Schedule(recipe="family", at="02:00", keep_all=False)
    monkeypatch.setattr(backup_schedule, "load_schedule", lambda: on)
    now = datetime.now().astimezone()
    at = now.isoformat()
    backup_schedule.save_state(backup_schedule.State(last_try=at, last_saved=at, last_proof=at))
    assert backup_schedule.health()[0]
    lost.setup("\ny\n\n")
    assert not backup_schedule.health()[0]
    assert backup_schedule.is_due(backup_schedule.load_state(), on.at, now)


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("why", ["later", "a wrong token"])
def test_a_setup_that_stops_before_the_new_key_leaves_the_settings(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    def stop(*_a: object, **_kw: object) -> None:
        raise b2.NoAccountYetError("no backup yet") if why == "later" else UserError(why)

    monkeypatch.setattr(lost.wizard, "_prompt_validated", stop)
    before = lost.mac.settings.read_bytes()
    command = ["cloud", "setup", "--backend", lost.backend, "--no-open"]
    assert CliRunner().invoke(app, command, input="\ny\n").exit_code == 1
    assert lost.mac.settings.read_bytes() == before


@pytest.mark.usefixtures("terminal")
def test_no_persist_leaves_the_settings_as_they_are(lost: Cloud) -> None:
    before = lost.mac.settings.read_bytes()
    command = ("cloud", "setup", "--backend", lost.backend, "--no-open", "--no-persist")
    said = lost.mac.sanctum(*command, answers="\ny\n\n")
    assert lost.mac.settings.read_bytes() == before
    assert len(lost.made) == 1
    assert "no longer name" not in said


def _has_another_key(cloud: Cloud) -> None:
    """Somebody typed a new password, as version 1.0.25 said. It opens nothing."""
    cloud.mac.keychain[BACKUP_KEY] = "another key"
    names = ("r2-access-key-id", "r2-secret-access-key")
    if cloud.backend == "b2":
        names = ("b2-account-id", "b2-application-key")
    for name, value in zip(names, cloud.key, strict=True):
        cloud.mac.keychain["sanctum", name] = value


@pytest.mark.usefixtures("terminal")
def test_a_key_that_does_not_open_the_store_is_a_lost_key(lost: Cloud) -> None:
    _has_another_key(lost)
    old = lost.store_in_the_settings()
    said = lost.setup("\ny\n\n")
    assert f"This Mac does not have the key to: {old}" in said
    assert "Make a new store with the backup key of this Mac?" in said
    assert lost.store_in_the_settings() == f"{lost.address}{lost.made[0]}" != old
    lost.mac.sanctum("backup", "run", "--recipe", "family")


@pytest.mark.parametrize("why", ["no network", "no time"])
def test_a_store_that_does_not_answer_is_not_lost(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    def no_answer(*_a: object) -> bool:
        raise UserError(why) if why == "no network" else LocalError(why)

    _has_another_key(lost)
    assert b2.lost_stores(config.load()) == {"primary": lost.store_in_the_settings()}
    monkeypatch.setattr(b2, "_opens", no_answer)
    assert b2.lost_stores(config.load()) == {}


@pytest.mark.parametrize("pipe", ["stdin", "stdout"])
def test_a_pipe_on_1_side_is_no_terminal(pipe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """`yes | sanctum cloud setup` makes no new store."""
    ends = {end: SimpleNamespace(isatty=lambda tty=end != pipe: tty) for end in ("stdin", "stdout")}
    monkeypatch.setattr(b2, "sys", SimpleNamespace(**ends))
    assert not b2._at_a_terminal()


@pytest.mark.usefixtures("terminal")
def test_a_no_names_the_question_that_takes_the_y(lost: Cloud) -> None:
    command = ["cloud", "setup", "--backend", lost.backend, "--no-open"]
    said = CliRunner().invoke(app, command, input="\nn\n").output
    assert "type y at the question about it" in " ".join(said.split())


# A store that somebody made by hand, as docs/configuration.md shows it. Its key is a password.
BY_HAND = "/Volumes/My [red]Disk/sanctum"


@pytest.mark.parametrize("repo", [BY_HAND, OLD_STORE])
def test_the_password_of_a_store_made_by_hand_can_be_typed_again(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    command = 'security add-generic-password -a "sanctum-backup" -s "sanctum-backup-key" -w'

    def missing(**_kw: object) -> str:
        raise keychain.KeychainEntryMissingError("x", fix=command)

    monkeypatch.setattr(keychain, "read", missing)
    mac.uses(repo)
    store = config.load().cli.cloud_backup
    assert store is not None
    assert store.primary is not None
    with pytest.raises(LocalError) as stop:
        restic_env_for_repo(store.primary)
    (row,) = doctor._repos(config.load())
    for said in (stop.value.words, str(row.detail)):
        assert "`sanctum keys restore FILE`" in said
        assert (f"type the password of the store again: `{command}`" in said) is (repo == BY_HAND)
        assert ("offers a new store" in said) is (repo != BY_HAND)
    step = _on_the_backup_page()
    assert step["lost"] == {"slot": "primary", "needs": "own"}
    assert bool(step["new_store"]) is (repo != BY_HAND)
    assert "${cmd('sanctum doctor')}" in setup_page.PAGE


@pytest.mark.usefixtures("terminal")
def test_the_setup_says_that_a_password_can_be_typed_again(mac: Mac) -> None:
    mac.uses(BY_HAND)
    said = mac.sanctum("cloud", "setup", "--backend", "r2", "--no-open", answers="y\n")
    assert f"This Mac does not have the key to: {BY_HAND} Nobody" in said
    assert "Its key is the password that you gave it. sanctum doctor says how to type it again." in said


# On Google Drive the first store has the name `sanctum-restic`, on each Mac.
DRIVE = "rclone:gdrive-sanctum:sanctum-restic"
FAKE_RCLONE = """#!/bin/sh
case "$1 $2" in
  "config file") echo "$STORES/rclone.conf" ;;
  "lsf --dirs-only") ls "$STORES/drive" | sed 's|$|/|' ;;
  "mkdir "*) mkdir -p "$STORES/drive/${2#*:}" ;;
esac
"""


@pytest.fixture
def drive(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> Mac:
    """A Mac with a login at Google Drive. The store of the old Mac is there."""

    def round_trip(repo: str, env: dict[str, str]) -> None:
        assert b2._opens(repo, env), "the key does not open the store"

    _has_rclone(mac)
    monkeypatch.setattr(gdrive, "_prompt_validated", lambda *_a, **_k: "typed")
    monkeypatch.setattr(gdrive, "_round_trip", round_trip)
    mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    _make_folder(mac, DRIVE, OLD_KEY)
    return mac


def _has_rclone(mac: Mac) -> None:
    rclone = mac.stores.parent / "bin" / "rclone"
    rclone.write_text(FAKE_RCLONE, encoding="utf-8")
    rclone.chmod(0o755)


def _make_folder(mac: Mac, store: str, key: str) -> None:
    (mac.stores / "drive" / store.rsplit(":", 1)[1]).mkdir(parents=True)
    gdrive._restic_init(store, key)


SETUP_DRIVE = ("cloud", "setup", "--backend", "gdrive", "--no-open")
WALK = "\n" * 5  # through the pages of Google


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("in_the_settings", [True, False])
def test_a_new_store_on_google_drive_gets_its_own_folder(drive: Mac, in_the_settings: bool) -> None:
    if in_the_settings:
        drive.uses(DRIVE)
    before = _files(drive.stores)
    answers = f"\ny\n{WALK}" if in_the_settings else f"{WALK}\ny\n"
    said = drive.sanctum(*SETUP_DRIVE, answers=answers)
    assert f"This Mac does not have the key to: {DRIVE} Nobody can open a store without its key." in said
    assert said.count("Make a new store with a new key?") == 1
    store = config.load().cli.cloud_backup
    assert store is not None and store.primary is not None
    assert store.primary.repo.startswith(f"{DRIVE}-")
    assert drive.keychain[BACKUP_KEY] != OLD_KEY
    assert {name: data for name, data in _files(drive.stores).items() if name in before} == before


def test_the_key_finds_its_folder_on_google_drive(drive: Mac) -> None:
    _make_folder(drive, f"{DRIVE}-new-mac-cd34", "the new key")
    drive.keychain[BACKUP_KEY] = "the new key"
    said = drive.sanctum(*SETUP_DRIVE, answers=f"{WALK}\n")
    assert "a store from Sanctum: sanctum-restic-new-mac-cd34. Use it again?" in said
    store = config.load().cli.cloud_backup
    assert store is not None and store.primary is not None
    assert store.primary.repo == f"{DRIVE}-new-mac-cd34"


def test_the_setup_goes_back_to_the_cloud_of_the_old_store() -> None:
    clouds = {OLD_STORE: "r2", "b2:sanctum-restic-old-mac-ab12": "b2", DRIVE: "gdrive"}
    clouds["s3:abc.r2.cloudflarestorage.com/restic"] = "r2"  # restic also takes it without https
    by_hand = (
        "/Volumes/MyDisk/restic",
        "sftp:me@example.com:/restic",
        "s3:https://nas.example.com/my.r2.cloudflarestorage.com/restic",  # only a folder
        "",
    )
    clouds |= dict.fromkeys(by_hand, "")
    assert {store: cloud_of(store) for store in clouds} == clouds


def test_a_script_gets_no_new_folder_on_google_drive(drive: Mac) -> None:
    result = CliRunner().invoke(app, SETUP_DRIVE, input="y\n" * 60)
    assert result.exit_code == 1
    assert f"this Mac does not have the key to {DRIVE}" in " ".join(result.output.split())
    assert [p.name for p in (drive.stores / "drive").iterdir()] == ["sanctum-restic"]
    assert (drive.keychain, config.load().cli.cloud_backup) == ({}, None)


# ─── An old restic ──────────────────────────────────────────────────


TOO_OLD = "this Mac has restic 0.17.0, and Sanctum needs 0.17.1 or newer"


@pytest.fixture
def old_restic(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last one that has no exit code of its own for a wrong key."""
    monkeypatch.setenv("RESTIC_HERE", "0.17.0")
    monkeypatch.setenv("WRONG_KEY", "1")


@pytest.mark.usefixtures("old_restic", "terminal")
def test_an_old_restic_stops_the_setup_before_the_first_question(cloud: Cloud) -> None:
    """It gives no exit code for a wrong key, and the setup took that for a problem of the network."""
    cloud.has_the_store_of(OLD_KEY)
    typed = cloud.typed[:]
    result = CliRunner().invoke(app, ["cloud", "setup", "--backend", cloud.backend, "--no-open"])
    assert result.exit_code == 1
    said = " ".join(result.output.split())
    assert f"error: {TOO_OLD} fix: Update restic. With Homebrew: `brew upgrade restic`" in said
    assert "internet connection" not in said
    assert (cloud.typed, cloud.made, cloud.mac.keychain) == (typed, [], {})


@pytest.mark.usefixtures("old_restic")
def test_an_old_restic_stops_the_setup_of_google_drive(drive: Mac) -> None:
    result = CliRunner().invoke(app, SETUP_DRIVE, input=WALK)
    assert result.exit_code == 1
    assert TOO_OLD in " ".join(result.output.split())
    assert "Create a Cloud project" not in result.output


@pytest.mark.usefixtures("old_restic")
def test_the_first_setup_goes_on_with_an_old_restic(mac: Mac) -> None:
    mac.has_a_letter()
    said = mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert f"No backup yet. The setup goes on without it: {TOO_OLD}." in said
    assert "Step 5 of 5" in said
    assert "Your Data no backup yet" in said
    last = f"No backup yet: {TOO_OLD}. Update restic. With Homebrew: `brew upgrade restic`. "
    assert f"{last}Then run `sanctum onboard` again." in said


@pytest.mark.usefixtures("old_restic")
def test_a_store_that_works_does_not_need_a_new_restic(old_mac: Mac) -> None:
    assert "Your Data backup ✓" in old_mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    old_mac.sanctum("backup", "run", "--recipe", "family")


@pytest.mark.usefixtures("old_restic")
def test_the_doctor_asks_for_a_new_restic(old_mac: Mac) -> None:
    advice = f"{TOO_OLD}. Update restic. With Homebrew: `brew upgrade restic`"
    (row,) = doctor._repos(config.load())
    assert (row.status, row.detail) == ("DEGRADED", advice)
    old_mac.keychain[BACKUP_KEY] = "a wrong key"  # that is worse, so it stays first
    (row,) = doctor._repos(config.load())
    assert (row.status, row.detail) == ("FAILED", f"Fatal: wrong password. {advice}")


@pytest.mark.parametrize(
    ("said", "too_old"),
    [
        ("restic 0.9.6 compiled with go1.13.4 on darwin/amd64", True),
        ("restic 0.17.0 compiled with go1.22.5 on darwin/arm64", True),
        ("restic 0.17.1 compiled with go1.23.1 on darwin/arm64", False),
        ("restic 0.18.0-dev (compiled manually) compiled with go1.24.1 on darwin/arm64", False),
        ("restic 1.0.0 compiled with go1.30 on darwin/arm64", False),
        ("restic of tomorrow", False),
        ("", False),
        (OSError("no such file"), False),
        (subprocess.TimeoutExpired("restic", 1), False),
    ],
)
def test_only_a_restic_that_says_so_is_too_old(
    monkeypatch: pytest.MonkeyPatch, said: str | Exception, too_old: bool
) -> None:
    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        assert cmd == ["/x/restic", "version"]
        if isinstance(said, Exception):
            raise said
        return subprocess.CompletedProcess(cmd, 0, f"{said}\n", "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/x/{name}")
    monkeypatch.setattr(subprocess, "run", run)
    assert (b2.old_restic() is not None) is too_old


# ─── No account yet ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("backend", "question"),
    [
        ("r2", "No account yet? Type later. Cloudflare account ID"),
        ("b2", "No account yet? Type later. keyID"),
        ("gdrive", "No client_id yet? Type later. client_id"),
    ],
)
def test_the_first_question_says_that_it_takes_the_word_later(
    mac: Mac, backend: str, question: str
) -> None:
    _has_rclone(mac)
    mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    answers = f"{WALK if backend == 'gdrive' else ''}later\n"
    command = ["cloud", "setup", "--backend", backend, "--no-open"]
    result = CliRunner().invoke(app, command, input=answers)
    assert result.exit_code == 1
    said = " ".join(result.output.split())
    assert question in said
    assert said.endswith("error: no backup yet fix: run this command again when you are ready")
    assert (mac.keychain, config.load().cli.cloud_backup) == ({}, None)


@pytest.mark.no_haus_stub
@pytest.mark.parametrize("backend", ["r2", "b2", "gdrive"])
@pytest.mark.parametrize("answer", ["", "later"])
def test_the_setup_goes_on_without_an_account(mac: Mac, backend: str, answer: str) -> None:
    mac.has_a_letter()
    _has_rclone(mac)
    answers = f"\n{WALK if backend == 'gdrive' else ''}{answer}\n" + "\n" * 60
    said = mac.sanctum("onboard", "--backend", backend, "--no-open", answers=answers)
    assert "yet? Type later." in said
    assert ("invalid format" in said) == (answer == "")
    assert "Step 5 of 5" in said
    assert "Your Data no backup yet" in said
    assert "No backup yet. When you want one, run `sanctum onboard` again." in said
    assert "list your backup history" not in said
    assert "Backups do not run by themselves yet" not in said
    assert "Daily backup" not in said
    assert "Setup verified" not in said
    assert config.load().cli.cloud_backup is None


def test_without_restic_the_last_screen_names_it(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    mac.has_a_letter()
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: name != "restic" and which(name, **kw))
    said = mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert "Your Data no backup yet" in said
    assert "No backup yet. Run `brew install restic`, then `sanctum onboard` again." in said


def test_restic_comes_before_the_key_of_the_store(
    lost: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last screen named only the key, and the next run stopped at restic again."""
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: name != "restic" and which(name, **kw))
    said = lost.mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert "Your Data no backup yet" in said
    assert "No backup yet. Run `brew install restic`, then `sanctum onboard` again." in said
    assert "sanctum keys restore FILE" not in said


def test_a_store_that_restic_cannot_make_is_no_missing_restic(cloud: Cloud) -> None:
    cloud.mac.has_a_letter()
    cloud.buckets = []
    cloud.mac.stores.chmod(0o555)
    result = CliRunner().invoke(
        app, ["onboard", "--backend", cloud.backend, "--no-open"], input="\n" * 60
    )
    assert result.exit_code == 1
    assert "restic init failed" in result.output
    assert "restic not installed" not in result.output
