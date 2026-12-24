"""What the commands do while the Keychain is locked. Over ssh, macOS always has it locked."""

from __future__ import annotations

import json
import shutil
import subprocess
import webbrowser
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import typer
from rich.prompt import Prompt
from typer.testing import CliRunner

from sanctum_cli import apple_dev, config, keychain
from sanctum_cli.cli import app
from sanctum_cli.commands import doctor, module, onboard, self_test, setup, status, tailnet
from sanctum_cli.errors import ExitCode
from sanctum_cli.modules.manifest import ManifestError

if TYPE_CHECKING:
    from pathlib import Path

UNLOCK = "Keychain is locked. unlock with: security unlock-keychain"


@pytest.fixture(autouse=True)
def _a_locked_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    config.ensure()
    monkeypatch.setattr(keychain, "_locked", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name, **_kw: f"/nowhere/{name}")


@pytest.mark.parametrize(
    "command",
    [
        "cloud setup --backend r2",
        "cloud setup --backend b2",
        "cloud setup --backend gdrive",
        "tailnet creds",
        "onboard",
        "keychain test",
    ],
)
def test_nobody_makes_or_types_a_key_that_cannot_be_kept(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page of a key shows it 1 time. So the refusal comes before the page, not after it."""

    def too_early(*_a: object, **_kw: object) -> None:
        pytest.fail("it opened a page or asked for a key")

    monkeypatch.setattr(webbrowser, "open", too_early)
    monkeypatch.setattr(tailnet, "_open_url", too_early)
    monkeypatch.setattr(Prompt, "ask", too_early)
    monkeypatch.setattr(typer, "prompt", too_early)
    result = CliRunner().invoke(app, command.split())
    assert result.exit_code == ExitCode.LOCAL_ERROR, result.output
    assert "Keychain is locked" in result.output
    assert "security unlock-keychain" in result.output


@pytest.mark.parametrize("too_old", ["apple_development_fresh", "developer_id_fresh"])
def test_apple_makes_no_certificate_whose_key_would_be_lost(
    too_old: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple gives a team only a few of them, and the key of each is on this Mac only."""
    posture: dict[str, Any] = {
        "team_id": "T",
        "apple_development_fresh": True,
        "developer_id_fresh": True,
        too_old: False,
    }
    monkeypatch.setattr(apple_dev, "collect_signing_cert_posture", lambda **_kw: posture)
    monkeypatch.setattr(apple_dev, "list_xcode_accounts", list)
    monkeypatch.setattr(apple_dev, "load_asc_config", lambda: (None, "not_configured"))
    monkeypatch.setattr(
        apple_dev, "generate_signing_csr", lambda *_a, **_kw: pytest.fail("it began a certificate")
    )
    with pytest.raises(keychain.KeychainLockedError):
        apple_dev.renew_apple_signing_certificates()


def test_tailnet_apply_does_not_send_the_user_for_a_new_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("TS_OAUTH_CLIENT_ID", "TS_OAUTH_SECRET", "TS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    policy = tmp_path / "acl.hujson"
    policy.write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(app, ["tailnet", "apply", "--acl", str(policy)])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "Keychain is locked" in result.output
    assert "tailnet creds" not in result.output


def _stores(*repos: str) -> config.Config:
    key = {"service": "sanctum-backup-key", "account": "sanctum-backup"}
    slots = zip(("primary", "secondary"), repos, strict=False)
    cfg = config.load()
    cfg.cli.cloud_backup = config.CloudBackup.model_validate(
        {slot: {"repo": repo, "keychain": key} for slot, repo in slots}
    )
    return cfg


def test_a_good_backup_does_not_look_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a password, restic says no. That is no fault of the store."""
    asked: list[str] = []

    def no(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        asked.append(cmd[2])
        assert kw["stdin"] is subprocess.DEVNULL, "restic waits for a password from the keyboard"
        return subprocess.CompletedProcess(cmd, 1, "", "an empty password is not allowed")

    monkeypatch.setattr(subprocess, "run", no)
    cfg = _stores("b2:mine", "/Volumes/Disk/store")
    seen = [(row.repo, row.status, row.detail) for row in status.collect_backups(cfg)]
    assert seen == [(repo, "UNKNOWN", UNLOCK) for repo in ("b2:mine", "/Volumes/Disk/store")]
    assert asked == ["/Volumes/Disk/store"], "a cloud store lets the user wait for nothing"
    assert [(row.repo, row.status, row.detail) for row in doctor._repos(cfg)] == seen


@pytest.mark.parametrize(
    ("snapshots", "answer"),
    [([{"time": datetime.now(tz=UTC).isoformat()}], "OPERATIONAL"), ([], "DEGRADED")],
)
def test_a_password_from_the_environment_is_enough(
    snapshots: list[dict[str, str]], answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", "/a/file")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, json.dumps(snapshots), ""),
    )
    assert [row.status for row in status.collect_backups(_stores("b2:mine"))] == [answer]


def test_the_log_still_knows_the_backups_on_a_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(tz=UTC).isoformat()
    row = status.BackupInfo("/Volumes/Disk/store", now, "0s", None, "OPERATIONAL", "from the log")
    monkeypatch.setattr(status, "probe_backup", lambda *_a: row)
    assert status.collect_backups(_stores("/Volumes/Disk/store")) == [row]


def test_the_self_test_does_not_say_that_there_is_no_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _stores("b2:mine")
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(self_test, "_nothing_set_up_yet", lambda: False)
    result = self_test.probe_backup_recent()
    assert not result.passed
    assert result.detail == f"the backup could not be checked: {UNLOCK}"


def test_a_module_that_needs_a_secret_names_the_command() -> None:
    with pytest.raises(ManifestError, match=UNLOCK):
        module._real_keychain_mint("sanctum", "a-key")


def test_the_setup_page_does_not_say_that_there_is_no_key() -> None:
    """With an empty field, which means the key that is on this Mac."""
    with pytest.raises(keychain.KeychainLockedError):
        setup._act_provider("gemini", "")


def test_tailnet_apply_does_not_blame_the_keychain_for_a_credential_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TS_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("TS_OAUTH_SECRET", "too old")
    monkeypatch.setattr(tailnet, "_mint_oauth_token", lambda *_a: None)
    policy = tmp_path / "acl.hujson"
    policy.write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(app, ["tailnet", "apply", "--acl", str(policy)])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "no working Tailscale API credential" in result.output


def test_onboard_with_yes_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody types a key there. The setup of a store looks at the Keychain itself."""
    monkeypatch.setattr(onboard, "_run_data_chapter", lambda **_kw: onboard.CanaryOutcome.NO_BACKUP)
    result = CliRunner().invoke(app, ["onboard", "--yes"])
    assert result.exit_code == 0, result.output


def test_a_refused_onboard_writes_nothing() -> None:
    config.instance_path().unlink()
    assert CliRunner().invoke(app, ["onboard"]).exit_code == ExitCode.LOCAL_ERROR
    assert not config.instance_path().exists()
