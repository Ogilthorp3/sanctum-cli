"""Tests for ``sanctum status`` backup & telemetry probes."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from sanctum_cli import config
from sanctum_cli.commands import dragon, haus_cmd, status

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("installed", "went_back_from", "offered", "expected"),
    [
        ("rust-v1.0.12", None, "rust-v1.0.13", ["Rust suite rust-v1.0.13"]),
        ("rust-v1.0.12", "rust-v1.0.13", "rust-v1.0.13", []),
        ("rust-v1.0.12", "rust-v1.0.13", "rust-v1.0.14", ["Rust suite rust-v1.0.14"]),
        ("rust-v1.0.13", None, "rust-v1.0.12", []),
        ("rust-v1.0.12", None, "", []),
        ("", None, "rust-v1.0.13", []),
    ],
)
def test_status_offers_only_a_suite_that_an_update_would_install(
    installed: str, went_back_from: str | None, offered: str, expected: list[str]
) -> None:
    left = {"went_back_from": {"release_tag": went_back_from}} if went_back_from else {}
    haus_cmd.save_rust_state({"release_tag": installed, **left})
    assert status._newer_parts({"cached_rust_tag": offered}) == expected


def test_status_offers_a_newer_dragon() -> None:
    dragon.save_manifest({"release_tag": "dragon-3"})
    assert status._newer_parts({"cached_dragon_tag": "dragon-4"}) == ["Dragon dragon-4"]
    assert status._newer_parts({"cached_dragon_tag": "dragon-3"}) == []


def test_restic_timeout_allows_cloud_remote_roundtrip() -> None:
    assert status.RESTIC_TIMEOUT_S >= 20


def test_probe_backup_uses_compact_flag_and_parses_latest() -> None:
    captured: dict[str, object] = {}
    recent_iso = (datetime.now(tz=UTC) - timedelta(hours=2)).isoformat()

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["timeout"] = kwargs.get("timeout")
        payload = json.dumps([{"id": "snap1", "time": recent_iso}])
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    with (
        patch("sanctum_cli.commands.status.shutil.which", return_value="/opt/homebrew/bin/restic"),
        patch("sanctum_cli.commands.status.subprocess.run", side_effect=fake_run),
    ):
        info = status.probe_backup(
            "rclone:gdrive-sanctum:sanctum-restic", {"RESTIC_PASSWORD": "pw"}
        )

    assert info.status == "OPERATIONAL"
    assert info.snapshot_count == 1
    assert info.age_human == "2h"
    assert info.detail is None
    assert "--compact" in captured["cmd"]  # type: ignore[operator]
    assert "--latest" in captured["cmd"]  # type: ignore[operator]
    assert "--no-lock" in captured["cmd"]  # type: ignore[operator]
    assert captured["timeout"] == status.RESTIC_TIMEOUT_S


@pytest.mark.parametrize(
    ("tag", "count", "state"), [("canary", 0, "DEGRADED"), ("daily", 1, "OPERATIONAL")]
)
def test_the_test_file_of_the_setup_is_no_backup(tag: str, count: int, state: str) -> None:
    at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    said = json.dumps([{"short_id": "1a2b3c4d", "time": at, "tags": [tag]}])
    done = subprocess.CompletedProcess([], 0, said, "")
    with (
        patch("sanctum_cli.commands.status.shutil.which", return_value="/opt/homebrew/bin/restic"),
        patch("sanctum_cli.commands.status.subprocess.run", return_value=done),
    ):
        info = status.probe_backup("b2:sanctum-restic-new", {})
    assert (info.snapshot_count, info.status) == (count, state)


def test_probe_backup_timeout_returns_unknown() -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=status.RESTIC_TIMEOUT_S)

    with (
        patch("sanctum_cli.commands.status.shutil.which", return_value="/opt/homebrew/bin/restic"),
        patch("sanctum_cli.commands.status.subprocess.run", side_effect=fake_run),
    ):
        info = status.probe_backup("rclone:gdrive-sanctum:sanctum-restic", {})

    assert info.status == "UNKNOWN"
    assert info.detail == "restic timed out"


def test_collect_probes_primary_and_secondary_preserving_order(full_instance_yaml: Path) -> None:
    cfg = config.load(full_instance_yaml)
    recent_iso = (datetime.now(tz=UTC) - timedelta(hours=3)).isoformat()

    def fake_probe_backup(repo: str, env: dict[str, str]) -> status.BackupInfo:
        assert env.get("RESTIC_PASSWORD") == "secret-pw"
        return status.BackupInfo(
            repo=repo,
            last_snapshot_iso=recent_iso,
            age_human="3h",
            snapshot_count=5,
            status="OPERATIONAL",
            detail=None,
        )

    with (
        patch("sanctum_cli.keychain.read", return_value="secret-pw") as kc,
        patch("sanctum_cli.commands.status.probe_backup", side_effect=fake_probe_backup),
    ):
        snap = status.collect(cfg)

    # Shared keychain ref across primary & secondary is read only once.
    kc.assert_called_once_with(account="sanctum-backup", service="sanctum-backup-key")
    repos = [b.repo for b in snap["backups"]]
    assert repos == [
        "/Volumes/MyDisk/sanctum-restic",
        "rclone:gdrive-sanctum:sanctum-restic",
    ]


def test_collect_injects_cloud_creds_for_s3_and_b2(tmp_path: Path) -> None:
    inst = tmp_path / "instance.yaml"
    inst.write_text(
        """\
