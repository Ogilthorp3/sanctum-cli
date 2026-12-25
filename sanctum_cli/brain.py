"""The local brain, asked through the local proxy: 1 address, 1 certificate, 1 way to ask.

An open port does not prove that the brain can think. The model may still load, it may not fit
in memory, or the GPU code may not run on this macOS. So the install, the update and the
self-test ask 1 real, tiny question and wait for words. The proxy may not send this question to
another model, because then a cloud model would answer for a brain that is down.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from sanctum_cli import proxyd

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# The name of the local brain in the config of the proxy (``write_portable_proxyd_config``).
MODEL = "council-mlx"
SERVICE = "haus.sanctum.mlx"
QUESTION = "Answer with 1 word: are you ready?"
# The first start reads up to 16 GB from the disk and compiles the GPU code.
START_TIMEOUT_S = 300.0
SELF_TEST_TIMEOUT_S = 60.0
LOAD_TIMEOUT_S = 120.0
NOTICE_AFTER_S = 4.0
LOADING = "The local model is loading or thinking. The first answer can take some minutes."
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


def words_of(problem: Any) -> str:
    """The text of an ``error`` in the form of the OpenAI API.

    Our proxy writes its own for Claude Code: "ALL SEATS FAILED requested=... · last=WHY · double-esc
    or shrink context". Nobody else can use more of it than the reason.
    """
    said = str((problem.get("message") if isinstance(problem, dict) else None) or problem)
    if "ALL SEATS FAILED" in said and " · last=" in said:
        said = said.split(" · last=", 1)[1].split(" · double-esc", 1)[0]
    return said


def _error_of(response: httpx.Response) -> str:
    """The status and the words of an answer that is an error."""
    try:
        said = response.text
    except httpx.ResponseNotRead:
        said = ""
    with contextlib.suppress(ValueError, TypeError, KeyError):
        said = words_of(json.loads(said)["error"])
    return ": ".join(filter(None, (f"HTTP {response.status_code}", " ".join(said.split())[:300])))


def reason(exc: Exception) -> str:
    """Why a question got no answer. A server says it in its body, and httpx does not show that."""
    if isinstance(exc, httpx.HTTPStatusError):
        return _error_of(exc.response)
    return str(exc) or type(exc).__name__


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
        raise BrainError(f"the proxy answered with {_error_of(response)}")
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


def _is_on() -> bool:
    """launchd has the service of the brain. After ``sanctum haus stop`` it does not."""
    try:
        done = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{SERVICE}"],
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def is_starting(exc: Exception) -> bool:
    """The proxy or the brain does not listen yet, but launchd is there to start it."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (502, 503, 504) and _is_on()
    return isinstance(exc, httpx.ConnectError) and "CERTIFICATE" not in str(exc) and _is_on()


# The proxy says 503 for every silence, also after a timeout. Only these words of it prove that no
# model has begun: nobody listens at the address of a brain on this Mac, or it still loads its model.
# A brain that takes a question opens its answer before it works, so a later crash is no 503.
_NOT_BEGUN = ("error sending request for url (https://127.0.0.1:", "model_warming")


def _nobody_has_begun(exc: httpx.HTTPError) -> bool:
    """No model has worked on the question, so it may go out again."""
    return isinstance(exc, httpx.ConnectError) or any(words in reason(exc) for words in _NOT_BEGUN)


@contextlib.contextmanager
def _say_that_it_takes_a_while(line: str) -> Iterator[None]:
    """After some seconds without a word. A program that reads the output gets no such line."""
    if not sys.stderr.isatty():
        yield
        return
    notice = threading.Timer(NOTICE_AFTER_S, lambda: print(line, file=sys.stderr, flush=True))
    notice.daemon = True
    notice.start()
    try:
        yield
    finally:
        notice.cancel()


def with_a_notice(ask: Callable[[], Iterator[str]], line: str) -> Iterator[str]:
    """The words that ``ask`` brings, and ``line`` on the screen when the first takes some seconds."""
    with _say_that_it_takes_a_while(line):
        words = iter(ask())
        first = next(words, None)
    if first is not None:
        yield first
        yield from words


def patiently(ask_once: Callable[[], Iterator[str]]) -> Iterator[str]:
    """The answer that ``ask_once`` brings, word by word.

    After a start of the Mac the model needs a while to load, and until then nothing answers. So
    that refusal is not the end: it waits for the brain, and asks 1 more time. Every other refusal
    is the end: a model has maybe worked on the question, and a second one costs time or money.
    """
    with _say_that_it_takes_a_while(LOADING):
        words = ask_once()
        try:
            first = next(words, None)
        except httpx.HTTPError as exc:
            if not (_nobody_has_begun(exc) and is_starting(exc)):
                raise
            wait_for_answer(timeout_s=LOAD_TIMEOUT_S)
            words = ask_once()
            first = next(words, None)
    if first is not None:
        yield first
        yield from words
