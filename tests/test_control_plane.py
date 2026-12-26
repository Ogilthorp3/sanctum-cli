"""chitti refuses a call without the token of this Mac, and the stress of the council reads chitti.

The server here answers as the real one does: 401 without the right token.
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from sanctum_cli import control_plane
from sanctum_cli.commands import haus_cmd, self_test
from sanctum_cli.endocrine import bloodstream, gland_daemon
from sanctum_cli.endocrine.gland import Panel

if TYPE_CHECKING:
    from collections.abc import Iterator

NAMES = (
    "SANCTUM_CONTROL_PLANE_IPC_TOKEN",
    "SANCTUM_CONTROL_PLANE_TOKEN",
    "SANCTUM_CONTROL_PLANE_IPC_TOKEN_FILE",
    "SANCTUM_CONTROL_PLANE_TOKEN_FILE",
)


@pytest.fixture(autouse=True)
def home(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The home folder of this test: conftest gives each test its own."""
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    Path.home().mkdir(parents=True, exist_ok=True)
    return Path.home()


def write_token(home: Path, text: str = "the-token-of-this-mac\n") -> Path:
    path = home / ".sanctum" / "secrets" / "control-plane-ipc.token"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def chitti(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, object]]]:
    """The records that it took."""
    took: list[dict[str, object]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def allowed(self) -> bool:
            if self.headers.get("Authorization") == "Bearer the-token-of-this-mac":
                return True
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self) -> None:
            if not self.allowed():
                return
            body = json.dumps({"kosha": {"annamaya": {"memory_available_gb": 7.5}}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            sent = self.rfile.read(int(self.headers["Content-Length"]))
            if not self.allowed():
                return
            took.append(json.loads(sent))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv(bloodstream.CHITTI_ENV, f"http://127.0.0.1:{server.server_address[1]}")
    yield took
    server.shutdown()
    server.server_close()


def test_the_gland_sees_the_memory(home: Path, chitti: list[dict[str, object]]) -> None:
    write_token(home)
    assert gland_daemon.read_memory_headroom_mb(timeout=5.0) == 7680


def test_chitti_takes_the_panel(home: Path, chitti: list[dict[str, object]]) -> None:
    write_token(home)
    assert bloodstream.broadcast_to_chitti(Panel.neutral(), timeout=5.0) is True
    assert [record["pattern"] for record in chitti] == ["hormone-panel"]


def test_no_proxy_of_the_shell_gets_the_token(
    home: Path, chitti: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy does not reach the 127.0.0.1 of this Mac. It only reads the call, with the token in it."""
    write_token(home)
    monkeypatch.setattr(urllib.request, "_opener", None)  # `urlopen` keeps the proxies of its first call
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    port = int(bloodstream.chitti_base().rsplit(":", 1)[1])
    assert gland_daemon.read_memory_headroom_mb(timeout=5.0) == 7680
    assert bloodstream.broadcast_to_chitti(Panel.neutral(), timeout=5.0) is True
    assert haus_cmd.post_r2d2_heartbeat(port=port) is True
    assert [record["pattern"] for record in chitti] == ["hormone-panel", "cycle"]


def test_without_a_token_nothing_is_invented(chitti: list[dict[str, object]]) -> None:
    assert gland_daemon.read_memory_headroom_mb(timeout=5.0) is None
    assert bloodstream.broadcast_to_chitti(Panel.neutral(), timeout=5.0) is False
    assert chitti == []


def test_the_order_is_the_order_of_the_services(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_token(home, "file of this mac\n")
    assert control_plane.token() == "file of this mac"
    for number, name in enumerate(("SANCTUM_CONTROL_PLANE_TOKEN_FILE", "SANCTUM_CONTROL_PLANE_IPC_TOKEN_FILE")):
        path = home / f"other-{number}"
        path.write_text(f"{name}\n", encoding="utf-8")
        monkeypatch.setenv(name, str(path))
        assert control_plane.token() == name
    for name in ("SANCTUM_CONTROL_PLANE_TOKEN", "SANCTUM_CONTROL_PLANE_IPC_TOKEN"):
        monkeypatch.setenv(name, f" {name} ")
        assert control_plane.token() == name


@pytest.mark.parametrize("text", ["", " \n"])
def test_an_empty_file_is_no_token(home: Path, text: str) -> None:
    write_token(home, text)
    assert control_plane.token() is None
    assert control_plane.headers("http://127.0.0.1:2188/fluid") == {}


def test_a_file_that_is_not_text_is_no_token(home: Path) -> None:
    write_token(home).write_bytes(b"\xff\xfe\x00")
    assert control_plane.token() is None


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("http://127.0.0.1:2188/fluid", True),
        ("http://localhost:2188/fluid", True),
        ("http://[::1]:2188/fluid", True),
        ("http://chitti.example.com:2188/fluid", False),
        ("http://127.0.0.1.example.com/fluid", False),
        ("http://127.0.0.1@example.com/fluid", False),
        ("not an address", False),
        ("http://[::1", False),
    ],
)
def test_the_token_never_leaves_this_mac(home: Path, url: str, sent: bool) -> None:
    write_token(home)
    want = {"Authorization": "Bearer the-token-of-this-mac"} if sent else {}
    assert control_plane.headers(url) == want


def test_the_self_test_reads_the_same_token(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = home / "elsewhere"
    path.write_text("from-the-file\n", encoding="utf-8")
    monkeypatch.setenv("SANCTUM_CONTROL_PLANE_IPC_TOKEN_FILE", str(path))
    monkeypatch.setattr(self_test, "_rests", lambda *labels: None)
    seen: list[str | None] = []

    def answer(_opener: object, request: urllib.request.Request, *_a: object, **_k: object) -> None:
        seen.append(request.get_header("Authorization"))
        raise OSError("enough")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", answer)
    self_test.probe_r2d2_heartbeat()
    assert seen == ["Bearer from-the-file"]