instance:
  name: Cloud Box
  slug: cloud-box
cli:
  cloud_backup:
    primary:
      kind: restic
      repo: s3:https://id.r2.cloudflarestorage.com/bucket
      keychain:
        service: primary-pw-svc
        account: primary-acct
    secondary:
      kind: restic
      repo: b2:my-bucket:path
      keychain:
        service: secondary-pw-svc
        account: secondary-acct
""",
        encoding="utf-8",
    )
    cfg = config.load(inst)
    seen_envs: dict[str, dict[str, str]] = {}

    def fake_probe_backup(repo: str, env: dict[str, str]) -> status.BackupInfo:
        seen_envs[repo] = env
        return status.BackupInfo(
            repo=repo,
            last_snapshot_iso=None,
            age_human=None,
            snapshot_count=0,
            status="OPERATIONAL",
            detail=None,
        )

    def fake_read(*, account: str, service: str) -> str:
        return f"{account}:{service}"

    with (
        patch("sanctum_cli.keychain.read", side_effect=fake_read),
        patch("sanctum_cli.commands.status.probe_backup", side_effect=fake_probe_backup),
    ):
        status.collect(cfg)

    r2_env = seen_envs["s3:https://id.r2.cloudflarestorage.com/bucket"]
    assert r2_env["RESTIC_PASSWORD"] == "primary-acct:primary-pw-svc"
    assert r2_env["AWS_ACCESS_KEY_ID"] == "sanctum:r2-access-key-id"
    assert r2_env["AWS_SECRET_ACCESS_KEY"] == "sanctum:r2-secret-access-key"
    assert r2_env["AWS_DEFAULT_REGION"] == "auto"

    b2_env = seen_envs["b2:my-bucket:path"]
    assert b2_env["RESTIC_PASSWORD"] == "secondary-acct:secondary-pw-svc"
    assert b2_env["B2_ACCOUNT_ID"] == "sanctum:b2-account-id"
    assert b2_env["B2_ACCOUNT_KEY"] == "sanctum:b2-application-key"


def test_probe_backup_uses_zero_tcc_receipt_on_operation_not_permitted() -> None:
    from sanctum_cli.restic import RemovableVolumeBackupReceipt

    recent_iso = (datetime.now(tz=UTC) - timedelta(hours=4)).isoformat()

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="Fatal: open /Volumes/Backup/sanctum-restic/config: operation not permitted",
        )

    fake_receipt = RemovableVolumeBackupReceipt(
        last_snapshot_iso=recent_iso,
        age_seconds=14400,
        snapshot_count=88,
        status="OPERATIONAL",
        detail="verified via SanctumBackup log (Zero-TCC terminal)",
    )
    with (
        patch("sanctum_cli.commands.status.shutil.which", return_value="/opt/homebrew/bin/restic"),
        patch("sanctum_cli.commands.status.subprocess.run", side_effect=fake_run),
        patch(
            "sanctum_cli.commands.status.removable_volume_tcc_receipt",
            return_value=fake_receipt,
        ),
    ):
        info = status.probe_backup("/Volumes/Backup/sanctum-restic", {"RESTIC_PASSWORD": "pw"})

    assert info.status == "OPERATIONAL"
    assert info.snapshot_count == 88
    assert info.age_human == "4h"
    assert "SanctumBackup log" in (info.detail or "")
