"""End-to-end tests for `sanctum chat`."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from sanctum_cli import cli, telemetry
from sanctum_cli.cli import app
from sanctum_cli.commands import brainstorm, chat, council
from sanctum_cli.errors import UserError
from sanctum_cli.providers.base import HealthSnapshot, Provider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import BinaryIO

runner = CliRunner()


class _FakeProvider(Provider):
    name = "fake"
    capabilities = 0  # type: ignore[assignment]

    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks

    def chat(self, _messages, _opts):  # type: ignore[no-untyped-def]
        yield from self._chunks

    def health(self) -> HealthSnapshot:
        return HealthSnapshot(ok=True, latency_ms=1, quota_remaining=None, detail=None)

    def cost(self, _usage):  # type: ignore[no-untyped-def]
        from decimal import Decimal

        return Decimal(0)


def test_chat_streams_to_stdout(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    fake = _FakeProvider(["Hello, ", "world."])
    with patch("sanctum_cli.commands.chat.make_provider", return_value=fake) as mp:
        result = runner.invoke(app, ["chat", "-p", "mlx_local", "hi"])
    assert result.exit_code == 0, result.stdout
    assert "Hello, world." in result.stdout
    mp.assert_called_once()
    args = mp.call_args
    assert args.args[0] == "mlx_local"


def test_chat_unknown_provider_returns_user_error(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    result = runner.invoke(app, ["chat", "-p", "openai", "hi"])
    assert result.exit_code == 1  # USER_ERROR
    combined = result.stdout + (result.stderr or "")
    assert "unknown provider" in combined.lower()


def test_chat_provider_failure_maps_to_provider_error(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))

    class _Boom(_FakeProvider):
        def chat(self, _messages, _opts):  # type: ignore[no-untyped-def]
            raise RuntimeError("upstream blew up")
            yield  # pragma: no cover

    with patch("sanctum_cli.commands.chat.make_provider", return_value=_Boom([])):
        result = runner.invoke(app, ["chat", "-p", "claude", "hi"])
    assert result.exit_code == 2  # PROVIDER_ERROR
    combined = result.stdout + (result.stderr or "")
    assert "claude" in combined.lower() or "provider" in combined.lower()


def test_a_company_that_quotes_the_key_puts_it_nowhere(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error stands on the screen, and in the telemetry file."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    key = "3f9a1c7be24d5860" * 4

    class _Quotes(_FakeProvider):
        _api_key = key

        def chat(self, _messages, _opts):  # type: ignore[no-untyped-def]
            raise RuntimeError(f"401 no user has the key {key}")
            yield  # pragma: no cover

    logged: list[str] = []
    monkeypatch.setattr(telemetry, "emit", lambda *_a, **fields: logged.append(fields["error"]))
    with patch("sanctum_cli.commands.chat.make_provider", return_value=_Quotes([])):
        result = runner.invoke(app, ["chat", "-p", "claude", "hi"])
    for said in (result.output, *logged):
        assert "401 no user has the key <your key>" in said
        assert key not in said
    assert len(logged) == 1


def test_chat_telemetry_records_route_and_provider(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    tel_path = tmp_path / "cli.jsonl"

    # Override the telemetry path inside config without altering the YAML
    real_load = __import__("sanctum_cli.config", fromlist=["load"]).load

    def patched_load(*args, **kwargs):  # type: ignore[no-untyped-def]
        cfg = real_load(*args, **kwargs)
        cfg.cli.telemetry.path = tel_path
        return cfg

    fake = _FakeProvider(["ok"])
    with (
        patch("sanctum_cli.commands.chat.make_provider", return_value=fake),
        patch("sanctum_cli.commands.chat.config.load", side_effect=patched_load),
    ):
        result = runner.invoke(app, ["chat", "-p", "claude", "ping"])
    assert result.exit_code == 0
    assert tel_path.exists()
    events = [json.loads(line) for line in tel_path.read_text().splitlines() if line]
    assert len(events) == 1
    e = events[0]
    assert e["command"] == "chat"
    assert e["provider"] == "claude"
    assert e["route_rule"] == "flag.provider"
    assert e["status"] == "ok"
    assert "prompt_redacted" in e
    assert str(e["prompt_redacted"]).startswith("sha256:")  # default redaction


def test_chat_reads_from_file(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    f = tmp_path / "p.txt"
    f.write_text("from-file", encoding="utf-8")
    captured: dict[str, object] = {}
    fake = _FakeProvider(["ack"])

    def make(name, _cfg):  # type: ignore[no-untyped-def]
        captured["name"] = name
        return fake

    with patch("sanctum_cli.commands.chat.make_provider", side_effect=make):
        result = runner.invoke(app, ["chat", "-p", "mlx_local", "-f", str(f)])
    assert result.exit_code == 0
    assert "ack" in result.stdout


def test_a_file_that_is_no_text_gets_a_clear_answer(
    tmp_path: Path, full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PDF ended in a traceback."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    f = tmp_path / "report.pdf"
    f.write_bytes(b"%PDF-1.7\n\xe2\xe3\xcf\xd3\n")
    result = runner.invoke(app, ["chat", "-p", "mlx_local", "-f", str(f)])
    assert result.exit_code == 1, result.output
    text = " ".join(result.output.split())
    assert "is not plain text in UTF-8" in text
    assert "encoding Unicode (UTF-8)" in text


@pytest.mark.parametrize("encoding", ["cp1252", "utf-16", "mac-roman"])
@pytest.mark.parametrize("through_a_pipe", [True, False])
def test_a_text_with_another_encoding_gets_the_step_that_helps(
    full_instance_yaml: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    encoding: str,
    through_a_pipe: bool,
) -> None:
    """Through a pipe it ended in a traceback. As a file it was "not a text file"."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    note = tmp_path / "note.txt"
    note.write_bytes("Résumé de l'été: ça va".encode(encoding))
    if through_a_pipe:
        result = runner.invoke(app, ["chat", "-p", "mlx_local"], input=note.read_bytes())
    else:
        result = runner.invoke(app, ["chat", "-p", "mlx_local", "-f", str(note)])
    assert result.exit_code == 1, result.output
    text = " ".join(result.output.split())
    assert "is not plain text in UTF-8" in text
    assert "encoding Unicode (UTF-8)" in text


