"""The local models come from 1 pinned revision, and each file has 1 known SHA-256."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import haus_cmd

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

REPO, REVISION = "somebody/small-model", "c" * 40
CONTENT = {"config.json": b'{"small": true}', "model.safetensors": b"numbers" * 1000}


class Site:
    """Hugging Face, with files that a test can change."""

    def __init__(self) -> None:
        self.files: dict[str, bytes | Iterator[bytes]] = dict(CONTENT)
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path.startswith("/api/"):
            names = [{"rfilename": name} for name in self.files]
            return httpx.Response(200, json={"siblings": names})
        return httpx.Response(200, content=self.files[request.url.path.rsplit("/", 1)[1]])


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    from sanctum_cli import model_pins

    files = tuple(
        model_pins.File(name, len(data), hashlib.sha256(data).hexdigest())
        for name, data in CONTENT.items()
    )
    monkeypatch.setitem(model_pins.MODELS, REPO, model_pins.Model(REPO, REVISION, files))
    return Site()


def _fetch(site: Site, folder: Path, repo: str = REPO) -> None:
    haus_cmd.download_hf_snapshot(repo, folder, transport=httpx.MockTransport(site))


def test_each_model_of_the_install_has_complete_pins() -> None:
    from sanctum_cli import model_pins

    assert set(model_pins.MODELS) == {dragon_cmd.MODEL_27B, dragon_cmd.MODEL_9B}
    for model in model_pins.MODELS.values():
        assert re.fullmatch("[0-9a-f]{40}", model.revision)
        names = [file.name for file in model.files]
        assert len(set(names)) == len(names)
        assert {"config.json", "tokenizer.json", "model.safetensors.index.json"} <= set(names)
        # Every numbered part of the weights is there: 1 of N to N of N.
        parts = [re.fullmatch(r"model-(\d+)-of-(\d+)\.safetensors", name) for name in names]
        numbers = [(int(part[1]), int(part[2])) for part in parts if part]
        assert numbers == [(n, len(numbers)) for n in range(1, len(numbers) + 1)]
        for file in model.files:
            assert re.fullmatch("[0-9a-f]{64}", file.sha256)
            assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", file.name)  # stays in its folder
            assert file.size > 0
    assert dragon_cmd.MODEL_BYTES[dragon_cmd.MODEL_9B] == 5_977_071_733
    assert dragon_cmd.MODEL_BYTES[dragon_cmd.MODEL_27B] == 16_081_485_353


def test_the_files_come_from_the_pinned_revision(site: Site, tmp_path: Path) -> None:
    _fetch(site, tmp_path / "model")
    assert site.paths == [f"/{REPO}/resolve/{REVISION}/{name}" for name in CONTENT]
    assert {p.name: p.read_bytes() for p in (tmp_path / "model").iterdir()} == CONTENT


def test_a_complete_download_is_not_fetched_again(site: Site, tmp_path: Path) -> None:
    _fetch(site, tmp_path)
    site.paths.clear()
    _fetch(site, tmp_path)
    assert site.paths == []
    (tmp_path / "config.json").unlink()
    _fetch(site, tmp_path)
    assert site.paths == [f"/{REPO}/resolve/{REVISION}/config.json"]


def test_a_damaged_copy_of_the_right_size_is_fetched_again(site: Site, tmp_path: Path) -> None:
    _fetch(site, tmp_path)
    weights = tmp_path / "model.safetensors"
    weights.write_bytes(b"damaged".ljust(weights.stat().st_size, b"-"))
    _fetch(site, tmp_path)
    assert weights.read_bytes() == CONTENT["model.safetensors"]


def test_another_file_on_the_real_page_of_the_model_stops_the_download(tmp_path: Path) -> None:
    site = Site()
    site.files = {"README.md": b"This is not the page of this model."}
    with pytest.raises(RuntimeError, match=r"README\.md is not the file"):
        _fetch(site, tmp_path / "model", dragon_cmd.MODEL_9B)
    assert list((tmp_path / "model").iterdir()) == []


@pytest.mark.parametrize("change", ["same size", "shorter", "longer"])
def test_a_different_download_is_thrown_away(site: Site, tmp_path: Path, change: str) -> None:
    good = CONTENT["model.safetensors"]
    site.files["model.safetensors"] = {
        "same size": good[::-1],
        "shorter": good[:-1],
        "longer": good + b"!",
    }[change]
    with pytest.raises(haus_cmd.ModelFileError, match=r"model\.safetensors is not the file"):
        _fetch(site, tmp_path / "model")
    assert [p.name for p in (tmp_path / "model").iterdir()] == ["config.json"]


def test_a_download_that_does_not_end_is_stopped(site: Site, tmp_path: Path) -> None:
    """The size is known, so a server that goes on for ever cannot fill the disk."""
    sent = []

    def too_much() -> Iterator[bytes]:
        for number in range(20):  # it does end, so that this test cannot hang
            sent.append(number)
            yield b"x" * 1024 * 1024

    site.files["model.safetensors"] = too_much()
    with pytest.raises(haus_cmd.ModelFileError, match=r"model\.safetensors is not the file"):
        _fetch(site, tmp_path / "model")
    assert len(sent) < 10


@pytest.mark.parametrize(("tampered", "exit_code"), [(True, 1), (False, 0)])
def test_the_second_model_of_a_big_mac(
    tampered: bool, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost connection leaves out the second model, as before. A wrong file stops the install."""

    def download(repo: str, *_a: Any, **_k: Any) -> None:
        if repo == dragon_cmd.MODEL_9B:
            if tampered:
                raise haus_cmd.ModelFileError("config.json is not the file")
            raise httpx.ConnectError("the line is down")

    def rust(*_a: Any, **_k: Any) -> tuple[str, list[str]]:
        return "a" * 64, ["sanctum-mlx"]

    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 64)
    monkeypatch.setattr(haus_cmd, "download_and_install_rust_suite", rust)
    monkeypatch.setattr(haus_cmd, "download_hf_snapshot", download)
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", lambda *_a, **_k: "b" * 64)
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    res = CliRunner().invoke(app, ["haus", "install", "--skip-boot"])
    assert res.exit_code == exit_code, res.output
    assert ("config.json is not the file" in res.output) is tampered


