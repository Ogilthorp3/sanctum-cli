"""Top-level Typer app + global error trap.

Every subcommand is registered here. A ``SanctumError`` that a subcommand
does not catch is caught at this boundary (:class:`_ErrorsInWords`): it
prints a one-liner with its suggested fix and ends with its exit code (per
``sanctum_cli.errors.ExitCode``).
"""

from __future__ import annotations

import sys
from pathlib import Path  # noqa: TC003 - Typer evaluates the annotation at decoration time
from traceback import format_exception, format_exception_only, format_tb
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.text import Text
from typer.core import TyperGroup

from sanctum_cli import __version__, haus
from sanctum_cli.commands import agent as agent_cmd
from sanctum_cli.commands import backup as backup_cmd
from sanctum_cli.commands import (
    backup_schedule,
    config_cmd,
    doctor,
    endocrine_cmd,
    haus_cmd,
    hive_cmd,
    init_cmd,
    service_user_cmd,
    status,
    ui_cmd,
    vault_armor_cmd,
)
from sanctum_cli.commands import brainstorm as brainstorm_cmd
from sanctum_cli.commands import bridge as bridge_cmd
from sanctum_cli.commands import (
    bug_report as bug_report_cmd,
)
from sanctum_cli.commands import chat as chat_cmd
from sanctum_cli.commands import cloud as cloud_cmd
from sanctum_cli.commands import code as code_cmd
from sanctum_cli.commands import council as council_cmd
from sanctum_cli.commands import deadman as deadman_cmd
from sanctum_cli.commands import devices as devices_cmd
from sanctum_cli.commands import (
    dragon as dragon_cmd,
)
from sanctum_cli.commands import holidays as holidays_cmd
from sanctum_cli.commands import keychain_cmd as keychain_command
from sanctum_cli.commands import keys_backup as keys_backup_cmd
from sanctum_cli.commands import logs as logs_cmd
from sanctum_cli.commands import matrix as matrix_cmd
from sanctum_cli.commands import onboard as onboard_cmd
from sanctum_cli.commands import proxy as proxy_cmd
from sanctum_cli.commands import schedule as schedule_cmd
from sanctum_cli.commands import screen_time as screentime_cmd
from sanctum_cli.commands import self_test as self_test_cmd
from sanctum_cli.commands import setup as setup_cmd
from sanctum_cli.commands import uninstall as uninstall_cmd
from sanctum_cli.commands import update as update_cmd
from sanctum_cli.commands import upgrade as upgrade_cmd
from sanctum_cli.commands import vision as vision_cmd
from sanctum_cli.commands import wizard as wizard_cmd
from sanctum_cli.commands import (
    yoda as yoda_cmd,
)
from sanctum_cli.commands.apple_cmd import apple_app
from sanctum_cli.commands.bench_cmd import bench_app
from sanctum_cli.commands.browser_cmd import browser_app
from sanctum_cli.commands.crypto_cmd import crypto_app
from sanctum_cli.commands.gtm_cmd import gtm_app
from sanctum_cli.commands.hands_cmd import hands_app
from sanctum_cli.commands.link import link_app
from sanctum_cli.commands.linkedin_cmd import linkedin_app
from sanctum_cli.commands.mesh import mesh_app
from sanctum_cli.commands.module import module_app
from sanctum_cli.commands.net import net_app
from sanctum_cli.commands.node import node_app
from sanctum_cli.commands.pact_cmd import pact_app
from sanctum_cli.commands.safari_cmd import safari_app
from sanctum_cli.commands.tailnet import tailnet_app
from sanctum_cli.errors import ExitCode, SanctumError, UserError
from sanctum_cli.haus import haus_required
from sanctum_cli.install_path import InstallPathError, enforce_install_path


class _ErrorsInWords(TyperGroup):
    """No command ends in 200 lines of Python for an error that has its own words.

    ``sys.excepthook`` is no place for this: Typer puts its own hook there at each start.
    """

    def invoke(self, ctx: Any) -> Any:  # its class belongs to click, which newer versions of Typer hide
        try:
            return super().invoke(ctx)
        except SanctumError as exc:
            _report(exc)
            if ctx.params["traceback"]:
                _say_where(exc)
            raise typer.Exit(code=int(exc.exit_code)) from exc
        except typer.Exit as exc:  # the command has said its words
            if ctx.params["traceback"]:
                _say_where(exc.__cause__)
            raise


app = typer.Typer(
    name="sanctum",
    cls=_ErrorsInWords,
    help="Unified terminal binary for Sanctum hosts — router, wizard, doctor.",
    no_args_is_help=False,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
)

config_app = typer.Typer(help="Configuration commands.")
app.add_typer(apple_app, name="apple")
app.add_typer(bench_app, name="bench")
app.add_typer(browser_app, name="browser")
app.add_typer(config_app, name="config")
app.add_typer(crypto_app, name="crypto")
app.add_typer(gtm_app, name="gtm")
app.add_typer(hands_app, name="hands")
app.add_typer(linkedin_app, name="linkedin")
app.add_typer(pact_app, name="pact")
app.add_typer(safari_app, name="safari")