@pytest.mark.parametrize("command", [["chat", "-p", "mlx_local"], ["code"]])
def test_a_file_and_a_question_go_together(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]
) -> None:
    """The program refused the 2 together, and docs/commands.md promises them."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    note = tmp_path / "note.txt"
    note.write_text("Milk, eggs, bread.\n", encoding="utf-8")
    fake = _FakeProvider(["ok"])
    asked: list[str] = []
    monkeypatch.setattr(fake, "chat", lambda m, _o: asked.append(m[0].content) or iter(["ok"]))
    with patch("sanctum_cli.commands.chat.make_provider", return_value=fake):
        result = runner.invoke(app, [*command, "-f", str(note), "What do I buy?"])
    assert result.exit_code == 0, result.output
    assert asked == ["Milk, eggs, bread.\n\n\nWhat do I buy?"]


GOES_ALONG = (
    "The text from the pipe goes along with the question. "
    "In a loop, write `< /dev/null` after the question."
)


@pytest.fixture
def pipe(monkeypatch: pytest.MonkeyPatch) -> Iterator[BinaryIO]:
    """A real pipe as stdin of the program. The test writes into the other end."""
    out, into = os.pipe()
    monkeypatch.setattr(chat, "_PIPE_WAIT_S", 0.2)
    with os.fdopen(out, encoding="utf-8") as reader, os.fdopen(into, "wb", buffering=0) as writer:
        monkeypatch.setattr(sys, "stdin", reader)
        yield writer


def test_a_text_from_a_pipe_goes_along_with_the_question(
    pipe: BinaryIO, capsys: pytest.CaptureFixture[str]
) -> None:
    """`cat notes.txt | sanctum chat "Sum this up"` left the text out, without a word."""
    pipe.write("Lait, œufs, pain.".encode())
    pipe.close()
    assert chat._resolve_prompt("What do I buy?", None) == "Lait, œufs, pain.\n\nWhat do I buy?"
    said = capsys.readouterr()
    assert said.err == f"{GOES_ALONG}\n"
    assert said.out == ""


def test_the_line_about_a_text_comes_before_the_end_of_the_text(
    pipe: BinaryIO, capsys: pytest.CaptureFixture[str]
) -> None:
    """`tail -f list.txt | while read ...`: that pipe stays open, and the program was silent."""
    pipe.write(b"Bob\n")
    asked: list[str] = []
    question = threading.Thread(target=lambda: asked.append(chat._resolve_prompt("Ann", None)))
    question.start()
    said, deadline = "", time.monotonic() + 30
    while GOES_ALONG not in said and time.monotonic() < deadline:
        time.sleep(0.01)
        said += capsys.readouterr().err
    assert GOES_ALONG in said
    assert not asked
    pipe.close()
    question.join(30)
    assert asked == ["Bob\n\n\nAnn"]


def test_a_question_that_comes_through_the_pipe_needs_no_word(
    pipe: BinaryIO, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe.write(b"What do I buy?")
    pipe.close()
    assert chat._resolve_prompt(None, None) == "What do I buy?"
    assert capsys.readouterr().err == ""


def test_the_way_out_for_a_loop_over_a_pipe(tmp_path: Path) -> None:
    """In `cat list.txt | while read ...` the first question takes the list. `< /dev/null` helps."""
    asks = "from sanctum_cli.commands.chat import _resolve_prompt as r; import sys; print([r(sys.argv[1], None)])"
    ask = f"{sys.executable} -c '{asks}'"
    names = tmp_path / "list.txt"
    names.write_text("Ann\nBob\nEve\n", encoding="utf-8")

    def loop(question: str) -> subprocess.CompletedProcess[str]:
        script = f"cat {names} | while read -r name; do {question}; done"
        return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, check=True)

    whole = loop(f'{ask} "$name"')
    assert whole.stdout.splitlines() == ["['Bob\\nEve\\n\\n\\nAnn']"]
    assert whole.stderr == f"{GOES_ALONG}\n"
    each = loop(f'{ask} "$name" < /dev/null')
    assert each.stdout.splitlines() == ["['Ann']", "['Bob']", "['Eve']"]
    assert each.stderr == ""


def test_an_empty_question_that_takes_the_list_along_says_so(
    pipe: BinaryIO, capsys: pytest.CaptureFixture[str]
) -> None:
    """A list that begins with an empty line: the rest went out as 1 question, without a word."""
    pipe.write(b"Ann\nBob\n")
    pipe.close()
    assert chat._resolve_prompt("", None) == "Ann\nBob\n"
    assert capsys.readouterr().err == f"{GOES_ALONG}\n"


def test_a_program_without_stdin_asks_for_a_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sanctum chat <&-` ended in "internal error: AttributeError"."""
    monkeypatch.setattr(sys, "stdin", None)
    with pytest.raises(UserError, match="no prompt provided"):
        chat._resolve_prompt(None, None)


