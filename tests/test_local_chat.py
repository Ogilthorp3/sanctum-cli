"""After a normal install, every chat reaches the brain on this Mac, through the local proxy."""

from __future__ import annotations

import http.server
import json
import ssl
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli import proxyd
from sanctum_cli.cli import app
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import haus_cmd

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()
HOME_ENTRY = {"instance": {"name": "Home", "slug": "home"}}


class Proxy:
    def __init__(self) -> None:
        self.status = 200
        self.words = ["Hello ", "from this Mac."]
        self.asked: list[dict[str, Any]] = []


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[Proxy]:
    """A stand-in for the proxy, with the certificate that the install makes for this Mac."""
    state = Proxy()
    certs = haus_cmd.mint_local_pki(Path.home() / ".sanctum" / "certs")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.asked.append({k.lower(): v for k, v in self.headers.items()} | {"body": body})
            chunks = [{"choices": [{"delta": {"content": word}}]} for word in state.words]
            data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            answer = f"{data}data: [DONE]\n\n".encode()
            self.send_response(state.status)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certs["server_cert"], certs["server_key"])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setattr(proxyd, "DEFAULT_URL", f"https://127.0.0.1:{server.server_port}")
        monkeypatch.setenv(proxyd.CA_ENV, str(certs["ca_cert"]))
        yield state
        server.shutdown()


@pytest.fixture
def installed() -> Path:
    """What ``sanctum haus install`` leaves behind. Returns the path of instance.yaml."""
    root = Path.home() / ".sanctum"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "sanctum-mlx").touch()
    model = Path.home() / "models" / "mlx" / "brain"
    model.mkdir(parents=True)
    (model / "model.safetensors").touch()
    haus_cmd.save_rust_state({"release_tag": haus_cmd.DEFAULT_RUST_TAG, "model_dir": str(model)})
    haus_cmd.ensure_hub_instance_yaml(root / "instance.yaml")
    return root / "instance.yaml"


# ── sanctum chat ─────────────────────────────────────────────────────


@pytest.mark.parametrize("onboarding_first", [False, True])
def test_chat_asks_the_local_brain(proxy: Proxy, installed: Path, onboarding_first: bool) -> None:
    if onboarding_first:  # then the install finds an instance.yaml and leaves it as it is
        installed.write_text(yaml.safe_dump(HOME_ENTRY))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 0, res.output
    assert "Hello from this Mac." in res.output
    question = proxy.asked[0]
    assert question["body"]["model"] == "council-mlx"
    # "Local" is a promise: the proxy may not send the question to a cloud model.
    assert question["x-sanctum-no-fallback"] == "1"


@pytest.mark.parametrize(
    ("cli", "provider"),
    [
        ({"default_provider": "claude"}, "claude"),
        ({"default_provider": "mlx_local", "routing": {"fallback": "gemini"}}, "gemini"),
    ],
)
def test_chat_keeps_the_choice_of_the_user(
    installed: Path, cli: dict[str, Any], provider: str
) -> None:
    installed.write_text(yaml.safe_dump({**HOME_ENTRY, "cli": cli}))
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.return_value = ["ok"]
        res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 0, res.output
    assert make.call_args.args[0] == provider


@pytest.mark.usefixtures("installed")
def test_chat_without_an_answer_names_the_next_step(proxy: Proxy) -> None:
    proxy.status = 503
    for reason in ("503", "empty answer"):
        res = runner.invoke(app, ["chat", "hello"])
        assert res.exit_code == 2, res.output
        text = " ".join(res.output.split())
        assert reason in text
        assert "sanctum haus start" in text
        proxy.status, proxy.words = 200, []


@pytest.mark.usefixtures("installed")
def test_chat_after_an_install_without_a_model_names_the_install(proxy: Proxy) -> None:
    """``sanctum haus install --skip-model``: there is no brain that could start."""
    haus_cmd.save_rust_state({"release_tag": haus_cmd.DEFAULT_RUST_TAG, "model_dir": "/nowhere"})
    proxy.status = 503
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "there is no model on this Mac yet" in text
    assert "sanctum haus install" in text
    assert "sanctum haus start" not in text


@pytest.mark.usefixtures("proxy", "installed")
@pytest.mark.parametrize("own_certificates", [False, True])
def test_a_certificate_that_does_not_fit_gets_a_fix_that_helps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_certificates: bool
) -> None:
    """To start the brain again does not repair a certificate. The install makes new ones, but it
    must not send a user to move away the certificates that Sanctum did not make."""
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: own_certificates)
    other = haus_cmd.mint_local_pki(tmp_path / "other")
    monkeypatch.setenv(proxyd.CA_ENV, str(other["ca_cert"]))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "certificate verify failed" in text
    assert "~/.sanctum/certs" in text
    assert "sanctum haus start" not in text
    assert ("sanctum haus install" in text) is not own_certificates


def test_chat_before_an_install_names_the_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _component: False)
    assert "sanctum haus install" in runner.invoke(app, ["chat", "hello"]).output


# ── sanctum dragon chat, serve, start ────────────────────────────────


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("manifest", [{}, {"runtime": "sanctum-mlx-rust", "tier": "27b"}])
def test_dragon_chat_is_a_talk_with_the_local_brain(
    proxy: Proxy, manifest: dict[str, str]
) -> None:
    if manifest:  # the 9B model of a small Mac has no Dragon manifest
        dragon_cmd.save_manifest(manifest)
    res = runner.invoke(app, ["dragon", "chat"], input="hello\n\nand now?\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("Hello from this Mac.") == 2
    first, second = (question["body"]["messages"] for question in proxy.asked)
    assert [m["content"] for m in first] == ["hello"]
    assert [m["content"] for m in second] == ["hello", "Hello from this Mac.", "and now?"]


@pytest.mark.usefixtures("installed")
def test_a_long_talk_is_shortened_and_begins_with_the_user(proxy: Proxy) -> None:
    res = runner.invoke(app, ["dragon", "chat"], input="and then?\n" * 25)
    assert res.exit_code == 0, res.output
    last = proxy.asked[-1]["body"]["messages"]
    assert len(proxy.asked) == 25
    assert len(last) == 41
    assert last[0]["role"] == last[-1]["role"] == "user"


@pytest.mark.usefixtures("installed")
def test_dragon_chat_without_an_answer_is_an_error(proxy: Proxy) -> None:
    proxy.status = 503
    res = runner.invoke(app, ["dragon", "chat"], input="hello\n")
    assert res.exit_code == 1, res.output
    assert "sanctum haus start" in res.output


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("command", ["serve", "start"])
@pytest.mark.parametrize("up", [True, False])
def test_dragon_serve_and_start_name_the_service(
    command: str, up: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(haus_cmd, "mlx_health", lambda **_k: up)
    res = runner.invoke(app, ["dragon", command])
    assert res.exit_code == (0 if up else 1), res.output
    text = " ".join(res.output.split())
    assert "sanctum haus start" in text
    assert "https://127.0.0.1:4040/v1" in text
    assert "not installed" not in text


@pytest.mark.usefixtures("installed")
def test_the_python_dragon_keeps_its_own_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = dragon_cmd.dragon_dir()
    for name in (".venv/bin/python", "chat.py"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).touch()
    dragon_cmd.save_manifest({"runtime": "python", "tier": "9b"})
    with patch("sanctum_cli.commands.dragon.subprocess.run") as run:
        run.return_value.returncode = 0
        assert runner.invoke(app, ["dragon", "chat"]).exit_code == 0
    assert run.call_args.args[0] == [str(folder / ".venv/bin/python"), str(folder / "chat.py")]
