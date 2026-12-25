"""Unit tests for shared restic environment builder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from sanctum_cli import config
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.restic import removable_volume_tcc_receipt, restic_env_for_repo


def _repo(repo: str, *, account: str = "acct", service: str = "svc") -> config.CloudBackupRepo:
    return config.CloudBackupRepo(
        kind="restic",
        repo=repo,
        keychain=config.KeychainRef(account=account, service=service),
    )


def test_restic_env_for_repo_b2() -> None:
    def fake_read(*, account: str, service: str) -> str:
        return f"{account}/{service}"

    with patch("sanctum_cli.keychain.read", side_effect=fake_read):
        env = restic_env_for_repo(_repo("b2:my-bucket:sanctum"), base_env={"PATH": "/usr/bin"})

    assert env["RESTIC_PASSWORD"] == "acct/svc"
    assert env["B2_ACCOUNT_ID"] == "sanctum/b2-account-id"
    assert env["B2_ACCOUNT_KEY"] == "sanctum/b2-application-key"
    assert "AWS_ACCESS_KEY_ID" not in env


def test_restic_env_for_repo_r2_and_s3() -> None:
    def fake_read(*, account: str, service: str) -> str:
        return f"{account}/{service}"

    with patch("sanctum_cli.keychain.read", side_effect=fake_read):
        for target in ("r2:bucket", "s3:https://acct.r2.cloudflarestorage.com/bucket"):
            env = restic_env_for_repo(_repo(target), base_env={})
            assert env["RESTIC_PASSWORD"] == "acct/svc"
            assert env["AWS_ACCESS_KEY_ID"] == "sanctum/r2-access-key-id"
            assert env["AWS_SECRET_ACCESS_KEY"] == "sanctum/r2-secret-access-key"
            assert env["AWS_DEFAULT_REGION"] == "auto"
            assert "B2_ACCOUNT_ID" not in env


def test_restic_env_for_repo_generic_s3_falls_back_to_base_env() -> None:
    def fake_read(*, account: str, service: str) -> str:
        if service == "svc":
            return "repo-pw"
        raise KeychainEntryMissingError("missing r2 cred")

    with patch("sanctum_cli.keychain.read", side_effect=fake_read):
        env = restic_env_for_repo(
            _repo("s3:s3.amazonaws.com/my-bucket"),
            base_env={
                "AWS_ACCESS_KEY_ID": "existing-key",
                "AWS_SECRET_ACCESS_KEY": "existing-secret",
            },
        )
    assert env["RESTIC_PASSWORD"] == "repo-pw"
    assert env["AWS_ACCESS_KEY_ID"] == "existing-key"
    assert env["AWS_SECRET_ACCESS_KEY"] == "existing-secret"

    with (
        patch("sanctum_cli.keychain.read", side_effect=fake_read),
        pytest.raises(KeychainEntryMissingError),
    ):
        restic_env_for_repo(
            _repo("s3:https://id.r2.cloudflarestorage.com/my-bucket"),
            base_env={"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"},
        )


@pytest.mark.parametrize(
    ("service", "words"),
    [
        ("sanctum-backup-key", "the key of your backup store is not on this Mac. Bring it back"),
        ("made-by-hand", "nothing there. type it in again"),
    ],
)
def test_a_missing_password_names_its_own_way_back(service: str, words: str) -> None:
    gone = KeychainEntryMissingError("nothing there", fix="type it in again")
    with (
        patch("sanctum_cli.keychain.read", side_effect=gone),
        pytest.raises(KeychainEntryMissingError) as error,
    ):
        restic_env_for_repo(_repo("/Volumes/MyDisk/restic", service=service), base_env={})
    assert error.value.words.startswith(words)


def test_restic_env_for_repo_local_and_cache_dedup() -> None:
    cache: dict[tuple[str, str], str] = {}
    with patch("sanctum_cli.keychain.read", return_value="local-pw") as kc:
        env1 = restic_env_for_repo(_repo("/Volumes/MyDisk/restic"), base_env={}, cache=cache)
        env2 = restic_env_for_repo(_repo("/Volumes/MyDisk/restic"), base_env={}, cache=cache)

    kc.assert_called_once_with(account="acct", service="svc")
    assert env1["RESTIC_PASSWORD"] == "local-pw"
    assert env2["RESTIC_PASSWORD"] == "local-pw"


def test_restic_env_for_repo_partial_r2_keychain_is_atomic() -> None:
    def fake_read(*, account: str, service: str) -> str:
        if service == "svc":
            return "repo-pw"
        if service == "r2-access-key-id":
            return "r2-only-access-key"
        raise KeychainEntryMissingError("missing r2 secret")

    with patch("sanctum_cli.keychain.read", side_effect=fake_read):
        env = restic_env_for_repo(
            _repo("s3:s3.amazonaws.com/my-bucket"),
            base_env={
                "AWS_ACCESS_KEY_ID": "aws-key",
                "AWS_SECRET_ACCESS_KEY": "aws-secret",
            },
        )

    assert env["RESTIC_PASSWORD"] == "repo-pw"
    assert env["AWS_ACCESS_KEY_ID"] == "aws-key"
    assert env["AWS_SECRET_ACCESS_KEY"] == "aws-secret"
    assert "AWS_DEFAULT_REGION" not in env


def test_restic_env_for_repo_uppercase_r2_host_fails_closed() -> None:
    def fake_read(*, account: str, service: str) -> str:
        if service == "svc":
            return "repo-pw"
        raise KeychainEntryMissingError("missing r2 cred")

    with (
        patch("sanctum_cli.keychain.read", side_effect=fake_read),
        pytest.raises(KeychainEntryMissingError),
    ):
        restic_env_for_repo(
            _repo("s3:https://id.R2.CLOUDFLARESTORAGE.COM/my-bucket"),
            base_env={"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"},
        )


def test_removable_volume_tcc_receipt_fresh_stale_and_fail_closed(tmp_path: Path) -> None:
    log_file = tmp_path / "sanctum-backup.log"
    now_local = datetime.now().astimezone().replace(microsecond=0)
    snap_str = (now_local - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    log_file.write_text(
        f"""\
