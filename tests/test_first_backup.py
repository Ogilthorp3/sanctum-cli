"""The first backup of a new person, and the way back from it.

Cloudflare and restic are stand-ins here. The stand-in for Cloudflare follows its manual:
https://developers.cloudflare.com/r2/api/tokens/#permissions
"""

from __future__ import annotations

import contextlib
import inspect
import os
import re
import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli.backends import r2
from sanctum_cli.cli import app
from sanctum_cli.commands import backup, haus_cmd, logs, status
from sanctum_cli.commands import self_test as st
from sanctum_cli.errors import UserError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

runner = CliRunner()
CREDS = r2._R2Creds("0" * 32, "1" * 32, "2" * 64)
EMPTY = "<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"


# ─── The Cloudflare permission ──────────────────────────────────────


def _cloudflare(monkeypatch: pytest.MonkeyPatch, permission: list[str]) -> list[str]:
    """Only an Admin token can list and make buckets. Returns the names of the new buckets."""
    made: list[str] = []

    def answer(method: str, url: str) -> httpx.Response:
        ok = permission[-1] == "Admin Read & Write"
        if ok and method == "PUT":
            made.append(url.rsplit("/", 1)[1])
        return httpx.Response(
            200 if ok else 403, text=EMPTY if ok else "AccessDenied", request=httpx.Request(method, url)
        )

    monkeypatch.setattr(r2.httpx, "get", lambda url, **_kw: answer("GET", url))
    monkeypatch.setattr(r2.httpx, "put", lambda url, **_kw: answer("PUT", url))
    return made


