"""The Python Dragon has exactly the packages of 1 list, each with 1 version and its checksums."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import release_feed
from sanctum_cli.cli import app
from sanctum_cli.commands import dragon as dragon_cmd

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


@pytest.fixture(autouse=True)
def _a_feed_with_a_version_that_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    feed = {
        "dragon_tag": dragon_cmd.DEFAULT_DRAGON_TAG,
        "dragon_url": dragon_cmd.DEFAULT_DRAGON_URL,
        "dragon_sha256": dragon_cmd.DEFAULT_DRAGON_SHA256,
        "mlx_lm_version": "0.99.0",
    }
    monkeypatch.setattr(release_feed, "read", lambda **_k: feed)


class Uv:
    """A stand-in for uv. It installs nothing, and it knows what somebody asked for."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []
        self.works = True

    def __call__(self, cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pip", "install"]:
            self.asked.append(cmd[3:])
            if not self.works:
                raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def uv(monkeypatch: pytest.MonkeyPatch) -> Uv:
    uv = Uv()
    monkeypatch.setattr(dragon_cmd.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}")
    monkeypatch.setattr(dragon_cmd.subprocess, "run", uv)
    return uv


def _dragon_of_an_older_version() -> None:
    dragon_cmd.save_manifest(
        {
            "release_tag": dragon_cmd.DEFAULT_DRAGON_TAG,
            "zip_sha256": dragon_cmd.DEFAULT_DRAGON_SHA256,
            "mlx_lm_version": dragon_cmd.DEFAULT_MLX_LM_VERSION,
        }
    )


def test_every_package_has_1_version_and_a_checksum() -> None:
    text = dragon_cmd.PACKAGES.read_text(encoding="utf-8")
    assert "make dragon-packages" in text  # how to renew it
    assert "\ndragon-packages:\n" in (ROOT / "Makefile").read_text(encoding="utf-8")

    entries = re.sub(r"\\\n|^ *#.*\n", "", text, flags=re.MULTILINE).splitlines()
    pinned = {}
    for entry in entries:
        found = re.fullmatch(r"([a-z0-9-]+)==([\w.]+)(?: +--hash=sha256:[0-9a-f]{64})+", entry)
        assert found, entry[:80]
        pinned[found[1]] = found[2]
    assert pinned["mlx-lm"] == dragon_cmd.DEFAULT_MLX_LM_VERSION, "run `make dragon-packages`"
    behind = {"mlx", "mlx-metal", "numpy", "transformers", "tokenizers", "huggingface-hub"}
    assert behind <= set(pinned)


def test_an_install_gets_exactly_this_list(uv: Uv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dragon_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(dragon_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(dragon_cmd, "detect_ram_gb", lambda: 16)
    sha = dragon_cmd.DEFAULT_DRAGON_SHA256
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", lambda *_a, **_k: sha)

    res = runner.invoke(app, ["dragon", "install", "--runtime", "python"])
    assert res.exit_code == 0, res.output
    assert "0.99.0" not in res.output
    python = dragon_cmd.dragon_dir() / ".venv" / "bin" / "python"
    checked = ["--require-hashes", "--only-binary", ":all:", "-r", str(dragon_cmd.PACKAGES)]
    assert uv.asked == [["--python", str(python), *checked]]

    ok, said = dragon_cmd.update_dragon_if_needed()
    assert ok
    assert said.startswith("already up-to-date"), said


def test_a_dragon_that_is_there_gets_the_list_too(
    uv: Uv, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Also when mlx-lm keeps its number, for example for a fix in a package behind it."""
    _dragon_of_an_older_version()
    status = json.loads(runner.invoke(app, ["dragon", "status", "--json"]).output)
    assert status["update_available"] is True

    what = f"the Python packages of dragon-3 (mlx-lm {dragon_cmd.DEFAULT_MLX_LM_VERSION})"
    assert dragon_cmd.update_dragon_if_needed(dry_run=True) == (True, f"would renew {what}")
    assert uv.asked == []

    uv.works = False
    ok, said = dragon_cmd.update_dragon_if_needed()
    assert not ok
    assert said.startswith("failed:")
    uv.works = True
    assert dragon_cmd.update_dragon_if_needed() == (True, f"renewed {what}")
    assert dragon_cmd.update_dragon_if_needed()[1].startswith("already up-to-date")
    status = json.loads(runner.invoke(app, ["dragon", "status", "--json"]).output)
    assert status["update_available"] is False

    renewed = tmp_path / "dragon-packages.txt"
    renewed.write_text("another list", encoding="utf-8")
    monkeypatch.setattr(dragon_cmd, "PACKAGES", renewed)
    assert dragon_cmd.update_dragon_if_needed() == (True, f"renewed {what}")
    assert uv.asked[-1][-1] == str(renewed)


def test_a_newer_mlx_lm_and_the_rust_brain_stay_as_they_are(uv: Uv) -> None:
    _dragon_of_an_older_version()
    old = dragon_cmd.load_manifest()
    for more in ({"mlx_lm_version": "0.99.0"}, {"runtime": "sanctum-mlx-rust"}):
        dragon_cmd.save_manifest({**old, **more})
        ok, said = dragon_cmd.update_dragon_if_needed()
        assert ok
        assert said.startswith("already up-to-date"), said
    assert uv.asked == []
