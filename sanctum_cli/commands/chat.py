"""``sanctum chat "..."`` — first dispatch through the router.

Streams the response chunk-by-chunk to stdout so the operator sees
the model thinking. Telemetry Span captures provider, route rule, and
duration; error events go to the same JSONL.

Attachment-aware routing lands in v0.3 (vision/code subcommands lift
hints up; this v0.2 chat is text-only).
"""

from __future__ import annotations

import contextlib
import os
import select
import stat
import sys
from pathlib import Path  # noqa: TC003 - Typer evaluates the annotation at decoration time
from typing import TYPE_CHECKING, Annotated, Literal, cast

import typer

from sanctum_cli import brain, config, haus, proxyd, telemetry
from sanctum_cli.commands import haus_cmd
from sanctum_cli.errors import LocalError, ProviderError, UserError, not_plain_text, plain_text
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.providers import ChatOpts, Message, is_key_problem, is_outage, make_provider
from sanctum_cli.providers.base import without_the_key
from sanctum_cli.router import Decision, Flags, Intent, route, usual

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sanctum_cli.providers import Provider

ProviderName = Literal["claude", "gemini", "mlx_local"]
_VALID = frozenset({"claude", "gemini", "mlx_local"})
_SET_UP: dict[str, tuple[str, str]] = {
    "claude": ("Claude", "`sanctum onboard` asks for your Anthropic API key"),
    "gemini": ("Gemini", "`sanctum onboard` asks for your Google API key"),
}
#: Why an answer stops early, when it is good up to there.
_STOPS_THERE = {
    "max_tokens": "it reached the limit. `--max-tokens` with a higher number allows more.",
    "model_context_window_exceeded": "your text and the answer together are too long for the model.",
}
_TOO_LONG = (
    "prompt is too long",  # Anthropic
    "request_too_large",
    "exceeds the maximum number of tokens",  # Google
)
#: So long can a slow command in front of the pipe need for its first word.
_PIPE_WAIT_S = 3.0


class OutageError(ProviderError):
    """Nobody answers at the provider, and no word of an answer came."""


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

    p = open_provider(decision.provider, cfg.cli)
    opts = ChatOpts(stream=not no_stream, max_tokens=max_tokens, temperature=temperature)
    messages = [Message(role="user", content=text)]

    with telemetry.Span(cfg.cli.telemetry, command="chat") as span:
        span.set(
            provider=decision.provider,
            route_rule=decision.rule,
            intent="chat",
            prompt=text,
        )
        try:
            _ask(decision.provider, p, messages, opts, cfg.cli)
        except OutageError as exc:
            if not _the_brain_steps_in(decision, cfg.cli):
                raise
            who, why = _SET_UP[decision.provider][0], _why(p, cast("Exception", exc.__cause__))
            print(
                f"{who} does not answer ({' '.join(why.split())[:160]}). "
                "The question goes to your local model instead.",
                file=sys.stderr,
            )
            span.set(provider="mlx_local", route_rule=f"outage.{decision.provider}")
            _ask("mlx_local", open_provider("mlx_local", cfg.cli), messages, opts, cfg.cli)


def _ask(
    name: ProviderName, p: Provider, messages: list[Message], opts: ChatOpts, cfg: config.CliConfig
) -> None:
    if _goes_through_the_proxy(name, cfg):
        answer = brain.patiently(lambda: p.chat(messages, opts))
    else:
        answer = brain.with_a_notice(lambda: p.chat(messages, opts), f"{name} is thinking.")
    say(name, p, answer, cfg)


def _the_brain_steps_in(decision: Decision, cfg: config.CliConfig) -> bool:
    """The usual company is away: may the brain on this Mac answer in its place?

    Not for a provider that the user named for this 1 question. And only our own brain may:
    another server, or another seat of the proxy, can belong to a company.
    """
    named_now = decision.rule.startswith(("flag.", "env.", "intent."))
    return (
        not named_now
        and decision.provider != "mlx_local"
        and not _nobody_set_it_up(decision.provider, cfg)
        and _goes_through_the_proxy("mlx_local", cfg)
        and haus_cmd.answers_on_this_mac(cfg.providers.mlx_local.model)
        and is_ready("mlx_local", cfg)
    )