def test_a_slow_command_in_front_of_the_pipe_gets_time(
    pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`curl -s https://example.com | sanctum chat "Sum this up"`."""
    monkeypatch.setattr(chat, "_PIPE_WAIT_S", 30)

    def answer_later() -> None:
        time.sleep(0.05)
        pipe.write(b"the page")
        pipe.close()

    server = threading.Thread(target=answer_later)
    server.start()
    assert chat._resolve_prompt("Sum this up", None) == "the page\n\nSum this up"
    server.join()


@pytest.mark.usefixtures("pipe")
def test_a_silent_pipe_does_not_stop_the_question(capsys: pytest.CaptureFixture[str]) -> None:
    """Over ssh, stdin is a pipe that stays open. The program must not wait for ever."""
    assert chat._resolve_prompt("hello", None) == "hello"
    said = capsys.readouterr()
    assert "Nothing came through the pipe" in said.err
    assert "For a slow command, add `-f /dev/stdin`, which waits." in said.err
    assert said.out == ""


def test_a_pipe_that_ends_without_a_word_is_no_text(
    pipe: BinaryIO, capsys: pytest.CaptureFixture[str]
) -> None:
    pipe.close()
    assert chat._resolve_prompt("hello", None) == "hello"
    assert capsys.readouterr().err == ""


def test_the_list_of_a_loop_stays_with_the_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`while read -r line; do sanctum chat "$line"; done < list.txt` asks each line."""
    names = tmp_path / "list.txt"
    names.write_text("first\nsecond\nthird\n", encoding="utf-8")
    with names.open(encoding="utf-8") as reader:
        monkeypatch.setattr(sys, "stdin", reader)
        assert chat._resolve_prompt("all", None) == "first\nsecond\nthird\n\n\nall"
    with names.open(encoding="utf-8") as reader:
        os.lseek(reader.fileno(), len("first\n"), os.SEEK_SET)  # the loop took its first line
        monkeypatch.setattr(sys, "stdin", reader)
        assert chat._resolve_prompt("first", None) == "first"
        assert os.lseek(reader.fileno(), 0, os.SEEK_CUR) == len("first\n")


@pytest.mark.usefixtures("pipe")
def test_in_a_terminal_nothing_waits_for_a_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The normal way to ask. The silent pipe stands in for a terminal: it is open, and no pipe."""
    monkeypatch.setattr(stat, "S_ISFIFO", lambda _mode: False)
    assert chat._resolve_prompt("hello", None) == "hello"
    assert capsys.readouterr().err == ""


def test_a_program_without_stdin_asks_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    assert chat._resolve_prompt("hello", None) == "hello"
    with Path(os.devnull).open(encoding="utf-8") as nothing:
        monkeypatch.setattr(sys, "stdin", nothing)
        assert chat._resolve_prompt("hello", None) == "hello"


@pytest.mark.parametrize("prompt", ["", "  ", None])
def test_an_empty_question_is_not_sent(pipe: BinaryIO, prompt: str | None) -> None:
    pipe.write(b"\n")
    pipe.close()
    with pytest.raises(UserError, match="no prompt provided"):
        chat._resolve_prompt(prompt, None)


# ── The same for the 2 commands that ask all seats ───────────────────


@pytest.fixture
def seats(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the seats get from ``sanctum council`` and ``sanctum brainstorm``."""
    got: list[str] = []

    def summon(_url: str, _verify: object, chosen: list[str], topic: str, *_a: object, **_k: object):
        got.append(topic)
        return [
            brainstorm.SeatResult(
                seat, "m", "m", "yes", None, "claude", brainstorm.Status.OK, False, None
            )
            for seat in chosen
        ]

    monkeypatch.setattr(brainstorm, "_summon", summon)
    monkeypatch.setattr(brainstorm, "_load_telemetry", lambda: None)
    monkeypatch.setattr(council, "council_ask", lambda q: got.append(q) or council.CouncilResult())
    return got


def _ask_the_seats(command: str, question: str | None, file: Path | None = None) -> None:
    if command == "council":
        council.council_command(question)
    else:
        brainstorm.brainstorm_command(question, file, url="http://127.0.0.1:4040")


@pytest.mark.parametrize("command", ["council", "brainstorm"])
def test_the_seats_get_the_text_from_a_pipe_too(
    pipe: BinaryIO, seats: list[str], capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Both commands left the text out, without a word."""
    pipe.write(b"Milk, eggs, bread.")
    pipe.close()
    _ask_the_seats(command, "What do I buy?")
    assert seats == ["Milk, eggs, bread.\n\nWhat do I buy?"]
    said = capsys.readouterr()
    assert GOES_ALONG in said.err
    assert "Milk" not in said.out  # a long text would push the answers away
    assert ("The council considers: What do I buy?" in said.out) is (command == "council")


@pytest.mark.usefixtures("pipe")
@pytest.mark.parametrize(
    ("command", "way"),
    [
        ("brainstorm", "add `-f /dev/stdin`, which waits."),
        ("council", "save its text in a file, and write `< FILE` after the question."),
    ],
)
def test_a_silent_pipe_does_not_stop_the_seats(
    seats: list[str], capsys: pytest.CaptureFixture[str], command: str, way: str
) -> None:
    _ask_the_seats(command, "What do I buy?")
    assert seats == ["What do I buy?"]
    said = " ".join(capsys.readouterr().err.split())
    assert "Nothing came through the pipe" in said
    assert f"For a slow command, {way}" in said


@pytest.mark.parametrize("command", ["council", "brainstorm"])
def test_the_way_that_a_silent_pipe_names_works(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seats: list[str], command: str
) -> None:
    note = tmp_path / "note.txt"
    note.write_text("Milk, eggs, bread.", encoding="utf-8")
    if command == "council":  # it has no --file
        with note.open(encoding="utf-8") as reader:
            monkeypatch.setattr(sys, "stdin", reader)
            _ask_the_seats(command, "What do I buy?")
    else:
        _ask_the_seats(command, "What do I buy?", note)
    assert seats == ["Milk, eggs, bread.\n\nWhat do I buy?"]


@pytest.mark.parametrize("ask", [cli.council_top, cli.brainstorm_top])
def test_a_photo_in_the_pipe_is_no_internal_error(
    pipe: BinaryIO,
    seats: list[str],
    capsys: pytest.CaptureFixture[str],
    ask: Callable[[str], None],
) -> None:
    pipe.write(b"\xff\xd8\xff\xe0")
    pipe.close()
    with pytest.raises(typer.Exit):
        ask("What is this?")
    said = " ".join(capsys.readouterr().err.split())
    assert "error: the text from the pipe is not plain text in UTF-8" in said
    assert seats == []


@pytest.mark.parametrize("question", ["Is [/b] closed?", "Is [bold] a word?"])
def test_the_council_shows_a_question_with_brackets_as_it_is(
    pipe: BinaryIO, seats: list[str], capsys: pytest.CaptureFixture[str], question: str
) -> None:
    """The first one ended in an internal error, after all seats had answered."""
    pipe.close()
    _ask_the_seats("council", question)
    assert seats == [question]
    assert f"The council considers: {question}" in capsys.readouterr().out


def test_the_council_room_keeps_the_lines_from_a_pipe(
    pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a question, each line is for the room."""
    lines: list[str] = []
    monkeypatch.setattr(council, "_repl", lambda: lines.append(sys.stdin.read()))
    pipe.write(b"/seats\n/quit\n")
    pipe.close()
    _ask_the_seats("council", None)
    assert lines == ["/seats\n/quit\n"]


@pytest.mark.parametrize("question", ["", "  "])
def test_an_empty_question_opens_no_council_room(
    pipe: BinaryIO, seats: list[str], monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    """In a loop over a list with an empty line, the room took the rest of the list."""
    monkeypatch.setattr(council, "_repl", lambda: pytest.fail("the room opened"))
    pipe.write(b"\n")
    pipe.close()
    with pytest.raises(UserError, match="no question provided"):
        _ask_the_seats("council", question)
    assert seats == []


@pytest.mark.parametrize("topic", ["", "  ", None])
def test_brainstorm_without_a_topic_says_so(pipe: BinaryIO, seats: list[str], topic: str | None) -> None:
    pipe.write(b"\n")
    pipe.close()
    with pytest.raises(UserError, match="no topic provided"):
        _ask_the_seats("brainstorm", topic)
    assert seats == []
