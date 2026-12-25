"""A Mac that cannot use the download is told so before the download, in 1 sentence."""

from __future__ import annotations

import collections
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import haus_cmd

runner = CliRunner()
GB = 1_000_000_000
Usage = collections.namedtuple("Usage", "total used free")
SKIP = "SANCTUM_SKIP_PREFLIGHT"


class _WentOnError(Exception):
    """The program went on to the download."""


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A Mac that the test describes. A download raises, so that the test sees it."""
    monkeypatch.delenv(SKIP)
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")

    def download(*_a: Any, **_k: Any) -> None:
        raise _WentOnError

    monkeypatch.setattr(haus_cmd, "download_and_install_rust_suite", download)
    monkeypatch.setattr(haus_cmd, "download_hf_snapshot", download)
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", download)

    def describe(*, macos: str = "27.3.1", ram_gb: int = 64, free_gb: int = 500) -> None:
        def run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
            out = f"{macos}\n" if Path(cmd[0]).name == "sw_vers" else ""
            return subprocess.CompletedProcess(cmd, 0, out, "")

        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: ram_gb)
        monkeypatch.setattr(dragon_cmd, "detect_ram_gb", lambda: ram_gb)
        monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(10**12, 0, free_gb * GB))

    return describe


def _install(*options: str) -> tuple[bool, str]:
    """Whether ``sanctum haus install`` went on to a download, and what it printed."""
    res = runner.invoke(app, ["haus", "install", *options])
    text = " ".join(res.output.split())
    went_on = "Rust suite install failed" in text or isinstance(res.exception, _WentOnError)
    assert went_on or res.exit_code == 1, res.output
    return went_on, text


@pytest.mark.parametrize("macos", ["14.7.2", "14.0", "13.6.9"])
def test_an_older_macos_stops_the_install(mac: Any, macos: str) -> None:
    mac(macos=macos)
    went_on, text = _install()
    assert not went_on
    assert (
        f"The Rust suite {haus_cmd.DEFAULT_RUST_TAG} needs macOS 15 or newer, "
        f"and this Mac has macOS {macos} ({SKIP}=1 skips this check)." in text
    )


@pytest.mark.parametrize("macos", ["15.0", "15.6.1", "26.5.2", "27.3.1"])
def test_a_macos_that_is_new_enough_goes_on(mac: Any, macos: str) -> None:
    mac(macos=macos)
    assert _install()[0]


def test_too_little_memory_stops_the_install(mac: Any) -> None:
    mac(ram_gb=8)
    went_on, text = _install()
    assert not went_on
    assert "needs 16 GB of memory, and this Mac has 8 GB" in text
    assert SKIP in text
    mac(ram_gb=16)
    assert _install()[0]


def test_a_full_disk_stops_the_install(mac: Any) -> None:
    mac(ram_gb=32, free_gb=28)  # the 27B model: 16 GB, the suite: 2 GB, room to work: 10 GB
    went_on, text = _install()
    assert not went_on
    assert "needs 29 GB of free disk space" in text
    assert "this Mac has 28 GB free" in text
    assert SKIP in text
    mac(ram_gb=32, free_gb=29)
    assert _install()[0]
    mac(ram_gb=16, free_gb=18)  # the 9B model: 6 GB
    assert _install()[0]
    mac(ram_gb=32, free_gb=3)  # without a model, only the suite has to fit
    assert _install("--skip-model")[0]


NO_CONNECTION = "Check your internet connection, then run sanctum haus install again."
NO_FAULT_OF_YOURS = "The server answered with an error, so your connection works."


def _from_the_server(status: int) -> httpx.HTTPStatusError:
    there = httpx.Request("GET", "https://github.com/suite.tar.gz")
    return httpx.HTTPStatusError(f"{status}", request=there, response=httpx.Response(status))


@pytest.mark.parametrize(
    ("error", "step"),
    [
        (httpx.ConnectError("[Errno 61] Connection refused"), NO_CONNECTION),
        (httpx.ReadTimeout("timed out"), NO_CONNECTION),
        (_from_the_server(404), NO_FAULT_OF_YOURS),
        (_from_the_server(503), NO_FAULT_OF_YOURS),
        (ValueError("SHA-256 mismatch"), ""),
    ],
)
def test_a_failed_download_names_the_next_step(
    mac: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, step: str
) -> None:
    """It said "Connection refused", and nothing else. Later, each error was the connection."""
    mac()

    def download(*_a: Any, **_k: Any) -> None:
        raise error

    monkeypatch.setattr(haus_cmd, "download_and_install_rust_suite", download)
    text = _install()[1]
    assert str(error) in text
    assert [s for s in (NO_CONNECTION, NO_FAULT_OF_YOURS) if s in text] == ([step] if step else [])

    monkeypatch.setattr(haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, []))
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "download_hf_snapshot", download)
    text = _install()[1]
    assert "Model download failed" in text
    assert [s for s in (NO_CONNECTION, NO_FAULT_OF_YOURS) if s in text] == ([step] if step else [])
    assert ("It keeps each file that is complete." in text) is bool(step)


def test_what_is_already_there_does_not_need_room_again(mac: Any) -> None:
    mac(ram_gb=32, free_gb=14)
    assert not _install()[0]
    folder = Path.home() / "models" / "mlx" / "Arete-27B-MLX-4bit"
    folder.mkdir(parents=True)
    (folder / "model-00001-of-00003.safetensors").touch()
    os.truncate(folder / "model-00001-of-00003.safetensors", 15 * GB)  # takes no real room
    assert _install()[0]


def test_the_variable_skips_the_check(mac: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mac(macos="15.0", ram_gb=8, free_gb=1)
    monkeypatch.setenv(SKIP, "1")
    assert _install()[0]


def test_without_a_model_the_memory_does_not_matter(mac: Any) -> None:
    mac(ram_gb=8)
    assert not _install()[0]
    assert _install("--skip-model")[0]
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.12", "tar_sha256": "old"})
    ok, said = haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=_feed("rust-v99.0.0"))
    assert ok, said
    _with_a_model(release_tag="rust-v1.0.12", tar_sha256="old")
    ok, said = haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=_feed("rust-v99.0.0"))
    assert not ok
    assert "needs 16 GB of memory, and this Mac has 8 GB" in said


def test_a_dry_run_tells_it_too(mac: Any) -> None:
    mac(macos="14.7.2")
    went_on, text = _install("--dry-run")
    assert not went_on
    assert "needs macOS 15" in text


def _feed(tag: str, **more: str) -> httpx.MockTransport:
    url = f"https://github.com/sanctum-haus/homebrew-sanctum/releases/download/{tag}/s.tar.gz"
    body = {"rust_tag": tag, "rust_url": url, "rust_sha256": "a" * 64, **more}
    return httpx.MockTransport(lambda _r: httpx.Response(200, json=body))


@pytest.mark.parametrize(
    ("macos", "min_macos", "stops"),
    [
        ("27.3.1", "28.0", True),
        ("26.1", "26.0", False),
        ("14.7.2", "", True),  # no word from the feed: the number next to the built-in suite
        ("14.7.2", "soon", True),
        ("14.7.2", "14.0", True),  # a mistake in the feed: the suite would not run on this Mac
        ("15.6", "14.0", False),
        ("15.1", "15.2", True),
    ],
)
def test_the_feed_can_only_raise_the_oldest_macos(
    mac: Any, macos: str, min_macos: str, stops: bool
) -> None:
    mac(macos=macos)
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0", "tar_sha256": "old"})
    more = {"min_macos": min_macos} if min_macos else {}
    ok, message = haus_cmd.update_rust_suite_if_needed(
        dry_run=True, transport=_feed("rust-v99.0.0", **more)
    )
    assert ok is not stops, message
    if stops:
        needs = min_macos if min_macos in ("28.0", "15.2") else "15"
        assert f"rust-v99.0.0 needs macOS {needs} or newer" in message
        assert "You still have rust-v1.0.0." in message


def _with_a_model(**state: str) -> None:
    """The Mac has a Rust suite and the files of a model."""
    folder = Path.home() / "models" / "mlx" / "a-model"
    folder.mkdir(parents=True)
    (folder / "model.safetensors").touch()
    haus_cmd.save_rust_state({**state, "model_dir": str(folder)})


def test_an_update_stops_before_the_download(mac: Any) -> None:
    _with_a_model(release_tag="rust-v1.0.0", tar_sha256="old")
    for wrong in ({"macos": "14.0"}, {"ram_gb": 8}, {"free_gb": 1}):
        mac(**wrong)
        ok, message = haus_cmd.update_rust_suite_if_needed(transport=_feed("rust-v99.0.0"))
        assert not ok
        assert SKIP in message, message


def test_the_python_dragon_asks_for_disk_and_memory(mac: Any) -> None:
    for wrong, word in (({"ram_gb": 8}, "memory"), ({"free_gb": 20}, "free disk space")):
        mac(**wrong)
        res = runner.invoke(app, ["dragon", "install", "--runtime", "python", "--tier", "27b"])
        assert res.exit_code == 1
        assert word in " ".join(res.output.split())
        assert SKIP in res.output
