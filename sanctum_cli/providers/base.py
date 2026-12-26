"""Provider abstraction.

A Provider is a pluggable model backend. The router picks one per
request based on intent, attachments, and config; the chosen Provider
handles the actual chat/vision/code call.

The interface is **synchronous and generator-based** in v0.2 — each
``chat()`` returns an iterator of text chunks. Async streaming is on
the v1.0 roadmap once the surface is stable.
"""

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Flag, auto
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator
    from decimal import Decimal
    from pathlib import Path

    import httpx


CONNECT_TIMEOUT_S = 5.0


def connect_timeout(seconds: float) -> float:
    """An answer can take minutes, a connection can not: the next model waits for the end of it."""
    return min(float(seconds), CONNECT_TIMEOUT_S)


class Capability(Flag):
    """What a provider can do. Combined as bitflags."""

    NONE = 0
    CHAT = auto()
    VISION = auto()
    TOOLS = auto()
    STREAMING = auto()
    THINKING = auto()


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """One-shot view of a provider's reachability and quota."""

    ok: bool
    latency_ms: int | None
    quota_remaining: int | None
    detail: str | None


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts for a single completed request."""

    tokens_in: int
    tokens_out: int


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file attached to a multimodal Message. ``data`` overrides ``path``
    if both are set (used by tests + memory-resident inputs)."""

    kind: Literal["image", "video", "file"]
    path: Path
    mime_type: str = "application/octet-stream"
    data: bytes | None = None

    def read_bytes(self) -> bytes:
        if self.data is not None:
            return self.data
        return self.path.read_bytes()


@dataclass(frozen=True, slots=True)
class Message:
    """One turn in a chat.

    ``attachments`` are the pictures of ``sanctum vision``. Only Gemini sends them. The other
    providers send the text alone.
    """

    role: Literal["user", "assistant", "system"]
    content: str
    attachments: tuple[Attachment, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class ChatOpts:
    """Per-call dispatch options."""

    stream: bool = True
    max_tokens: int | None = None
    temperature: float | None = None


#: Why an answer ended early: in the words of the OpenAI API, and in the words that we use.
ENDED_EARLY = {"length": "max_tokens", "content_filter": "refusal"}

#: What to say about an answer of the local brain that is not complete, and what helps.
UNFINISHED = {
    "max_tokens": (
        "The answer stops there because it reached its limit.",
        "Ask for 1 part at a time.",
    ),
    "timeout": (
        "The answer is not complete: the brain works at most 15 minutes on 1 answer.",
        "Ask for 1 part at a time.",
    ),
    "broke off": ("The answer is not complete: the brain broke it off.", "Ask again."),
}

_WRONG_KEY = (
    "AuthenticationError",
    "authentication_error",
    "API key not valid",
    "API Key not found",
    "API key expired",
    "reported as leaked",
    "401 UNAUTHENTICATED",  # Google, for a key that begins with "AQ."
)


def is_key_problem(problem: str) -> bool:
    """Anthropic or Google does not accept the API key."""
    return any(sign in problem for sign in _WRONG_KEY)


def without_the_key(said: str, key: str | None) -> str:
    """An error as the user may see it: a company, or a gateway, can quote the ``key``.

    Call it before you cut the text, because nobody finds the half of a key. A word of less than
    16 characters is no key, and it can be a part of the reason.
    """
    return said.replace(key, "<your key>") if key and len(key) > 15 else said


#: The classes of an error when nobody is there. The SDKs of the companies bring httpx2 along, a
#: second httpx with the same names, so the name counts and not the class.
_NOBODY_THERE = frozenset(
    {"TimeoutException", "NetworkError", "ProxyError", "RemoteProtocolError", "ConnectionError"}
)
#: What Anthropic calls a fault of its own. It can also come inside an answer that began with 200.
_THEIR_FAULT = frozenset({"api_error", "overloaded_error", "timeout_error"})


def is_outage(exc: BaseException | None) -> bool:
    """The company does not answer: no network, nobody at its address, or a fault of its servers.

    A key that it refuses, an empty account or a wrong setting is no outage: the user can repair it.
    """
    while exc is not None:
        codes = (getattr(exc, "code", 0), getattr(getattr(exc, "response", None), "status_code", 0))
        if any(isinstance(code, int) and code >= 500 for code in codes):
            return True
        if getattr(exc, "type", None) in _THEIR_FAULT:
            return True
        if not _NOBODY_THERE.isdisjoint(cls.__name__ for cls in type(exc).__mro__):
            return True
        exc = exc.__cause__
    return False


def lines_of(response: httpx.Response) -> Iterator[str]:
    """The lines of a streamed answer.

    ``httpx.Response.iter_lines`` also ends a line at U+2028 or U+0085. A model can write these
    characters, and then that piece of its answer was lost.
    """
    rest = b""
    for piece in response.iter_bytes():
        *lines, rest = (rest + piece).split(b"\n")
        yield from (line.decode("utf-8", "replace").rstrip("\r") for line in lines)
    yield rest.decode("utf-8", "replace").rstrip("\r")


class Provider(ABC):
    """Interface every provider must implement.

    The router does not look at ``capabilities``: ``sanctum vision`` names its provider itself.
    """

    name: str
    capabilities: Capability
    #: Why the last answer ended early: ``max_tokens``, ``refusal``, ``timeout``, ``broke off``, or
    #: another word of the server.
    stop_reason: str | None = None

    @abstractmethod
    def chat(self, messages: list[Message], opts: ChatOpts) -> Iterator[str]:
        """Yield response text chunks. Returns immediately if ``opts.stream``
        is False — yields a single full chunk in that case so callers don't
        branch on streaming mode."""

    @abstractmethod
    def health(self) -> HealthSnapshot:
        """Single round-trip probe. Bounded by the provider's timeout config.

        Must never raise — failures populate ``ok=False`` with a ``detail``."""

    @abstractmethod
    def cost(self, usage: Usage) -> Decimal:
        """USD cost for a given usage, computed locally — no network call."""

    def close(self) -> None:
        """Release any network client held by the provider. Safe to call more
        than once and safe to skip. Prevents leaked sockets when a provider is
        built for a one-off probe (e.g. ``doctor``/status health checks) and
        then discarded — otherwise the pooled httpx connection lingers to GC."""
        for attr in ("_http", "_client"):
            client = getattr(self, attr, None)
            close = getattr(client, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
