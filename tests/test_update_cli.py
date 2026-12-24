"""Regression tests for ``sanctum update`` (M-CLI-5)."""

from __future__ import annotations

import http.server
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import certifi
import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import haus_cmd
from sanctum_cli.commands import self_test as st
from sanctum_cli.commands import update as update_cmd

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """An update feed on a port of this test. The test fills in the answer."""
    answer: dict[str, Any] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", f"http://127.0.0.1:{server.server_port}")
        yield answer
        server.shutdown()


def _install_suite(tag: str) -> None:
    haus_cmd.save_rust_state({"release_tag": tag, "tar_sha256": haus_cmd.DEFAULT_RUST_SHA256})
    binary = haus_cmd.sanctum_root() / "bin" / "sanctum-mlx"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("x", encoding="utf-8")


def test_the_new_program_does_the_suite_step_not_the_old_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, feed: dict[str, Any]
) -> None:
    """``brew upgrade`` deletes the folder of the program that runs, with its certificate list.

    After that the old code in memory cannot read the update feed. It hid the error and said
    "already up-to-date", so each suite arrived 1 update late."""
    cellar = tmp_path / "Cellar" / "sanctum-cli" / "1.0.22"
    cellar.mkdir(parents=True)
    certificates = cellar / "cacert.pem"
    shutil.copy(certifi.where(), certificates)
    monkeypatch.setattr(certifi, "where", lambda: str(certificates))
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    _install_suite("rust-v1.0.12")
    feed.update(
        rust_tag="rust-v99.0.0",
        rust_url=haus_cmd.DEFAULT_RUST_URL.replace(haus_cmd.DEFAULT_RUST_TAG, "rust-v99.0.0"),
        rust_sha256="a" * 64,
    )
    before = haus_cmd.fetch_latest_rust_release()
    assert before["rust_tag"] == "rust-v99.0.0", "with its own files, the program reads the feed"

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:2] == ["brew", "upgrade"]:
            shutil.rmtree(cellar)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(update_cmd.subprocess, "run", fake_run)
    res = runner.invoke(app, ["update"])

    assert "already up-to-date (rust-v1.0.12)" not in res.output
    assert res.exit_code == 0, res.output
    assert calls == [
        ["brew", "update"],
        ["brew", "upgrade", "sanctum-haus/sanctum/sanctum-cli"],
        ["/opt/homebrew/bin/sanctum", "update", "--after-brew"],
    ]


def test_after_brew_updates_the_suite_and_runs_the_self_test_without_brew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    _install_suite("rust-v1.0.12")
    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
    )
    monkeypatch.setattr(
        haus_cmd, "update_rust_suite_if_needed", lambda **_kw: (True, "upgraded to rust-v99.0.0")
    )
    res = runner.invoke(app, ["update", "--after-brew"])
    assert res.exit_code == 0, res.output
    assert "upgraded to rust-v99.0.0" in res.output
    assert calls == [["/opt/homebrew/bin/sanctum", "self-test"]]


def test_the_choices_of_the_user_reach_the_new_program(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
    )
    runner.invoke(app, ["update", "--skip-self-test", "--cli-only"])
    assert calls[-1] == [
        "/opt/homebrew/bin/sanctum",
        "update",
        "--after-brew",
        "--skip-self-test",
        "--cli-only",
    ]


@pytest.mark.parametrize("fails", ["update", "upgrade"])
def test_homebrew_speaks_for_itself_and_its_error_ends_the_update(
    fails: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """1.0.22 kept the words of Homebrew back. It showed the last 300 letters: "failed: --tenacity"."""
    started = tmp_path / "started"
    for name, script in (
        ("brew", f'echo "brew $1, no question: $HOMEBREW_NO_ASK"; [ "$1" != {fails} ]'),
        ("sanctum", f"touch {started}"),
    ):
        program = tmp_path / name
        program.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")

    result = runner.invoke(app, ["update"])

    assert f"brew {fails}, no question: 1" in capfd.readouterr().out, "in the terminal, at once"
    assert result.exit_code == 1
    assert f"`brew {fails}" in result.output
    assert not started.exists()


def test_a_new_program_that_does_not_start_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] != "brew":
            raise FileNotFoundError(2, "No such file or directory")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(update_cmd.subprocess, "run", fake_run)
    res = runner.invoke(app, ["update"])
    assert res.exit_code == 1
    assert "/opt/homebrew/bin/sanctum" in res.output


def test_a_suite_that_was_not_updated_is_not_called_a_failed_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_suite("rust-v1.0.12")
    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr(
        haus_cmd, "update_rust_suite_if_needed", lambda **_kw: (False, "the feed did not answer")
    )
    res = runner.invoke(app, ["update", "--after-brew"])
    assert res.exit_code == 1
    assert "the feed did not answer" in res.output
    assert "self-test failed" not in res.output


def test_update_spawns_subprocess_self_test_never_in_process(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fail_in_process(*_a: object, **_kw: object) -> None:
        raise AssertionError("must not call self_test_command in-process")

    def fake_which(name: str) -> str | None:
        if name == "brew":
            return "/opt/homebrew/bin/brew"
        if name == "sanctum":
            return "/opt/homebrew/bin/sanctum"
        return None

    monkeypatch.setattr(update_cmd.shutil, "which", fake_which)
    monkeypatch.setattr(update_cmd.subprocess, "run", fake_run)
    monkeypatch.setattr(st, "self_test_command", fail_in_process)

    res = runner.invoke(app, ["update", "--after-brew"])
    assert res.exit_code == 0, res.output
    assert calls == [["/opt/homebrew/bin/sanctum", "self-test"]]


def test_resolve_self_test_cmd_falls_back_to_sys_executable(monkeypatch) -> None:
    monkeypatch.setattr(update_cmd.shutil, "which", lambda _n: None)
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    assert update_cmd._resolve_self_test_cmd() == [sys.executable, "-m", "sanctum_cli", "self-test"]


def test_update_propagates_nonzero_self_test_exit(monkeypatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        rc = 1 if cmd[0] != "brew" else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(update_cmd.subprocess, "run", fake_run)

    res = runner.invoke(app, ["update", "--after-brew"])
    assert res.exit_code == 1
    assert "self-test failed" in res.output.lower()

    # The first half ends with the exit code of the second half.
    assert runner.invoke(app, ["update"]).exit_code == 1


def test_update_dry_run_and_skip_self_test_and_missing_brew(monkeypatch) -> None:
    monkeypatch.setattr(update_cmd.shutil, "which", lambda _n: None)
    res_dry = runner.invoke(app, ["update", "--dry-run"])
    assert res_dry.exit_code == 0

    res_missing = runner.invoke(app, ["update"])
    assert res_missing.exit_code == 1
    assert "brew" in res_missing.output.lower()

    calls: list[list[str]] = []
    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "", ""))[1],
    )
    res_skip = runner.invoke(app, ["update", "--after-brew", "--skip-self-test"])
    assert res_skip.exit_code == 0
    assert calls == []
