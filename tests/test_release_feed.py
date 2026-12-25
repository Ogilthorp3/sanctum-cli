"""The update feed: no answer is an error, and an update never goes to an older version."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli import hive_pulse, release_feed
from sanctum_cli.cli import app
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import haus_cmd
from sanctum_cli.commands import update as update_cmd

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

runner = CliRunner()
RELEASES = "https://github.com/sanctum-haus/homebrew-sanctum/releases/download"


def _suite(tag: str, sha: str = "a" * 64) -> dict[str, str]:
    url = f"{RELEASES}/{tag}/sanctum-rust-suite-arm64.tar.gz"
    return {"rust_tag": tag, "rust_url": url, "rust_sha256": sha}


def _dragon(tag: str, sha: str = "b" * 64, mlx: str = "0.32.2") -> dict[str, str]:
    url = f"{RELEASES}/{tag}/sanctum-dragon-guest.zip"
    return {"dragon_tag": tag, "dragon_url": url, "dragon_sha256": sha, "mlx_lm_version": mlx}


def _have_suite(tag: str, sha: str = haus_cmd.DEFAULT_RUST_SHA256) -> None:
    haus_cmd.save_rust_state({"release_tag": tag, "tar_sha256": sha, "binaries": ["sanctum-mlx"]})
    binary = haus_cmd.sanctum_root() / "bin" / "sanctum-mlx"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("installed", encoding="utf-8")


def _have_dragon(tag: str, sha: str = dragon_cmd.DEFAULT_DRAGON_SHA256, **more: str) -> None:
    has = {"mlx_lm_version": "0.32.2", "packages_sha256": dragon_cmd._sha256_file(dragon_cmd.PACKAGES)}
    dragon_cmd.save_manifest({"release_tag": tag, "zip_sha256": sha, **has, **more})


def _down(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route to host")


FAULTS: dict[str, Callable[[httpx.Request], httpx.Response]] = {
    "no answer": _down,
    "server error": lambda _r: httpx.Response(503),
    "not json": lambda _r: httpx.Response(200, text="<html>"),
    "a list": lambda _r: httpx.Response(200, json=[]),
    "empty": lambda _r: httpx.Response(200, json={}),
    "another repository": lambda _r: httpx.Response(
        200,
        json={
            **_suite("rust-v9.0.0"),
            "rust_url": "https://github.com/somebody/evil/releases/download/v9/s.tar.gz",
            **_dragon("dragon-9"),
            "dragon_url": "https://github.com/somebody/evil/releases/download/v9/d.zip",
        },
    ),
    "a tag without a number": lambda _r: httpx.Response(
        200, json={**_suite("rust-latest"), **_dragon("dragon-latest")}
    ),
    "a number that is too long": lambda _r: httpx.Response(
        200, json={**_suite("rust-v" + "9" * 5000), **_dragon("dragon-" + "9" * 5000)}
    ),
}


@pytest.fixture(autouse=True)
def no_download(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record a download and refuse it."""
    seen: list[str] = []

    def refuse(url: str, *_a: Any, **_k: Any) -> None:
        seen.append(url)
        raise AssertionError(f"downloaded {url}")

    monkeypatch.setattr(haus_cmd, "download_and_install_rust_suite", refuse)
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", refuse)
    return seen


@pytest.mark.parametrize("fault", FAULTS)
def test_an_update_says_that_the_feed_gave_no_usable_answer(
    fault: str, no_download: list[str]
) -> None:
    _have_suite("rust-v1.0.12")
    _have_dragon("dragon-3")
    transport = httpx.MockTransport(FAULTS[fault])
    ok, message = haus_cmd.update_rust_suite_if_needed(transport=transport)
    assert not ok
    assert "update feed" in message
    assert "rust-v1.0.12" in message
    ok, message = dragon_cmd.update_dragon_if_needed(transport=transport)
    assert not ok
    assert "update feed" in message
    assert "dragon-3" in message
    assert no_download == []


def test_a_feed_that_takes_the_question_and_says_nothing_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(release_feed, "TIMEOUT_S", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, f"http://127.0.0.1:{server.getsockname()[1]}")
        # Without a time limit in the program, this ends the wait with another error.
        stop = threading.Timer(3, server.close)
        stop.start()
        try:
            with pytest.raises(release_feed.FeedError, match="timed out"):
                release_feed.read()
        finally:
            stop.cancel()


def test_no_answer_never_puts_an_older_suite_back(no_download: list[str]) -> None:
    """The version built into the program was used when the feed was silent."""
    _have_suite("rust-v1.0.99", "c" * 64)
    _have_dragon("dragon-99", "c" * 64)
    transport = httpx.MockTransport(_down)
    assert not haus_cmd.update_rust_suite_if_needed(transport=transport)[0]
    assert not dragon_cmd.update_dragon_if_needed(transport=transport)[0]
    assert no_download == []


def test_sanctum_update_ends_with_an_error_when_the_feed_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _have_suite("rust-v1.0.12")
    monkeypatch.setattr(update_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(
        update_cmd.subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, "", "")
    )
    for options in ([], ["--skip-self-test"], ["--dry-run"]):
        res = runner.invoke(app, ["update", "--after-brew", *options])  # tests have no network
        assert res.exit_code == 1, (options, res.output)
        assert "did not answer" in " ".join(res.output.split())