[sanctum-backup 20261208-050005] → Disk backup (/Volumes/FakeDisk/sanctum-restic)
snapshot 2a327c49 saved
[sanctum-backup 20261208-050005] → Disk recent snapshots:
2a327c49  {snap_str}  host.lan  daily   31.208 GiB
-------------------------------------------------------------
88 snapshots
[sanctum-backup 20261208-050005] === Sanctum backup complete ===
""",
        encoding="utf-8",
    )

    with patch.object(Path, "is_dir", return_value=True):
        rec = removable_volume_tcc_receipt(
            "/Volumes/FakeDisk/sanctum-restic",
            "Fatal: unable to open config file: open /Volumes/FakeDisk/sanctum-restic/config: operation not permitted",
            log_path=log_file,
            now=now_local.astimezone(UTC),
        )
        assert rec is not None
        assert rec.status == "OPERATIONAL"
        assert rec.snapshot_count == 88

        # Non-TCC errors (e.g., wrong password) MUST fail closed.
        assert (
            removable_volume_tcc_receipt(
                "/Volumes/FakeDisk/sanctum-restic",
                "Fatal: wrong password or no key found",
                log_path=log_file,
                now=now_local.astimezone(UTC),
            )
            is None
        )

        # If a subsequent run started and was SIGKILLed/truncated before printing
        # `recent snapshots:`, older snapshots MUST NOT mask the incomplete run.
        truncated_log = tmp_path / "truncated-backup.log"
        truncated_log.write_text(
            f"""\
