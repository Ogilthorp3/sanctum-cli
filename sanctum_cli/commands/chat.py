"""``sanctum chat "..."`` — first dispatch through the router.

Streams the response chunk-by-chunk to stdout so the operator sees
the model thinking. Telemetry Span captures provider, route rule, and
duration; error events go to the same JSONL.

Attachment-aware routing lands in v0.3 (vision/code subcommands lift
hints up; this v0.2 chat is text-only).
"""

from __future__ import annotations

import sys
from pathlib import Path  # noqa: TC003 - Typer evaluates the annotation at decoration time
from typing import Annotated, Literal, cast

import typer

from sanctum_cli import config, telemetry
from sanctum_cli.commands import haus_cmd
from sanctum_cli.errors import ProviderError, UserError
from sanctum_cli.haus import haus_required
from sanctum_cli.providers import ChatOpts, Message, make_provider
from sanctum_cli.router import Flags, Intent, route

ProviderName = Literal["claude", "gemini", "mlx_local"]
_VALID = frozenset({"claude", "gemini", "mlx_local"})


def chat_command(
    prompt: Annotated[str | None, typer.Argument(help="Prompt text. Omit to read from stdin.")] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            "-p",
            help="Force a provider: claude | gemini | mlx_local. Skips routing.",
        ),
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Read prompt from a file."),
    ] = None,
    no_stream: Annotated[
        bool, typer.Option("--no-stream", help="Wait for full response before printing.")
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens", "-t", help="Cap response length (default: provider config max).", min=1
        ),
    ] = None,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature 0.0..2.0.", min=0.0, max=2.0),
    ] = None,
) -> None:
    """Send a prompt; the router picks the model unless ``--provider`` overrides."""
    haus_required("council")
    text = _resolve_prompt(prompt, file)
    cfg = config.load()

    decision = route(
        Intent(kind="chat"),
        attachments=[],
        flags=Flags(provider=_validate_provider(provider)),
        cfg=cfg.cli,
        local_brain=haus_cmd.is_rust_suite_installed(),
    )

    if provider is not None and provider not in {"claude", "gemini", "mlx_local"}:
        msg = f"unknown provider: {provider!r} (expected: claude, gemini, mlx_local)"
        raise UserError(msg)

    p = make_provider(decision.provider, cfg.cli.providers)
    opts = ChatOpts(stream=not no_stream, max_tokens=max_tokens, temperature=temperature)
    messages = [Message(role="user", content=text)]

    with telemetry.Span(cfg.cli.telemetry, command="chat") as span:
        span.set(
            provider=decision.provider,
            route_rule=decision.rule,
            intent="chat",
            prompt=text,
        )
        said_something = False
        try:
            for chunk in p.chat(messages, opts):
                said_something = True
                sys.stdout.write(chunk)
                sys.stdout.flush()
        except Exception as exc:
            msg = f"{decision.provider} call failed: {type(exc).__name__}: {exc}"
            raise ProviderError(msg, fix=_next_step(decision.provider, msg)) from exc
        if not said_something:
            msg = f"{decision.provider} gave an empty answer"
            raise ProviderError(msg, fix=_next_step(decision.provider, msg))

    sys.stdout.write("\n")
    sys.stdout.flush()


def _next_step(provider: str, problem: str) -> str:
    """What the user can do about ``problem``."""
    if provider != "mlx_local":
        return "run `sanctum doctor` to probe provider health"
    if haus_cmd.is_rust_suite_installed() and not haus_cmd.has_local_model(haus_cmd.load_rust_state()):
        return "there is no model on this Mac yet, and `sanctum haus install` downloads it"
    if "CERTIFICATE_VERIFY_FAILED" not in problem:
        return (
            "start the local brain with `sanctum haus start`, "
            "then check it with `sanctum self-test --only yoda`"
        )
    if haus_cmd.is_operator_haus() or haus_cmd.is_fleet_satellite_or_pinned():
        return "check the certificates in ~/.sanctum/certs"  # Sanctum did not make these
    return (
        "the certificates in ~/.sanctum/certs are too old or do not belong together. Move that "
        "folder to another place, then run `sanctum haus install`, which makes new ones"
    )


def _resolve_prompt(prompt: str | None, file: Path | None) -> str:
    if prompt and file:
        msg = "pass either a positional prompt or --file, not both"
        raise UserError(msg)
    if file is not None:
        try:
            return file.read_text(encoding="utf-8")
        except OSError as exc:
            msg = f"cannot read --file {file}: {exc}"
            raise UserError(msg, fix="check the path and permissions") from exc
    if prompt is not None:
        return prompt
    if sys.stdin.isatty():
        msg = "no prompt provided"
        raise UserError(msg, fix='pass a prompt: sanctum chat "..."  (or pipe text on stdin)')
    return sys.stdin.read()


def _validate_provider(name: str | None) -> ProviderName | None:
    if name is None:
        return None
    if name not in _VALID:
        msg = f"unknown provider: {name!r} (expected: claude, gemini, mlx_local)"
        raise UserError(msg)
    return cast("ProviderName", name)