def open_provider(name: ProviderName, cfg: config.CliConfig) -> Provider:
    try:
        return make_provider(name, cfg.providers)
    except KeychainEntryMissingError as exc:
        raise LocalError(exc.message, fix=_next_step(name, exc.message, cfg)) from exc


def say(name: ProviderName, p: Provider, answer: Iterator[str], cfg: config.CliConfig) -> None:
    """Print the answer as it comes, and say so when it is not complete."""
    said_something = False
    try:
        for chunk in answer:
            said_something = True
            sys.stdout.write(chunk)
            sys.stdout.flush()
        _end_the_line(said_something)
    except BrokenPipeError:  # `sanctum chat ... | head -1` has what it wants
        _nobody_reads()
        return
    except Exception as exc:
        _end_the_line(said_something)
        msg = f"{name} call failed: {type(exc).__name__}: {_why(p, exc)}"
        if is_outage(exc) and not said_something:
            raise OutageError(msg, fix=_next_step(name, msg, cfg)) from exc
        raise ProviderError(msg, fix=_next_step(name, msg, cfg)) from exc
    ended = p.stop_reason or ""
    if ended == "refusal":
        msg = f"{name} declined to answer this question"
        raise ProviderError(msg, fix="ask it in other words, or ask another model")
    if ended == "timeout":
        msg = "the answer is not complete: the local brain works at most 15 minutes on 1 answer"
        raise ProviderError(msg, fix="ask for 1 part at a time")
    if ended == "broke off":
        msg = "the answer is not complete: the local brain broke it off"
        raise ProviderError(msg, fix="ask again. `sanctum self-test --only yoda` checks the brain")
    if ended == "max_tokens" and not said_something:
        msg = f"{name} reached the limit while it was still thinking"
        raise ProviderError(msg, fix="give a higher `--max-tokens`, or leave it out")
    if not said_something:
        msg = f"{name} gave an empty answer"
        raise ProviderError(msg, fix=_next_step(name, msg, cfg))
    if ended in _STOPS_THERE:
        print(f"The answer stops there because {_STOPS_THERE[ended]}", file=sys.stderr)


def _why(p: Provider, exc: Exception) -> str:
    """The reason of an error. A company, or a gateway, can quote the key in it."""
    return without_the_key(brain.reason(exc), getattr(p, "_api_key", None))


def _end_the_line(said_something: bool) -> None:
    if said_something:
        sys.stdout.write("\n")
        sys.stdout.flush()


def _nobody_reads() -> None:
    """Python writes the rest of its output at the end, and complains when nobody takes it."""
    with contextlib.suppress(OSError, ValueError):
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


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
    return provider if is_ready(provider, cfg) else None


def usual_provider(cfg: config.CliConfig) -> ProviderName:
    """Who answers by the settings. A choice for 1 shell or a routing rule does not count."""
    return usual(cfg, local_brain=haus_cmd.is_rust_suite_installed()).provider


def two_providers(cfg: config.CliConfig) -> str:
    """What to say when the settings name 2 providers for the same questions, else ""."""
    wins, other = cfg.routing.fallback, cfg.default_provider
    named = cfg.routing.model_fields_set | cfg.model_fields_set
    if wins == other or not named >= {"fallback", "default_provider"}:
        return ""
    return (
        f"Your settings name 2 providers. `cli.routing.fallback` ({wins}) wins over "
        f"`cli.default_provider` ({other}). To change that, open {config.instance_path()} and write "
        "the one that you want in both places."
    )


