"""``sanctum backup`` — thin shims around the user's restic repos.

The actual backup work is done by ``~/Backups/sanctum-backup.sh`` (or
whatever path the operator configures). This module just provides the
typed CLI surface — list snapshots, run a backup, verify integrity,
restore — so operators don't have to remember the restic incantations.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import config, keychain, recipes
from sanctum_cli.errors import LocalError, UserError
from sanctum_cli.restic import address_for, restic_env_for_repo, restic_env_for_repo_path

console = Console()
err = Console(stderr=True)

DEFAULT_BACKUP_SCRIPT = Path("~/Backups/sanctum-backup.sh").expanduser()
SNAPSHOTS_TIMEOUT_S = 30
BACKUP_TIMEOUT_S = 60 * 60  # 1h cap on a recipe-driven backup
RESTIC_INCOMPLETE = 3  # restic saved the backup, but could not read every file
ESTIMATE_TIMEOUT_S = 60
R2_FREE_TIER_GB = 10
DAILY_TAG = "daily"
ERROR_LINES_SHOWN = 10
DAMAGED = "repository contains errors"  # the words of `restic check`
DAMAGED_FIX = "Do not delete the store. Run `sanctum bug-report`, and we help you."

RepoFilter = Literal["primary", "secondary", "all"]


class NoPermissionError(LocalError):
    """macOS does not let this program read a folder of the backup."""


class IncompleteBackupError(LocalError):
    """The backup is in the store, but some files are missing from it."""

    def __init__(self, message: str, *, fix: str | None, needs_you: bool) -> None:
        super().__init__(message, fix=fix)
        self.needs_you = needs_you


@dataclass(frozen=True, slots=True)
class _Repo:
    label: str
    path: str
    repo_cfg: config.CloudBackupRepo | None = None


def _resolve_recipe_target(cfg: config.Config, recipe: config.Recipe) -> _Repo:
    """Return the cloud_backup repo the recipe targets."""
    cb = cfg.cli.cloud_backup
    if cb is None:
        msg = "no cloud_backup configured in instance.yaml"
        raise UserError(
            msg, fix="run `sanctum cloud setup` to configure a backup target"
        )
    slot = recipe.target
    repo_cfg = cb.primary if slot == "primary" else cb.secondary
    if repo_cfg is None:
        msg = f"recipe targets cloud_backup.{slot}, but it's not configured"
        raise UserError(msg, fix=f"run `sanctum cloud setup` to populate the {slot} slot")
    return _Repo(label=slot, path=repo_cfg.repo, repo_cfg=repo_cfg)


def _resolve_repos(cfg: config.Config, repo_filter: RepoFilter) -> list[_Repo]:
    cb = cfg.cli.cloud_backup
    if cb is None:
        msg = "no cloud_backup configured in instance.yaml"
        raise UserError(
            msg,
            fix="run `sanctum cloud setup` to configure a backup target",
        )
    repos: list[_Repo] = []
    if repo_filter in ("primary", "all") and cb.primary is not None:
        repos.append(_Repo(label="primary", path=cb.primary.repo, repo_cfg=cb.primary))
    if repo_filter in ("secondary", "all") and cb.secondary is not None:
        repos.append(_Repo(label="secondary", path=cb.secondary.repo, repo_cfg=cb.secondary))
    if not repos:
        msg = f"no {repo_filter} repo configured"
        raise UserError(msg, fix="check instance.yaml cli.cloud_backup")
    return repos


def _load_password(cfg: config.Config) -> str:
    cb = cfg.cli.cloud_backup
    if cb is None or cb.primary is None:
        msg = "cannot find Keychain pointer (cloud_backup.primary missing)"
        raise UserError(msg)
    return keychain.read(
        account=cb.primary.keychain.account, service=cb.primary.keychain.service
    )


def _restic_env(cfg: config.Config | None, repo: _Repo) -> dict[str, str]:
    """Env for a restic invocation against ``repo`` via shared ``restic_env_for_repo``."""
    if repo.repo_cfg is not None:
        return restic_env_for_repo(repo.repo_cfg)
    password = _load_password(cfg)  # type: ignore[arg-type]
    return restic_env_for_repo_path(repo.path, password=password)


def restic_command(repo: _Repo, *args: str) -> list[str]:
    """restic for this store. When another Mac works in the store, it waits for up to 1 hour."""
    return ["restic", *address_for(repo.path), "--retry-lock", "1h", *args]


def _on_the_screen(cmd: list[str], env: dict[str, str]) -> int:
    """restic for a user who looks at it. In an error it can name the store with its password."""
    with subprocess.Popen(
        cmd, stderr=subprocess.PIPE, text=True, errors="replace", env=env
    ) as proc:
        for line in proc.stderr or ():
            words = config.redact_password(line.rstrip())
            err.print(words, markup=False, highlight=False, soft_wrap=True)
    return proc.returncode


# ─── run ────────────────────────────────────────────────────────────


def backup_run(
    recipe: Annotated[
        str | None,
        typer.Option(
            "--recipe",
            "-r",
            help="Backup recipe (family | operator | code | <user-defined>). "
            "If omitted, runs the legacy ~/Backups/sanctum-backup.sh.",
        ),
    ] = None,
    script: Annotated[
        Path | None,
        typer.Option(
            "--script",
            help=f"Path to backup script. Default: {DEFAULT_BACKUP_SCRIPT}.",
            exists=True,
            dir_okay=False,
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be backed up without writing."),
    ] = False,
) -> None:
    """Run a backup. With --recipe, drives restic directly from a recipe;
    otherwise invokes the legacy bash script for backwards compatibility."""
    if recipe is not None:
        _backup_recipe(recipe, dry_run=dry_run)
        return

    target = script or DEFAULT_BACKUP_SCRIPT
    if not target.exists():
        msg = f"backup script not found: {target}"
        raise UserError(msg, fix="pass --script <path> or create the default script")
    proc = subprocess.Popen(
        ["/bin/bash", str(target)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    if proc.stdout is None:  # pragma: no cover - defensive
        msg = "subprocess stdout pipe missing"
        raise LocalError(msg)
    for line in proc.stdout:
        console.print(line.rstrip())
    rc = proc.wait()
    if rc != 0:
        msg = f"backup script exited with code {rc}"
        raise LocalError(msg)


def _backup_recipe(name: str, *, dry_run: bool, tags: tuple[str, ...] = ()) -> None:
    """Run an in-CLI restic backup driven by a recipe."""
    cfg = config.load()
    recipe = recipes.resolve(name, cfg.cli)
    repo = _resolve_recipe_target(cfg, recipe)
    sources = recipes.expand_sources(recipe)
    if not sources:
        msg = f"recipe {name!r} has no resolvable sources on this host"
        raise UserError(
            msg,
            fix="check the recipe's `sources:` paths exist (or add them to instance.yaml)",
        )
    excludes = recipes.effective_excludes(recipe)

    if not shutil.which("restic"):
        msg = "restic not installed"
        raise LocalError(msg, fix="brew install restic")

    env = _restic_env(cfg, repo)

    # Write excludes to a temp file (restic --exclude-file)
    import tempfile

    with tempfile.NamedTemporaryFile(
        "w", prefix="sanctum-excludes-", suffix=".txt", delete=False, encoding="utf-8"
    ) as fh:
        for pattern in excludes:
            fh.write(pattern + "\n")
        excludes_path = Path(fh.name)

    try:
        cmd = restic_command(repo, "backup")
        if dry_run:
            cmd.append("--dry-run")
        else:
            # A restic that was killed leaves its lock behind. No backup would run ever again.
            unlock = restic_command(repo, "unlock")
            subprocess.run(unlock, capture_output=True, check=False, env=env)
        cmd.extend(["--host", host_name()])
        for tag in (DAILY_TAG, recipe_tag(name), *tags):
            cmd.extend(["--tag", tag])
        cmd.extend(["--exclude-file", str(excludes_path), "--exclude-caches"])
        cmd.extend(str(s) for s in sources)

        console.print(
            f"[bold]recipe[/] [cyan]{name}[/] · "
            f"target={repo.label} ({config.redact_password(repo.path)}) · "
            f"sources={len(sources)} · excludes={len(excludes)}"
            + (" · [yellow]DRY RUN[/]" if dry_run else "")
        )
        for s in sources:
            console.print(f"  [dim]+[/] {s}")

        errors: list[str] = []
        last = ""
        with subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env
        ) as proc:
            if proc.stdout is None:  # pragma: no cover
                msg = "restic stdout pipe missing"
                raise LocalError(msg)
            try:
                for raw in proc.stdout:
                    line = config.redact_password(raw.rstrip())
                    if line.lower().startswith("error: "):
                        errors.append(line[len("error: ") :])
                        if len(errors) > ERROR_LINES_SHOWN:
                            continue
                    last = line or last
                    console.print(line, markup=False)
                rc = proc.wait(timeout=BACKUP_TIMEOUT_S)
            except BaseException:
                proc.terminate()  # restic gives its lock back
                raise
        if len(errors) > ERROR_LINES_SHOWN:
            console.print(f"[dim]… and {len(errors) - ERROR_LINES_SHOWN} more files[/]")
        if rc == RESTIC_INCOMPLETE:
            missing = _missing_files(errors, dry_run=dry_run)
            if missing is not None and not dry_run:
                raise missing
            if missing is not None:
                console.print(f"{missing.message}. {missing.fix}", style="yellow", markup=False)
        elif rc != 0:
            msg = f"restic backup failed with rc={rc}: {last_words(last)}"
            raise LocalError(msg)
        console.print(
            f"[green]✓[/] recipe {name!r} backup complete"
            + (" (dry run — nothing written)" if dry_run else "")
        )
        if not dry_run:
            from sanctum_cli import hive_pulse

            hive_pulse.maybe_heartbeat("backup")
    finally:
        excludes_path.unlink(missing_ok=True)


def _missing_files(errors: list[str], *, dry_run: bool) -> IncompleteBackupError | None:
    """Which files restic could not read, and what to do about it.

    A file that disappeared between the look into the folder and the copy is not a problem."""
    left = [e for e in errors if "no such file or directory" not in e]
    if errors and not left:
        return None
    begin = "a backup would leave out" if dry_run else "the backup is saved without"
    denied = [e for e in left if "not permitted" in e or "permission denied" in e]
    # restic gets this answer for a file that iCloud keeps, and that is not on the disk.
    away = [e for e in left if "resource deadlock avoided" in e]
    if denied:
        msg = f"{begin} {_files(denied)}, because macOS did not let it read them"
        fix = "Open System Settings > Privacy & Security > Files & Folders, and allow the folder"
    elif away and len(away) == len(left):
        msg = f"{begin} {_files(away)}, because they are in iCloud and not on this Mac"
        fix = "Finder > right click on the folder > Keep Downloaded"
    else:
        msg = f"{begin} {_files(left)}, because they could not be read"
        fix = "Look at the lines that start with `error:` above"
    return IncompleteBackupError(msg, fix=fix, needs_you=len(away) != len(left) or not left)


def _files(errors: list[str]) -> str:
    """How many files, and the first of them. restic writes: open /path/to/file: reason."""
    if not errors:
        return "some files"
    first = errors[0].rsplit(": ", 1)[0].split(" ", 1)[-1]
    return f"{len(errors)} files (for example {first})" if len(errors) > 1 else f"1 file ({first})"


def last_words(stderr: str) -> str:
    """The line in which restic says why it stopped."""
    lines = [line.strip() for line in config.redact_password(stderr).splitlines() if line.strip()]
    fatal = [line for line in lines if line.startswith("Fatal: ")]
    return (fatal or lines or ["it gave no reason"])[-1].removeprefix("Fatal: ")[:200]


def host_name() -> str:
    """The name under which the store knows this Mac. The first one is kept for good.

    A router can change the network name, and macOS does it when another Mac has the same one.
    restic would take the Mac for a new one: it would read every file again, and the rule for old
    backups would no longer see the earlier ones."""
    kept = Path.home() / ".sanctum" / "state" / "backup-host-name"
    with contextlib.suppress(OSError):
        if name := kept.read_text(encoding="utf-8").strip():
            return name
    name = _network_name()
    with contextlib.suppress(OSError):
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(name + "\n", encoding="utf-8")
    return name


def _network_name() -> str:
    try:
        out = subprocess.run(
            ["/usr/sbin/scutil", "--get", "LocalHostName"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return socket.gethostname()
    name = out.stdout.strip()
    return f"{name}.local" if out.returncode == 0 and name else socket.gethostname()


def recipe_tag(name: str) -> str:
    """Stable restic tag for the recipe — for `restic snapshots --tag`."""
    return f"recipe:{name}"


# ─── recipes (list) ──────────────────────────────────────────────────


def backup_recipes(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """List available backup recipes (built-in + user-defined)."""
    cfg = config.load()
    rows = recipes.list_all(cfg.cli)
    overridden = set(cfg.cli.recipes.keys())

    if json_output:
        print(
            json.dumps(
                {
                    name: {
                        "description": r.description,
                        "sources": r.sources,
                        "excludes_count": len(r.excludes),
                        "target": r.target,
                        "auto_exclude_icloud_photos": r.auto_exclude_icloud_photos,
                        "user_override": name in overridden,
                    }
                    for name, r in rows.items()
                },
                indent=2,
            )
        )
        return

    t = Table(title="backup recipes", show_header=True, header_style="bold")
    t.add_column("name")
    t.add_column("origin", justify="right")
    t.add_column("target", justify="right")
    t.add_column("sources", justify="right")
    t.add_column("description")
    for name, r in rows.items():
        origin = "[yellow]override[/]" if name in overridden else "[dim]built-in[/]"
        t.add_row(name, origin, r.target, str(len(r.sources)), r.description)
    console.print(t)
    default = recipes.default_name(cfg.cli)
    console.print(f"\n[dim]default recipe:[/] [bold]{default}[/]")


# ─── estimate ────────────────────────────────────────────────────────


def backup_estimate(
    recipe: Annotated[
        str,
        typer.Argument(help="Recipe name (family | operator | code | <user>)."),
    ],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Estimate the on-disk size a recipe would back up before dedup.

    Uses ``du`` per-source — fast, doesn't read pack-level data. Doesn't
    account for restic dedup, so the number is an upper bound. After the
    first snapshot exists, dedup typically gives a 30-70% reduction on
    subsequent backups.
    """
    cfg = config.load()
    rcp = recipes.resolve(recipe, cfg.cli)
    sources = recipes.expand_sources(rcp)
    excludes = recipes.effective_excludes(rcp)

    if not sources:
        msg = f"recipe {recipe!r} has no resolvable sources on this host"
        raise UserError(msg)

    if not shutil.which("du"):
        msg = "du not installed"
        raise LocalError(msg)

    per_source: list[dict[str, object]] = []
    total_kb = 0
    for src in sources:
        # `du -sk` returns size in KB. Excludes via -I requires GNU du; macOS
        # du doesn't support it. We approximate by post-filtering find output.
        try:
            out = subprocess.run(
                ["du", "-sk", str(src)],
                capture_output=True,
                text=True,
                timeout=ESTIMATE_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            per_source.append({"path": str(src), "size_kb": None, "note": "timeout"})
            continue
        if out.returncode != 0:
            per_source.append(
                {"path": str(src), "size_kb": None, "note": out.stderr.strip()[:80]}
            )
            continue
        kb = int(out.stdout.split("\t", 1)[0])
        total_kb += kb
        per_source.append({"path": str(src), "size_kb": kb})

    total_gb = total_kb / 1024 / 1024
    fits_free_tier = total_gb < R2_FREE_TIER_GB

    if json_output:
        print(
            json.dumps(
                {
                    "recipe": recipe,
                    "target": rcp.target,
                    "total_kb": total_kb,
                    "total_gb": round(total_gb, 2),
                    "fits_r2_free_tier": fits_free_tier,
                    "free_tier_gb": R2_FREE_TIER_GB,
                    "sources": per_source,
                    "excludes_count": len(excludes),
                    "note": "raw size pre-dedup; first snapshot ~= this, subsequent typically 30-70% smaller",
                },
                indent=2,
            )
        )
        return

    t = Table(title=f"estimate · recipe={recipe}", show_header=True, header_style="bold")
    t.add_column("source")
    t.add_column("size", justify="right")
    t.add_column("note")
    for s in per_source:
        size = (
            f"{s['size_kb'] / 1024 / 1024:.2f} GB"
            if isinstance(s["size_kb"], int)
            else "?"
        )
        t.add_row(str(s["path"]), size, str(s.get("note", "")))
    console.print(t)
    console.print()
    color = "green" if fits_free_tier else "yellow"
    console.print(
        f"[bold]total raw[/]   {total_gb:.2f} GB pre-dedup\n"
        f"[bold]R2 free[/]    {R2_FREE_TIER_GB} GB · "
        f"[{color}]{'fits' if fits_free_tier else 'EXCEEDS'}[/] free tier"
    )
    console.print(
        "[dim]first snapshot ~= raw size; subsequent backups typically 30-70% smaller after dedup.[/]"
    )


# ─── snapshots ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Snap:
    repo_label: str
    snap_id: str
    time: str
    host: str
    paths: list[str]
    tags: list[str]

    @property
    def when(self) -> str:
        """The time on the clock of this Mac."""
        try:
            return f"{datetime.fromisoformat(self.time).astimezone():%Y-%m-%d %H:%M}"
        except ValueError:
            return self.time


def _restic_snapshots(repo: _Repo, env: dict[str, str]) -> list[_Snap]:
    if not shutil.which("restic"):
        msg = "restic not installed"
        raise LocalError(msg, fix="brew install restic")
    try:
        out = subprocess.run(
            ["restic", *address_for(repo.path), "snapshots", "--json", "--no-lock"],
            capture_output=True,
            text=True,
            timeout=SNAPSHOTS_TIMEOUT_S,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{repo.label} did not answer within {SNAPSHOTS_TIMEOUT_S} seconds"
        raise LocalError(msg, fix="check your internet connection, then try again") from exc
    if out.returncode != 0:
        msg = f"restic snapshots failed for {repo.label}: {last_words(out.stderr)}"
        raise LocalError(msg)
    data = json.loads(out.stdout or "[]")
    return [
        _Snap(
            repo_label=repo.label,
            snap_id=s.get("short_id", s.get("id", "?"))[:8],
            time=s.get("time", "?"),
            host=s.get("hostname", "?"),
            paths=s.get("paths", []) or [],
            tags=s.get("tags", []) or [],
        )
        for s in data
    ]


def backup_snapshots(
    repo: Annotated[
        str,
        typer.Option(
            "--repo",
            help="Which repo: primary | secondary | all.",
        ),
    ] = "all",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """List snapshots from configured restic repos."""
    cfg = config.load()
    repos = _resolve_repos(cfg, _validate_repo(repo))

    snaps: list[_Snap] = []
    for r in repos:
        # Per-repo env: primary and secondary can be different backends
        # (b2 + r2), each needing its own cloud creds.
        snaps.extend(_restic_snapshots(r, _restic_env(cfg, r)))

    if json_output:
        print(
            json.dumps(
                [
                    {
                        "repo": s.repo_label,
                        "id": s.snap_id,
                        "time": s.time,
                        "host": s.host,
                        "paths": s.paths,
                        "tags": s.tags,
                    }
                    for s in snaps
                ],
                indent=2,
            )
        )
        return

    if not snaps:
        console.print("[dim]no snapshots[/]")
        return
    t = Table(title="restic snapshots", show_header=True, header_style="bold")
    t.add_column("repo")
    t.add_column("id")
    t.add_column("time")
    t.add_column("Mac")
    t.add_column("tags")
    for s in snaps:
        t.add_row(s.repo_label, s.snap_id, s.when, s.host, ", ".join(s.tags))
    console.print(t)


# ─── verify ─────────────────────────────────────────────────────────


def backup_verify(
    repo: Annotated[
        str,
        typer.Option("--repo", help="Which repo: primary | secondary | all."),
    ] = "all",
) -> None:
    """Run ``restic check`` against the configured repos."""
    cfg = config.load()
    repos = _resolve_repos(cfg, _validate_repo(repo))

    failed: list[str] = []
    for r in repos:
        console.print(f"[bold]{r.label}[/] {config.redact_password(r.path)}")
        env = _restic_env(cfg, r)  # per-repo cloud creds
        # No time limit: it shows its progress, and restic itself stops when the store is gone.
        rc = _on_the_screen(["restic", *address_for(r.path), "check", "--no-lock"], env)
        if rc != 0:
            failed.append(r.label)
            err.print(f"[red]✗[/] {r.label} verification failed (rc={rc})")
        else:
            console.print(f"[green]✓[/] {r.label} verified")
    if failed:
        msg = f"verification failed for: {', '.join(failed)}"
        raise LocalError(msg, fix=f"If restic says `{DAMAGED}`: {DAMAGED_FIX}")


# ─── restore ────────────────────────────────────────────────────────


def _newest(repo: _Repo, env: dict[str, str]) -> _Snap:
    """The newest backup. The setup leaves a test file in the store, which is not one."""
    found = [s for s in _restic_snapshots(repo, env) if "canary" not in s.tags]
    if not found:
        msg = "the store has no backup yet"
        raise LocalError(msg, fix="sanctum backup run --recipe family")
    return max(found, key=lambda s: datetime.fromisoformat(s.time))


def backup_restore(
    snapshot: Annotated[
        str, typer.Argument(help="Id of the backup (short or full), or latest for the newest one.")
    ],
    target: Annotated[Path, typer.Argument(help="Directory to restore into.")],
    repo: Annotated[
        str,
        typer.Option("--repo", help="Which repo: primary | secondary."),
    ] = "primary",
    include: Annotated[
        list[str] | None,
        typer.Option("--include", help="Only this file or folder. Give its full path."),
    ] = None,
) -> None:
    """Restore a snapshot, or some files of it, to a target directory."""
    cfg = config.load()
    if repo not in ("primary", "secondary"):
        msg = f"--repo must be primary or secondary, got {repo!r}"
        raise UserError(msg)
    repos = _resolve_repos(cfg, repo)  # type: ignore[arg-type]
    repo_path = repos[0].path
    env = _restic_env(cfg, repos[0])
    if snapshot == "latest":
        newest = _newest(repos[0], env)
        snapshot = newest.snap_id
        console.print(f"The newest backup is {snapshot}, of {newest.when}, from {newest.host}.")

    target.mkdir(parents=True, exist_ok=True)
    wanted = [str(Path(path).expanduser().absolute()) for path in include or ()]
    # Without a lock: nothing that another run left behind may stop a restore.
    cmd = ["restic", *address_for(repo_path), "restore", snapshot]
    cmd += ["--target", str(target), "--no-lock"]
    for path in wanted:
        cmd.extend(["--include", re.sub(r"([\\*?\[])", r"\\\1", path)])  # a name, not a pattern
    # No time limit. A family restore over a slow line takes more than half an hour, and a restore
    # that is cut leaves a part of the files.
    if (rc := _on_the_screen(cmd, env)) != 0:
        msg = f"restic restore failed (rc={rc})"
        raise LocalError(msg)
    missing = [path for path in wanted if not os.path.lexists(f"{target}{path}")]
    if missing:
        msg = f"the backup {snapshot} does not have {', '.join(missing)}"
        raise LocalError(msg, fix="See the other backups with `sanctum backup snapshots`")
    for path in wanted or [""]:
        console.print(f"[green]✓[/] restored {snapshot} → {target}{path}")


def _validate_repo(name: str) -> RepoFilter:
    if name not in ("primary", "secondary", "all"):
        msg = f"--repo must be primary, secondary, or all (got {name!r})"
        raise UserError(msg)
    return name  # type: ignore[return-value]
