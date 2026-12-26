"""``sanctum status`` — health snapshot.

Reads ``instance.yaml``, queries restic for the most recent snapshot
across both repos, runs ``df`` for disk pressure, and aggregates a 7-day
telemetry summary from the JSONL log. All probes are bounded with
explicit timeouts; any single probe failure degrades that field to
``UNKNOWN`` rather than failing the whole command.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from sanctum_cli import config, keychain
from sanctum_cli.errors import LocalError
from sanctum_cli.keychain import KeychainLockedError
from sanctum_cli.restic import address_for, removable_volume_tcc_receipt, restic_env_for_repo

console = Console()

DF_PATH = "/System/Volumes/Data"
DF_TIMEOUT_S = 2
# rclone-backed cloud repos (e.g. Google Drive) spend ~4-6s refreshing listing
# metadata on cold calls, which exceeded the old 5s cap while doctor (10s)
# passed. 25s covers cold cloud round-trips without hanging an interactive CLI.
RESTIC_TIMEOUT_S = 25


@dataclass(frozen=True, slots=True)
class DiskInfo:
    used_pct: int | None
    used_gb: int | None
    free_gb: int | None
    total_gb: int | None
    status: str  # OPERATIONAL | DEGRADED | FAILED | UNKNOWN


@dataclass(frozen=True, slots=True)
class BackupInfo:
    repo: str
    last_snapshot_iso: str | None
    age_human: str | None
    snapshot_count: int | None
    status: str  # OPERATIONAL | DEGRADED | FAILED | UNKNOWN
    detail: str | None


@dataclass(frozen=True, slots=True)
class TelemetrySummary:
    window_days: int
    request_count: int
    error_count: int


# ─── Probes ─────────────────────────────────────────────────────────


def probe_disk() -> DiskInfo:
    if not shutil.which("df"):
        return DiskInfo(None, None, None, None, "UNKNOWN")
    try:
        out = subprocess.run(
            ["df", "-k", DF_PATH],
            capture_output=True,
            text=True,
            timeout=DF_TIMEOUT_S,
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return DiskInfo(None, None, None, None, "UNKNOWN")

    lines = out.stdout.strip().split("\n")
    if len(lines) < 2:
        return DiskInfo(None, None, None, None, "UNKNOWN")
    cols = lines[1].split()
    if len(cols) < 5:
        return DiskInfo(None, None, None, None, "UNKNOWN")

    try:
        total_kb = int(cols[1])
        used_kb = int(cols[2])
        free_kb = int(cols[3])
        used_pct = int(cols[4].rstrip("%"))
    except ValueError:
        return DiskInfo(None, None, None, None, "UNKNOWN")

    status = "OPERATIONAL"
    if used_pct >= 90:
        status = "FAILED"
    elif used_pct >= 85:
        status = "DEGRADED"
    return DiskInfo(
        used_pct=used_pct,
        used_gb=round(used_kb / 1024 / 1024),
        free_gb=round(free_kb / 1024 / 1024),
        total_gb=round(total_kb / 1024 / 1024),
        status=status,
    )


def probe_backup(repo: str, password_env: dict[str, str]) -> BackupInfo:
    if not shutil.which("restic"):
        return BackupInfo(repo, None, None, None, "UNKNOWN", "restic not installed")
    try:
        out = subprocess.run(
            [
                "restic",
                *address_for(repo),
                "snapshots",
                "--json",
                "--latest",
                "1",
                "--compact",
                "--no-lock",
            ],
            capture_output=True,
            text=True,
            timeout=RESTIC_TIMEOUT_S,
            check=False,
            env=password_env,
            stdin=subprocess.DEVNULL,  # else restic waits for a password that nobody sees it ask for
        )
    except subprocess.TimeoutExpired:
        return BackupInfo(repo, None, None, None, "UNKNOWN", "restic timed out")

    if out.returncode != 0:
        receipt = removable_volume_tcc_receipt(repo, out.stderr)
        if receipt is not None:
            return BackupInfo(
                repo=repo,
                last_snapshot_iso=receipt.last_snapshot_iso,
                age_human=_human_age(receipt.last_snapshot_iso),
                snapshot_count=receipt.snapshot_count,
                status=receipt.status,
                detail=receipt.detail,
            )
        last = (out.stderr.strip().splitlines() or ["restic failed"])[-1]
        return BackupInfo(repo, None, None, None, "FAILED", config.redact_password(last)[:120])

    try:
        snaps = json.loads(out.stdout)
    except json.JSONDecodeError:
        return BackupInfo(repo, None, None, None, "UNKNOWN", "unparseable restic output")
    snaps = [s for s in snaps if "canary" not in s.get("tags", [])]  # the test file of the setup
    if not snaps:
        return BackupInfo(repo, None, None, 0, "DEGRADED", "no snapshots yet")

    latest = max(snaps, key=lambda s: s["time"])
    iso = latest["time"]
    age = _human_age(iso)
    status = _backup_status_from_age(iso)
    return BackupInfo(
        repo=repo,
        last_snapshot_iso=iso,
        age_human=age,
        snapshot_count=len(snaps),
        status=status,
        detail=None,
    )


def probe_telemetry(path: Path, window_days: int) -> TelemetrySummary:
    requests = 0
    errors = 0
    if not path.exists():
        return TelemetrySummary(window_days, 0, 0)
    cutoff = datetime.now(tz=UTC).timestamp() - window_days * 86_400
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts = event.get("ts", "")
            try:
                ts_epoch = datetime.fromisoformat(ts).timestamp()
            except (ValueError, TypeError):
                continue
            if ts_epoch < cutoff:
                continue
            requests += 1
            if event.get("status") == "error":
                errors += 1
    return TelemetrySummary(window_days, requests, errors)


# ─── Helpers ────────────────────────────────────────────────────────


def _human_age(iso: str) -> str:
    try:
        ts = datetime.fromisoformat(iso)
    except ValueError:
        return "?"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    delta = datetime.now(tz=UTC) - ts
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86_400}d"


def _backup_status_from_age(iso: str) -> str:
    try:
        ts = datetime.fromisoformat(iso)
    except ValueError:
        return "UNKNOWN"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    seconds = (datetime.now(tz=UTC) - ts).total_seconds()
    if seconds < 36 * 3600:
        return "OPERATIONAL"
    if seconds < 72 * 3600:
        return "DEGRADED"
    return "FAILED"


def _repo_password_env(
    repo_cfg: config.CloudBackupRepo,
    base_env: dict[str, str],
    cache: dict[tuple[str, str], str],
) -> dict[str, str]:
    """Build env with RESTIC_PASSWORD + cloud creds for a single repo, caching Keychain reads."""
    try:
        return restic_env_for_repo(repo_cfg, base_env=base_env, cache=cache)
    except LocalError:
        return dict(base_env)


def _probe(repo: str, env: dict[str, str], locked: str) -> BackupInfo:
    """``locked``: why nobody could read the password. Then a failure is no fault of the store."""
    # The user can give the password in the environment, and a log knows the backups on a disk.
    if not locked or repo.startswith("/Volumes/") or any("RESTIC_PASSWORD" in name for name in env):
        row = probe_backup(repo, env)
        if not locked or row.last_snapshot_iso or row.snapshot_count == 0:
            return row
    return BackupInfo(repo, None, None, None, "UNKNOWN", locked)


# ─── Aggregator ─────────────────────────────────────────────────────


def collect_backups(cfg: config.Config) -> list[BackupInfo]:
    """The newest snapshot of each configured repo. Empty when no backup is set up."""
    import os as _os

    backups: list[BackupInfo] = []
    cb = cfg.cli.cloud_backup
    if cb is not None:
        locked = ""
        try:
            keychain.must_be_open()
        except KeychainLockedError as exc:
            locked = exc.words
        base_env = dict(_os.environ)
        cache: dict[tuple[str, str], str] = {}
        targets: list[tuple[str, dict[str, str]]] = []
        if cb.primary is not None:
            targets.append((cb.primary.repo, _repo_password_env(cb.primary, base_env, cache)))
        if cb.secondary is not None:
            targets.append((cb.secondary.repo, _repo_password_env(cb.secondary, base_env, cache)))
        if len(targets) == 1:
            backups.append(_probe(*targets[0], locked))
        elif len(targets) > 1:
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                futures = [pool.submit(_probe, repo, env, locked) for repo, env in targets]
                backups.extend(f.result() for f in futures)
    return [replace(b, repo=config.redact_password(b.repo)) for b in backups]


def collect(cfg: config.Config) -> dict[str, Any]:
    disk = probe_disk()
    backups = collect_backups(cfg)
    telemetry = probe_telemetry(
        Path(cfg.cli.telemetry.path).expanduser(),
        cfg.cli.telemetry.aggregate_window_days,
    )
    from sanctum_cli.commands import backup_schedule, chat, config_cmd

    return {
        "daily_backup": backup_schedule.as_dict(),
        "instance": cfg.instance.name,
        "host": socket.gethostname(),
        "default_provider": chat.who_answers(cfg.cli),
        "two_providers": chat.two_providers(cfg.cli),
        "notes": config_cmd.notes(cfg.cli),
        "disk": disk,
        "backups": backups,
        "telemetry": telemetry,
    }


# ─── Renderers ──────────────────────────────────────────────────────


def render_oneline(snap: dict[str, Any]) -> str:
    disk = snap["disk"]
    backups = snap["backups"]
    bk_summary = "no-backup-config"
    if backups:
        ages = [b.age_human or "?" for b in backups]
        bk_summary = "backup " + " / ".join(ages)
    disk_pct = f"{disk.used_pct}%" if disk.used_pct is not None else "?%"
    return (
        f"sanctum @ {snap['instance']} · {bk_summary} · "
        f"router→{snap['default_provider'] or 'none'} · disk {disk_pct} ({disk.status.lower()}) · "
        f"telemetry {snap['telemetry'].request_count}r/{snap['telemetry'].error_count}e/"
        f"{snap['telemetry'].window_days}d"
    )


def render_table(snap: dict[str, Any]) -> None:
    disk = snap["disk"]
    tel = snap["telemetry"]

    header = Table.grid(padding=(0, 2))
    header.add_column(style="bold cyan")
    header.add_column()
    header.add_row("instance", snap["instance"])
    header.add_row("host", snap["host"])
    header.add_row("default provider", snap["default_provider"] or "none yet: sanctum haus install")
    console.print(header)
    if snap["two_providers"]:
        console.print(snap["two_providers"], style="yellow", markup=False, highlight=False)
    console.print()

    disk_table = Table(title="disk", show_header=True, header_style="bold")
    disk_table.add_column("path")
    disk_table.add_column("used")
    disk_table.add_column("free")
    disk_table.add_column("total")
    disk_table.add_column("status", justify="right")
    disk_table.add_row(
        DF_PATH,
        f"{disk.used_gb} GB ({disk.used_pct}%)" if disk.used_gb is not None else "?",
        f"{disk.free_gb} GB" if disk.free_gb is not None else "?",
        f"{disk.total_gb} GB" if disk.total_gb is not None else "?",
        _color(disk.status),
    )
    console.print(disk_table)
    console.print()

    if snap["backups"]:
        bk = Table(title="backups", show_header=True, header_style="bold")
        bk.add_column("repo")
        bk.add_column("snapshots", justify="right")
        bk.add_column("age", justify="right")
        bk.add_column("status", justify="right")
        bk.add_column("detail")
        for b in snap["backups"]:
            bk.add_row(
                _abbrev(b.repo, 50),
                str(b.snapshot_count) if b.snapshot_count is not None else "?",
                b.age_human or "?",
                _color(b.status),
                b.detail or "",
            )
        console.print(bk)
        daily = snap["daily_backup"]
        if daily["on"]:
            mark = "[green]✓[/]" if daily["ok"] else "[red]✗[/]"
            console.print(f"{mark} daily backup at {daily['at']}: ", end="")
            console.print(daily["detail"], markup=False, highlight=False)
        else:
            console.print("[dim]daily backup is off · switch it on: sanctum backup schedule --on[/]")
        console.print()

    console.print(
        f"telemetry: {tel.request_count} requests · {tel.error_count} errors · last {tel.window_days}d"
    )


def render_json(snap: dict[str, Any]) -> str:
    out = {
        "instance": snap["instance"],
        "host": snap["host"],
        "default_provider": snap["default_provider"],
        "disk": _dataclass_dict(snap["disk"]),
        "backups": [_dataclass_dict(b) for b in snap["backups"]],
        "daily_backup": snap["daily_backup"],
        "telemetry": _dataclass_dict(snap["telemetry"]),
        "notes": snap["notes"],
    }
    return json.dumps(out, indent=2)


def _dataclass_dict(obj: object) -> dict[str, Any]:
    """Convert frozen dataclass to plain dict (no copies of None)."""
    fields = getattr(obj, "__dataclass_fields__", None)
    if fields is None:
        return {}
    return {k: getattr(obj, k) for k in fields}


def _color(status: str) -> str:
    return {
        "OPERATIONAL": "[green]OPERATIONAL[/]",
        "DEGRADED": "[yellow]DEGRADED[/]",
        "FAILED": "[red]FAILED[/]",
        "UNKNOWN": "[dim]UNKNOWN[/]",
    }.get(status, status)


def _abbrev(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ─── Entry ──────────────────────────────────────────────────────────


def _render_first_run(*, json_output: bool, oneline: bool) -> None:
    """Friendly first-run nudge when no instance.yaml exists yet.

    A brand-new machine has no config; ``config.load()`` would hard-raise
    ConfigError (exit 5) here. Bare ``sanctum`` and ``sanctum status`` are the
    first thing a curious user types, so degrade to a "run init / onboard"
    pointer instead of a traceback-ish error (the same stance ``self-test``
    takes for a fresh box). Exit 0 — nothing is wrong, the haus just isn't set
    up yet.
    """
    target = config.instance_path()
    if json_output:
        print(
            json.dumps(
                {
                    "configured": False,
                    "instance_file": str(target),
                    "hint": "run `sanctum init` or `sanctum onboard --recipe family`",
                },
                indent=2,
            )
        )
        return
    if oneline:
        print("sanctum: not set up yet — run `sanctum init` or `sanctum onboard --recipe family`")
        return
    console.print("[bold]Sanctum is not set up on this machine yet.[/]\n")
    console.print(f"[dim]no config at {target}[/]\n")
    console.print("Get started:")
    console.print("  [cyan]sanctum init[/]                     create a minimal config")
    console.print("  [cyan]sanctum onboard --recipe family[/]  one-shot: config + first backup")


def _newer_parts(pulse: dict[str, Any]) -> list[str]:
    """The parts that ``sanctum update`` would replace, from the last look at the update feed."""
    from sanctum_cli import release_feed
    from sanctum_cli.commands import dragon, haus_cmd

    parts = []
    suite = haus_cmd.load_rust_state()
    installed, offered = str(suite.get("release_tag") or ""), str(pulse.get("cached_rust_tag") or "")
    left_out = haus_cmd.refused_suite(suite).get("release_tag")  # after `sanctum haus rollback`
    ours = installed and not haus_cmd.is_operator_haus()
    if ours and offered != left_out and release_feed.is_newer(offered, installed):
        parts.append(f"Rust suite {offered}")
    installed = str(dragon.load_manifest().get("release_tag") or "")
    offered = str(pulse.get("cached_dragon_tag") or "")
    if installed and release_feed.is_newer(offered, installed):
        parts.append(f"Dragon {offered}")
    return parts


def status_command(*, json_output: bool, oneline: bool) -> None:
    import sys

    from sanctum_cli import hive_pulse

    if not config.instance_path().exists():
        _render_first_run(json_output=json_output, oneline=oneline)
        return
    cfg = config.load()
    snap = collect(cfg)
    if json_output:
        print(render_json(snap))
    elif oneline:
        print(render_oneline(snap))
    else:
        render_table(snap)
        if sys.stdin.isatty() and sys.stdout.isatty():
            newer = hive_pulse.maybe_check_update()
            notes = [f"CLI v{newer}"] if newer else []
            notes += _newer_parts(hive_pulse.load_state())
            if notes:
                console.print(
                    f"[dim]update available: {' · '.join(notes)} "
                    "(run `sanctum update` · opt out: SANCTUM_NO_UPDATE_CHECK=1)[/]"
                )
    hive_pulse.maybe_heartbeat("status")
