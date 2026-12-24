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

from sanctum_cli import brain, config, haus, proxyd, telemetry
from sanctum_cli.commands import haus_cmd
from sanctum_cli.errors import LocalError, ProviderError, UserError
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.providers import ChatOpts, Message, is_key_problem, make_provider
from sanctum_cli.router import Decision, Flags, Intent, route

ProviderName = Literal["claude", "gemini", "mlx_local"]
_VALID = frozenset({"claude", "gemini", "mlx_local"})
_SET_UP: dict[str, tuple[str, str]] = {
    "claude": ("Claude", "`sanctum onboard` asks for your Anthropic API key"),
    "gemini": ("Gemini", "`sanctum onboard` asks for your Google API key"),
}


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
    wanted = _validate_provider(provider)
    engine = haus.is_present("council")
    if not engine and not config.instance_path().exists():
        raise _no_model(wanted)  # the first thing that somebody types on a new Mac
    cfg = config.load()
    decision = decide(cfg.cli, wanted)
    if not engine and not _is_set_up_by_the_user(decision.provider, cfg.cli):
        if config.instance_role() == "satellite":
            haus.haus_required("council")
        raise _no_model(wanted)
    text = _resolve_prompt(prompt, file)

    try:
        p = make_provider(decision.provider, cfg.cli.providers)
    except KeychainEntryMissingError as exc:
        fix = _next_step(decision.provider, exc.message, cfg.cli)
        raise LocalError(exc.message, fix=fix) from exc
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
            if _goes_through_the_proxy(decision.provider, cfg.cli):
                answer = brain.patiently(lambda: p.chat(messages, opts))
            else:
                words = iter(p.chat(messages, opts))
                answer = brain.with_a_notice(words, f"{decision.provider} is thinking.")
            for chunk in answer:
                said_something = True
                sys.stdout.write(chunk)
                sys.stdout.flush()
        except Exception as exc:
            msg = f"{decision.provider} call failed: {type(exc).__name__}: {exc}"
            raise ProviderError(msg, fix=_next_step(decision.provider, msg, cfg.cli)) from exc
        ended = p.stop_reason
        if ended == "refusal":
            msg = f"{decision.provider} declined to answer this question"
            raise ProviderError(msg, fix="ask it in other words, or ask another model")
        if ended == "max_tokens" and not said_something:
            msg = f"{decision.provider} reached the limit while it was still thinking"
            raise ProviderError(msg, fix="give a higher `--max-tokens`, or leave it out")
        if not said_something:
            msg = f"{decision.provider} gave an empty answer"
            raise ProviderError(msg, fix=_next_step(decision.provider, msg, cfg.cli))

    sys.stdout.write("\n")
    sys.stdout.flush()
    if ended == "max_tokens":
        print(
            "The answer stops there because it reached the limit. "
            "`--max-tokens` with a higher number allows more.",
            file=sys.stderr,
        )


def decide(cfg: config.CliConfig, wanted: ProviderName | None = None) -> Decision:
    """Which model answers ``sanctum chat``, and why."""
    return route(
        Intent(kind="chat"),
        attachments=[],
        flags=Flags(provider=wanted),
        cfg=cfg,
        local_brain=haus_cmd.is_rust_suite_installed(),
    )


def who_answers(cfg: config.CliConfig) -> ProviderName | None:
    """The provider that a plain ``sanctum chat`` asks. ``None`` when there is no model yet."""
    provider = decide(cfg).provider
    ready = haus.is_present("council") or _is_set_up_by_the_user(provider, cfg)
    return provider if ready else None


def _goes_through_the_proxy(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """The model of Sanctum answers, not another server that the user named in the settings."""
    endpoint = cfg.providers.mlx_local.endpoint.rstrip("/")
    return provider == "mlx_local" and endpoint == proxyd.base_url()


def _is_set_up_by_the_user(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """The settings name this provider, and it answers without the engine of Sanctum."""
    return provider in cfg.providers.model_fields_set and not _goes_through_the_proxy(provider, cfg)


def _no_model(wanted: ProviderName | None) -> UserError:
    if wanted in _SET_UP:
        name, step = _SET_UP[wanted]
        return UserError(f"{name} is not set up on this Mac", fix=step)
    return UserError(
        "there is no model on this Mac yet",
        fix="`sanctum haus install` downloads one (Apple Silicon, 16 GB of memory or more). "
        "Or use your own API key: `sanctum onboard`",
    )


def _next_step(provider: ProviderName, problem: str, cfg: config.CliConfig) -> str:
    """What the user can do about ``problem``."""
    if provider in _SET_UP:
        no_key = "Keychain entry missing" in problem or is_key_problem(problem)
        if provider not in cfg.providers.model_fields_set or no_key:
            return _SET_UP[provider][1]
        if "NotFoundError" in problem:
            return (
                "this model does not exist any more: run `sanctum update`, and remove a `model` "
                f"that stands under `cli.providers.{provider}` in ~/.sanctum/instance.yaml"
            )
        if "temperature" in problem:
            return "leave `--temperature` out: this model does not take it"
        if "credit balance" in problem or "billing_error" in problem:
            return "add credit to your account: https://platform.claude.com/settings/billing"
        return "run `sanctum doctor` to probe provider health"
    named_by_the_user = haus_cmd.has_daily_upkeep() and not haus_cmd.is_rust_suite_installed()
    if named_by_the_user or not _goes_through_the_proxy(provider, cfg):
        return f"check that the server at {cfg.providers.mlx_local.endpoint} runs"
    if haus_cmd.is_rust_suite_installed() and not haus_cmd.has_local_model(haus_cmd.load_rust_state()):
        return "there is no model on this Mac yet, and `sanctum haus install` downloads it"
    if "'413 " in problem:
        return (
            "this text is too long for the model on this Mac, which takes about 24,000 words. "
            "Give it a shorter one, or ask Claude or Gemini with your own key"
        )
    if "BrainError" in problem:  # launchd runs it, and a start would begin the load again
        return (
            "the model may still be loading. Ask again in some minutes. No answer then? "
            "`sanctum haus start` starts it again"
        )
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
        except UnicodeDecodeError as exc:
            msg = f"{file} is not a text file"
            raise UserError(msg, fix="`--file` takes plain text. Save the file as text first") from exc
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
