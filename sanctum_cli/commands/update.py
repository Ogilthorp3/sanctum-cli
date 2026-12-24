"""``sanctum update`` — pull the latest sanctum-cli via the Homebrew tap.

Wraps ``brew upgrade sanctum-haus/sanctum/sanctum-cli`` with a self-test
gate: refuses to call it "done" unless ``sanctum self-test`` passes
after the upgrade. The two-line equivalent for the operator, but the
self-test gate is the value-add (an upgrade that silently broke
something is the kind of thing the operator finds out at 3am).

The work has 2 halves, in 2 processes. This program runs Homebrew. Then it starts the
program that Homebrew just installed, with the hidden option ``--after-brew``, and that one
updates the Rust suite, the Dragon and Yoda and runs the self-test. The first program cannot
do the second half: ``brew upgrade`` deletes the folder it runs from, and its checks are the
old ones.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel

console = Console()


def _program_on_disk() -> list[str]:
    """The command that starts the ``sanctum`` that is installed now.

    Prefers ``shutil.which("sanctum")`` and Homebrew prefix bins before
    ``sys.executable`` so ``brew upgrade`` executes the newly symlinked
    version rather than an in-process pre-upgrade module or old Cellar venv.
    """
    which_bin = shutil.which("sanctum")
    if which_bin:
        return [which_bin]
    for candidate in (Path("/opt/homebrew/bin/sanctum"), Path("/usr/local/bin/sanctum")):
        if candidate.is_file():
            return [str(candidate)]
    sibling = Path(sys.executable).with_name("sanctum")
    if sibling.is_file():
        return [str(sibling)]
    return [sys.executable, "-m", "sanctum_cli"]


def _resolve_self_test_cmd() -> list[str]:
    """Resolve the post-upgrade ``sanctum self-test`` command on disk."""
    return [*_program_on_disk(), "self-test"]


def _start(cmd: list[str], **settings: str) -> int:
    """Run ``cmd`` in this terminal and return its exit code."""
    try:
        return subprocess.run(cmd, check=False, env={**os.environ, **settings}).returncode
    except OSError as exc:
        console.print(f"  [red]could not start {cmd[0]}:[/] {exc}")
        raise typer.Exit(code=1) from exc


def _brew(*words: str) -> None:
    """Run Homebrew, which speaks for itself: it can work for minutes, and only it knows an error."""
    # Homebrew asks before it also upgrades a library. The user said yes with `sanctum update`.
    if _start(["brew", *words], HOMEBREW_NO_ASK="1") != 0:
        console.print(
            f"\n[red]`brew {' '.join(words)}` failed.[/] Homebrew says above why. The version from "
            "before is still there. Then run [cyan]sanctum update[/] again."
        )
        raise typer.Exit(code=1)


def update_command(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would happen, don't do it.")
    ] = False,
    skip_self_test: Annotated[
        bool, typer.Option("--skip-self-test", help="Don't run self-test after upgrade."),
    ] = False,
    cli_only: Annotated[
        bool, typer.Option("--cli-only", help="Only update sanctum-cli (skip Dragon and Yoda/Signal).")
    ] = False,
    after_brew: Annotated[
        bool, typer.Option("--after-brew", hidden=True, help="The second half, without Homebrew.")
    ] = False,
) -> None:
    """Pull the latest sanctum-cli (+ installed Rust suite, Dragon & Yoda/Signal) + self-test gate."""
    if after_brew:
        _update_parts(dry_run=dry_run, skip_self_test=skip_self_test, cli_only=cli_only)
        return

    console.print()
    console.print(Panel.fit("[bold]sanctum update[/]", border_style="cyan"))
    console.print()

    if not dry_run and not shutil.which("brew"):
        console.print("[red]Homebrew (brew) not found on PATH.[/]")
        raise typer.Exit(code=1)

    console.print("[bold]Step 1.[/] brew update")
    if dry_run:
        console.print("  [dim](dry-run, skipping)[/]")
    else:
        _brew("update")

    console.print("[bold]Step 2.[/] brew upgrade sanctum-haus/sanctum/sanctum-cli")
    if dry_run:
        console.print("  [dim](dry-run, skipping)[/]")
    else:
        _brew("upgrade", "sanctum-haus/sanctum/sanctum-cli")

    if dry_run:  # nothing changed on disk, so this program can say the rest itself
        _update_parts(dry_run=True, skip_self_test=skip_self_test, cli_only=cli_only)
        return

    cmd = [*_program_on_disk(), "update", "--after-brew"]
    if skip_self_test:
        cmd.append("--skip-self-test")
    if cli_only:
        cmd.append("--cli-only")
    raise typer.Exit(code=_start(cmd))


def _update_parts(*, dry_run: bool, skip_self_test: bool, cli_only: bool) -> None:
    """The second half: the Rust suite, the Dragon, Yoda and the self-test."""
    from sanctum_cli.commands import dragon as dragon_cmd
    from sanctum_cli.commands import haus_cmd
    from sanctum_cli.commands import yoda as yoda_cmd
    from sanctum_cli.devices import ha_green

    extra_failed = False
    if not cli_only and haus_cmd.is_rust_suite_installed():
        console.print("[bold]Step 2a.[/] Sanctum Rust Engine suite (sanctum-rs)")
        r_ok, r_msg = haus_cmd.update_rust_suite_if_needed(dry_run=dry_run)
        if r_ok:
            console.print(f"  {r_msg}")
        else:
            console.print(f"  [red]{r_msg}[/]")
            extra_failed = True
        if not dry_run and haus_cmd.has_daily_upkeep():
            # Only an install writes the files of the jobs. This one also depends on the pairing.
            haus_cmd.refresh_force_flow_agent(only_if_new=True)
            haus_cmd.name_every_seat()
            paired = ha_green.pairing()
            if paired and not paired.phone:
                console.print(
                    "  [yellow]Home Assistant is paired, but no phone gets alerts yet.[/] "
                    "Choose one: `sanctum onboard`"
                )

    if not cli_only and dragon_cmd.is_dragon_installed():
        console.print("[bold]Step 2b.[/] Sanctum Dragon champion + mlx-lm")
        d_ok, d_msg = dragon_cmd.update_dragon_if_needed(dry_run=dry_run)
        if d_ok:
            console.print(f"  {d_msg}")
        else:
            console.print(f"  [red]{d_msg}[/]")
            extra_failed = True

    if not cli_only and yoda_cmd.is_yoda_signal_installed():
        console.print("[bold]Step 2c.[/] Yoda on Signal (signal-cli + OpenClaw)")
        y_ok, y_msg = yoda_cmd.update_yoda_if_needed(dry_run=dry_run)
        if y_ok:
            console.print(f"  {y_msg}")
        else:
            console.print(f"  [red]{y_msg}[/]")
            extra_failed = True

    if skip_self_test:
        console.print()
        console.print("[dim]--skip-self-test: not running the gate. Run `sanctum self-test` manually.[/]")
        raise typer.Exit(code=1 if extra_failed else 0)

    console.print()
    console.print("[bold]Step 3.[/] sanctum self-test (gate)")
    if dry_run:
        console.print("  [dim](dry-run, skipping)[/]")
        raise typer.Exit(code=int(extra_failed))

    self_test_rc = _start(_resolve_self_test_cmd())
    if self_test_rc != 0:
        console.print(Panel(
            "[bold red]Update applied, but self-test failed.[/] The red lines above say what to do.",
            border_style="red",
        ))
    elif extra_failed:
        console.print(Panel(
            "[bold red]Update not complete.[/] The self-test passed, but not every part was updated. "
            "Read the red lines above, then run [bold]sanctum update[/] again.",
            border_style="red",
        ))
    else:
        console.print(Panel(
            "[bold green]Update complete.[/] Self-test passed.",
            border_style="green",
        ))
    raise typer.Exit(code=self_test_rc or int(extra_failed))