def _install(
    monkeypatch: pytest.MonkeyPatch, site: Any, *, ram_gb: int, broken: str
) -> tuple[int, str]:
    """``sanctum haus install`` with stand-ins, where Hugging Face answers for the model ``broken``."""
    real = haus_cmd.download_hf_snapshot

    def download(repo: str, folder: Path, **_k: Any) -> None:
        if repo == broken:
            real(repo, folder, transport=httpx.MockTransport(site))

    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: ram_gb)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    monkeypatch.setattr(haus_cmd, "download_hf_snapshot", download)
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", lambda *_a, **_k: "b" * 64)
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    res = CliRunner().invoke(app, ["haus", "install", "--skip-boot"])
    return res.exit_code, " ".join(res.output.split())


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_a_revision_that_is_gone_says_what_to_do(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a newer version of the program can know another place for the file."""

    def gone(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, request=request)

    code, text = _install(monkeypatch, gone, ram_gb=16, broken=dragon_cmd.MODEL_9B)
    assert code == 1
    assert "Hugging Face no longer gives README.md" in text
    assert "`sanctum update`" in text
    assert "developer.mozilla.org" not in text
    # A Mac with 2 models works without the second one.
    code, text = _install(monkeypatch, gone, ram_gb=64, broken=dragon_cmd.MODEL_9B)
    assert code == 0, text
    assert "continuing with primary" in text


@pytest.mark.parametrize("fault", ["no network", "the line breaks", "busy"])
def test_a_lost_connection_says_that_a_second_try_goes_on(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def half_a_file() -> Any:
        yield b"x" * 100
        raise httpx.RemoteProtocolError("peer closed connection")

    def site(request: httpx.Request) -> httpx.Response:
        if fault == "no network":
            raise httpx.ConnectError("nodename nor servname provided")
        if fault == "busy":
            return httpx.Response(503, request=request)
        return httpx.Response(200, content=half_a_file())

    code, text = _install(monkeypatch, site, ram_gb=16, broken=dragon_cmd.MODEL_9B)
    assert code == 1
    assert "run sanctum haus install again" in text.lower()
    assert ("Check your internet connection" in text) is (fault != "busy")
    assert "keeps each file that is complete" in text