@config_app.command(
    "validate", help="Schema-check ~/.sanctum/instance.yaml against the cli schema."
)
def config_validate_top(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        config_cmd.validate_command(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


err_console = Console(stderr=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"sanctum {__version__}")
        raise typer.Exit(code=ExitCode.OK)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
    traceback: Annotated[
        bool,
        typer.Option(
            "--traceback",
            help="Show the Python error behind a failure, for a bug report. "
            "Read it before you send it.",
        ),
    ] = False,
) -> None:
    """Sanctum CLI entry point.

    With no subcommand: prints the status one-liner (the HUD), then — only
    when stdin AND stdout are a real TTY — opens the Jedi Council chamber.
    Pipes, scripts, and sentinels calling bare ``sanctum`` keep getting the
    banner and a clean exit; an automation must never hang in a REPL.
    """
    # Typer put its own hook there when it started. It shows an error as it is, with its keys.
    sys.excepthook = _excepthook if traceback else _say_what_went_wrong

    try:
        enforce_install_path()
    except InstallPathError as exc:
        err_console.print(f"[bold red]{exc}[/]")
        err_console.print(
            "[dim]The sanctum binary is in a directory other users can write. "
            "Install it with Homebrew, or move it out of that directory.[/]"
        )
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR)) from exc

    if ctx.invoked_subcommand is None:
        # Default: brevity-gated status one-liner
        try:
            status.status_command(json_output=False, oneline=True)
        except SanctumError as exc:
            _report(exc)
            raise typer.Exit(code=int(exc.exit_code)) from exc
        # The council chamber only opens on a full haus; a beta box gets the
        # status one-liner and a clean prompt back, never a broken REPL.
        if _stdio_is_tty() and haus.is_present("council"):
            council_cmd._repl()


