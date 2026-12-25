"""After a normal install, every chat reaches the brain on this Mac, through the local proxy."""

from __future__ import annotations

import http.server
import importlib
import io
import json
import os
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli import brain, config, haus, proxyd
from sanctum_cli.cli import app
from sanctum_cli.commands import brainstorm as brainstorm_cmd
from sanctum_cli.commands import chat, council, doctor, haus_cmd, ui_cmd
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import yoda as yoda_cmd
from sanctum_cli.errors import ProviderError, UserError
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.providers import is_outage
from sanctum_cli.providers.mlx_local import MAX_TOKENS, MlxLocalProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()
HOME_ENTRY = {"instance": {"name": "Home", "slug": "home"}}
# What the proxy says about a brain that has not begun: first nobody listens, then it warms up.
BRAIN_AT = "https://127.0.0.1:1337/v1/chat/completions"
NOBODY_LISTENS = f"OpenAI connection error: error sending request for url ({BRAIN_AT})"
STILL_LOADS = (
    f'503 {BRAIN_AT}: {{"error":{{"message":"model weights are still warming; retry shortly",'
    '"type":"model_warming"}}'
)


class Proxy:
    def __init__(self) -> None:
        self.status = 200
        self.words = ["Hello ", "from this Mac."]
        self.ends: str | None = "stop"
        self.last: list[dict[str, Any]] = []  # after the words, in place of an end
        self.takes = 10**6  # characters of 1 question. The real one counts tokens.
        self.refusal: dict[str, Any] | None = None  # the body of an answer that is an error
        self.asked: list[dict[str, Any]] = []

    def refuses(self, why: str, seat: str = "council-mlx") -> None:
        """The 503 of the real proxy, word for word, when ``seat`` gave no answer."""
        said = f"requested={seat} · [{seat}✗{why[:40]}] · last={why} · double-esc or shrink context"
        message = f"[sanctum-proxy] ALL SEATS FAILED {said}\n"
        self.status = 503
        self.refusal = {"type": "error", "error": {"type": "api_error", "message": message}}

    def answers(self) -> None:
        self.status, self.refusal = 200, None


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
            chunks += state.last or [{"choices": [{"delta": {}, "finish_reason": state.ends}]}]
            data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            answer = f"{data}data: [DONE]\n\n".encode()
            fits = sum(len(m["content"]) for m in body["messages"]) <= state.takes
            if state.refusal:
                answer = json.dumps(state.refusal).encode()
            self.send_response(state.status if fits else 413)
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
@pytest.mark.parametrize("option", [[], ["--no-stream"]])
def test_a_long_answer_of_the_local_brain_is_not_cut_without_a_word(
    proxy: Proxy, option: list[str]
) -> None:
    """Without a limit in the question, it stopped after about 1,500 words. In 1 piece, the proxy
    waits only 300 seconds for it, so it comes word by word also with ``--no-stream``."""
    for ends in ("stop", "length"):
        proxy.ends = ends
        res = runner.invoke(app, ["chat", *option, "hello"])
        assert res.exit_code == 0, res.output
        assert res.stdout == "Hello from this Mac.\n"
        assert ("because it reached the limit" in res.stderr) is (ends == "length")
        asked = proxy.asked[-1]["body"]
        assert asked["stream"] is True
        assert asked["max_tokens"] == 8192
    runner.invoke(app, ["chat", *option, "--max-tokens", "20000", "hello"])
    assert proxy.asked[-1]["body"]["max_tokens"] == 20000


OVER_TIME = {"error": {"type": "timeout", "message": "request exceeded timeout_secs"}}
GPU_FAULT = {"error": {"type": "inference_error", "message": "backend error during generation"}}
SILENCE: dict[str, Any] = {"choices": []}


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("flags", [[], ["--no-stream"]])
@pytest.mark.parametrize(
    ("last", "why"),
    [
        (OVER_TIME, "works at most 15 minutes on 1 answer fix: ask for 1 part at a time"),
        (GPU_FAULT, "the local brain broke it off fix: ask again"),
        (SILENCE, "the local brain broke it off fix: ask again"),
    ],
)
def test_an_answer_that_the_brain_breaks_off_does_not_look_complete(
    proxy: Proxy, flags: list[str], last: dict[str, Any], why: str
) -> None:
    """The engine ends such a stream like a good one. It was exit code 0, without a word."""
    proxy.last = [last]
    res = runner.invoke(app, ["chat", *flags, "write a long guide"])
    assert res.exit_code == 2, res.output
    assert res.stdout == "Hello from this Mac.\n"
    text = " ".join(res.stderr.split())
    assert "the answer is not complete" in text
    assert why in text


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("in_1_piece", [False, True])
def test_the_reader_of_the_answer_can_go_away(
    monkeypatch: pytest.MonkeyPatch, in_1_piece: bool
) -> None:
    """``sanctum chat ... | head -1`` ended with an error about the brain. With ``--no-stream`` the
    reader can go away between the answer and the last end of the line."""
    reads, writes = os.pipe()

    def answer() -> Iterator[str]:
        if in_1_piece:
            yield "1\n2"
            os.close(reads)
        else:
            os.close(reads)
            yield "1\n"
            pytest.fail("nobody reads, and the brain still works")

    with os.fdopen(writes, "w") as gone:  # the end of it writes the rest, as the end of Python does
        monkeypatch.setattr(sys, "stdout", gone)
        chat.say("mlx_local", MagicMock(), answer(), MagicMock())


