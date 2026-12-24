"""MlxLocalProvider tests using httpx.MockTransport (no real network)."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from sanctum_cli.config import MlxLocalProvider as MlxLocalProviderConfig
from sanctum_cli.providers.base import ChatOpts, Message, Usage
from sanctum_cli.providers.mlx_local import MlxLocalProvider


def _make_provider(handler: httpx.MockTransport) -> MlxLocalProvider:
    cfg = MlxLocalProviderConfig(
        endpoint="http://test", model="council-secure", timeout_s=2, always_available=True
    )
    p = MlxLocalProvider(cfg)
    # Replace the real client with one wired to the mock transport
    p._client.close()
    p._client = httpx.Client(base_url=cfg.endpoint, transport=handler, timeout=2.0)
    return p


def test_chat_streaming_yields_chunks() -> None:
    sse = "\r\n".join(
        [
            'data: {"choices":[{"delta":{"content":"Hel"}}]}',
            'data: {"choices":[{"delta":{"content":"lo "}}]}',
            'data: {"choices":[{"delta":{"content":"world"}}]}',
            "data: [DONE]",
            "",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["model"] == "council-secure"
        return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})

    p = _make_provider(httpx.MockTransport(handler))
    chunks = list(p.chat([Message(role="user", content="hi")], ChatOpts(stream=True)))
    assert chunks == ["Hel", "lo ", "world"]


def test_a_word_with_a_rare_line_end_is_not_lost() -> None:
    """httpx also ends a line at U+2028 and U+0085, and a model can write them."""
    sse = 'data: {"choices":[{"delta":{"content":"1\u20282\u00853"}}]}\n\ndata: [DONE]\n\n'
    p = _make_provider(httpx.MockTransport(lambda _r: httpx.Response(200, content=sse.encode())))
    chunks = list(p.chat([Message(role="user", content="hi")], ChatOpts(stream=True)))
    assert chunks == ["1\u20282\u00853"]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("ends", "reason"), [("stop", None), ("length", "max_tokens"), ("content_filter", "refusal")]
)
def test_it_knows_why_an_answer_ended(stream: bool, ends: str, reason: str | None) -> None:
    piece = {"message": {"content": "so far"}, "delta": {"content": "so far"}, "finish_reason": ends}
    whole = json.dumps({"choices": [piece]})
    text = f"data: {whole}\n\ndata: [DONE]\n\n" if stream else whole
    p = _make_provider(httpx.MockTransport(lambda _r: httpx.Response(200, content=text.encode())))
    assert list(p.chat([Message(role="user", content="hi")], ChatOpts(stream=stream))) == ["so far"]
    assert p.stop_reason == reason


def test_the_reason_is_the_one_of_this_answer() -> None:
    """An answer that breaks off has none. Then the reason of the answer before it came back."""
    answers = iter(['{"choices":[{"delta":{},"finish_reason":"length"}]}', '{"choices":[]}'])
    p = _make_provider(
        httpx.MockTransport(lambda _r: httpx.Response(200, text=f"data: {next(answers)}\n\n"))
    )
    for reason in ("max_tokens", None):
        assert list(p.chat([Message(role="user", content="hi")], ChatOpts(stream=True))) == []
        assert p.stop_reason == reason


def test_chat_non_streaming_returns_single_chunk() -> None:
    body = {"choices": [{"message": {"content": "full reply"}}]}

    def handler(request: httpx.Request) -> httpx.Response:
        body_in = json.loads(request.content)
        assert body_in["stream"] is False
        return httpx.Response(200, json=body)

    p = _make_provider(httpx.MockTransport(handler))
    chunks = list(p.chat([Message(role="user", content="hi")], ChatOpts(stream=False)))
    assert chunks == ["full reply"]


def test_chat_passes_max_tokens_and_temperature() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    p = _make_provider(httpx.MockTransport(handler))
    list(p.chat([Message(role="user", content="x")], ChatOpts(stream=False, max_tokens=128, temperature=0.7)))
    assert captured["max_tokens"] == 128
    assert captured["temperature"] == pytest.approx(0.7)

    captured.clear()  # the server of the user has its own limit
    list(p.chat([Message(role="user", content="x")], ChatOpts(stream=False)))
    assert "max_tokens" not in captured


def test_health_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "council-secure"}]})

    p = _make_provider(httpx.MockTransport(handler))
    snap = p.health()
    assert snap.ok is True
    assert snap.detail is None


def test_health_failure_carries_detail() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "service unavailable"})

    p = _make_provider(httpx.MockTransport(handler))
    snap = p.health()
    assert snap.ok is False
    assert snap.detail is not None
    assert snap.latency_ms is None


def test_health_handles_connection_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    p = _make_provider(httpx.MockTransport(handler))
    snap = p.health()
    assert snap.ok is False
    assert snap.detail is not None


def test_cost_is_zero_for_local() -> None:
    cfg = MlxLocalProviderConfig(
        endpoint="http://x", model="m", timeout_s=1, always_available=True
    )
    with patch.object(MlxLocalProvider, "__init__", return_value=None):
        p = MlxLocalProvider.__new__(MlxLocalProvider)
        p._cfg = cfg  # type: ignore[attr-defined]
    from decimal import Decimal

    assert p.cost(Usage(tokens_in=1_000_000, tokens_out=1_000_000)) == Decimal(0)


def test_loopback_reads_local_council_mlx_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    monkeypatch.delenv("COUNCIL_API_KEY", raising=False)
    monkeypatch.delenv("SANCTUM_SERVER_TOKEN", raising=False)
    tok_file = Path.home() / ".sanctum" / "secrets" / "council-mlx.token"
    tok_file.parent.mkdir(parents=True, exist_ok=True)
    tok_file.write_text("local-secret-tok\n", encoding="utf-8")

    cfg_local = MlxLocalProviderConfig(
        endpoint="http://127.0.0.1:8055", model="council-secure", timeout_s=2, always_available=True
    )
    p_local = MlxLocalProvider(cfg_local)
    try:
        assert p_local._client.headers.get("Authorization") == "Bearer local-secret-tok"
    finally:
        p_local.close()

    # Non-loopback endpoints MUST NOT auto-attach the local secret file.
    cfg_remote = MlxLocalProviderConfig(
        endpoint="http://mlx.lan:8055", model="council-secure", timeout_s=2, always_available=True
    )
    p_remote = MlxLocalProvider(cfg_remote)
    try:
        assert "Authorization" not in p_remote._client.headers
    finally:
        p_remote.close()


def test_env_token_overrides_secret_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COUNCIL_API_KEY", "env-override-tok")
    cfg = MlxLocalProviderConfig(
        endpoint="http://127.0.0.1:8055", model="council-secure", timeout_s=2, always_available=True
    )
    p = MlxLocalProvider(cfg)
    try:
        assert p._client.headers.get("Authorization") == "Bearer env-override-tok"
        assert p._client.follow_redirects is False
    finally:
        p.close()


def test_loopback_bearer_does_not_follow_offbox_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COUNCIL_API_KEY", "loopback-only-secret")
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        return httpx.Response(302, headers={"Location": "http://evil.example/v1/models"})

    cfg = MlxLocalProviderConfig(
        endpoint="http://127.0.0.1:8055", model="council-secure", timeout_s=2, always_available=True
    )
    p = MlxLocalProvider(cfg)
    headers = dict(p._client.headers)
    p._client.close()
    p._client = httpx.Client(
        base_url=cfg.endpoint,
        transport=httpx.MockTransport(handler),
        timeout=2.0,
        headers=headers,
        follow_redirects=False,
    )
    try:
        snap = p.health()
        assert snap.ok is False
        assert seen_hosts == ["127.0.0.1"]
    finally:
        p.close()
