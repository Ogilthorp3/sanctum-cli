"""What the real SDKs send, and how long they wait. The other provider tests replace the SDKs."""

from __future__ import annotations

import http.server
import json
import threading
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest

from sanctum_cli import config
from sanctum_cli.providers.base import ChatOpts, Message
from sanctum_cli.providers.claude import ClaudeProvider
from sanctum_cli.providers.gemini import GeminiProvider
from sanctum_cli.providers.mlx_local import MlxLocalProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

QUESTION = [Message(role="user", content="hello")]
KEY = "a-key"
OTHER = "http://127.0.0.1:9"  # a program of the user


def claude(via: str, seconds: int) -> ClaudeProvider:
    cfg = config.ClaudeProvider(via=via, endpoint=OTHER, timeout_s=seconds)
    return ClaudeProvider(cfg, KEY)


def gemini(via: str, seconds: int) -> GeminiProvider:
    return GeminiProvider(config.GeminiProvider(via=via, timeout_s=seconds), KEY)


def local(_via: str, seconds: int) -> MlxLocalProvider:
    return MlxLocalProvider(config.MlxLocalProvider(endpoint=OTHER, timeout_s=seconds))


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, float]]:
    """The time limits of each request, on a network that does not answer."""
    seen: list[dict[str, float]] = []

    def hangs(package: Any) -> Callable[[object, Any], None]:
        def handle_request(_self: object, request: Any) -> None:
            seen.append(request.extensions["timeout"])
            raise package.ConnectTimeout("no answer", request=request)

        return handle_request

    monkeypatch.setattr("time.sleep", lambda _seconds: None)  # between 2 tries of an SDK
    for package in (httpx, httpx2):
        monkeypatch.setattr(package.HTTPTransport, "handle_request", hangs(package))
    return seen


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("make", "via"),
    [(claude, "direct"), (claude, "proxy"), (gemini, "direct"), (gemini, "proxy"), (local, "")],
)
@pytest.mark.parametrize(("seconds", "connect"), [(300, 5.0), (3, 3.0)])
def test_a_dead_network_is_known_after_seconds_and_not_after_minutes(
    waits: list[dict[str, float]],
    make: Callable[[str, int], Any],
    via: str,
    stream: bool,
    seconds: int,
    connect: float,
) -> None:
    """The model on this Mac waited 300 seconds for a connection that never came."""
    with pytest.raises(Exception, match=r"no answer|timed out|Connection error"):
        list(make(via, seconds).chat(QUESTION, ChatOpts(stream=stream)))
    tries = 3 if (make, via) == (claude, "direct") else 1  # its SDK tries again by itself
    assert [(limit["connect"], limit["read"]) for limit in waits] == [(connect, float(seconds))] * tries


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    """A server in the place of Google: its address, and the path and the key of each question."""
    seen: list[tuple[str, str | None]] = []
    send = httpx2.HTTPTransport.handle_request

    def only_here(transport: Any, request: Any) -> Any:
        assert request.url.host == "127.0.0.1", "a test asks the real Google"
        return send(transport, request)

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", only_here)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("x-goog-api-key")))
            answer = {"candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}}]}
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("slash", ["", "/"])
def test_gemini_asks_the_address_in_the_settings(
    google: tuple[str, list[tuple[str, str | None]]], slash: str
) -> None:
    """With ``via: direct``, the setting ``endpoint`` changed nothing."""
    address, seen = google
    cfg = config.GeminiProvider(via="direct", endpoint=f"{address}{slash}")
    assert list(GeminiProvider(cfg, KEY).chat(QUESTION, ChatOpts(stream=False))) == ["hi"]
    [(path, key)] = seen
    assert path.endswith("/models/gemini-3.8-flash:generateContent")
    assert key == KEY


def test_the_key_does_not_go_to_an_address_that_can_be_another_program(
    google: tuple[str, list[tuple[str, str | None]]],
) -> None:
    """In settings without ``via``, ``endpoint`` can be the address of a proxy of the user."""
    address, seen = google
    provider = GeminiProvider(config.GeminiProvider(endpoint=address), KEY)
    with pytest.raises(Exception, match=r"generativelanguage\.googleapis\.com"):
        list(provider.chat(QUESTION, ChatOpts(stream=False)))
    assert seen == []


@pytest.mark.parametrize("settings", [{}, {"via": "direct"}])
def test_the_key_does_not_go_to_the_address_of_another_tool(
    google: tuple[str, list[tuple[str, str | None]]],
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, Any],
) -> None:
    """Without an address from us, Google's SDK takes the one in GOOGLE_GEMINI_BASE_URL."""
    address, seen = google
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", address)
    provider = GeminiProvider(config.GeminiProvider(**settings), KEY)
    with pytest.raises(Exception, match=r"generativelanguage\.googleapis\.com"):
        list(provider.chat(QUESTION, ChatOpts(stream=False)))
    assert seen == []
