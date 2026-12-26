"""End-to-end CLI tests via Typer's testing harness."""

from __future__ import annotations

import json
import re
import sys
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import brainstorm, config_cmd
from sanctum_cli.errors import LocalError

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "sanctum" in result.stdout


def test_help_lists_status_and_config() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "status" in result.stdout
    assert "config" in result.stdout


def test_config_validate_minimal(
    minimal_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    result = runner.invoke(app, ["config", "validate"])
    assert result.exit_code == 0, result.stdout
    assert "valid" in result.stdout.lower()


def test_config_validate_json(
    minimal_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    result = runner.invoke(app, ["config", "validate", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["instance"]["slug"] == "test-instance"


def test_config_validate_bad_yaml_returns_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("instance:\n  bogus: 1\n", encoding="utf-8")  # missing required name/slug
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(bad))
    result = runner.invoke(app, ["config", "validate"])
    assert result.exit_code == 5  # ExitCode.CONFIG_ERROR
    combined = result.stdout + (result.stderr or "")
    assert "schema violation" in combined.lower() or "name" in combined


def test_config_validate_missing_returns_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(tmp_path / "nope.yaml"))
    result = runner.invoke(app, ["config", "validate"])
    assert result.exit_code == 5


def test_config_validate_prints_bracketed_values_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brackets in a path or a value are text, not Rich markup, and long lines never break."""
    target = tmp_path / "[site]" / "instance.yaml"
    target.parent.mkdir()
    target.write_text(
        'instance:\n  name: Box\n  slug: box\nflag: !!bool "[bold]maybe[/bold]"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(target))
    result = runner.invoke(app, ["config", "validate"])
    assert result.exit_code == 5
    lines = result.stderr.splitlines()
    assert lines[0] == (
        f'error: cannot read {target}: !!bool "[bold]maybe[/bold]" on line 4 '
        "is not a valid true/false value"
    )
    assert lines[1] == "fix: correct the value on line 4 or drop its tag, then re-run"


@pytest.mark.parametrize(
    ("default", "fallback", "first"),
    [
        ("claude", "mlx_local", "mlx_local"),
        ("mlx_local", "claude", "claude"),
        ("gemini", "gemini", None),
        ("gemini", "", None),
        ("", "gemini", None),
    ],
)
def test_2_providers_in_the_settings_and_the_one_that_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default: str, fallback: str, first: str | None
) -> None:
    """``routing.fallback`` won over ``default_provider`` without a word."""
    target = tmp_path / "instance.yaml"
    names = [f"  default_provider: {default}\n"] if default else []
    names += [f"  routing: {{fallback: {fallback}}}\n"] if fallback else []
    target.write_text(f"instance: {{name: X, slug: x}}\ncli:\n{''.join(names)}", encoding="utf-8")
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(target))
    for command in (["config", "validate"], ["status"]):
        shown = runner.invoke(app, command)
        assert shown.exit_code == 0, shown.output
        said = "".join(shown.stdout.split())  # a long path is broken into 2 lines
        assert f"defaultprovider{':' * (command != ['status'])}{first or 'gemini'}" in said
        words = (
            f"Your settings name 2 providers. `cli.routing.fallback` ({fallback}) wins over "
            f"`cli.default_provider` ({default}). To change that, open {target} and write the one "
            "that you want in both places."
        )
        assert ("".join(words.split()) in said) is (first is not None)
        assert ("2providers" in said) is (first is not None)


def test_the_help_of_chat_names_the_order_of_the_settings() -> None:
    said = " ".join(runner.invoke(app, ["chat", "--help"]).stdout.replace("\u2502", " ").split())
    names = ["SANCTUM_PROVIDER", "routing.rules", "routing.fallback", "default_provider"]
    assert sorted(names, key=said.index) == names


def test_status_oneline(
    minimal_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    result = runner.invoke(app, ["status", "--oneline"])
    assert result.exit_code == 0, result.stdout
    assert "sanctum" in result.stdout.lower()
    assert "router" in result.stdout.lower()


def test_status_json(
    minimal_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(minimal_instance_yaml))
    result = runner.invoke(app, ["status", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["instance"] == "Test Instance"
    assert payload["default_provider"] == "claude"
    assert "disk" in payload
    assert "telemetry" in payload


KEY = "sk-ant-" + "x" * 30
SETTING = "passphrase = correct horse"
WORDS = "error: it did not work\nfix: try again\n"


def _foresee_nothing(**_: Any) -> None:
    passphrase = SETTING
    raise RuntimeError(f"the server refused {KEY} at https://me:s3cret@x/, {len(passphrase)}")


REFUSED = "RuntimeError: the server refused <REDACTED_ANTHROPIC_KEY> at https://me:***@x/, 26\n"


def _put_it_in_words(*_args: Any, **_options: Any) -> None:
    try:
        raise ValueError(SETTING)
    except ValueError as exc:
        raise LocalError("it did not work", fix="try again") from exc


def _shell(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[object, str]:
    """The exit code and stderr of the command in a shell, with what Python does at its end."""
    code: object = 1
    try:
        app(args)
    except SystemExit as end:
        code = end.code
    except Exception as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    return code, capsys.readouterr().err


@pytest.fixture
def shell_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)


@pytest.mark.usefixtures("shell_hook")
def test_traceback_shows_where_an_unforeseen_error_came_from(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The option changed nothing."""
    monkeypatch.setattr(config_cmd, "validate_command", _foresee_nothing)
    code, said = _shell(["--traceback", "config", "validate"], capsys)
    assert code == 1
    assert said.startswith("Traceback (most recent call last):\n")
    assert f'  File "{__file__}", line ' in said
    assert ", in _foresee_nothing\n" in said
    assert said.endswith(f"\n{REFUSED}")
    assert KEY not in said
    assert SETTING not in said


@pytest.mark.usefixtures("shell_hook")
def test_an_unforeseen_error_is_2_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before, it was a frame of Python that showed keys and passwords as they are."""
    monkeypatch.setattr(config_cmd, "validate_command", _foresee_nothing)
    args = ["config", "validate"]
    code, said = _shell(args, capsys)
    assert code == 1
    assert said.startswith(f"error: {REFUSED}fix: ")
    assert said.count("\n") == 2
    advice = re.search("`sanctum (.*?) ...`", said)
    assert advice, said
    assert "in _foresee_nothing" in _shell([advice[1], *args], capsys)[1]


@pytest.mark.usefixtures("shell_hook")
@pytest.mark.parametrize(
    ("args", "function", "words", "exit_code"),
    [
        (["config", "validate"], "commands.config_cmd.validate_command", WORDS, 4),
        (["wizard"], "commands.wizard.wizard_command", WORDS, 4),
        (["soak", "backup", "--once"], "soak.run_soak", "soak error: it did not work\n", 1),
    ],
)
def test_traceback_shows_what_is_behind_an_error_in_words(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    function: str,
    words: str,
    exit_code: int,
) -> None:
    """Only the places and the names. The words can leave a message out on purpose."""
    monkeypatch.setattr(f"sanctum_cli.{function}", _put_it_in_words)
    assert _shell(args, capsys) == (exit_code, words)
    code, said = _shell(["--traceback", *args], capsys)
    assert code == exit_code
    assert said.startswith(words)
    assert ", in _put_it_in_words\n" in said
    assert "\nValueError\n" in said
    assert said.endswith("\nLocalError\n")
    assert SETTING not in said


@pytest.mark.usefixtures("shell_hook")
def test_the_advice_to_use_traceback_works(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _seat_health(*_: Any) -> None:
        raise KeyError("seats")

    monkeypatch.setattr(brainstorm, "_seat_health", _seat_health)
    args = ["brainstorm", "--url", "http://127.0.0.1:9", "a topic"]
    code, said = _shell(args, capsys)
    assert code == 4
    assert "error: council fan-out failed: KeyError: 'seats'" in said
    advice = re.search("`sanctum (.*?) brainstorm ...`", " ".join(said.split()))
    assert advice, said
    code, said = _shell([advice[1], *args], capsys)
    assert code == 4
    assert ", in _seat_health\n" in said
    assert "\nKeyError\n" in said
