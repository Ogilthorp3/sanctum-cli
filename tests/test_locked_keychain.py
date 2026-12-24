"""What the commands do while the Keychain is locked. Over ssh, macOS always has it locked."""

from __future__ import annotations

import shutil
import webbrowser
from typing import TYPE_CHECKING, Any

import pytest
import typer
from rich.prompt import Prompt
from typer.testing import CliRunner

from sanctum_cli import apple_dev, config, keychain
from sanctum_cli.cli import app
from sanctum_cli.commands import doctor, module, status, tailnet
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
        "onboard --yes",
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


def test_a_good_backup_does_not_look_broken() -> None:
    key = {"service": "sanctum-backup-key", "account": "sanctum-backup"}
    stores = {slot: {"repo": f"/Volumes/{slot}", "keychain": key} for slot in ("primary", "secondary")}
    cfg = config.load()
    cfg.cli.cloud_backup = config.CloudBackup.model_validate(stores)
    seen = [(row.repo, row.status, row.detail) for row in status.collect_backups(cfg)]
    assert seen == [(f"/Volumes/{slot}", "UNKNOWN", UNLOCK) for slot in stores]
    assert [(row.repo, row.status, row.detail) for row in doctor._repos(cfg)] == seen


def test_a_module_that_needs_a_secret_names_the_command() -> None:
    with pytest.raises(ManifestError, match=UNLOCK):
        module._real_keychain_mint("sanctum", "a-key")