[sanctum-backup 20261208-050005] → Disk backup (/Volumes/FakeDisk/sanctum-restic)
[sanctum-backup 20261208-050005] → Disk recent snapshots:
2a327c49  {snap_str}  host.lan  daily   31.208 GiB
88 snapshots
[sanctum-backup 20261209-050005] → Disk backup (/Volumes/FakeDisk/sanctum-restic)
""",
            encoding="utf-8",
        )
        assert (
            removable_volume_tcc_receipt(
                "/Volumes/FakeDisk/sanctum-restic",
                "operation not permitted",
                log_path=truncated_log,
                now=now_local.astimezone(UTC),
            )
            is None
        )

        # If a subsequent run logged FAILED, older snapshots MUST NOT mask the failure.
        failed_log = tmp_path / "failed-backup.log"
        failed_log.write_text(
            log_file.read_text(encoding="utf-8")
            + "[sanctum-backup 20261209-050005] → Disk backup (/Volumes/FakeDisk/sanctum-restic)\n"
            + "[sanctum-backup 20261209-050010] WARN: Disk backup FAILED (rc=1)\n",
            encoding="utf-8",
        )
        assert (
            removable_volume_tcc_receipt(
                "/Volumes/FakeDisk/sanctum-restic",
                "operation not permitted",
                log_path=failed_log,
                now=now_local.astimezone(UTC),
            )
            is None
        )

    # Unmounted volume MUST fail closed even if log has a fresh snapshot.
    with patch.object(Path, "is_dir", return_value=False):
        assert (
            removable_volume_tcc_receipt(
                "/Volumes/FakeDisk/sanctum-restic",
                "operation not permitted",
                log_path=log_file,
                now=now_local.astimezone(UTC),
            )
            is None
        )

    # Multi-megabyte Sunday GFS `restic forget --prune` path tables (>256 KiB, e.g. 2.2 MiB)
    # between `→ Disk backup` and `→ Disk recent snapshots:` MUST still locate the run start
    # via backward chunk scanning, while still failing closed if a later run logged FAILED.
    sunday_gfs_padding = (" " * 80 + "/Users/operator/Projects/repo-data-chunk\n") * 20_000
    assert len(sunday_gfs_padding.encode("utf-8")) > 2_000_000
    sunday_log = tmp_path / "sunday-gfs-backup.log"
    sunday_log.write_text(
        f"""\
[sanctum-backup 20261220-050006] → Disk backup (/Volumes/FakeDisk/sanctum-restic)
snapshot f83ff898 saved
[sanctum-backup 20261220-050006] WARN: Disk backup completed with non-fatal read warnings (rc=3, snapshot saved)
[sanctum-backup 20261220-050006] → Disk forget+prune (Sunday — GFS 7d/4w/12m)
{sunday_gfs_padding}
[sanctum-backup 20261220-050006] → Disk recent snapshots:
f83ff898  {snap_str}  sanctum-hub.local  daily   37.082 GiB
-------------------------------------------------------------
1 snapshots
[sanctum-backup 20261220-050006] === Sanctum backup complete ===
""",
        encoding="utf-8",
    )
    with patch.object(Path, "is_dir", return_value=True):
        sunday_rec = removable_volume_tcc_receipt(
            "/Volumes/FakeDisk/sanctum-restic",
            "Fatal: unable to open config file: open /Volumes/FakeDisk/sanctum-restic/config: operation not permitted",
            log_path=sunday_log,
            now=now_local.astimezone(UTC),
        )
        assert sunday_rec is not None
        assert sunday_rec.status == "OPERATIONAL"
        assert sunday_rec.snapshot_count == 1

        # Exact 256 KiB chunk-boundary straddle: `[sanctum-backup ...]` prefix sits just before
        # `read_start` while `backup (<repo>)` lands in the current chunk.
        tail_body = (
            f"[sanctum-backup 20261220-050006] → Disk backup (/Volumes/FakeDisk/sanctum-restic)\n"
            f"snapshot f83ff898 saved\n"
            f"[sanctum-backup 20261220-050006] → Disk recent snapshots:\n"
            f"f83ff898  {snap_str}  sanctum-hub.local  daily   37.082 GiB\n"
            f"1 snapshots\n"
        )
        tail_bytes = tail_body.encode("utf-8")
        needle_offset_in_line = tail_bytes.index(b"backup (/Volumes/FakeDisk/sanctum-restic)")
        # Pad after tail_body so `(size - 262_144)` lands right inside the `[sanctum-backup ...]` prefix!
        pad_after = b"#" * (262_144 - (len(tail_bytes) - (needle_offset_in_line - 5))) + b"\n"
        straddle_log = tmp_path / "straddle-backup.log"
        straddle_log.write_bytes(b"old-line\n" + tail_bytes + pad_after)
        straddle_rec = removable_volume_tcc_receipt(
            "/Volumes/FakeDisk/sanctum-restic",
            "operation not permitted",
            log_path=straddle_log,
            now=now_local.astimezone(UTC),
        )
        assert straddle_rec is not None
        assert straddle_rec.status == "OPERATIONAL"
