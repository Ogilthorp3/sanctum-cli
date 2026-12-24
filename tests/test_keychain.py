"""Keychain wrapper tests — boundaries are mocked subprocess.run."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from sanctum_cli import keychain
from sanctum_cli.errors import LocalError
from sanctum_cli.keychain import KeychainEntryMissingError, KeychainLockedError


def _completed(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_read_success(run_mock, which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(0, stdout="hunter2\n")
    out = keychain.read("acct", "svc")
    assert out == "hunter2"
    assert which_mock.called


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_missing_entry_maps_to_specific_error(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(44, stderr="The specified item could not be found in the keychain.")
    with pytest.raises(KeychainEntryMissingError) as ei:
        keychain.read("acct", "svc")
    assert "Keychain entry missing" in ei.value.message
    assert ei.value.fix is not None
    assert "add-generic-password" in ei.value.fix


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_locked_keychain_maps_to_specific_error(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(36, stderr="errSecAuthFailed")
    with pytest.raises(KeychainLockedError) as ei:
        keychain.read("acct", "svc")
    assert "locked" in ei.value.message.lower()
    assert ei.value.fix is not None
    assert "unlock-keychain" in ei.value.fix


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_other_failure_is_local_error(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(99, stderr="some new mode")
    with pytest.raises(LocalError) as ei:
        keychain.read("acct", "svc")
    assert "rc=99" in ei.value.message


@patch("sanctum_cli.keychain.shutil.which", return_value=None)
def test_missing_security_bin(_which_mock):  # type: ignore[no-untyped-def]
    with pytest.raises(LocalError) as ei:
        keychain.read("acct", "svc")
    assert "missing required binary" in ei.value.message
    assert ei.value.fix is not None


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_exists_returns_true_on_success(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(0, stdout="x\n")
    assert keychain.exists("a", "b") is True


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_exists_returns_false_on_missing(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(44)
    assert keychain.exists("a", "b") is False


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_timeout_maps_to_local_error(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.side_effect = subprocess.TimeoutExpired(cmd="security", timeout=5)
    with pytest.raises(LocalError) as ei:
        keychain.read("a", "b")
    assert "timed out" in ei.value.message
    assert "choose Always Allow" in str(ei.value.fix)
    assert run_mock.call_args.kwargs["timeout"] >= 60  # a person types a password in this time


class _MacOS:
    """The function of macOS that tells the state of a Keychain, as bits. 1 stands for open."""

    def __init__(self, bits: int, status: int = 0) -> None:
        self.bits, self.status = bits, status

    def SecKeychainGetStatus(self, which: object, state: object) -> int:  # noqa: N802
        assert which is None, "the default Keychain: `security` writes there"
        state._obj.value = self.bits  # type: ignore[attr-defined]
        return self.status


@pytest.mark.parametrize(
    ("macos", "locked"),
    [
        (_MacOS(7), False),
        (_MacOS(2), True),  # over ssh, for example
        (_MacOS(0), True),
        (_MacOS(0, status=-25307), False),  # there is no default Keychain
        (object(), False),  # a macOS that has this function no more
    ],
)
def test_macos_tells_if_the_keychain_is_locked(
    macos: object, locked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keychain.ctypes, "CDLL", lambda _path: macos)
    assert keychain._locked() is locked


def test_without_the_library_of_macos_the_keychain_counts_as_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_library(_path: str) -> None:
        raise OSError

    monkeypatch.setattr(keychain.ctypes, "CDLL", no_library)
    assert keychain._locked() is False


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain._locked", return_value=True)
@patch("sanctum_cli.keychain.subprocess.run")
def test_a_locked_keychain_opens_no_window(run_mock, _locked_mock, _which_mock):  # type: ignore[no-untyped-def]
    """``security`` would wait for the password there, and nobody may be at the Mac."""
    for refused in (
        lambda: keychain.read("a", "b"),
        lambda: keychain.write("a", "b", "c"),
        keychain.must_be_open,
    ):
        with pytest.raises(KeychainLockedError) as ei:
            refused()
        assert ei.value.fix == "unlock with: security unlock-keychain"
    run_mock.assert_not_called()


@patch("sanctum_cli.keychain._locked", return_value=True)
@patch("sanctum_cli.keychain.subprocess.run")
def test_a_locked_keychain_still_tells_what_is_in_it(run_mock, _locked_mock):  # type: ignore[no-untyped-def]
    """macOS opens a window only for the value (``-w``). "Missing" would be a wrong word there."""
    run_mock.return_value = _completed(0)
    assert keychain.exists("a", "b") is True
    assert keychain.exists(None, "b") is True
    assert [call.args[0][1:] for call in run_mock.call_args_list] == [
        ["find-generic-password", "-a", "a", "-s", "b"],
        ["find-generic-password", "-s", "b"],
    ]


@pytest.mark.parametrize("fault", [FileNotFoundError(), subprocess.TimeoutExpired("security", 1)])
def test_without_an_answer_an_entry_counts_as_missing(
    fault: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_answer(*_a: object, **_kw: object) -> None:
        raise fault

    monkeypatch.setattr(keychain.subprocess, "run", no_answer)
    assert keychain.exists("a", "b") is False


@pytest.mark.skipif(sys.platform != "darwin", reason="asks macOS")
def test_the_real_macos_tells_that_a_keychain_is_locked(tmp_path: Path) -> None:
    """For a user, the Keychain of the system is always locked. Here it is the default one.

    In a new process, because macOS remembers the default Keychain of the first look.
    """
    folder = tmp_path / "Library" / "Keychains"
    folder.mkdir(parents=True)
    (folder / "login.keychain-db").symlink_to("/Library/Keychains/System.keychain")
    said = subprocess.run(
        [sys.executable, "-c", "from sanctum_cli import keychain; print(keychain._locked())"],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert said.stdout.strip() == "True", said.stderr


def test_the_answer_of_security_is_text_and_goes_to_sanctum_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    program = tmp_path / "security"
    program.write_text("#!/bin/sh\necho the-secret\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setattr(keychain, "SECURITY_BIN", str(program))
    assert keychain.read("a", "b") == "the-secret"
    assert capfd.readouterr() == ("", "")


def test_every_part_looks_first_if_the_keychain_is_locked() -> None:
    """``keychain.ask`` does that. The others may go without: macOS lets them look and delete."""
    call = re.compile(
        r'([\w.]+)(?:\(| = )\s*\[\s*(?:"(?:/usr/bin/)?security"|(?:\w+\.)?SECURITY_BIN),\s*'
        r'"(-i|import|delete-certificate|\w+-generic-password)"'
    )
    package = Path(keychain.__file__).parent
    found = {
        (file.name, who, what)
        for file in package.rglob("*.py")
        for who, what in call.findall(file.read_text(encoding="utf-8"))
        if not who.endswith(("ask", "ask_keychain"))
    }
    assert found == {
        ("apple_dev.py", "import_key_cmd", "import"),  # goes to ask_keychain in the next lines
        ("keychain.py", "cmd", "find-generic-password"),  # only looks if it is there
        ("onboard.py", "subprocess.run", "delete-generic-password"),
        ("uninstall.py", "subprocess.run", "delete-generic-password"),
        ("uninstall.py", "subprocess.run", "find-generic-password"),  # only looks if it is there
    }


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_read_preserves_hex_api_tokens_verbatim(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    for hex_token in (
        "636cc3a92df09f94912d746f6b656e",
        "0123456789abcdef" * 4,
    ):
        run_mock.return_value = _completed(0, stdout=f"{hex_token}\n")
        assert keychain.read("acct", "svc") == hex_token


@patch("sanctum_cli.keychain.shutil.which", return_value="/usr/bin/security")
@patch("sanctum_cli.keychain.subprocess.run")
def test_write_uses_security_interactive_stdin(run_mock, _which_mock):  # type: ignore[no-untyped-def]
    run_mock.return_value = _completed(0)
    secret = 'p@"ss\\w$rd`id`;!\''
    keychain.write("acct", "svc", secret)
    argv = run_mock.call_args.args[0]
    stdin_text = run_mock.call_args.kwargs["input"]
    assert argv == ["/usr/bin/security", "-i"]
    assert secret not in argv
    assert f"-X {secret.encode('utf-8').hex()}" in stdin_text

    keychain.write("acct", "svc", "")
    assert '-w ""' in run_mock.call_args.kwargs["input"]


def test_write_rejects_control_chars_in_account_or_service() -> None:
    for bad in ("a\nb", "a\rb", "a\x00b"):
        with pytest.raises(LocalError):
            keychain.write(bad, "svc", "val")
        with pytest.raises(LocalError):
            keychain.write("acct", bad, "val")