def is_ready(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """The user set it up, or this Mac has the engine. The brain of our suite needs its model too."""
    if _is_set_up_by_the_user(provider, cfg):
        return True
    needs_a_model = provider == "mlx_local" and haus_cmd.is_rust_suite_installed()
    return haus.is_present("council") and (
        not needs_a_model or haus_cmd.has_local_model(haus_cmd.load_rust_state())
    )


def _goes_through_the_proxy(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """The model of Sanctum answers, not another server that the user named in the settings."""
    endpoint = cfg.providers.mlx_local.endpoint.rstrip("/")
    return provider == "mlx_local" and endpoint == proxyd.base_url()


def _is_set_up_by_the_user(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """The settings name this provider, and it answers without the engine of Sanctum."""
    return provider in cfg.providers.model_fields_set and not _goes_through_the_proxy(provider, cfg)


def _nobody_set_it_up(provider: ProviderName, cfg: config.CliConfig) -> bool:
    """Without settings, Claude means a proxy on this Mac, and nobody set one up."""
    return provider == "claude" and provider not in cfg.providers.model_fields_set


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
        if no_key or _nobody_set_it_up(provider, cfg):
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
        if "ClientError: 402" in problem or "prepayment credits" in problem:
            return "add credit to your account: https://ai.studio/projects"
        if any(sign in problem for sign in _TOO_LONG):
            return "this text is too long for the model. Give it a shorter one"
        return "run `sanctum doctor` to probe provider health"
    named_by_the_user = haus_cmd.has_daily_upkeep() and not haus_cmd.is_rust_suite_installed()
    if named_by_the_user or not _goes_through_the_proxy(provider, cfg):
        return f"check that the server at {cfg.providers.mlx_local.endpoint} runs, and read its log"
    return haus_cmd.next_step_of_the_brain(problem)


def _resolve_prompt(prompt: str | None, file: Path | None) -> str:
    whole = whole_text(prompt, file)
    if not whole.strip():
        msg = "no prompt provided"
        raise UserError(msg, fix='pass a prompt: sanctum chat "..."  (or pipe text on stdin)')
    return whole


def whole_text(
    prompt: str | None,
    file: Path | None = None,
    *,
    for_a_slow_command: str = "add `-f /dev/stdin`, which waits",
) -> str:
    """The text of ``--file`` or of a pipe, and after it the question.

    ``sanctum council`` and ``sanctum brainstorm`` take a text along in the same way.
    """
    text = ""
    if file is not None:
        text = _text_of(file)
    elif (prompt is None and sys.stdin and not sys.stdin.isatty()) or _text_comes_along(
        for_a_slow_command
    ):
        try:
            text = sys.stdin.read(1)
            if prompt is not None and text:  # before the rest: that can take long
                typer.echo(
                    "The text from the pipe goes along with the question. "
                    "In a loop, write `< /dev/null` after the question.",
                    err=True,
                )
            text += sys.stdin.read()
        except UnicodeDecodeError as exc:
            raise not_plain_text("the text from the pipe") from exc
    return plain_text("\n\n".join(part for part in (text, prompt) if part))


def _text_of(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise not_plain_text(str(file)) from exc
    except OSError as exc:
        msg = f"cannot read --file {file}: {exc}"
        raise UserError(msg, fix="check the path and permissions") from exc


def _text_comes_along(for_a_slow_command: str) -> bool:
    """True for ``cat notes.txt | sanctum chat "Sum this up"``.

    A pipe can stay open and silent: over ssh, or in a script. That is no text. And the list of
    ``while read -r line; do sanctum chat "$line"; done < list.txt`` belongs to the loop. For
    ``cat list.txt | while read ...`` nothing shows that, so the first question takes the list along.
    """
    try:
        stdin = sys.stdin.fileno()
        mode = os.fstat(stdin).st_mode
        if stat.S_ISREG(mode):
            return os.lseek(stdin, 0, os.SEEK_CUR) == 0
        if not stat.S_ISFIFO(mode):
            return False
        ready, _, _ = select.select([stdin], [], [], _PIPE_WAIT_S)
    except (AttributeError, OSError, ValueError):  # a program without stdin
        return False
    if not ready:
        typer.echo(
            f"Nothing came through the pipe in {_PIPE_WAIT_S:.0f} seconds. The question goes without it. "
            f"For a slow command, {for_a_slow_command}.",
            err=True,
        )
    return bool(ready)


def _validate_provider(name: str | None) -> ProviderName | None:
    if name is None:
        return None
    if name not in _VALID:
        msg = f"unknown provider: {name!r} (expected: claude, gemini, mlx_local)"
        raise UserError(msg)
    return cast("ProviderName", name)