@pytest.mark.parametrize(
    ("installed", "offered"),
    [("rust-v1.0.12", "rust-v1.0.9"), ("rust-v1.1.0", "rust-v1.0.12"), ("rust-v2", "rust-v1.9.9")],
)
def test_an_older_suite_in_the_feed_is_not_an_update(
    installed: str, offered: str, no_download: list[str]
) -> None:
    _have_suite(installed)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=_suite(offered)))
    for dry_run in (True, False):
        ok, message = haus_cmd.update_rust_suite_if_needed(dry_run=dry_run, transport=transport)
        assert ok
        assert message.startswith("already up-to-date"), message
    assert no_download == []


def test_an_older_dragon_or_mlx_in_the_feed_is_not_an_update(no_download: list[str]) -> None:
    _have_dragon("dragon-10")
    older = httpx.MockTransport(lambda _r: httpx.Response(200, json=_dragon("dragon-9")))
    assert dragon_cmd.update_dragon_if_needed(transport=older)[1].startswith("already up-to-date")

    _have_dragon("dragon-3")
    same = _dragon("dragon-3", dragon_cmd.DEFAULT_DRAGON_SHA256, mlx="0.9.1")
    older_mlx = httpx.MockTransport(lambda _r: httpx.Response(200, json=same))
    ok, message = dragon_cmd.update_dragon_if_needed(dry_run=True, transport=older_mlx)
    assert ok
    assert message.startswith("already up-to-date"), message
    assert no_download == []


def test_a_new_mlx_lm_does_not_restart_the_rust_brain() -> None:
    _have_dragon("dragon-3", runtime="sanctum-mlx-rust")
    feed = _dragon("dragon-3", dragon_cmd.DEFAULT_DRAGON_SHA256, mlx="0.99.0")
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=feed))
    ok, message = dragon_cmd.update_dragon_if_needed(dry_run=True, transport=transport)
    assert ok
    assert message.startswith("already up-to-date"), message


@pytest.mark.parametrize(
    ("installed", "offered"), [("rust-v1.0.9", "rust-v1.0.12"), ("rust-v1.0.12", "rust-v1.1")]
)
def test_versions_are_compared_as_numbers(installed: str, offered: str) -> None:
    _have_suite(installed)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=_suite(offered)))
    ok, message = haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=transport)
    assert ok
    assert message == f"would upgrade {installed} -> {offered}"


def test_the_same_version_with_another_file_is_installed_again() -> None:
    _have_suite("rust-v1.0.12", "d" * 64)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=_suite("rust-v1.0.12")))
    ok, message = haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=transport)
    assert ok
    assert message.startswith("would upgrade")


def test_a_new_install_may_use_the_built_in_version_and_says_so() -> None:
    down = httpx.MockTransport(_down)
    suite, note = haus_cmd.rust_release_to_install(transport=down)
    assert suite["rust_tag"] == haus_cmd.DEFAULT_RUST_TAG
    assert note
    assert "did not answer" in note
    dragon, note = dragon_cmd.dragon_release_to_install(transport=down)
    assert dragon["dragon_tag"] == dragon_cmd.DEFAULT_DRAGON_TAG
    assert note
    assert "did not answer" in note


def test_a_new_install_takes_the_newer_of_the_feed_and_the_built_in_version() -> None:
    def feed(rust: str, dragon: str) -> httpx.MockTransport:
        body = {**_suite(rust), **_dragon(dragon)}
        return httpx.MockTransport(lambda _r: httpx.Response(200, json=body))

    newer, older = feed("rust-v99.0.0", "dragon-99"), feed("rust-v1.0.1", "dragon-1")
    assert haus_cmd.rust_release_to_install(transport=newer)[0]["rust_tag"] == "rust-v99.0.0"
    assert dragon_cmd.dragon_release_to_install(transport=newer)[0]["dragon_tag"] == "dragon-99"
    suite, note = haus_cmd.rust_release_to_install(transport=older)
    assert suite["rust_tag"] == haus_cmd.DEFAULT_RUST_TAG
    assert suite["rust_url"] == haus_cmd.DEFAULT_RUST_URL
    assert suite["rust_sha256"] == haus_cmd.DEFAULT_RUST_SHA256
    assert note is None
    dragon, note = dragon_cmd.dragon_release_to_install(transport=older)
    assert dragon["dragon_tag"] == dragon_cmd.DEFAULT_DRAGON_TAG
    assert note is None


def test_status_says_unknown_when_the_feed_is_silent() -> None:
    _have_suite("rust-v1.0.12")
    _have_dragon("dragon-3")
    for command in ("haus", "dragon"):
        res = runner.invoke(app, [command, "status", "--json"])  # tests have no network
        assert res.exit_code == 0, res.output
        info = json.loads(res.output)
        assert info["latest_tag"] is None
        assert "did not answer" in info["feed_error"]
        assert "unknown" in runner.invoke(app, [command, "status"]).output


def test_a_second_install_keeps_a_newer_suite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, no_download: list[str]
) -> None:
    """``sanctum haus install`` is also the repair. It must not go back when the feed is silent."""
    _have_suite("rust-v1.0.99", "c" * 64)
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    monkeypatch.setattr(haus_cmd, "ensure_sanctum_fonts", lambda: (True, "test"))
    res = runner.invoke(app, ["haus", "install", "--tier", "9b", "--skip-model", "--skip-boot"])
    assert res.exit_code == 0, res.output
    assert "Keeping the installed Rust suite rust-v1.0.99" in res.output
    state = haus_cmd.load_rust_state()
    assert state["release_tag"] == "rust-v1.0.99"
    assert state["tar_sha256"] == "c" * 64
    assert no_download == []
