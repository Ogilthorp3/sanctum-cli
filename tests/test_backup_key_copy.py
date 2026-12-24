"""The backup key lives in the Keychain of 1 Mac. Onboarding helps the user to save a copy elsewhere."""

from __future__ import annotations

import errno
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import keys_backup as kb
from sanctum_cli.commands import onboard

if TYPE_CHECKING:
    from pathlib import Path

KEY = "the-key-that-opens-the-backups"
PASSPHRASE = "correct-horse-staple"
runner = CliRunner()


@pytest.fixture(autouse=True)
def keychain(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The Keychain, as a dict."""
    entries = {"sanctum-backup-key": KEY}
    monkeypatch.setattr(kb, "_read_keychain", lambda service, _account: entries.get(service))
    return entries


class User:
    """Somebody at a terminal, with prepared answers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.files: list[str] = []
        self.passphrases: list[str] = []
        self.yes_or_no: list[bool] = []
        self.asked: list[str] = []
        there = SimpleNamespace(isatty=lambda: True)
        monkeypatch.setattr(kb, "sys", SimpleNamespace(stdin=there, stdout=there))
        monkeypatch.setattr(kb.Prompt, "ask", lambda *_a, **_k: self.files.pop(0))
        monkeypatch.setattr(kb.getpass, "getpass", lambda *_a: self.passphrases.pop(0))
        monkeypatch.setattr(kb.Confirm, "ask", self.confirm)

    def confirm(self, question: str, **_kwargs: object) -> bool:
        self.asked.append(question.strip())
        return self.yes_or_no.pop(0)


@pytest.fixture
def user(monkeypatch: pytest.MonkeyPatch) -> User:
    return User(monkeypatch)


def test_without_a_terminal_it_is_1_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert kb.offer_a_copy(yes=False) is False
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert "only on this Mac" in out
    assert "sanctum keys backup ~/Desktop/sanctum-keys-" in out


def test_a_saved_key_can_be_restored_and_is_never_shown(
    user: User, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    user.files, user.passphrases, user.yes_or_no = [str(tmp_path)], [PASSPHRASE] * 2, [True]
    assert kb.offer_a_copy(yes=False) is True
    assert user.asked == [
        "Is the file outside this Mac now, and the passphrase in a safe place?"
    ]
    out = capsys.readouterr().out
    assert KEY not in out
    assert PASSPHRASE not in out

    (file,) = tmp_path.glob("sanctum-keys-*.enc")  # a folder is a good answer too
    assert KEY.encode() not in file.read_bytes()
    back: dict[str, str] = {}
    monkeypatch.setattr(
        kb, "_write_keychain", lambda service, _account, value: not back.update({service: value})
    )
    user.passphrases = [PASSPHRASE]
    kb.keys_restore_command(path=file)
    assert back == {"sanctum-backup-key": KEY}


def test_a_no_leaves_a_reminder(
    user: User, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "copy.enc"
    user.files, user.passphrases, user.yes_or_no = [str(file)], [PASSPHRASE] * 2, [False]
    assert kb.offer_a_copy(yes=False) is False
    assert "copy.enc" in "".join(capsys.readouterr().out.split())


def test_a_mistake_can_be_repaired(user: User, tmp_path: Path) -> None:
    user.files = [str(tmp_path / "copy.enc")] * 3
    user.passphrases = [PASSPHRASE, "something-else", "short", "short", PASSPHRASE, PASSPHRASE]
    user.yes_or_no = [True, True, True]
    assert kb.offer_a_copy(yes=False) is True
    assert user.asked[:2] == ["Try again?", "Try again?"]


def test_later_or_a_file_without_the_key_is_not_a_copy(
    user: User, keychain: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    user.files = ["later"]
    assert kb.offer_a_copy(yes=False) is False
    assert "sanctum keys backup ~/Desktop/sanctum-keys-" in capsys.readouterr().out

    keychain.clear()
    keychain["anthropic-api-key"] = "another-key"
    user.files, user.passphrases = [str(tmp_path / "copy.enc")], [PASSPHRASE] * 2
    user.yes_or_no = [False]
    assert kb.offer_a_copy(yes=False) is False
    assert "The backup key is not in this file" in capsys.readouterr().out


def test_a_locked_keychain_does_not_end_the_setup(
    user: User, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def locked(*_a: object) -> None:
        raise kb.LocalError("Keychain is locked")

    monkeypatch.setattr(kb, "_read_keychain", locked)
    user.files, user.passphrases = [str(tmp_path / "copy.enc")], [PASSPHRASE] * 2
    user.yes_or_no = [False]
    assert kb.offer_a_copy(yes=False) is False
    assert "Keychain is locked" in capsys.readouterr().out
    assert list(tmp_path.glob("*.enc")) == []


def test_keys_backup_of_an_empty_keychain_is_an_error(
    user: User, keychain: dict[str, str], tmp_path: Path
) -> None:
    keychain.clear()
    user.passphrases = [PASSPHRASE] * 2
    with pytest.raises(typer.Exit) as stop:
        kb.keys_backup_command(tmp_path / "copy.enc", yes=True)
    assert stop.value.exit_code == 1
    assert list(tmp_path.glob("*.enc")) == []


@pytest.fixture
def usb_stick(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A USB stick has the exFAT or the FAT format. macOS refuses a hard link there."""

    def no_links(*_a: object, **_k: object) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(kb.os, "link", no_links)
    stick = tmp_path / "stick"
    stick.mkdir()
    return stick


def test_a_copy_goes_to_a_usb_stick(user: User, usb_stick: Path) -> None:
    user.files, user.passphrases, user.yes_or_no = [str(usb_stick)], [PASSPHRASE] * 2, [True]
    assert kb.offer_a_copy(yes=False) is True
    (file,) = usb_stick.iterdir()  # and no temporary file stays
    assert file.stat().st_mode & 0o777 == 0o600
    entries = kb._extract_in_memory_bundle(kb._decrypt_v2(file.read_bytes(), PASSPHRASE))
    assert entries["sanctum-backup-key"] == KEY.encode()


def test_a_usb_stick_keeps_the_file_that_it_has(
    user: User, usb_stick: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program can write the same name after the first check."""
    file = usb_stick / "copy.enc"

    def somebody_was_faster(*_a: object, **_k: object) -> None:
        file.write_text("not ours")
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(kb.os, "link", somebody_was_faster)
    user.passphrases = [PASSPHRASE] * 2
    with pytest.raises(typer.Exit):
        kb.keys_backup_command(file, yes=True)
    assert [p.name for p in usb_stick.iterdir()] == ["copy.enc"]
    assert file.read_text() == "not ours"


def test_a_full_usb_stick_gets_no_half_file(
    user: User, usb_stick: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(kb.os, "fsync", full)
    user.files, user.passphrases, user.yes_or_no = [str(usb_stick)], [PASSPHRASE] * 2, [False]
    assert kb.offer_a_copy(yes=False) is False
    assert "No space left on device" in capsys.readouterr().out
    assert list(usb_stick.iterdir()) == []


# ── In the onboarding ────────────────────────────────────────────────


def _onboard(calls: list[str]) -> str:
    here = "sanctum_cli.commands.onboard"
    with (
        patch(f"{here}.backup_cmd.backup_estimate", lambda **_k: calls.append("estimate")),
        patch(f"{here}._dispatch_cloud_setup", lambda *_a, **_k: calls.append("setup")),
        patch(f"{here}.backup_cmd.backup_run", lambda **_k: calls.append("backup")),
        patch(f"{here}._run_canary", lambda: onboard.CanaryOutcome.VERIFIED),
        patch("sanctum_cli.commands.screen_time._fetch_bridge_json", lambda _path: None),
    ):
        res = runner.invoke(app, ["onboard", "--yes"])
    assert res.exit_code == 0, res.output
    return " ".join(res.output.replace("│", " ").split())  # without the frames


@pytest.mark.parametrize("saved", [True, False])
def test_the_offer_comes_right_after_the_setup(
    saved: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def offer(*, yes: bool) -> bool:
        assert yes
        calls.append("offer")
        return saved

    monkeypatch.setattr(kb, "offer_a_copy", offer)
    out = _onboard(calls)
    assert calls == ["estimate", "setup", "offer", "backup", "backup"]
    assert ("copy saved" if saved else "only on this Mac") in out


def test_a_script_gets_the_line_and_no_promise_of_daily_backups() -> None:
    out = _onboard([])
    assert out.count("sanctum keys backup ~/Desktop/sanctum-keys-") == 1
    # The daily job comes in a later version. Until then the last screen may not promise it.
    assert "daily backups" not in out
    assert "Backups do not run by themselves yet." in out
    assert "sanctum backup run --recipe family" in out


def test_a_cloud_that_was_ready_before_gets_no_offer(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    assert "sanctum keys backup" not in _onboard([])
