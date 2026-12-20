"""Shared restic subprocess environment builder (`CRIT-02`).

Injects ``RESTIC_PASSWORD`` from the repo's Keychain ref plus cloud backend
credentials (``B2_ACCOUNT_ID``/``B2_ACCOUNT_KEY`` for ``b2:``;
``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY``/``AWS_DEFAULT_REGION="auto"``
for ``r2:`` and ``s3:``) consistently across ``backup``, ``onboard``,
``status``, and ``doctor``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sanctum_cli import keychain
from sanctum_cli.backends import b2 as _b2
from sanctum_cli.backends import r2 as _r2
from sanctum_cli.keychain import KeychainEntryMissingError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sanctum_cli import config


def _read_cached(
    account: str,
    service: str,
    cache: dict[tuple[str, str], str] | None = None,
) -> str:
    key = (account, service)
    if cache is not None and key in cache:
        return cache[key]
    value = keychain.read(account=account, service=service)
    if cache is not None:
        cache[key] = value
    return value


def restic_env_for_repo_path(
    repo: str,
    *,
    password: str,
    base_env: Mapping[str, str] | None = None,
    cache: dict[tuple[str, str], str] | None = None,
) -> dict[str, str]:
    """Build restic env from an explicit ``repo`` string and ``password``."""
    env = dict(os.environ if base_env is None else base_env)
    env["RESTIC_PASSWORD"] = password
    if repo.startswith("b2:"):
        env["B2_ACCOUNT_ID"] = _read_cached(
            _b2.KEYCHAIN_ACCOUNT, _b2.KEYCHAIN_SERVICE_KEY_ID, cache
        )
        env["B2_ACCOUNT_KEY"] = _read_cached(
            _b2.KEYCHAIN_ACCOUNT, _b2.KEYCHAIN_SERVICE_APP_KEY, cache
        )
    elif repo.startswith(("s3:", "r2:")):
        try:
            r2_access_key = _read_cached(
                _b2.KEYCHAIN_ACCOUNT, _r2.KEYCHAIN_SERVICE_R2_ACCESS_KEY, cache
            )
            r2_secret_key = _read_cached(
                _b2.KEYCHAIN_ACCOUNT, _r2.KEYCHAIN_SERVICE_R2_SECRET, cache
            )
        except KeychainEntryMissingError:
            # Generic non-R2 s3: repos can rely on caller-supplied AWS_* env vars.
            if (
                repo.startswith("s3:")
                and "r2.cloudflarestorage.com" not in repo.lower()
                and env.get("AWS_ACCESS_KEY_ID")
                and env.get("AWS_SECRET_ACCESS_KEY")
            ):
                pass
            else:
                raise
        else:
            env["AWS_ACCESS_KEY_ID"] = r2_access_key
            env["AWS_SECRET_ACCESS_KEY"] = r2_secret_key
            env["AWS_DEFAULT_REGION"] = "auto"
    return env


def restic_env_for_repo(
    repo_cfg: config.CloudBackupRepo,
    *,
    base_env: Mapping[str, str] | None = None,
    cache: dict[tuple[str, str], str] | None = None,
) -> dict[str, str]:
    """Build restic subprocess env for a configured :class:`CloudBackupRepo`."""
    password = _read_cached(repo_cfg.keychain.account, repo_cfg.keychain.service, cache)
    return restic_env_for_repo_path(
        repo_cfg.repo,
        password=password,
        base_env=base_env,
        cache=cache,
    )


BackupReceiptStatus = Literal["OPERATIONAL", "DEGRADED", "FAILED"]

_BACKUP_START_RE = re.compile(r"\[sanctum-backup [0-9-]+\] → (\S+) backup \(([^)]+)\)\s*$")
_RECENT_SNAPS_RE = re.compile(r"\[sanctum-backup [0-9-]+\] → (\S+) recent snapshots:\s*$")
_LOG_LINE_RE = re.compile(r"^\[sanctum-backup [0-9-]+\] (.*)$")
_SNAP_ROW_RE = re.compile(r"^[0-9a-f]{8}\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+")
_SNAP_COUNT_RE = re.compile(r"^(\d+)\s+snapshots\s*$")
_LOG_SCAN_CHUNK_BYTES = 262_144
_MAX_LOG_SCAN_BYTES = 64 * 1024 * 1024


def _read_tail_from_last_repo_run(target_log: Path, repo: str) -> str | None:
    """Stream backwards from EOF in 256 KiB blocks until locating the latest
    ``[sanctum-backup ...] → <label> backup (<repo>)`` start line (up to 64 MiB),
    then return the decoded log slice from that run's start line to EOF.

    Prevents multi-megabyte Sunday GFS ``restic forget --prune`` path tables from
    truncating the ``backup (<repo>)`` start marker while keeping normal-day reads
    to a single 256 KiB block.
    """
    needle = f"backup ({repo})".encode("utf-8")
    try:
        with target_log.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                return ""
            min_offset = max(0, size - _MAX_LOG_SCAN_BYTES)
            cursor = size
            carry = b""
            start_offset: int | None = None
            while cursor > min_offset:
                read_start = max(min_offset, cursor - _LOG_SCAN_CHUNK_BYTES)
                fh.seek(read_start, os.SEEK_SET)
                chunk = fh.read(cursor - read_start)
                window = chunk + carry
                pos = window.rfind(needle)
                if pos != -1:
                    line_start = window.rfind(b"\n", 0, pos)
                    if line_start == -1 and read_start > 0:
                        back_start = max(0, read_start - 512)
                        fh.seek(back_start, os.SEEK_SET)
                        prefix = fh.read(read_start - back_start)
                        nl = prefix.rfind(b"\n")
                        start_offset = back_start if nl == -1 else back_start + nl + 1
                    else:
                        rel = 0 if line_start == -1 else line_start + 1
                        start_offset = read_start + rel
                    break
                carry = chunk[: min(len(chunk), len(needle) + 128)]
                cursor = read_start
            if start_offset is None:
                start_offset = max(0, size - _LOG_SCAN_CHUNK_BYTES)
            fh.seek(start_offset, os.SEEK_SET)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class RemovableVolumeBackupReceipt:
    """Verified backup receipt parsed from FDA-signed ``SanctumBackup`` logs when
    the interactive terminal intentionally lacks Removable-Volumes TCC grants."""

    last_snapshot_iso: str
    age_seconds: int
    snapshot_count: int | None
    status: BackupReceiptStatus
    detail: str


def removable_volume_tcc_receipt(
    repo: str,
    stderr: str,
    *,
    log_path: Path | None = None,
    now: datetime | None = None,
) -> RemovableVolumeBackupReceipt | None:
    """Verify a ``/Volumes/<Vol>/...`` restic repo via ``SanctumBackup`` log receipt
    strictly when direct CLI access fails with macOS TCC ``operation not permitted``.

    Fails closed (returns ``None``) if:
    - ``repo`` is not under ``/Volumes/<Mount>/...`` or the volume mountpoint is absent
    - ``stderr`` is not an ``operation not permitted`` TCC denial
    - the log is missing, unreadable, has no snapshot receipt for ``repo``, or the
      most recent run for ``repo`` logged ``FAILED`` / ``TIMED OUT``.
    """
    if not repo.startswith("/Volumes/") or "operation not permitted" not in stderr.lower():
        return None
    parts = Path(repo).parts
    if len(parts) < 3:
        return None
    mountpoint = Path(parts[0]) / parts[1] / parts[2]
    if not mountpoint.is_dir():
        return None

    target_log = (
        log_path
        if log_path is not None
        else Path.home() / ".openclaw" / "logs" / "sanctum-backup.log"
    )
    text = _read_tail_from_last_repo_run(target_log, repo)
    if text is None:
        return None

    local_tz = datetime.now().astimezone().tzinfo or UTC
    target_label: str | None = None
    in_target_snapshots = False
    latest_dt: datetime | None = None
    latest_count: int | None = None
    last_run_failed = False

    for raw in text.splitlines():
        m_start = _BACKUP_START_RE.search(raw)
        if m_start:
            label, logged_repo = m_start.group(1), m_start.group(2)
            in_target_snapshots = False
            if logged_repo == repo:
                target_label = label
                last_run_failed = False
                # Fail closed on SIGKILL / mid-run truncation: a new run for `repo`
                # invalidates earlier runs until its own `recent snapshots:` block commits.
                latest_dt = None
                latest_count = None
            continue

        m_recent = _RECENT_SNAPS_RE.search(raw)
        if m_recent:
            in_target_snapshots = target_label is not None and m_recent.group(1) == target_label
            continue

        m_log = _LOG_LINE_RE.match(raw)
        if m_log:
            in_target_snapshots = False
            msg = m_log.group(1)
            if target_label and (
                f"{target_label} backup FAILED" in msg
                or f"{target_label} backup TIMED OUT" in msg
            ):
                last_run_failed = True
                latest_dt = None
                latest_count = None
            continue

        if in_target_snapshots and not last_run_failed:
            m_row = _SNAP_ROW_RE.match(raw.strip())
            if m_row:
                try:
                    dt_local = datetime.strptime(m_row.group(1), "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=local_tz
                    )
                    dt_utc = dt_local.astimezone(UTC)
                    if latest_dt is None or dt_utc >= latest_dt:
                        latest_dt = dt_utc
                except ValueError:
                    pass
                continue
            m_cnt = _SNAP_COUNT_RE.match(raw.strip())
            if m_cnt:
                latest_count = int(m_cnt.group(1))

    if last_run_failed or latest_dt is None:
        return None

    ref_now = now if now is not None else datetime.now(tz=UTC)
    age_s = max(0, int((ref_now - latest_dt).total_seconds()))
    if age_s < 36 * 3600:
        status: BackupReceiptStatus = "OPERATIONAL"
        detail = "verified via SanctumBackup log (Zero-TCC terminal)"
    elif age_s < 72 * 3600:
        status = "DEGRADED"
        detail = "stale snapshot in SanctumBackup log (Zero-TCC terminal)"
    else:
        status = "FAILED"
        detail = "expired snapshot in SanctumBackup log (>=72h)"

    return RemovableVolumeBackupReceipt(
        last_snapshot_iso=latest_dt.isoformat(),
        age_seconds=age_s,
        snapshot_count=latest_count,
        status=status,
        detail=detail,
    )
