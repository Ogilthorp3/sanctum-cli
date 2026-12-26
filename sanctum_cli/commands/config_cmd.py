"""``sanctum config validate`` — schema-check ``instance.yaml``."""

from __future__ import annotations

import json
from typing import Annotated

import typer
from rich.console import Console

from sanctum_cli import config
from sanctum_cli.commands import chat

console = Console()


def notes(cfg: config.CliConfig) -> list[str]:
    """What is right for the schema, and does not do what it says."""
    said = [chat.two_providers(cfg)]
    if "ui" in cfg.model_fields_set:
        said.append("`cli.ui` changes nothing: no command reads it.")
    if "modules" in cfg.model_fields_set:
        said.append("`cli.modules` switches nothing off: no command reads it.")
    gemini = cfg.providers.gemini
    if gemini.endpoint != config.GeminiProvider().endpoint and "via" not in gemini.model_fields_set:
        said.append(
            "`cli.providers.gemini.endpoint` changes nothing without `via`. Add `via: direct` if your "
            "key may go to this address, or `via: proxy` for a program of yours."
        )
    for name in ("primary", "secondary"):
        store = getattr(cfg.cloud_backup, name, None)
        if store is not None and store.kind != "restic":
            said.append(
                f"`cli.cloud_backup.{name}.kind` is {store.kind}, but every backup command runs restic."
            )
    return [note for note in said if note]


def validate_command(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    """Validate the resolved instance config against the schema.

    Exit code 0 if valid, 5 (CONFIG_ERROR) with a precise pointer if not.
    The location of the file checked respects ``$SANCTUM_INSTANCE_FILE``.
    """
    target = config.instance_path()
    cfg = config.load(target)  # raises ConfigError if invalid

    if json_output:
        out = {
            "path": str(target),
            "ok": True,
            "instance": cfg.instance.model_dump(),
            "notes": notes(cfg.cli),
        }
        typer.echo(json.dumps(out, indent=2))
        return

    console.print(f"[green]✓[/] {target} valid")
    console.print(f"  instance: [bold]{cfg.instance.name}[/] (slug={cfg.instance.slug})")
    console.print(f"  default provider: {chat.usual_provider(cfg.cli)}")
    console.print(f"  routing rules:    {len(cfg.cli.routing.rules)}")
    console.print(f"  telemetry:        {'on' if cfg.cli.telemetry.enabled else 'off'}")
    for note in notes(cfg.cli):
        console.print(note, style="yellow", markup=False, highlight=False)