@pytest.mark.usefixtures("installed")
def test_a_reader_that_goes_away_is_no_error_in_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sanctum status` counted it as an error."""
    monkeypatch.setattr(chat, "_nobody_reads", lambda: None)
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.side_effect = BrokenPipeError(32, "Broken pipe")
        assert runner.invoke(app, ["chat", "hello"]).exit_code == 0
    log = Path.home() / ".sanctum" / "telemetry" / "cli.jsonl"
    assert json.loads(log.read_text().splitlines()[-1])["status"] == "ok"


def test_an_error_in_the_middle_of_an_answer_gets_its_own_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def half() -> Iterator[str]:
        yield "Hello"
        raise RuntimeError("the line is gone")

    with pytest.raises(ProviderError):
        chat.say("claude", MagicMock(), half(), config.CliConfig())
    assert capsys.readouterr().out == "Hello\n"


@pytest.mark.parametrize("over", [None, "length"])
@pytest.mark.parametrize("command", ["yoda", "ui"])
def test_the_other_chats_get_the_same_whole_answer(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, command: str, over: str | None
) -> None:
    """They cut a long answer without a word, and the proxy could ask a cloud model for them."""
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    proxy.ends = over or "stop"
    if command == "yoda":
        res = runner.invoke(app, ["yoda", "chat", "write", "a", "guide"])
        assert res.exit_code == 0, res.output
        said = " ".join(res.output.split())
    else:
        works, said, via = ui_cmd.dispatch_local_chat(model="", prompt="write a guide")
        assert (works, via) == (True, "on this Mac (council-mlx)")
    assert "Hello from this Mac." in said
    assert ("reached its limit. Ask for 1 part at a time." in said) is (over is not None)
    [asked] = proxy.asked
    assert asked["body"]["max_tokens"] == MAX_TOKENS
    assert asked["body"]["messages"][1] == {"role": "user", "content": "write a guide"}
    assert asked["x-sanctum-no-fallback"] == "1"


@pytest.mark.parametrize("words", [["Hello"], []])
def test_the_other_chats_without_an_answer(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, words: list[str]
) -> None:
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    proxy.words, proxy.status = words, 500 if words else 200
    res = runner.invoke(app, ["yoda", "chat", "hello"])
    assert res.exit_code == 1, res.output
    assert "sanctum haus start" in res.output
    works, said, _ = ui_cmd.dispatch_local_chat(model="", prompt="hello")
    assert not works
    assert said


def test_the_other_chats_wait_for_a_brain_that_loads(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    def model_is_there(**_: object) -> None:
        proxy.answers()

    proxy.refuses(STILL_LOADS)
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", model_is_there)
    res = runner.invoke(app, ["yoda", "chat", "hello"])
    assert res.exit_code == 0, res.output
    assert "Hello from this Mac." in res.output


def test_yoda_prints_brackets_as_they_are(proxy: Proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    proxy.words = ["Look in [/etc] for [bold]."]
    res = runner.invoke(app, ["yoda", "chat", "hello"])
    assert res.exit_code == 0, res.output
    assert "Look in [/etc] for [bold]." in res.output


def test_the_page_asks_the_seat_that_the_user_chose(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    works, _, via = ui_cmd.dispatch_local_chat(model="council-code", prompt="hello")
    assert (works, via) == (True, "on this Mac (council-code)")
    assert proxy.asked[0]["body"]["model"] == "council-code"


@pytest.fixture
def seats(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The settings of the proxy after a normal install."""
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    root = haus_cmd.sanctum_root()
    path = root / "sanctum-proxy" / "config.yaml"
    return haus_cmd.write_portable_proxyd_config(
        config_path=path, certs_dir=root / "certs", api_model_name="brain"
    )


def _move(settings: Path, seat: str) -> None:
    """What a user can do by hand: send ``seat`` to a program of their own."""
    cfg = yaml.safe_load(settings.read_text(encoding="utf-8"))
    del cfg["model_aliases"][seat]
    cfg["models"].append({"name": seat, "provider": "local", "api_base": "http://127.0.0.1:4200"})
    settings.write_text(yaml.safe_dump(cfg), encoding="utf-8")


@pytest.mark.usefixtures("proxy")
def test_the_page_says_who_answered(seats: Path) -> None:
    """After a normal install every seat is the model on this Mac. The page named a company."""

    def who(seat: str) -> str:
        works, _, via = ui_cmd.dispatch_local_chat(model=seat, prompt="hello")
        assert works
        return via

    claude = "council-max-thinking"
    assert who(claude) == f"on this Mac ({claude})"
    _move(seats, claude)
    assert who(claude) == f"maybe outside this Mac ({claude})"
    assert who("gemini-31-pro") == "on this Mac (gemini-31-pro)"
    for broken in ("", "model_aliases:", "[]", "a: b: c", None):  # nobody knows, so nobody promises
        seats.write_text(broken) if broken is not None else seats.unlink()
        assert who("gemini-31-pro") == "maybe outside this Mac (gemini-31-pro)"
        assert who("council-mlx") == "on this Mac (council-mlx)"


@pytest.mark.parametrize("moved", [True, False])
def test_the_page_gives_the_reason_and_the_step_for_a_silent_seat(
    proxy: Proxy, seats: Path, moved: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It showed "Server error '503 Service Unavailable' for url ..." and nothing else."""
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda *_a: True)
    if moved:
        _move(seats, "council-finance")
    proxy.status = 503
    proxy.refusal = {
        "type": "error",
        "error": {
            "type": "api_error",
            "message": "[sanctum-proxy] ALL SEATS FAILED requested=council-finance · [council-finance✗"
            "error sending request for url (http://127.] · last=error sending request for url "
            "(http://127.0.0.1:4200/v1/chat/completions) · double-esc or shrink context\n",
        },
    }
    works, said, _ = ui_cmd.dispatch_local_chat(model="council-finance", prompt="hello")
    assert not works
    why = "error sending request for url (http://127.0.0.1:4200/v1/chat/completions)"
    assert said.startswith(f"council-finance did not answer: HTTP 503: {why}\nWhat to do next: ")
    assert ("the settings of your proxy send this seat to http://127.0.0.1:4200" in said) is moved
    assert ("`sanctum haus seats --back`" in said) is moved
    assert ("sanctum haus start" in said) is not moved


@pytest.mark.parametrize("python_dragon", [True, False])
@pytest.mark.parametrize("proxy_runs", [True, False])
def test_without_the_proxy_the_python_dragon_answers(
    monkeypatch: pytest.MonkeyPatch, python_dragon: bool, proxy_runs: bool
) -> None:
    """A proxy that runs, on a Mac without its certificates, is the proxy of somebody else."""
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: proxy_runs)
    monkeypatch.setattr(dragon_cmd, "_dragon_health", lambda: {} if python_dragon else None)
    found = dragon_cmd.local_model()
    if not python_dragon:
        assert found is None
        return
    assert found is not None
    provider, via = found
    assert via == "on this Mac (the Python Dragon)"
    assert (provider._cfg.endpoint, provider._cfg.model) == ("http://127.0.0.1:8787", "sanctum-dragon")


@pytest.mark.usefixtures("installed")
def test_a_text_that_is_too_long_for_the_local_brain(proxy: Proxy) -> None:
    """A new start of the brain does not help."""
    proxy.takes = 20
    res = runner.invoke(app, ["chat", "hello " * 10])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "this text is too long for the model on this Mac" in text
    assert "sanctum haus start" not in text


@pytest.mark.usefixtures("installed")
def test_a_brain_that_loads_for_a_long_time(proxy: Proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new start begins the load again. It helps only a brain that has crashed."""

    def still_loading(**_: object) -> None:
        raise brain.BrainError("the proxy answered with HTTP 503: loading")

    proxy.refuses(STILL_LOADS)
    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", still_loading)
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "Ask again in some minutes. No answer then? `sanctum haus start`" in " ".join(
        res.output.split()
    )


def ask(command: str, question: str = "hello") -> tuple[bool, str]:
    """1 question in one of the other chats: does it count as answered, and what is on the screen?"""
    if command == "ui":
        works, said, _ = ui_cmd.dispatch_local_chat(model="", prompt=question)
    elif command == "council":  # the chat that `sanctum` without a word more opens in a terminal
        talk = council.Transcript()
        with council.console.capture() as screen:
            council._say_turn(council.SEATS[council.DEFAULT_SEAT], talk, question)
        works, said = talk.messages()[-1]["content"] != "(seat unavailable)", screen.get()
    else:
        args = ["yoda", "chat", question] if command == "yoda" else ["dragon", "chat"]
        res = runner.invoke(app, args, input=f"{question}\n")
        assert res.exit_code in (0, 1), res.output
        works, said = res.exit_code == 0, res.output
    return works, " ".join(said.split())


@pytest.mark.usefixtures("installed", "seats")
@pytest.mark.parametrize("command", ["yoda", "ui", "dragon", "council"])
@pytest.mark.parametrize(
    ("fault", "step"),
    [
        ("it loads", "the model may still be loading or busy. Ask again in some minutes."),
        ("timeout", "the model may still be loading or busy. Ask again in some minutes."),
        ("too long", "too long for the model on this Mac"),
        ("no model", "no model on this Mac yet, and `sanctum haus install` downloads it"),
        ("crashed", "start the local brain with `sanctum haus start`"),
    ],
)
def test_the_other_chats_name_the_step_that_helps(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, command: str, fault: str, step: str
) -> None:
    """They always said: start it again. That begins the load of a model again, and it does not make
    a text shorter."""

    def still_loading(**_: object) -> None:
        raise brain.BrainError("the proxy answered with HTTP 503: loading")

    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    monkeypatch.setattr(brain, "_is_on", lambda: fault in ("it loads", "timeout"))
    monkeypatch.setattr(brain, "wait_for_answer", still_loading)
    proxy.status = 200 if fault == "too long" else 503
    if fault in ("it loads", "timeout"):
        proxy.refuses(STILL_LOADS if fault == "it loads" else "upstream timeout (TTFB budget)")
    if fault == "too long":
        proxy.takes = 3
        proxy.refusal = {"error": {"message": "41,000 tokens are too many"}}
    if fault == "no model":
        haus_cmd.save_rust_state({"release_tag": haus_cmd.DEFAULT_RUST_TAG, "model_dir": "/nowhere"})
    works, said = ask(command)
    assert step in said
    goes_on = command == "dragon" and fault == "too long"  # it has its own words for that
    assert works is goes_on
    assert ("41,000 tokens are too many" in said) is (fault == "too long" and not goes_on)
    assert "developer.mozilla.org" not in said
    if fault in ("too long", "no model"):
        assert "sanctum haus start" not in said


@pytest.mark.usefixtures("installed", "seats")
def test_the_whole_council_says_why_nobody_answers(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It showed the JSON of the proxy, cut in the middle of a word."""
    proxy.status = 503
    last = "[council-mlx✗down] · last=the model loads · double-esc or shrink context"
    proxy.refusal = {"error": {"message": f"[sanctum-proxy] ALL SEATS FAILED requested=x · {last}"}}
    res = runner.invoke(app, ["council", "hello"])
    assert res.exit_code == 0, res.output
    assert res.output.count("seat unavailable: HTTP 503: the model loads") == len(council.SEATS)
    assert "ALL SEATS FAILED" not in res.output

    def one_piece(seat: council.Seat, *_a: object, **_k: object) -> str:
        if len(answered) == len(council.SEATS):  # Yoda sums up when everybody has spoken
            httpx.get(f"{proxyd.base_url()}/", verify=proxyd.verify()).raise_for_status()
        answered.append(seat.label)
        return "yes"

    answered: list[str] = []
    monkeypatch.setattr(council, "_complete", one_piece)
    said = council.council_ask("hello").synthesis
    assert said.startswith("⚠ synthesis unavailable: HTTP 501"), said  # the stand-in takes only POST


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("command", ["yoda", "ui", "dragon"])
@pytest.mark.parametrize(
    ("last", "words"),
    [
        (OVER_TIME, "the brain works at most 15 minutes on 1 answer. {}Ask for 1 part at a time."),
        (GPU_FAULT, "the brain broke it off. {}Ask again."),
        (SILENCE, "the brain broke it off. {}Ask again."),
    ],
)
@pytest.mark.parametrize("some_words", [True, False])
def test_the_other_chats_say_that_the_brain_broke_off(
    proxy: Proxy,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    last: dict[str, Any],
    words: str,
    some_words: bool,
) -> None:
    """Without 1 word of an answer it was a success, and `--voice` spoke the error."""
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    proxy.last = [last]
    if not some_words:
        proxy.words = []
    works, said = ask(command)
    assert works is some_words
    assert ("Hello from this Mac." in said) is some_words
    if command == "dragon" and some_words:
        assert f"{words.split('{')[0]}Say: go on." in said
    else:
        assert words.format("" if some_words else "What to do next: ") in said


@pytest.mark.usefixtures("installed")
def test_nobody_speaks_an_error_aloud(proxy: Proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: True)
    monkeypatch.setattr(yoda_cmd.shutil, "which", lambda _name: "/usr/bin/say")
    monkeypatch.setattr(yoda_cmd.subprocess, "run", lambda *_a, **_k: pytest.fail("it speaks"))
    proxy.words, proxy.last = [], [GPU_FAULT]
    assert runner.invoke(app, ["yoda", "chat", "hello", "--voice"]).exit_code == 1


def own_server(monkeypatch: pytest.MonkeyPatch, url: str, *lines: str) -> list[dict[str, Any]]:
    """A server with the OpenAI API that is not our proxy. Returns the questions that it gets."""
    asked: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        return httpx.Response(200, text="".join(f"data: {line}\n\n" for line in lines))

    real = httpx.Client

    def client(**options: Any) -> httpx.Client:
        return real(base_url=options["base_url"], transport=httpx.MockTransport(answer))

    assert proxyd.base_url() != url
    monkeypatch.setattr("sanctum_cli.providers.mlx_local.httpx.Client", client)
    return asked


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    "problem", [{"message": "the context overflows", "type": "x"}, "the context overflows"]
)
def test_the_words_of_the_users_own_server_are_shown(
    monkeypatch: pytest.MonkeyPatch, problem: Any
) -> None:
    """It was "the local brain broke it off", and the next step led to another engine."""
    url = "http://127.0.0.1:1234"
    _write_settings(
        {
            "default_provider": "mlx_local",
            "providers": {"mlx_local": {"endpoint": url, "model": "x"}},
        }
    )
    own_server(monkeypatch, url, json.dumps({"error": problem}))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "mlx_local call failed: ServerError: the context overflows" in text
    assert f"check that the server at {url} runs, and read its log" in text
    assert "local brain" not in text


@pytest.mark.parametrize("command", ["yoda", "ui"])
def test_the_python_dragon_gets_its_highest_limit_and_its_own_steps(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Without a limit in the question it stops after 768 tokens, and says nothing about it."""
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: False)
    monkeypatch.setattr(dragon_cmd, "_dragon_health", dict)
    asked = own_server(monkeypatch, "http://127.0.0.1:8787")
    with patch.object(MlxLocalProvider, "chat", autospec=True, side_effect=MlxLocalProvider.chat):
        works, said = ask(command)
    assert asked[0]["max_tokens"] == MAX_TOKENS
    assert not works
    assert "~/.sanctum/logs/dragon.log" in said
    assert "`sanctum dragon stop` and `sanctum dragon start`" in said
    assert "sanctum haus start" not in said


# A file of an old Windows program, in "$(cat old.txt)": Python keeps the byte as an odd character.
ODD = "caf\udce9"


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("args", [["chat", ODD], ["yoda", "chat", ODD]])
def test_a_text_with_another_encoding_is_named(args: list[str]) -> None:
    """It was a traceback of 216 lines."""
    res = runner.invoke(app, args)
    assert res.exit_code == 1
    assert "error: this text is not plain text in UTF-8\nfix: save it as" in res.output


@pytest.mark.usefixtures("installed", "proxy")
def test_dragon_chat_names_a_text_with_another_encoding() -> None:
    res = runner.invoke(app, ["dragon", "chat"], input=b"caf\xe9\n")
    assert res.exit_code == 1
    assert "error: the text from the pipe is not plain text in UTF-8\nfix: save" in res.output


@pytest.mark.parametrize("road", ["argument", "file", "pipe"])
def test_brainstorm_names_a_text_with_another_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, road: str
) -> None:
    file = tmp_path / "old.txt"
    file.write_bytes(b"caf\xe9")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"caf\xe9"), encoding="utf-8"))
    with pytest.raises(UserError, match="is not plain text in UTF-8"):
        brainstorm_cmd._resolve_topic(
            ODD if road == "argument" else None, file if road == "file" else None
        )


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
    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_: pytest.fail("no wait repairs that"))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "certificate verify failed" in text
    assert "~/.sanctum/certs" in text
    assert "sanctum haus start" not in text
    assert ("sanctum haus install" in text) is not own_certificates


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("is_on", [True, False])
@pytest.mark.parametrize("command", [["chat", "hello"], ["dragon", "chat"]])
def test_a_question_waits_for_a_brain_that_is_starting(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, command: list[str], is_on: bool
) -> None:
    """After a start of the Mac the proxy says 503 until the model is there. After
    ``sanctum haus stop`` nobody starts it, so there is nothing to wait for."""
    waited: list[float] = []

    def model_is_there(*, timeout_s: float) -> None:
        waited.append(timeout_s)
        proxy.answers()

    proxy.refuses(NOBODY_LISTENS)
    monkeypatch.setattr(brain, "_is_on", lambda: is_on)
    monkeypatch.setattr(brain, "wait_for_answer", model_is_there)
    res = runner.invoke(app, command, input="hello\n")
    assert ("Hello from this Mac." in res.output) is is_on
    assert (res.exit_code == 0) is is_on
    assert len(waited) == is_on
    assert ("sanctum haus start" in res.output) is not is_on


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize(
    ("why", "times"),
    [
        (NOBODY_LISTENS, 2),
        (STILL_LOADS, 2),
        ("upstream timeout (TTFB budget)", 1),
        ("rate limited (429)", 1),
        ("OpenAI connection error: error sending request for url (https://api.example.com/v1)", 1),
        # The program of a user in front of a company. It can break off after it took the question.
        ("error sending request for url (http://127.0.0.1:4200/v1/chat/completions)", 1),
    ],
)
def test_only_a_question_that_nobody_has_begun_goes_out_again(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, why: str, times: int
) -> None:
    """The proxy says 503 for every silence. After a timeout a model has maybe worked, and the same
    question went out again at once. It cost the time 2 times, and with a company the money too."""
    waited: list[float] = []
    proxy.refuses(why)
    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", lambda *, timeout_s: waited.append(timeout_s))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "HTTP 503" in res.output
    assert (len(proxy.asked), len(waited)) == (times, times - 1)


def test_a_seat_that_goes_somewhere_else_gets_a_question_1_time(
    proxy: Proxy, seats: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait asks the brain of this Mac. That one was ready, so a seat with a company behind it
    got the same question again, less than 1 second after its timeout."""
    _move(seats, "council-finance")
    proxy.refuses("upstream timeout (TTFB budget)", seat="council-finance")
    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_: pytest.fail("it is another model"))
    works, said, _ = ui_cmd.dispatch_local_chat(model="council-finance", prompt="hello")
    assert not works
    assert "HTTP 503: upstream timeout" in said
    assert [question["body"]["model"] for question in proxy.asked] == ["council-finance"]


@pytest.mark.parametrize("fault", [httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout])
def test_a_question_that_was_on_its_way_does_not_go_out_again(
    monkeypatch: pytest.MonkeyPatch, fault: type[httpx.TransportError]
) -> None:
    """After a start of the Mac the proxy itself does not listen yet, so it never got the question.
    When the line breaks later, nobody knows what became of it."""
    asked: list[str] = []

    def ask_once() -> Iterator[str]:
        asked.append("hello")
        if len(asked) == 1:
            raise fault("no line")
        yield "Hello from this Mac."

    monkeypatch.setattr(brain, "_is_on", lambda: True)
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_: None)
    if fault is httpx.ConnectError:
        assert list(brain.patiently(ask_once)) == ["Hello from this Mac."]
    else:
        with pytest.raises(fault):
            list(brain.patiently(ask_once))
    assert len(asked) == (2 if fault is httpx.ConnectError else 1)


@pytest.mark.usefixtures("installed")
def test_a_question_does_not_wait_for_a_proxy_that_nobody_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_: pytest.fail("it waits"))
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "sanctum haus start" in res.output


@pytest.fixture
def certificates_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    """All that an uninstall leaves of the engine, and an install that stopped in the download."""
    for name in haus._COUNCIL_ENVS:
        monkeypatch.delenv(name, raising=False)
    certs = haus_cmd.mint_local_pki(Path.home() / ".sanctum" / "certs")
    monkeypatch.setattr(haus, "_CA_CERT", Path(certs["ca_cert"]))
    monkeypatch.setattr(proxyd, "DEFAULT_URL", "https://127.0.0.1:9")  # nobody listens there


@pytest.mark.no_haus_stub
@pytest.mark.usefixtures("certificates_stay")
@pytest.mark.parametrize("onboarding_first", [False, True])
def test_the_certificates_alone_are_no_engine(onboarding_first: bool) -> None:
    """With the onboarding first, chat went to Claude, and named a port that nobody knows."""
    if onboarding_first:
        _write_settings({})
    haus_cmd.ensure_hub_instance_yaml(Path.home() / SETTINGS)
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 1, res.output
    text = " ".join(res.output.split())
    assert "there is no model on this Mac yet" in text
    assert "sanctum haus install" in text
    shown = runner.invoke(app, ["status", "--json"])
    assert json.loads(shown.stdout)["default_provider"] is None
    rows = doctor._providers(config.load())
    assert {(row.status, row.detail) for row in rows} == {("REPORTING", "not set up")}


@pytest.mark.no_haus_stub
@pytest.mark.usefixtures("certificates_stay")
def test_a_hub_with_its_own_tools_never_had_the_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)
    _write_settings({"default_provider": "mlx_local"})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "sanctum haus start" in " ".join(res.output.split())


@pytest.mark.no_haus_stub
@pytest.mark.usefixtures("certificates_stay")
def test_a_proxy_that_the_user_names_needs_no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The brain of another Mac. An install on this one does not repair it."""
    monkeypatch.setenv(haus._COUNCIL_ENVS[0], "https://127.0.0.1:9")
    _write_settings({"default_provider": "mlx_local"})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "check that the server at https://127.0.0.1:9 runs" in text
    assert "sanctum haus install" not in text


@pytest.mark.parametrize("on_a_screen", [True, False])
def test_a_slow_first_word_is_explained_on_the_screen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], on_a_screen: bool
) -> None:
    def slowly() -> Iterator[str]:
        time.sleep(0.2)
        yield "at last"

    monkeypatch.setattr(brain, "NOTICE_AFTER_S", 0.01)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: on_a_screen)
    assert list(brain.patiently(slowly)) == ["at last"]
    assert (brain.LOADING in capsys.readouterr().err) is on_a_screen


def test_a_fast_answer_needs_no_explanation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(brain, "NOTICE_AFTER_S", 0.05)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert list(brain.patiently(lambda: iter(["now", " and here"]))) == ["now", " and here"]
    time.sleep(0.1)
    assert capsys.readouterr().err == ""


# ── sanctum chat without the engine ──────────────────────────────────


@pytest.fixture
def no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Mac on which nobody ran ``sanctum haus install``."""
    monkeypatch.setattr(haus, "is_present", lambda _component: False)


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize("settings", [False, True])
@pytest.mark.parametrize(
    ("command", "words", "step"),
    [
        (["chat", "hi"], "there is no model on this Mac yet", "sanctum haus install"),
        (["chat", "hi"], "there is no model on this Mac yet", "sanctum onboard"),
        (["code", "hi"], "Claude is not set up on this Mac", "your Anthropic API key"),
        (["chat", "-p", "gemini", "hi"], "Gemini is not set up", "your Google API key"),
        (["chat", "-p", "mlx_local", "hi"], "there is no model on", "sanctum haus install"),
    ],
)
def test_without_any_model_chat_names_the_way_to_one(
    command: list[str], words: str, step: str, settings: bool
) -> None:
    if settings:
        _write_settings({})
    res = runner.invoke(app, command)
    assert res.exit_code == 1, res.output
    text = " ".join(res.output.split())
    assert words in text
    assert step in text


SETTINGS = Path(".sanctum") / "instance.yaml"


def _write_settings(cli: dict[str, Any]) -> None:
    path = Path.home() / SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({**HOME_ENTRY, "cli": cli}), encoding="utf-8")


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    ("command", "cli"),
    [
        (["chat"], {"default_provider": "claude", "providers": {"claude": {"via": "direct"}}}),
        (["code"], {"default_provider": "gemini", "providers": {"claude": {"via": "direct"}}}),
        (["code"], {"providers": {"claude": {"via": "proxy", "endpoint": "http://127.0.0.1:3456"}}}),
        (
            ["chat"],
            {
                "default_provider": "mlx_local",
                "providers": {"mlx_local": {"endpoint": "http://127.0.0.1:1234", "model": "x"}},
            },
        ),
    ],
)
def test_a_model_of_the_user_needs_no_engine(command: list[str], cli: dict[str, Any]) -> None:
    _write_settings(cli)
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.return_value = iter(["ok"])
        res = runner.invoke(app, [*command, "hello"])
    assert res.exit_code == 0, res.output
    assert res.output == "ok\n"


@pytest.mark.usefixtures("no_engine")
def test_a_key_that_is_gone_from_the_keychain_names_the_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uninstall removes the keys, and leaves the settings."""

    def gone(*, account: str, service: str) -> str:
        raise KeychainEntryMissingError(f"Keychain entry missing: {account}, {service}")

    _write_settings({"default_provider": "claude", "providers": {"claude": {"via": "direct"}}})
    monkeypatch.setattr("sanctum_cli.keychain.read", gone)
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code != 0
    assert "sanctum onboard" in res.output


@pytest.mark.usefixtures("installed")
def test_claude_that_nobody_set_up_names_the_setup() -> None:
    """Without settings it means a proxy on this Mac, and a normal install has none."""
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.side_effect = RuntimeError("All connection attempts failed")
        res = runner.invoke(app, ["chat", "-p", "claude", "hello"])
    assert res.exit_code == 2, res.output
    assert "`sanctum onboard` asks for your Anthropic API key" in " ".join(res.output.split())


OWN_KEY = {"default_provider": "claude", "providers": {"claude": {"via": "direct"}}}


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    ("problem", "step"),
    [
        ("AuthenticationError", "`sanctum onboard` asks for your Anthropic API key"),
        ("Your credit balance is too low", "add credit to your account: https://platform.claude"),
        ("402 {'type': 'billing_error'}", "add credit to your account: https://platform.claude"),
        ("NotFoundError", "this model does not exist any more: run `sanctum update`"),
        ("400 prompt is too long: 1200000 tokens", "Give it a shorter one"),
        ("413 {'type': 'request_too_large'}", "Give it a shorter one"),
        ("temperature is not supported", "leave `--temperature` out"),
        ("Overloaded", "sanctum doctor"),
    ],
)
def test_what_a_cloud_model_refuses_gets_a_fix_that_helps(problem: str, step: str) -> None:
    _write_settings(OWN_KEY)
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.side_effect = RuntimeError(problem)
        res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert step in " ".join(res.output.split())


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    ("ended", "words", "code"),
    [
        ("refusal", "claude declined to answer this question", 2),
        ("max_tokens", "`--max-tokens` with a higher number allows more", 0),
        ("model_context_window_exceeded", "your text and the answer together are too long", 0),
        ("end_turn", "", 0),
    ],
)
def test_an_answer_that_ends_early_says_why(ended: str, words: str, code: int) -> None:
    _write_settings(OWN_KEY)
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.return_value = ["This much."]
        make.return_value.stop_reason = ended
        res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == code, res.output
    assert res.stdout.startswith("This much.")
    assert words in " ".join(res.stderr.split())
    assert (res.stderr == "") is (words == "")


@pytest.mark.usefixtures("no_engine")
def test_a_limit_that_is_too_low_for_the_first_word() -> None:
    """The model thinks first. It said "an empty answer", and sent the user to the doctor."""
    _write_settings(OWN_KEY)
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.return_value = []
        make.return_value.stop_reason = "max_tokens"
        res = runner.invoke(app, ["chat", "--max-tokens", "20", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert "claude reached the limit while it was still thinking" in text
    assert "give a higher `--max-tokens`" in text


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    ("problem", "asks_for_a_key"),
    [
        ("400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key.", True),
        ("400 INVALID_ARGUMENT. API Key not found. Please pass a valid API key.", True),
        ("403 PERMISSION_DENIED. Your API key was reported as leaked.", True),
        ("401 UNAUTHENTICATED. Request had invalid authentication credentials.", True),
        ("403 PERMISSION_DENIED. The API is disabled in your project.", False),
    ],
)
def test_what_google_says_about_a_key(problem: str, asks_for_a_key: bool) -> None:
    _write_settings({"default_provider": "gemini", "providers": {"gemini": {"via": "direct"}}})
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.side_effect = RuntimeError(problem)
        res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.output.split())
    assert ("asks for your Google API key" in text) is asks_for_a_key
    assert ("sanctum doctor" in text) is not asks_for_a_key


@pytest.mark.usefixtures("no_engine")
@pytest.mark.parametrize(
    ("problem", "step"),
    [
        ("429 Your prepayment credits are depleted.", "add credit to your account: https://ai.studio"),
        ("ClientError: 402 PAYMENT_REQUIRED.", "add credit to your account: https://ai.studio"),
        ("400 The input token count exceeds the maximum number of tokens", "Give it a shorter one"),
    ],
)
def test_what_google_says_about_the_account_and_the_text(problem: str, step: str) -> None:
    _write_settings({"default_provider": "gemini", "providers": {"gemini": {"via": "direct"}}})
    with patch("sanctum_cli.commands.chat.make_provider") as make:
        make.return_value.chat.side_effect = RuntimeError(problem)
        res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert step in " ".join(res.output.split())


@pytest.mark.parametrize("engine", ["no_engine", "installed"])
def test_a_server_of_the_user_that_does_not_answer_is_named(
    request: pytest.FixtureRequest, engine: str
) -> None:
    request.getfixturevalue(engine)
    server = "http://127.0.0.1:9"
    _write_settings(
        {
            "default_provider": "mlx_local",
            "providers": {"mlx_local": {"endpoint": server, "model": "x"}},
        }
    )
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert f"check that the server at {server} runs" in " ".join(res.output.split())


# ── An outage of a company ───────────────────────────────────────────


# Both companies, asked with a key of the user. The class Company below gives the addresses.
BY_KEY: dict[str, dict[str, Any]] = {
    "claude": {"via": "direct", "max_retries": 0},
    "gemini": {"via": "direct"},
}
OVERLOADED = b'{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
FIRST_WORDS = b"".join(
    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
    for event in (
        {
            "type": "message_start",
            "message": {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "claude",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hello from far away"},
        },
    )
)


class Company:
    """A stand-in for the servers of a company. Until it says something, nobody listens there."""

    def __init__(self, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked = 0
        self.answer = (200, "", b"")
        self._port = port
        self._monkeypatch = monkeypatch
        self._listen_at(9)  # a closed port

    def _listen_at(self, port: int) -> None:
        url = f"http://127.0.0.1:{port}"
        self._monkeypatch.setitem(BY_KEY["claude"], "endpoint", url)
        self._monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", url)

    def says(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.answer = (status, kind, body)
        self._listen_at(self._port)


@pytest.fixture
def company(monkeypatch: pytest.MonkeyPatch) -> Iterator[Company]:
    monkeypatch.setattr("sanctum_cli.keychain.read", lambda **_: "sk-not-a-real-key")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            state.asked += 1
            status, kind, body = state.answer
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        state = Company(server.server_port, monkeypatch)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield state
        server.shutdown()


def _last_event() -> dict[str, Any]:
    log = Path.home() / ".sanctum" / "telemetry" / "cli.jsonl"
    return dict(json.loads(log.read_text(encoding="utf-8").splitlines()[-1]))


INSTEAD = "The question goes to your local model instead."


@pytest.mark.usefixtures("installed", "company")
@pytest.mark.parametrize(
    "chosen",
    [
        {"default_provider": "claude"},
        {"routing": {"fallback": "claude"}},
        {"routing": {"rules": [{"when": {"intent": "chat"}, "then": "claude"}]}},
    ],
)
def test_the_brain_answers_when_the_usual_company_is_away(
    proxy: Proxy, chosen: dict[str, Any]
) -> None:
    """The question was lost, although the model on this Mac was there."""
    _write_settings({**chosen, "providers": BY_KEY})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 0, res.output
    assert res.stdout == "Hello from this Mac.\n"
    [line] = res.stderr.splitlines()
    assert line.startswith("Claude does not answer (Connection to 127.0.0.1:9 failed: ")
    assert line.endswith(f"). {INSTEAD}")
    [question] = proxy.asked
    assert question["body"]["messages"] == [{"role": "user", "content": "hello"}]
    assert question["x-sanctum-no-fallback"] == "1"
    event = _last_event()
    assert (event["provider"], event["route_rule"], event["status"]) == (
        "mlx_local",
        "outage.claude",
        "ok",
    )


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("flags", [[], ["--no-stream"]])
@pytest.mark.parametrize(
    ("kind", "answer", "why"),
    [
        ("claude", (529, OVERLOADED), "529 Overloaded"),
        ("claude", (500, b"{}"), "500"),
        ("claude", (502, b"<html>\n<body>Bad Gateway</body></html>"), "502 <html> <body>Bad Gateway"),
        ("claude", (500, b"nobody has the key sk-not-a-real-key"), "nobody has the key <your key>"),
        ("gemini", None, "no test opened port 9"),
        (
            "gemini",
            (503, b'{"error":{"code":503,"message":"The model is overloaded.","status":"UNAVAILABLE"}}'),
            "503 UNAVAILABLE",
        ),
    ],
)
def test_every_outage_counts(
    proxy: Proxy,
    company: Company,
    kind: str,
    answer: tuple[int, bytes] | None,
    why: str,
    flags: list[str],
) -> None:
    if answer:
        company.says(*answer)
    _write_settings({"default_provider": kind, "providers": BY_KEY})
    res = runner.invoke(app, ["chat", *flags, "hello"])
    assert res.exit_code == 0, res.output
    assert res.stdout == "Hello from this Mac.\n"
    [line] = res.stderr.splitlines()
    assert line.startswith(f"{kind.title()} does not answer (")
    assert why in line
    assert INSTEAD in line
    assert company.asked == (1 if answer else 0)


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("words_first", [False, True])
def test_an_outage_inside_an_answer_that_began(
    proxy: Proxy, company: Company, words_first: bool
) -> None:
    """After the first words, a second answer would only confuse."""
    stream = b"event: error\ndata: " + OVERLOADED + b"\n\n"
    company.says(200, FIRST_WORDS * words_first + stream, "text/event-stream")
    _write_settings({"default_provider": "claude", "providers": BY_KEY})
    res = runner.invoke(app, ["chat", "hello"])
    assert (INSTEAD in res.stderr) is not words_first
    if words_first:
        assert res.exit_code == 2, res.output
        assert res.stdout == "Hello from far away\n"
        assert "claude call failed" in res.stderr
        assert not proxy.asked
    else:
        assert res.exit_code == 0, res.output
        assert res.stdout == "Hello from this Mac.\n"


@pytest.mark.usefixtures("installed", "company")
@pytest.mark.parametrize("how", ["option", "environment", "code"])
def test_who_is_named_for_this_question_is_never_replaced(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _write_settings({"default_provider": "claude", "providers": BY_KEY})
    if how == "environment":
        monkeypatch.setenv("SANCTUM_PROVIDER", "claude")
    command = {"option": ["chat", "-p", "claude"], "environment": ["chat"], "code": ["code"]}[how]
    res = runner.invoke(app, [*command, "hello"])
    assert res.exit_code == 2, res.output
    assert "claude call failed" in res.stderr
    assert res.stdout == ""
    assert not proxy.asked


@pytest.mark.usefixtures("installed")
def test_a_question_to_the_brain_never_goes_to_a_company(
    monkeypatch: pytest.MonkeyPatch, company: Company
) -> None:
    company.says(200, b"{}")
    monkeypatch.setattr(proxyd, "DEFAULT_URL", "https://127.0.0.1:9")
    for cli in ({"default_provider": "mlx_local"}, {"routing": {"fallback": "mlx_local"}}, {}):
        _write_settings({**cli, "providers": BY_KEY})
        res = runner.invoke(app, ["chat", "hello"])
        assert res.exit_code == 2, res.output
        assert "mlx_local call failed" in res.stderr
    assert company.asked == 0


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, b'{"error":{"type":"invalid_request_error","message":"prompt is too long"}}'),
        (401, b'{"error":{"type":"authentication_error","message":"invalid x-api-key"}}'),
        (402, b'{"error":{"type":"billing_error","message":"no credit"}}'),
        (404, b'{"error":{"type":"not_found_error","message":"model: x"}}'),
        (429, b'{"error":{"type":"rate_limit_error","message":"slow down"}}'),
    ],
)
def test_a_refusal_is_no_outage(proxy: Proxy, company: Company, status: int, body: bytes) -> None:
    """The user can repair these. A quiet answer of another model would hide them."""
    company.says(status, body)
    _write_settings({"default_provider": "claude", "providers": BY_KEY})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "claude call failed" in res.stderr
    assert INSTEAD not in res.stderr
    assert not proxy.asked


@pytest.mark.usefixtures("installed", "company")
def test_a_mistake_in_the_address_is_no_outage(proxy: Proxy) -> None:
    claude = BY_KEY["claude"] | {"endpoint": "ftp://127.0.0.1:9"}
    _write_settings({"default_provider": "claude", "providers": {"claude": claude}})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert not proxy.asked


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize(
    ("name", "outage"),
    [
        ("ConnectError", True),
        ("ReadTimeout", True),
        ("RemoteProtocolError", True),
        ("ProxyError", True),
        ("LocalProtocolError", False),
        ("UnsupportedProtocol", False),
    ],
)
def test_the_sdks_have_2_libraries_for_the_same_errors(library: str, name: str, outage: bool) -> None:
    """Our own calls go through httpx, and Anthropic's SDK takes httpx2 and wraps its errors."""
    error = getattr(importlib.import_module(library), name)("why")
    assert is_outage(error) is outage
    wrapped = RuntimeError("Connection error.")
    wrapped.__cause__ = error
    assert is_outage(wrapped) is outage


@pytest.mark.usefixtures("company")
@pytest.mark.parametrize("engine", ["no_engine", "installed"])
def test_without_a_brain_of_our_own_an_outage_is_an_error(
    request: pytest.FixtureRequest, proxy: Proxy, engine: str
) -> None:
    """Another server of the user can belong to a company, so it gets no question by itself."""
    request.getfixturevalue(engine)
    server = {"mlx_local": {"endpoint": "http://127.0.0.1:1234"}} if engine == "installed" else {}
    _write_settings({"default_provider": "claude", "providers": BY_KEY | server})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "claude call failed" in res.stderr
    assert INSTEAD not in res.stderr
    assert not proxy.asked


@pytest.mark.usefixtures("installed", "company")
@pytest.mark.parametrize("moved", [True, False])
def test_a_seat_that_goes_somewhere_else_does_not_step_in(
    proxy: Proxy, seats: Path, moved: bool
) -> None:
    """The proxy can send a seat to a company, and the line promised the local model."""
    if moved:
        _move(seats, "council-finance")
    seat = {"mlx_local": {"model": "council-finance"}}
    _write_settings({"default_provider": "claude", "providers": BY_KEY | seat})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == (2 if moved else 0), res.output
    assert (INSTEAD in res.stderr) is not moved
    assert len(proxy.asked) == (0 if moved else 1)


@pytest.mark.usefixtures("installed")
@pytest.mark.parametrize("chosen", [{"default_provider": "claude"}, {"routing": {"fallback": "claude"}}])
def test_a_claude_that_nobody_set_up_is_no_outage(proxy: Proxy, chosen: dict[str, Any]) -> None:
    """The step that sets it up would be lost."""
    _write_settings(chosen)
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    assert "`sanctum onboard` asks for your Anthropic API key" in res.stderr
    assert not proxy.asked


@pytest.mark.usefixtures("installed", "company")
def test_nobody_answers_at_all(proxy: Proxy) -> None:
    proxy.refuses("no memory left")
    _write_settings({"default_provider": "claude", "providers": BY_KEY})
    res = runner.invoke(app, ["chat", "hello"])
    assert res.exit_code == 2, res.output
    text = " ".join(res.stderr.split())
    assert "Claude does not answer (Connection to 127.0.0.1:9 failed: " in text
    assert "error: mlx_local call failed" in text
    assert "no memory left" in text
    assert _last_event()["status"] == "error"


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
def test_dragon_chat_says_when_an_answer_reached_its_limit(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = "The answer stops there because it reached its limit. Say: go on."
    ends = iter(["length", "stop"])
    patiently = brain.patiently

    def next_answer(ask_once: Any) -> Iterator[str]:
        proxy.ends = next(ends)
        return patiently(ask_once)

    monkeypatch.setattr(brain, "patiently", next_answer)
    res = runner.invoke(app, ["dragon", "chat"], input="hello\ngo on\n")
    assert res.exit_code == 0, res.output
    first, second = res.output.split("Hello from this Mac.")[1:]
    assert limit in " ".join(first.split())
    assert limit not in " ".join(second.split())


@pytest.mark.usefixtures("installed")
def test_a_talk_that_gets_too_long_loses_its_oldest_part(proxy: Proxy) -> None:
    """It ended with "The local brain did not answer", and the talk was lost."""
    proxy.takes = 60  # room for 3 of the 26 characters that 1 question and its answer have
    res = runner.invoke(app, ["dragon", "chat"], input="next 1\nnext 2\nnext 3\nnext 4\nnext 5\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("Hello from this Mac.") == 5
    last = [m["content"] for m in proxy.asked[-1]["body"]["messages"]]
    assert last == ["next 3", "Hello from this Mac.", "next 4", "Hello from this Mac.", "next 5"]
    assert {asked["body"]["messages"][0]["role"] for asked in proxy.asked} == {"user"}


@pytest.mark.usefixtures("installed")
def test_a_question_that_is_too_long_does_not_end_the_talk(proxy: Proxy) -> None:
    proxy.takes = 60
    res = runner.invoke(app, ["dragon", "chat"], input=f"next 1\n{'long ' * 20}\nnext 2\n")
    assert res.exit_code == 0, res.output
    assert res.output.count("Hello from this Mac.") == 2
    assert "That is too long for the model on this Mac. Ask it shorter." in " ".join(
        res.output.split()
    )
    assert [m["content"] for m in proxy.asked[-1]["body"]["messages"]] == ["next 2"]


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


@pytest.mark.parametrize(
    ("engine", "model", "cli", "answers"),
    [
        (False, False, {}, None),
        (False, False, OWN_KEY, "claude"),
        (True, True, {}, "mlx_local"),
        (True, False, {}, None),  # after `sanctum haus install --skip-model`
        (True, True, OWN_KEY, "claude"),
        (True, False, OWN_KEY, "claude"),
    ],
)
def test_status_names_the_model_that_chat_asks(
    monkeypatch: pytest.MonkeyPatch,
    engine: bool,
    model: bool,
    cli: dict[str, Any],
    answers: str | None,
) -> None:
    """It said "claude" on a Mac on which nobody had set up any model."""
    _write_settings(cli)
    monkeypatch.setattr(haus, "is_present", lambda _component: engine)
    monkeypatch.setattr(haus_cmd, "is_rust_suite_installed", lambda: engine)
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda _state: model)
    shown = runner.invoke(app, ["status", "--json"])
    assert json.loads(shown.stdout)["default_provider"] == answers
    table = " ".join(runner.invoke(app, ["status"]).output.split())
    assert f"default provider {answers or 'none yet: sanctum haus install'}" in table
    assert f"router→{answers or 'none'} " in runner.invoke(app, ["status", "--oneline"]).output
