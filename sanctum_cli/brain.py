"""The local brain, asked through the local proxy: 1 address, 1 certificate, 1 way to ask.

An open port does not prove that the brain can think. The model may still load, it may not fit
in memory, or the GPU code may not run on this macOS. So the install, the update and the
self-test ask 1 real, tiny question and wait for words. The proxy may not send this question to
another model, because then a cloud model would answer for a brain that is down.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from sanctum_cli import proxyd

# The name of the local brain in the config of the proxy (``write_portable_proxyd_config``).
MODEL = "council-mlx"
QUESTION = "Answer with 1 word: are you ready?"
# The first start reads up to 16 GB from the disk and compiles the GPU code.
START_TIMEOUT_S = 300.0
SELF_TEST_TIMEOUT_S = 60.0
WAITING = "Asking the local brain 1 question. Its first answer can take some minutes…"
NEXT_STEPS = (
    "What to do next:\n"
    "  1. Read the end of its log:  [cyan]tail -50 ~/.sanctum/logs/sanctum-mlx.log[/]\n"
    "  2. Start it again:           [cyan]sanctum haus start[/]\n"
    "  3. Ask it again:             [cyan]sanctum self-test --only yoda[/]\n"
    "Still no answer? [cyan]sanctum bug-report[/] collects what we need to help."
)


class BrainError(RuntimeError):
    """The local brain gave no answer. The text says why, for the user."""


@dataclass(frozen=True)
class Answer:
    text: str
    seconds: float


def chat_url() -> str:
    return f"{proxyd.base_url()}/v1/chat/completions"


def headers() -> dict[str, str]:
    """The proxy listens on this Mac only, and any bearer token is good there."""
    return {"Authorization": "Bearer sanctum-local"}


def _said_something(body: Any) -> str | None:
    """The words of the answer, ``""`` for tokens without words, ``None`` for no answer."""
    try:
        message = body["choices"][0]["message"]
        for field in ("content", "reasoning_content", "reasoning"):
            text = message.get(field)
            if isinstance(text, str) and text.strip():
                return text.strip()
        # A model that thinks first can use up a tiny budget before the first visible word.
        return "" if int((body.get("usage") or {}).get("completion_tokens") or 0) > 0 else None
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None


def ask(*, timeout_s: float, transport: httpx.BaseTransport | None = None) -> Answer:
    """Ask the local brain 1 tiny question. Raises :class:`BrainError` when no words come back."""
    started = time.monotonic()
    try:
        with httpx.Client(
            timeout=timeout_s, verify=proxyd.verify(), transport=transport, trust_env=False
        ) as client:
            response = client.post(
                chat_url(),
                headers={**headers(), "x-sanctum-no-fallback": "1"},
                json={
                    "model": MODEL,
                    "max_tokens": 32,
                    "temperature": 0,
                    "messages": [{"role": "user", "content": QUESTION}],
                },
            )
    except httpx.TimeoutException as exc:
        raise BrainError(f"no answer within {timeout_s:.0f} seconds") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise BrainError(
            f"the proxy at {proxyd.base_url()} did not answer "
            f"({proxyd.describe_transport_error(exc)})"
        ) from exc
    if response.status_code != 200:
        said = " ".join(response.text.split())[:200]
        raise BrainError(f"the proxy answered with HTTP {response.status_code}: {said}")
    try:
        text = _said_something(response.json())
    except ValueError:
        text = None
    if text is None:
        raise BrainError("the answer was empty")
    return Answer(text=text, seconds=time.monotonic() - started)


def wait_for_answer(
    *, timeout_s: float, pause_s: float = 3.0, transport: httpx.BaseTransport | None = None
) -> Answer:
    """Ask again until the brain answers or ``timeout_s`` is over."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return ask(timeout_s=max(1.0, deadline - time.monotonic()), transport=transport)
        except BrainError:
            if time.monotonic() + pause_s >= deadline:
                raise
        time.sleep(pause_s)