def test_a_person_who_follows_the_words_of_the_wizard_gets_a_bucket(
    minimal_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    chosen = ["nothing yet"]
    made = _cloudflare(monkeypatch, chosen)
    answers = {"account ID": "0" * 32, "access key ID": "1" * 32, "secret": "2" * 64}

    printed: list[str] = []
    real_print = r2.console.print

    def keep(*args: object, **kw: object) -> None:
        printed.extend(str(a) for a in args)
        real_print(*args, **kw)

    def prompt(label: str, **_kw: object) -> str:
        # The person makes the token now, with the permission that the text above names in bold.
        chosen.append(re.findall(r"\[bold\](\w+ Read[^\[]*)\[/\]", "\n".join(printed))[-1])
        return next(v for k, v in answers.items() if k in label)

    monkeypatch.setattr(r2.console, "print", keep)
    monkeypatch.setattr(r2, "_prompt_validated", prompt)
    monkeypatch.setattr(r2.Confirm, "ask", lambda *_a, **_kw: True)
    monkeypatch.setattr(r2, "_round_trip", lambda *_a, **_kw: None)
    monkeypatch.setattr(r2, "_ensure_keychain_entry", lambda *_a, **_kw: None)
    monkeypatch.setattr(r2.keychain, "exists", lambda *_a, **_kw: True)
    monkeypatch.setattr(r2.keychain, "read", lambda *_a, **_kw: "passphrase")
    monkeypatch.setattr(r2.shutil, "which", lambda _name: "/x")
    monkeypatch.setattr(
        r2.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", "")
    )
    result = runner.invoke(app, ["cloud", "setup", "--no-open", "--no-persist"])
    assert result.exit_code == 0, result.output
    assert len(made) == 1


@pytest.mark.parametrize("call", [lambda: r2._list_buckets(CREDS), lambda: r2._create_bucket(CREDS, "b")])
def test_a_refused_token_names_the_permission_that_works(call, monkeypatch) -> None:
    _cloudflare(monkeypatch, ["Object Read & Write"])
    with pytest.raises(UserError) as caught:
        call()
    assert "403" in caught.value.message
    assert "'Admin Read & Write'" in (caught.value.fix or "")


# ─── restore, verify, snapshots ─────────────────────────────────────


def _restic_that_needs(hours: float, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        limit = kw.get("timeout")
        if limit is not None and limit < hours * 3600:  # type: ignore[operator]
            raise subprocess.TimeoutExpired(cmd, limit)  # type: ignore[arg-type]
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    @contextlib.contextmanager
    def popen(cmd: list[str], **_kw: object) -> Iterator[SimpleNamespace]:
        calls.append(cmd)
        yield SimpleNamespace(stderr=[], returncode=0, wait=lambda **kw: run(cmd, **kw).returncode)

    monkeypatch.setattr(backup.subprocess, "run", run)
    monkeypatch.setattr(backup.subprocess, "Popen", popen)
    monkeypatch.setattr(backup.shutil, "which", lambda _name: "/x")
    monkeypatch.setattr(backup, "_restic_env", lambda *_a: {})
    return calls


def test_a_restore_that_takes_5_hours_is_not_cut(
    full_instance_yaml: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    calls = _restic_that_needs(5, monkeypatch)
    result = runner.invoke(app, ["backup", "restore", "abc12345", str(tmp_path / "back")])
    assert result.exit_code == 0, result.output
    assert "restore" in calls[0]


def test_a_verify_that_takes_1_hour_is_not_cut(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    _restic_that_needs(1, monkeypatch)
    result = runner.invoke(app, ["backup", "verify"])
    assert result.exit_code == 0, result.output


def test_a_store_that_does_not_answer_is_said_in_words(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    _restic_that_needs(1, monkeypatch)
    result = runner.invoke(app, ["backup", "snapshots"])
    assert result.exit_code == 4, result.output  # LOCAL_ERROR, and no traceback
    assert "did not answer within" in result.output
    assert "internet connection" in result.output


# ─── The backup line of the self-test ───────────────────────────────


@pytest.fixture
def new_mac(
    full_instance_yaml: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> pytest.MonkeyPatch:
    """A Mac without the mark of a daily backup job, with a backup set up."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    monkeypatch.setattr(st.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(status, "_repo_password_env", lambda *_a: {})
    return monkeypatch


def _store(state: str, age: str | None, detail: str | None = None):
    return lambda repo, _env: status.BackupInfo(repo, None, age, 1 if age else 0, state, detail)


def test_no_backup_set_up_is_not_a_pass(
    minimal_instance_yaml: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    monkeypatch.setattr(st.Path, "home", lambda: tmp_path / "home")
    result = st.probe_backup_recent()
    assert result.not_applicable
    assert "sanctum onboard" in result.reason


@pytest.mark.parametrize(
    ("state", "age", "detail", "passed", "words"),
    [
        ("OPERATIONAL", "3h", None, True, "last backup 3h ago"),
        ("DEGRADED", "2d", None, True, "last backup 2d ago"),
        ("FAILED", "5d", None, False, "last backup 5d ago. Make one: sanctum backup run"),
        ("DEGRADED", None, "no snapshots yet", False, "no snapshots yet"),
        ("FAILED", None, "wrong password", False, "wrong password"),
        ("UNKNOWN", None, "restic timed out", False, "restic timed out"),
    ],
)
def test_the_self_test_asks_the_backup_store(new_mac, state, age, detail, passed, words) -> None:
    new_mac.setattr(status, "probe_backup", _store(state, age, detail))
    result = st.probe_backup_recent()
    assert (result.passed, result.not_applicable) == (passed, False)
    assert words in result.detail


def test_1_good_store_of_2_is_enough(new_mac) -> None:
    stores = {True: ("OPERATIONAL", "3h"), False: ("UNKNOWN", None)}
    new_mac.setattr(
        status, "probe_backup", lambda repo, env: _store(*stores["MyDisk" in repo])(repo, env)
    )
    assert st.probe_backup_recent().passed


def test_settings_that_cannot_be_read_are_not_a_pass(new_mac, tmp_path: Path) -> None:
    broken = tmp_path / "broken.yaml"
    broken.write_text("instance: [", encoding="utf-8")
    new_mac.setenv("SANCTUM_INSTANCE_FILE", str(broken))
    assert not st.probe_backup_recent().passed


@pytest.mark.parametrize(("hours", "passed"), [(3, True), (50, False)])
def test_the_mark_of_a_daily_job_still_decides(new_mac, tmp_path: Path, hours, passed) -> None:
    def nobody_asks(*_a: object) -> None:
        raise AssertionError("the store is not asked when the mark is there")

    new_mac.setattr(status, "probe_backup", nobody_asks)
    mark = tmp_path / "home/.sanctum/state/backup-canary.status"
    mark.parent.mkdir(parents=True)
    mark.write_text("ok", encoding="utf-8")
    then = st.time.time() - hours * 3600
    os.utime(mark, (then, then))
    assert st.probe_backup_recent().passed is passed


# ─── `sanctum logs` ─────────────────────────────────────────────────


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    new, old = tmp_path / ".sanctum/logs", tmp_path / ".openclaw/logs"
    new.mkdir(parents=True)
    old.mkdir(parents=True)
    monkeypatch.setattr(logs, "LOG_DIRS", (new, old))
    return new, old


@pytest.mark.parametrize("where", [0, 1])
def test_the_log_is_found_in_both_folders(folders, where: int) -> None:
    (folders[where] / "proxyd.log").write_text("the router speaks\n", encoding="utf-8")
    assert logs.paths_for("proxyd") == [folders[where] / "proxyd.log"]


@pytest.mark.parametrize("newest", [0, 1])
def test_the_log_that_was_written_last_wins(folders, newest: int) -> None:
    for i, folder in enumerate(folders):
        log = folder / "proxyd.log"
        log.write_text("x\n", encoding="utf-8")
        os.utime(log, (1_000_000 + (i == newest), 1_000_000 + (i == newest)))
    assert logs.paths_for("proxyd") == [folders[newest] / "proxyd.log"]


def test_a_new_mac_is_sent_to_the_folder_that_the_install_uses(folders) -> None:
    result = runner.invoke(app, ["logs", "proxyd", "--once"])
    assert result.exit_code == 2
    assert ".sanctum/logs/proxyd.log" in result.output.replace("\n", "")
    assert ".openclaw" not in result.output.replace("\n", "")


def test_every_log_of_the_install_can_be_read() -> None:
    written = set(re.findall(r'log_name="([^"]+)"', inspect.getsource(haus_cmd)))
    assert len(written) > 10
    assert written <= {str(name) for names in logs.LOG_MAP.values() for name in names}