def _stdio_is_tty() -> bool:
    """True when a human is at both ends (REPL-safe)."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


# Register status as a top-level command too (`sanctum status [--json]`)
@app.command("status", help="Health snapshot — backup age, providers, disk, telemetry summary.")
def status_top(
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of human-readable.")
    ] = False,
    oneline: Annotated[
        bool, typer.Option("--oneline", help="Force one-line summary even if errors exist.")
    ] = False,
) -> None:
    try:
        status.status_command(json_output=json_output, oneline=oneline)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command("chat", help="Send a prompt to the router-chosen provider; stream the response.")
def chat_top(
    prompt: Annotated[
        str | None, typer.Argument(help="Your question. Text from a pipe goes along with it.")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            "-p",
            help="Force provider: claude | gemini | mlx_local. Without it, the first of these "
            "decides: SANCTUM_PROVIDER, then cli.routing.rules, cli.routing.fallback and "
            "cli.default_provider in your settings, then the model on this Mac.",
        ),
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="Send this text, and no text from a pipe.")
    ] = None,
    no_stream: Annotated[
        bool, typer.Option("--no-stream", help="Wait for full response before printing.")
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option("--max-tokens", "-t", help="Cap response length.", min=1),
    ] = None,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature 0.0..2.0.", min=0.0, max=2.0),
    ] = None,
) -> None:
    try:
        chat_cmd.chat_command(
            prompt=prompt,
            provider=provider,
            file=file,
            no_stream=no_stream,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command(
    "brainstorm",
    help="Convene the heterogeneous Jedi Council on a topic; print each seat's take.",
)
def brainstorm_top(
    topic: Annotated[
        str | None, typer.Argument(help="Topic to brainstorm. Text from a pipe goes along with it.")
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="Send this text, and no text from a pipe.")
    ] = None,
    seats: Annotated[
        str | None,
        typer.Option("--seats", "-s", help="Comma list to subset seats (default: all seven)."),
    ] = None,
    url: Annotated[
        str, typer.Option("--url", help="proxyd base URL.", envvar="SANCTUM_COUNCIL_URL")
    ] = brainstorm_cmd.DEFAULT_URL,
    max_tokens: Annotated[
        int, typer.Option("--max-tokens", "-t", help="Per-seat response cap.", min=1)
    ] = 900,
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            min=0,
            help="Per-seat timeout CEILING (s) for every lane but the Max bridge; "
            "0 (default) = none: each seat waits as long as proxyd will.",
        ),
    ] = 0,
    cacert: Annotated[
        Path, typer.Option("--cacert", help="CA to verify proxyd's TLS chain.")
    ] = brainstorm_cmd.DEFAULT_CACERT,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of panels.")
    ] = False,
    min_families: Annotated[
        int,
        typer.Option(
            "--min-families", min=0, help="Warn/fail below N distinct own-model families; 0=auto."
        ),
    ] = 0,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Treat a duplicate-family fallback as a lost voice; exit 2 below floor.",
        ),
    ] = False,
    seat_timeout: Annotated[
        int | None,
        typer.Option(
            "--seat-timeout",
            min=1,
            help="Set EVERY seat's budget to N s (can raise or lower; all lanes).",
        ),
    ] = None,
    stream: Annotated[
        bool | None,
        typer.Option(
            "--stream/--no-stream",
            help="Stream every seat / no seat. Default: only the seat of Cilghal, because the "
            "proxy would cut its answer after 2 minutes of silence.",
        ),
    ] = None,
    concurrency: Annotated[
        int,
        typer.Option(
            "--concurrency",
            min=0,
            help="Max seats in flight; 0 = lane-aware (serial within single-lane backends).",
        ),
    ] = 0,
    require_all: Annotated[
        bool,
        typer.Option(
            "--require-all",
            help="Exit 2 unless EVERY seat answered, complete, in its own voice.",
        ),
    ] = False,
    repoll: Annotated[
        int,
        typer.Option(
            "--repoll", min=0, help="Re-ask seats that did not answer, serially, up to N rounds."
        ),
    ] = 0,
    repoll_wait: Annotated[
        int,
        typer.Option("--repoll-wait", min=0, help="Seconds to pause before each re-poll round."),
    ] = 30,
    wait_load: Annotated[
        float | None,
        typer.Option(
            "--wait-load",
            min=0.0,
            help="Dispatch (and re-poll) only when the host's load1 is below this.",
        ),
    ] = None,
    load_host: Annotated[
        str | None,
        typer.Option(
            "--load-host",
            envvar="SANCTUM_COUNCIL_LOAD_HOST",
            help="ssh host (a NAME, not an IP) whose load1 --wait-load reads.",
        ),
    ] = None,
    wait_max: Annotated[
        int, typer.Option("--wait-max", min=0, help="Give up on --wait-load after N seconds.")
    ] = 3600,
    allow_fallback: Annotated[
        bool,
        typer.Option(
            "--allow-fallback",
            help="Do NOT send x-sanctum-no-fallback: let proxyd answer from its fallback ladder. "
            "Almost never what you want — a stand-in's answer is never counted as the seat's "
            "voice anyway, and a hosted rung means the prompt left the box.",
        ),
    ] = False,
) -> None:
    try:
        brainstorm_cmd.brainstorm_command(
            topic=topic,
            file=file,
            seats=seats,
            url=url,
            max_tokens=max_tokens,
            timeout=timeout,
            cacert=cacert,
            json_output=json_output,
            min_families=min_families,
            strict=strict,
            seat_timeout=seat_timeout,
            stream=stream,
            concurrency=concurrency,
            require_all=require_all,
            repoll=repoll,
            repoll_wait=repoll_wait,
            wait_load=wait_load,
            load_host=load_host,
            wait_max=wait_max,
            allow_fallback=allow_fallback,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command("doctor", help="Health probes — LaunchAgents, providers, backup repos.")
def doctor_top(
    full: Annotated[bool, typer.Option("--full", help="Always print full per-row detail.")] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON (full report regardless of --full).")
    ] = False,
    ship: Annotated[
        str | None,
        typer.Option("--ship", help="Score a module against the ship bar."),
    ] = None,
    allow_amber: Annotated[
        bool,
        typer.Option(
            "--allow-amber",
            help="(--ship only) Exit 0 when the verdict is AMBER (conditionally ready).",
        ),
    ] = False,
) -> None:
    if ship is not None:
        from sanctum_cli.commands.ship import default_adapters, evaluate, render
        from sanctum_cli.modules.registry import ModuleRegistry

        report = evaluate(ship, ModuleRegistry.discover(), default_adapters())
        raise typer.Exit(render(report, json_out=json_output, allow_amber=allow_amber))

    try:
        doctor.doctor_command(full=full, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command(
    "bug-report",
    help="Generate a secret-redacted diagnostic report and open a pre-filled GitHub issue.",
)
def bug_report_top(
    summary: Annotated[
        str, typer.Option("--summary", "-m", help="Short description of what broke.")
    ] = "",
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Print report & URL without opening a browser.")
    ] = False,
    no_copy: Annotated[
        bool, typer.Option("--no-copy", help="Do not copy the report to the clipboard.")
    ] = False,
    skip_self_test: Annotated[
        bool, typer.Option("--skip-self-test", help="Skip running self-test (faster).")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit redacted report as JSON.")
    ] = False,
) -> None:
    bug_report_cmd.bug_report_command(
        summary=summary,
        no_open=no_open,
        no_copy=no_copy,
        skip_self_test=skip_self_test,
        json_output=json_output,
    )


@app.command(
    "ui",
    help="Launch the local zero-cloud Sanctum web dashboard (127.0.0.1 only).",
)
def ui_top(
    port: Annotated[
        int, typer.Option("--port", "-p", help="Loopback port for local dashboard.")
    ] = ui_cmd.DEFAULT_UI_PORT,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Do not auto-open the browser.")
    ] = False,
) -> None:
    ui_cmd.ui_command(port=port, no_open=no_open)


@app.command(
    "self-test",
    help="Canonical health probes — one command to verify the install is still good.",
)
def self_test_top(
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON instead of the panel.")
    ] = False,
    only: Annotated[
        str | None,
        typer.Option("--only", help="Substring filter: run only matching probes."),
    ] = None,
) -> None:
    self_test_cmd.self_test_command(json_output=json_output, only=only)


@app.command(
    "update",
    help="Update sanctum-cli (+ installed Rust suite, Dragon & Yoda/Signal) + run self-test gate.",
)
def update_top(
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    skip_self_test: Annotated[bool, typer.Option("--skip-self-test")] = False,
    cli_only: Annotated[
        bool,
        typer.Option("--cli-only", help="Only update sanctum-cli (skip Rust suite/Dragon/Yoda)."),
    ] = False,
    after_brew: Annotated[bool, typer.Option("--after-brew", hidden=True)] = False,
) -> None:
    update_cmd.update_command(
        dry_run=dry_run,
        skip_self_test=skip_self_test,
        cli_only=cli_only,
        after_brew=after_brew,
    )


@app.command(
    "upgrade",
    help="Toolchain currency — inventory every tool sanctum rides on, upgrade to latest stable.",
)
def upgrade_top(
    apply: Annotated[bool, typer.Option("--apply")] = False,
    only: Annotated[str | None, typer.Option("--only")] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    skip_self_test: Annotated[bool, typer.Option("--skip-self-test")] = False,
) -> None:
    upgrade_cmd.upgrade_command(
        apply=apply, only=only, json_output=json_output, skip_self_test=skip_self_test
    )


@app.command("uninstall", help="Remove sanctum from this machine. Preserves data by default.")
def uninstall_top(
    purge: Annotated[
        bool, typer.Option("--purge", help="Also give ~/.sanctum another name. It is not deleted.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask.")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what goes and what stays. Change nothing.")
    ] = False,
) -> None:
    uninstall_cmd.uninstall_command(purge=purge, yes=yes, dry_run=dry_run)


@app.command("logs", help="Tail the log file for a sanctum service.")
def logs_top(
    service: Annotated[
        str | None,
        typer.Argument(help="Service name. Use 'list' or --list to see what's known."),
    ] = None,
    follow: Annotated[bool, typer.Option("--follow/--once", "-f")] = True,
    lines: Annotated[int, typer.Option("--lines", "-n")] = 50,
    list_services: Annotated[bool, typer.Option("--list")] = False,
) -> None:
    logs_cmd.logs_command(service=service, follow=follow, lines=lines, list_services=list_services)


@app.command("devices", help="List the household device inventory.")
def devices_top() -> None:
    devices_cmd.devices_command()


@app.command("matrix", help="Follow the white rabbit — digital rain until Ctrl-C.")
def matrix_top() -> None:
    matrix_cmd.matrix_command()


@app.command("wizard", help="The Wizard will see you now — a small hello to the haus's human.")
def wizard_top() -> None:
    wizard_cmd.wizard_command()


@app.command(
    "council",
    help="Convene the Jedi Council: interactive chamber, or one-shot fan-out with a question.",
)
def council_top(
    question: Annotated[
        str | None,
        typer.Argument(
            help="Ask the full council once and exit. Text from a pipe goes along with it. "
            "Omit for the interactive chamber."
        ),
    ] = None,
) -> None:
    try:
        council_cmd.council_command(question)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command("schedule", help="Show the household curfew schedule.")
def schedule_top() -> None:
    schedule_cmd.schedule_command()


screentime_app = typer.Typer(help="Screen-time coverage, phone mode, and school holidays.")
app.add_typer(screentime_app, name="screen-time")

holidays_app = typer.Typer(
    help="List, add, remove, or import school holidays and exam periods."
)
screentime_app.add_typer(holidays_app, name="holidays")


@screentime_app.command(
    "coverage",
    help="Show which personal devices are network-enforced vs deferred to Apple Screen Time.",
)
def screentime_coverage() -> None:
    haus_required("screen-time")
    try:
        screentime_cmd.coverage_command()
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@screentime_app.command(
    "compat",
    help="Verify the paired Firewalla can enforce what Sanctum promises (model/mode/capacity/monitoring).",
)
def screentime_compat(
    strict: Annotated[
        bool, typer.Option("--strict", help="Treat warnings as failures (onboarding gate).")
    ] = False,
) -> None:
    haus_required("screen-time")
    try:
        screentime_cmd.compat_command(strict=strict)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@screentime_app.command(
    "phone-mode",
    help="Set a kid's phone mode: apple | macpause | both. Previews unless --apply.",
)
def screentime_phone_mode(
    kid: Annotated[str, typer.Argument(help="Child id as it appears in devices.yaml.")],
    mode: Annotated[str, typer.Argument(help="apple | macpause | both")],
    apply: Annotated[
        bool, typer.Option("--apply", help="Write the change (backs up devices.yaml first).")
    ] = False,
) -> None:
    haus_required("screen-time")
    try:
        screentime_cmd.phone_mode_command(kid=kid, mode=mode, apply=apply)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@holidays_app.command(
    "list",
    help="Show configured school holidays and exam periods.",
)
def screentime_holidays_list(
    file: Annotated[
        Path | None,
        typer.Option("--file", help="Operate on a local holidays.yaml file instead of live API."),
    ] = None,
    upcoming: Annotated[
        bool, typer.Option("--upcoming", help="Show active and future entries only.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit machine-readable JSON.")
    ] = False,
) -> None:
    if file is None and holidays_cmd.resolve_holidays_file(None) is None:
        haus_required("screen-time")
    try:
        holidays_cmd.list_command(file=file, upcoming=upcoming, as_json=as_json)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@holidays_app.command(
    "add",
    help="Add a holiday or exam range. Previews unless --apply.",
)
def screentime_holidays_add(
    name: Annotated[str, typer.Option("--name", help="Holiday or exam label.")],
    start: Annotated[str, typer.Option("--start", help="Start date (YYYY-MM-DD).")],
    end: Annotated[
        str | None, typer.Option("--end", help="Inclusive end date (YYYY-MM-DD).")
    ] = None,
    kind: Annotated[
        str | None, typer.Option("--kind", help="holiday | exam (auto-detected if omitted).")
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", help="Write to a local holidays.yaml instead of live API."),
    ] = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Apply the change (previews by default).")
    ] = False,
) -> None:
    if file is None:
        haus_required("screen-time")
    try:
        holidays_cmd.add_command(
            name=name, start=start, end=end, kind=kind, file=file, apply=apply
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@holidays_app.command(
    "remove",
    help="Remove a holiday by exact name. Previews unless --apply.",
)
def screentime_holidays_remove(
    name: Annotated[str, typer.Argument(help="Exact holiday name to remove.")],
    file: Annotated[
        Path | None,
        typer.Option("--file", help="Write to a local holidays.yaml instead of live API."),
    ] = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Apply the removal (previews by default).")
    ] = False,
) -> None:
    if file is None:
        haus_required("screen-time")
    try:
        holidays_cmd.remove_command(name=name, file=file, apply=apply)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@holidays_app.command(
    "import",
    help="Import a school calendar (.ics, webcal://, .yaml, .json, or text .pdf). Previews unless --apply.",
)
def screentime_holidays_import(
    source: Annotated[str, typer.Argument(help="Local path or https:// / webcal:// calendar URL.")],
    file: Annotated[
        Path | None,
        typer.Option("--file", help="Write to a local holidays.yaml instead of live API."),
    ] = None,
    include_all: Annotated[
        bool,
        typer.Option("--all", help="Include every calendar event, not just days off and exams."),
    ] = False,
    year: Annotated[
        int | None,
        typer.Option("--year", help="Default starting year for month-day text calendars."),
    ] = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Apply imported changes (previews by default).")
    ] = False,
) -> None:
    if file is None:
        haus_required("screen-time")
    try:
        holidays_cmd.import_command(
            source=source, file=file, include_all=include_all, year=year, apply=apply
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


app.add_typer(module_app, name="module")
app.add_typer(net_app, name="net")
app.add_typer(node_app, name="node")
app.add_typer(link_app, name="link")
app.add_typer(mesh_app, name="mesh")
app.add_typer(tailnet_app, name="tailnet")
app.add_typer(hive_cmd.app, name="hive")
app.add_typer(haus_cmd.app, name="haus")
app.add_typer(dragon_cmd.app, name="dragon")
app.add_typer(yoda_cmd.app, name="yoda")

# The seventh organ — hormone panel + creative-mode lever. Read-only/file-based;
# adds no behavior to any seat until a seat opts into the receptor.
app.add_typer(endocrine_cmd.app, name="endocrine")
app.add_typer(service_user_cmd.app, name="service-user")
app.add_typer(vault_armor_cmd.app, name="vault-armor")

keys_app = typer.Typer(help="Keychain-backed credential helpers.")
app.add_typer(keys_app, name="keys")


@keys_app.command("backup", help="Export sanctum Keychain entries to an encrypted bundle.")
def keys_backup_top(
    out: Annotated[Path, typer.Argument(help="Where to write the encrypted bundle.")],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    keys_backup_cmd.keys_backup_command(out=out, yes=yes)


@keys_app.command(
    "restore", help="Restore Keychain entries from an encrypted `keys backup` bundle."
)
def keys_restore_top(
    path: Annotated[Path, typer.Argument(help="The encrypted bundle to restore from.")],
    legacy: Annotated[
        bool,
        typer.Option(
            "--legacy",
            help="Allow decrypting legacy unauthenticated v1 (OpenSSL CBC) bundles.",
        ),
    ] = False,
) -> None:
    keys_backup_cmd.keys_restore_command(path=path, legacy=legacy)


@app.command("code", help="Forced Claude routing — coding-oriented prompt.")
def code_top(
    prompt: Annotated[
        str | None, typer.Argument(help="Your question. Text from a pipe goes along with it.")
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="Send this text, and no text from a pipe.")
    ] = None,
    no_stream: Annotated[
        bool, typer.Option("--no-stream", help="Wait for full response before printing.")
    ] = False,
    max_tokens: Annotated[
        int | None, typer.Option("--max-tokens", "-t", help="Cap response length.", min=1)
    ] = None,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature 0.0..2.0.", min=0.0, max=2.0),
    ] = None,
) -> None:
    try:
        code_cmd.code_command(
            prompt=prompt,
            file=file,
            no_stream=no_stream,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── backup subcommands ─────────────────────────────────────────────

backup_app = typer.Typer(help="Backup commands — run, list snapshots, verify, restore.")
app.add_typer(backup_app, name="backup")


@backup_app.command(
    "run",
    help="Run a backup. With --recipe, drives restic from a recipe; otherwise runs the legacy script.",
)
def backup_run_top(
    recipe: Annotated[
        str | None,
        typer.Option(
            "--recipe",
            "-r",
            help="Recipe name (family | operator | code | <user-defined>).",
        ),
    ] = None,
    script: Annotated[
        Path | None,
        typer.Option("--script", help="Path to backup script.", exists=True, dir_okay=False),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be backed up; write nothing."),
    ] = False,
) -> None:
    try:
        backup_cmd.backup_run(recipe=recipe, script=script, dry_run=dry_run)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command("recipes", help="List available backup recipes (built-in + user-defined).")
def backup_recipes_top(
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        backup_cmd.backup_recipes(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command(
    "estimate",
    help="Estimate raw size for a recipe before running it. Compares against R2 free tier.",
)
def backup_estimate_top(
    recipe: Annotated[str, typer.Argument()],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        backup_cmd.backup_estimate(recipe=recipe, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command("snapshots", help="List restic snapshots from configured repos.")
def backup_snapshots_top(
    repo: Annotated[str, typer.Option("--repo", help="primary | secondary | all.")] = "all",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        backup_cmd.backup_snapshots(repo=repo, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command("verify", help="restic check on configured repos.")
def backup_verify_top(
    repo: Annotated[str, typer.Option("--repo", help="primary | secondary | all.")] = "all",
) -> None:
    try:
        backup_cmd.backup_verify(repo=repo)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command("restore", help="Restore a snapshot to a target directory.")
def backup_restore_top(
    snapshot: Annotated[str, typer.Argument(help="Snapshot id (short or full).")],
    target: Annotated[Path, typer.Argument(help="Directory to restore into.")],
    repo: Annotated[str, typer.Option("--repo", help="primary | secondary.")] = "primary",
    include: Annotated[
        list[str] | None,
        typer.Option("--include", help="Only this file or folder. Give its full path."),
    ] = None,
) -> None:
    try:
        backup_cmd.backup_restore(snapshot=snapshot, target=target, repo=repo, include=include)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command(
    "schedule",
    help="The backup that runs by itself every day: show it, or switch it on or off.",
)
def backup_schedule_top(
    on: Annotated[bool, typer.Option("--on", help="Back up every day from now on.")] = False,
    off: Annotated[
        bool, typer.Option("--off", help="Stop the daily backup. The store keeps its backups.")
    ] = False,
    recipe: Annotated[
        str | None, typer.Option("--recipe", "-r", help="What to back up (with --on).")
    ] = None,
    at: Annotated[
        str | None, typer.Option("--at", help="Time of day, for example 02:00 (with --on).")
    ] = None,
    keep_all: Annotated[
        bool | None,
        typer.Option("--keep-all/--no-keep-all", help="Never remove old backups (with --on)."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        if on and off:
            msg = "--on and --off cannot be used together"
            raise UserError(msg)
        if not on and (recipe or at or keep_all is not None):
            msg = "--recipe, --at and --keep-all change the daily backup only together with --on"
            raise UserError(msg)
        if on:
            backup_schedule.switch_on(recipe=recipe, at=at, keep_all=keep_all)
        elif off:
            backup_schedule.switch_off()
        elif not backup_schedule.show(json_output=json_output):
            raise typer.Exit(code=1)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@backup_app.command("tick", hidden=True, help="One run of the daily backup. launchd starts it.")
def backup_tick_top(
    recipe: Annotated[str, typer.Option("--recipe")],
    at: Annotated[str, typer.Option("--at")],
    keep_all: Annotated[bool, typer.Option("--keep-all")] = False,
) -> None:
    try:
        if not backup_schedule.tick(recipe=recipe, at=at, keep_all=keep_all):
            raise typer.Exit(code=1)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── cloud subcommands ──────────────────────────────────────────────

cloud_app = typer.Typer(help="Cloud-backup configuration wizards.")
app.add_typer(cloud_app, name="cloud")


@cloud_app.command(
    "setup",
    help="Guided wizard to wire a backup target (r2 | b2 | gdrive | github Tier 0).",
)
def cloud_setup_top(
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="Backend: r2 (egress-free, recommended) | b2 | gdrive | github (Tier 0).",
        ),
    ] = "r2",
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Don't auto-open browser tabs.")
    ] = False,
    no_persist: Annotated[
        bool,
        typer.Option("--no-persist", help="Print YAML instead of editing instance.yaml."),
    ] = False,
) -> None:
    try:
        cloud_cmd.cloud_setup_command(backend=backend, no_open=no_open, no_persist=no_persist)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── deadman (off-box backup dead-man's-switch) ─────────────────────

deadman_app = typer.Typer(help="Off-box backup dead-man's-switch — heartbeat to GitHub.")
app.add_typer(deadman_app, name="deadman")


@deadman_app.command(
    "beat",
    help="Record a success heartbeat for <check> and push it off-box (call on backup success).",
)
def deadman_beat_top(
    check: Annotated[str, typer.Argument(help="Check id, e.g. backup-fresh | restore-drill.")],
    max_hours: Annotated[
        int | None,
        typer.Option(
            "--max-hours", help="Override the staleness threshold (hours) for this check."
        ),
    ] = None,
) -> None:
    try:
        key = deadman_cmd.beat(check, max_hours=max_hours)
        typer.echo(f"heartbeat written + pushed: {key}")
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── vision (multimodal Gemini) ─────────────────────────────────────


@app.command(
    "init",
    help="Create ~/.sanctum/instance.yaml, or add/update its instance: block (name, role) in place.",
)
def init_top(
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="Instance name (skips the prompt). Renames an existing instance: block; "
            "its slug stays.",
        ),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Accept the hostname-derived default; no prompts.")
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Replace the whole instance.yaml, dropping its other blocks "
            "(the old file is saved to instance.yaml.bak).",
        ),
    ] = False,
    role: Annotated[
        init_cmd.Role | None,
        typer.Option(
            "--role",
            help="Node role: satellite (contained remote site) or hub. "
            "Updates an existing instance: block in place.",
        ),
    ] = None,
) -> None:
    try:
        init_cmd.init_command(name=name, yes=yes, force=force, role=role)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command(
    "onboard",
    help="One-shot first-run: recipe → cloud setup → first backup → canary.",
)
def onboard_top(
    recipe: Annotated[
        str, typer.Option("--recipe", "-r", help="Recipe (family | operator | code).")
    ] = "family",
    backend: Annotated[
        str, typer.Option("--backend", help="Cloud backend (r2 | b2 | gdrive).")
    ] = "r2",
    no_open: Annotated[bool, typer.Option("--no-open")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    try:
        onboard_cmd.onboard_command(recipe=recipe, backend=backend, no_open=no_open, yes=yes)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command(
    "setup",
    help="Open the first-run Setup Assistant — a friendly GUI over onboard, in your browser.",
)
def setup_top(
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Start the server but don't open a browser window.")
    ] = False,
    port: Annotated[
        int, typer.Option("--port", help="Bind to a specific loopback port (0 = pick a free one).")
    ] = 0,
    install_app: Annotated[
        bool,
        typer.Option(
            "--install-app", help="Build a double-clickable Sanctum Setup.app in ~/Applications."
        ),
    ] = False,
) -> None:
    try:
        setup_cmd.setup_command(no_open=no_open, port=port, install_app=install_app)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command("vision", help="Send an image / video to Gemini with a prompt.")
def vision_top(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
    prompt: Annotated[
        str | None,
        typer.Argument(help="Prompt text. Defaults to 'Describe this in detail.' if omitted."),
    ] = None,
    no_stream: Annotated[
        bool, typer.Option("--no-stream", help="Wait for full response before printing.")
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option("--max-tokens", "-t", help="Cap response length.", min=1),
    ] = None,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature 0.0..2.0.", min=0.0, max=2.0),
    ] = None,
) -> None:
    try:
        vision_cmd.vision_command(
            file=file,
            prompt=prompt,
            no_stream=no_stream,
            max_tokens=max_tokens,
            temperature=temperature,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── agent subcommands ─────────────────────────────────────────────

agent_app = typer.Typer(help="LaunchAgent management for haus.sanctum.* labels.")
app.add_typer(agent_app, name="agent")


@agent_app.callback()
def _agent_gate() -> None:
    haus_required("launchagents")


@agent_app.command("list", help="List the haus.sanctum.* LaunchAgents, also the stopped ones.")
def agent_list_top(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        agent_cmd.agent_list(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@agent_app.command("status", help="Status for one LaunchAgent.")
def agent_status_top(
    label: Annotated[str, typer.Argument(help="Label, e.g. haus.sanctum.proxy.")],
) -> None:
    try:
        agent_cmd.agent_status(label)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@agent_app.command("start", help="Bootstrap (load) a LaunchAgent.")
def agent_start_top(label: Annotated[str, typer.Argument()]) -> None:
    try:
        agent_cmd.agent_start(label)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@agent_app.command("stop", help="Bootout (unload) a LaunchAgent.")
def agent_stop_top(label: Annotated[str, typer.Argument()]) -> None:
    try:
        agent_cmd.agent_stop(label)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@agent_app.command("restart", help="Bootout + bootstrap a LaunchAgent.")
def agent_restart_top(label: Annotated[str, typer.Argument()]) -> None:
    try:
        agent_cmd.agent_restart(label)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@agent_app.command("logs", help="Tail StandardOutPath/ErrorPath from the plist.")
def agent_logs_top(
    label: Annotated[str, typer.Argument()],
    follow: Annotated[bool, typer.Option("--follow", "-f")] = False,
    lines: Annotated[int, typer.Option("--lines", "-n", min=0, max=10_000)] = 50,
) -> None:
    try:
        agent_cmd.agent_logs(label, follow=follow, lines=lines)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── proxy subcommands ─────────────────────────────────────────────

proxy_app = typer.Typer(
    help="Look at the model servers of a house, and restart them."
)
app.add_typer(proxy_app, name="proxy")


@proxy_app.callback()
def _proxy_gate() -> None:
    haus_required("launchagents")


@proxy_app.command("status", help="LaunchAgent + HTTP /v1/models probe.")
def proxy_status_top(
    target: Annotated[str, typer.Argument()] = "all",
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        proxy_cmd.proxy_status(target=target, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@proxy_app.command("restart", help="Restart one proxy LaunchAgent.")
def proxy_restart_top(target: Annotated[str, typer.Argument()]) -> None:
    try:
        proxy_cmd.proxy_restart(target=target)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@proxy_app.command("logs", help="Tail proxy logs.")
def proxy_logs_top(
    target: Annotated[str, typer.Argument()],
    follow: Annotated[bool, typer.Option("--follow", "-f")] = False,
    lines: Annotated[int, typer.Option("--lines", "-n", min=0)] = 50,
) -> None:
    try:
        proxy_cmd.proxy_logs(target=target, follow=follow, lines=lines)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── keychain subcommands ──────────────────────────────────────────

keychain_app = typer.Typer(help="Inspect and rotate sanctum-managed Keychain entries.")
app.add_typer(keychain_app, name="keychain")


@keychain_app.command("list", help="List managed entries (values never printed).")
def keychain_list_top(
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        keychain_command.keychain_list(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@keychain_app.command("test", help="Read every managed entry to confirm Keychain access.")
def keychain_test_top() -> None:
    try:
        keychain_command.keychain_test()
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@keychain_app.command("rotate", help="Replace a Keychain entry with a fresh value.")
def keychain_rotate_top(
    service: Annotated[str, typer.Argument()],
    account: Annotated[
        str | None, typer.Option("--account", "-a", help="Account (default: sanctum).")
    ] = None,
    prompt: Annotated[
        bool,
        typer.Option(
            "--prompt",
            "-p",
            help="Prompt interactively for the new value (masked; never on argv).",
        ),
    ] = False,
    value_stdin: Annotated[
        bool,
        typer.Option(
            "--value-stdin",
            help="Read the new value from stdin (requires --yes).",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    try:
        keychain_command.keychain_rotate(
            service=service,
            account=account,
            prompt=prompt,
            value_stdin=value_stdin,
            yes=yes,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


# ─── bridge subcommands ────────────────────────────────────────────

bridge_app = typer.Typer(help="Talk to the Sanctum Bridge gateway (CF Access + HMAC + SharePoint).")
app.add_typer(bridge_app, name="bridge")


@bridge_app.callback()
def _bridge_gate() -> None:
    haus_required("bridge")


@bridge_app.command("health", help="Liveness check on the bridge.")
def bridge_health_top(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.health_command(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command(
    "whoami", help="Show effective bridge config (host + Keychain creds, redacted)."
)
def bridge_whoami_top() -> None:
    try:
        bridge_cmd.whoami_command()
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("manifest", help="List modules + actions exposed by the bridge.")
def bridge_manifest_top(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.manifest_command(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("folder", help="Look up a SharePoint folder by tenant-relative path.")
def bridge_folder_top(
    path: Annotated[str, typer.Argument(help="e.g. Projects/Example/Notes")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.folder_command(path=path, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("children", help="List the children of a SharePoint folder (read).")
def bridge_children_top(
    path: Annotated[str, typer.Argument(help="e.g. Projects/Example/Notes")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.children_command(path=path, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command(
    "download", help="Download a SharePoint file (read), optionally extracting text."
)
def bridge_download_top(
    path: Annotated[
        str, typer.Argument(help="Tenant-relative file path, e.g. Projects/Example/notes.docx")
    ],
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="Write decoded bytes to this path.", dir_okay=False),
    ] = None,
    extract_text: Annotated[
        bool,
        typer.Option(
            "--extract-text",
            help="Also return server-side plain text for .docx/.pdf/.xlsx.",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.download_command(
            path=path,
            out=out,
            extract_text=extract_text,
            json_output=json_output,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command(
    "doctor",
    help="Diagnose the bridge end-to-end: keychain, daemon, CF Access, rotator, allowlist.",
)
def bridge_doctor_top(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.doctor_command(json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("upload", help="Upload a file to a SharePoint folder via the bridge.")
def bridge_upload_top(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
    folder: Annotated[str, typer.Argument(help="Tenant-relative path, e.g. Projects/Example/Notes")],
    if_exists: Annotated[
        str,
        typer.Option(
            "--if-exists",
            help="version | overwrite | rename | fail (default: version).",
        ),
    ] = "version",
    doc_type: Annotated[
        str | None,
        typer.Option("--doc-type", help="Convenience for --metadata doc_type=<value>."),
    ] = None,
    metadata: Annotated[
        list[str] | None,
        typer.Option("--metadata", "-m", help="Metadata as key=value (repeatable)."),
    ] = None,
    no_create_folders: Annotated[
        bool,
        typer.Option(
            "--no-create-folders",
            help="Fail rather than create missing intermediate folders.",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.upload_command(
            file=file,
            folder=folder,
            if_exists=if_exists,
            doc_type=doc_type,
            metadata=metadata,
            no_create_folders=no_create_folders,
            json_output=json_output,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("rename", help="Rename a SharePoint file or folder in place via the bridge.")
def bridge_rename_top(
    path: Annotated[
        str,
        typer.Argument(help="Tenant-relative item path, e.g. Projects/Example/Notes/draft.docx"),
    ],
    new_name: Annotated[
        str,
        typer.Argument(help="New bare name (no '/'), e.g. report.docx"),
    ],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.rename_command(path=path, new_name=new_name, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("search", help="Search SharePoint for items matching a query (read).")
def bridge_search_top(
    query: Annotated[str, typer.Argument(help="Free-text query, e.g. Example")],
    folder: Annotated[
        str | None,
        typer.Option("--folder", help="Scope the search to this tenant-relative folder."),
    ] = None,
    top: Annotated[
        int,
        typer.Option("--top", help="Max hits to return (default 25).", min=1),
    ] = 25,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.search_command(query=query, folder=folder, top=top, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("move", help="Move a SharePoint item into another folder via the bridge.")
def bridge_move_top(
    path: Annotated[
        str,
        typer.Argument(help="Source item path, e.g. Projects/Example/Notes/draft.docx"),
    ],
    dest_folder: Annotated[
        str,
        typer.Argument(help="Destination folder, e.g. Projects/Example/Final"),
    ],
    new_name: Annotated[
        str | None,
        typer.Option("--name", help="Optional new bare name (no '/') at the destination."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.move_command(
            path=path, dest_folder=dest_folder, new_name=new_name, json_output=json_output
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@bridge_app.command("delete", help="Delete a SharePoint item to the Recycle Bin (write).")
def bridge_delete_top(
    path: Annotated[
        str,
        typer.Argument(help="Tenant-relative item path, e.g. Projects/Example/Notes/old.docx"),
    ],
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Confirm the delete. Required — delete is destructive."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        bridge_cmd.delete_command(path=path, yes=yes, json_output=json_output)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@app.command("soak", help="Record a module's unattended health sample (use --once for cron).")
def soak_top(
    module: Annotated[str, typer.Argument(help="Module name (e.g. backup).")],
    days: Annotated[
        float,
        typer.Option("--days", help="Target soak duration in days (informational).", min=0.0),
    ] = 7.0,
    interval_sec: Annotated[
        int,
        typer.Option(
            "--interval-sec", help="Seconds between samples (ignored with --once).", min=1
        ),
    ] = 3600,
    once: Annotated[
        bool,
        typer.Option("--once", help="Capture exactly one sample and exit."),
    ] = False,
) -> None:
    from sanctum_cli.modules.registry import ModuleRegistry
    from sanctum_cli.soak import run_soak

    try:
        registry = ModuleRegistry.discover()
        run_soak(module, registry, days=days, interval_sec=interval_sec, once=once)
    except Exception as exc:
        err_console.print(f"[bold red]soak error:[/] {exc}")
        raise typer.Exit(1) from exc


def _report(exc: SanctumError) -> None:
    """Pretty-print a SanctumError to stderr with optional fix suggestion.

    Printed as Text, never parsed as Rich markup, so a value in brackets (a path,
    a YAML value such as ``[bold]``) shows exactly as written; soft-wrapped, so a
    long path stays whole on its line.
    """
    err_console.print(Text.assemble(("error:", "bold red"), f" {exc.message}"), soft_wrap=True)
    if exc.fix:
        err_console.print(Text.assemble(("fix:", "dim"), f" {exc.fix}"), soft_wrap=True)


def _say_where(exc: BaseException | None) -> None:
    """``--traceback``: the way through the program of an error that has its words already.

    Places and names only: a message can quote the settings, and the words can leave that out on
    purpose.
    """
    chain: list[BaseException] = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    for error in reversed(chain):
        sys.stderr.write(f"{''.join(format_tb(error.__traceback__))}{type(error).__name__}\n")


def _excepthook(_exc_type: type[BaseException], exc: BaseException, _tb: object) -> None:
    """``--traceback``: an error that nobody foresaw, without keys and without variables."""
    sys.stderr.write(bug_report_cmd.redact_keys("".join(format_exception(exc))))


def _say_what_went_wrong(
    _exc_type: type[BaseException], exc: BaseException, _tb: object
) -> None:
    """An error that nobody foresaw: its first line, and the way to all of it."""
    said = bug_report_cmd.redact_keys("".join(format_exception_only(exc)))
    _report(
        SanctumError(
            said.partition("\n")[0],
            fix="this is a bug in sanctum. Run `sanctum --traceback ...` with the rest of your "
            "command, and report what it says",
        )
    )
