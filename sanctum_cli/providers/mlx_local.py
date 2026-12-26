"""MlxLocalProvider talks to the local brain through the local proxy, or to any other
server with the OpenAI API. Auto-attaches local bearer token on loopback when present."""

from __future__ import annotations

import contextlib
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from sanctum_cli import brain, proxyd
from sanctum_cli.providers.base import (
    ENDED_EARLY,
    Capability,
    ChatOpts,
    HealthSnapshot,
    Message,
    Provider,
    Usage,
    connect_timeout,
    lines_of,
)

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterator

    from sanctum_cli.config import MlxLocalProvider as MlxLocalProviderConfig


HEALTH_TIMEOUT_S = 2.0
HEALTH_ANSWER_TIMEOUT_S = 10.0
# Without a limit in the question, the local brain stops after 2,048 tokens, about 1,500 words.
MAX_TOKENS = 8192
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _resolve_bearer_token(endpoint: str) -> str | None:
    """Resolve optional bearer token for ``sanctum-server``.

    Checks ``COUNCIL_API_KEY`` / ``SANCTUM_SERVER_TOKEN`` first. Falls back to
    ``~/.sanctum/secrets/council-mlx.token`` strictly when ``endpoint`` targets a
    loopback host so local credentials are never sent off-box.
    """
    for env_key in ("COUNCIL_API_KEY", "SANCTUM_SERVER_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    host = (urlparse(endpoint).hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    token_path = Path.home() / ".sanctum" / "secrets" / "council-mlx.token"
    try:
        if token_path.is_file():
            tok = token_path.read_text(encoding="utf-8").strip()
            if tok:
                return tok
    except OSError:
        return None
    return None


class ServerError(RuntimeError):
    """What the user's own server says about a fault, in place of the rest of its answer."""


def _why_it_broke_off(problem: Any) -> str:
    """The engine stops in the middle after 15 minutes, or after a fault of the GPU."""
    said = problem.get("type") if isinstance(problem, dict) else None
    return "timeout" if said == "timeout" else "broke off"


class MlxLocalProvider(Provider):
    name = "mlx_local"
    capabilities = Capability.CHAT | Capability.STREAMING

    def __init__(self, cfg: MlxLocalProviderConfig) -> None:
        self._cfg = cfg
        verify: ssl.SSLContext | bool = True
        headers: dict[str, str] = {}
        self.model = cfg.model
        is_proxy = self.is_proxy = cfg.endpoint.rstrip("/") == proxyd.base_url()
        if is_proxy:
            # "Local" is a promise: without this header the proxy may ask a cloud model.
            headers = {**brain.headers(), "x-sanctum-no-fallback": "1"}
            # The proxy has a certificate that this Mac made itself. When it is not there, the
            # normal check stays on, so a call can fail but is never unchecked.
            with contextlib.suppress(OSError):
                verify = proxyd.verify()
        elif token := _resolve_bearer_token(cfg.endpoint):
            headers = {"Authorization": f"Bearer {token}"}
        self._client = httpx.Client(
            base_url=cfg.endpoint,
            timeout=httpx.Timeout(float(cfg.timeout_s), connect=connect_timeout(cfg.timeout_s)),
            headers=headers,
            verify=verify,
            follow_redirects=False,
            trust_env=not is_proxy,
        )

    def _body(self, messages: list[Message], opts: ChatOpts) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self._cfg.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": opts.stream,
        }
        if opts.max_tokens is not None:
            body["max_tokens"] = opts.max_tokens
        elif self.is_proxy:
            body["max_tokens"] = MAX_TOKENS
        if opts.temperature is not None:
            body["temperature"] = opts.temperature
        return body

    def chat(self, messages: list[Message], opts: ChatOpts) -> Iterator[str]:
        body = self._body(messages, opts)
        self.stop_reason = None
        if opts.stream:
            yield from self._words(body)
            return
        if self.is_proxy:
            # The proxy waits 300 seconds for an answer in 1 piece, and a small Mac needs more time
            # for a long one. Word by word, only the 15 minutes of the engine count.
            if answer := "".join(self._words({**body, "stream": True})):
                yield answer
            return

        response = self._client.post("/v1/chat/completions", json=body)
        response.raise_for_status()
        data = response.json()
        choices = data.get("choices") or []
        if choices:
            self.stop_reason = ENDED_EARLY.get(choices[0].get("finish_reason"))
            content = choices[0].get("message", {}).get("content", "")
            if content:
                yield content

    def _words(self, body: dict[str, Any]) -> Iterator[str]:
        """The answer word by word. Our own engine always says how it ended."""
        ended = None
        with self._client.stream("POST", "/v1/chat/completions", json=body) as response:
            if response.is_error:
                response.read()  # the reason stands in the body
            response.raise_for_status()
            for line in lines_of(response):
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    break
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if problem := obj.get("error"):
                    if not self.is_proxy:
                        raise ServerError(brain.words_of(problem))
                    ended = _why_it_broke_off(problem)
                    self.stop_reason = ended
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                if reason := choices[0].get("finish_reason"):
                    ended = reason
                    self.stop_reason = ENDED_EARLY.get(reason)
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if text:
                    yield text
        if self.is_proxy and not ended:
            self.stop_reason = "broke off"

    def health(self) -> HealthSnapshot:
        if self.is_proxy:
            return self._health_of_the_brain()
        try:
            t0 = time.perf_counter_ns()
            r = self._client.get("/v1/models", timeout=HEALTH_TIMEOUT_S)
            r.raise_for_status()
            latency_ms = (time.perf_counter_ns() - t0) // 1_000_000
            return HealthSnapshot(ok=True, latency_ms=int(latency_ms), quota_remaining=None, detail=None)
        except Exception as exc:
            return HealthSnapshot(
                ok=False, latency_ms=None, quota_remaining=None, detail=str(exc)[:160]
            )

    @staticmethod
    def _health_of_the_brain() -> HealthSnapshot:
        """1 tiny question. The proxy sends ``/v1/models`` to Anthropic, so that says nothing here."""
        try:
            answer = brain.ask(timeout_s=HEALTH_ANSWER_TIMEOUT_S)
        except brain.BrainError as exc:
            return HealthSnapshot(
                ok=False, latency_ms=None, quota_remaining=None, detail=str(exc)[:160]
            )
        return HealthSnapshot(
            ok=True, latency_ms=int(answer.seconds * 1000), quota_remaining=None, detail=None
        )

    def cost(self, _usage: Usage) -> Decimal:
        return Decimal(0)

    def __del__(self) -> None:  # pragma: no cover - best-effort cleanup
        with contextlib.suppress(Exception):
            self._client.close()
