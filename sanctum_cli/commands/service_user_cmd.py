"""``sanctum service-user`` — install and check the service user of the hub.

Subcommands:
  status   print who runs the services, and their health
  check    same as status; exit 1 on failure (CI / self-test)
  install  create the user and install the LaunchDaemons (asks for sudo);
           hub-only, so a declared satellite is refused (exit 5)
"""

from __future__ import annotations

from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from sanctum_cli import service_user as su
from sanctum_cli.errors import ConfigError, LocalError, SanctumError

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    help="Run the background services of the hub under their own macOS user, `sanctum`.",
    no_args_is_help=True,
)


def _print_report(report: su.Wave1Report) -> None:
    if not report.applicable:
        console.print(
            f"[dim]n/a[/] service principal not expected on this install "
            f"({report.reason})"
        )
        return
    table = Table(title="Service user", show_header=True, header_style="bold")
    table.add_column("check")
    table.add_column("result")
    table.add_column("detail")
    for item in report.items:
        if item.skip:
            mark = "[yellow]skip[/]"
        elif item.ok:
            mark = "[green]ok[/]"
        else:
            mark = "[red]FAIL[/]"
        table.add_row(item.name, mark, item.detail or "")
    console.print(table)
    if report.ok:
        console.print("[green]healthy: the background services run as the user sanctum[/]")
    else:
        console.print("[red]incomplete: at least 1 check failed, see the table[/]")
        if step := su.way_back():
            console.print(f"[dim]fix:[/] {step}", soft_wrap=True)
            return
        console.print("[dim]fix:[/] sudo sanctum service-user install")


@app.command("status", help="Show which user runs the background services, and their health.")
def status_cmd() -> None:
    report = su.check_wave1()
    _print_report(report)


@app.command(
    "check",
    help="Like status; exit 1 when the services are expected and unhealthy.",
)
def check_cmd() -> None:
    report = su.check_wave1()
    _print_report(report)
    if report.applicable and not report.ok:
        raise typer.Exit(code=1)


@app.command(
    "install",
    help="Create the user sanctum and install the background services on a hub (asks for admin).",
)
def install_cmd(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Check the packaged files and say what the install would do. Writes nothing.",
        ),
    ] = False,
) -> None:
    try:
        _install(dry_run=dry_run)
    except SanctumError as exc:
        _report_and_exit(exc)


def _report_and_exit(exc: SanctumError) -> NoReturn:
    """One clean ``error:`` / ``fix:`` pair and the error's exit code, never a traceback.

    Soft-wrapped, so a long path stays whole on its line (copy-pasteable).
    """
    err_console.print(Text.assemble(("error:", "bold red"), f" {exc.message}"), soft_wrap=True)
    if exc.fix:
        err_console.print(Text.assemble(("fix:", "dim"), f" {exc.fix}"), soft_wrap=True)
    raise typer.Exit(code=int(exc.exit_code)) from exc


def _install(*, dry_run: bool) -> None:
    # Before the banner and before sudo: hub-only, and an instance.yaml that does not
    # load is a ConfigError (exit 5) rather than a role silently read as unset.
    su.refuse_on_a_satellite()
    su.refuse_without_the_programs()
    if dry_run:
        rc = su.run_install(dry_run=True)
        if rc != 0:
            raise LocalError(f"service-user dry-run exited {rc}")
        dest = su.operator_home() / ".sanctum" / "launchdaemons"
        console.print(
            f"[dim]dry-run:[/] would materialize packaged plists → {dest}\n"
            f"[dim]would run as root:[/] create user sanctum + bootstrap LaunchDaemons"
        )
        return
    console.print(
        "Installing the user `sanctum` and the background services.\n"
        "Their settings come with this program. Their 3 programs must be on this Mac already.\n"
        "macOS will ask for your administrator password once.\n"
    )
    try:
        rc = su.run_install(dry_run=False)
    except FileNotFoundError as exc:
        raise ConfigError(str(exc)) from exc
    except OSError as exc:
        raise LocalError(f"install failed to start: {exc}") from exc
    if rc != 0:
        raise LocalError(
            f"service-user install exited {rc}",
            fix="Read the output above; then: sanctum service-user status",
        )
    report = su.check_wave1()
    _print_report(report)
    # Plists+user may be OK while binaries are not yet on PATH — warn, don't always hard-fail
    if report.applicable and not report.ok:
        console.print(
            "[yellow]install finished; some checks still fail "
            "(binaries under ~/.sanctum/bin may be missing on a brand-new hub)[/]"
        )
        raise typer.Exit(code=1)
