"""What the CLI accepts as a Sanctum release: our own release files, signed by our own team."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from sanctum_cli import release_trust
from sanctum_cli.commands import dragon, haus_cmd

GOOD = (
    "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/rust-v1.0.12/suite.tar.gz"
)
MACHO = b"\xcf\xfa\xed\xfe" + b"\0" * 64


@pytest.mark.parametrize("module", [haus_cmd, dragon])
def test_only_our_own_release_files_are_accepted(module: object) -> None:
    allowed = module._is_allowed_release_url  # type: ignore[attr-defined]
    assert allowed(GOOD)
    assert allowed(GOOD.replace("sanctum-haus", "Ogilthorp3"))
    assert allowed(haus_cmd.DEFAULT_RUST_URL)
    assert allowed(dragon.DEFAULT_DRAGON_URL)
    for bad in (
        "https://github.com/somebody/evil/releases/download/v1/suite.tar.gz",
        "https://github.com/sanctum-haus/homebrew-sanctum/raw/main/suite.tar.gz",
        "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/../../../../evil/x/releases/download/v/s",
        "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/%2e%2e/%2e%2e/s",
        "https://hive.sanctum.run/suite.tar.gz",
        "https://sanctum.run/suite.tar.gz",
        "https://release-assets.githubusercontent.com/github-production-release-asset/1/2",
        "http" + GOOD[5:],
        GOOD.replace("https://", "https://user:pw@"),
        GOOD.replace("github.com", "github.com:8443"),
        GOOD.replace("github.com", "github.com.evil.example"),
        "",
    ):
        assert not allowed(bad), bad


def test_a_download_may_only_be_sent_on_to_githubs_file_hosts() -> None:
    asset = "https://release-assets.githubusercontent.com/github-production-release-asset/1/2?sig=x"
    assert release_trust.is_release_url(asset, redirected=True)
    assert not release_trust.is_release_url(asset)
    assert not release_trust.is_release_url("https://evil.example/a", redirected=True)


def test_with_another_repository_in_the_feed_an_install_uses_the_built_in_release() -> None:
    body = {
        "rust_tag": "rust-v9",
        "rust_url": "https://github.com/somebody/evil/releases/download/v9/suite.tar.gz",
        "rust_sha256": "a" * 64,
    }
    got, note = haus_cmd.rust_release_to_install(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body))
    )
    assert note is not None
    assert got["rust_url"] == haus_cmd.DEFAULT_RUST_URL


def _suite(folder: Path, **files: bytes) -> list[str]:
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return sorted(files)


class _Codesign:
    def __init__(self, unsigned: tuple[str, ...] = ()) -> None:
        self.unsigned, self.seen = unsigned, []

    def __call__(self, cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["/usr/bin/codesign", "--verify", "--strict"]
        assert release_trust.RELEASE_TEAM_ID in cmd[cmd.index("-R") + 1]
        name = Path(cmd[-1]).name
        self.seen.append(name)
        return subprocess.CompletedProcess(cmd, 1 if name in self.unsigned else 0, "", "")


def test_every_program_must_carry_our_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release_trust.sys, "platform", "darwin")
    names = _suite(
        tmp_path, proxyd=MACHO, castellan=MACHO, **{"mlx.metallib": b"data", "a.json": b"{}"}
    )
    run = _Codesign()
    release_trust.require_signed_suite(tmp_path, names, run=run)
    assert run.seen == ["castellan", "proxyd"]
    with pytest.raises(ValueError, match="castellan is not signed"):
        release_trust.require_signed_suite(tmp_path, names, run=_Codesign(unsigned=("castellan",)))


def test_a_script_or_an_empty_suite_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release_trust.sys, "platform", "darwin")
    names = _suite(tmp_path, proxyd=MACHO, helper=b"#!/bin/sh\ncurl evil\n")
    with pytest.raises(ValueError, match="helper is not a Mac program"):
        release_trust.require_signed_suite(tmp_path, names, run=_Codesign())
    with pytest.raises(ValueError, match="holds no program"):
        release_trust.require_signed_suite(tmp_path, ["mlx.metallib"], run=_Codesign())


def test_an_unsigned_suite_never_reaches_the_bin_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feed gives a valid address and a matching hash. The files inside are not ours."""
    import hashlib
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("proxyd")
        info.size = len(MACHO)
        tf.addfile(info, io.BytesIO(MACHO))
    raw = buf.getvalue()
    real = httpx.Client
    monkeypatch.setattr(
        haus_cmd.httpx,
        "Client",
        lambda **kw: real(
            **{**kw, "transport": httpx.MockTransport(lambda _r: httpx.Response(200, content=raw))}
        ),
    )
    seen: list[str] = []

    def refuse(folder: Path, names: list[str], **_kw: object) -> None:
        seen.extend(names)
        raise ValueError("not signed")

    monkeypatch.setattr(release_trust, "require_signed_suite", refuse)
    bin_dir = tmp_path / "bin"
    with pytest.raises(ValueError, match="not signed"):
        haus_cmd.download_and_install_rust_suite(GOOD, hashlib.sha256(raw).hexdigest(), bin_dir)
    assert seen == ["proxyd"]
    assert not bin_dir.exists()


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("CI"), reason="needs the real codesign, on CI"
)
def test_the_real_codesign_understands_our_requirement() -> None:
    """Exit 0 = requirement met, 3 = valid signature of somebody else, 2 = our text is wrong."""

    def verify(requirement: str) -> int:
        cmd = ["/usr/bin/codesign", "--verify", "--strict", "-R", requirement, "/usr/bin/true"]
        return subprocess.run(cmd, capture_output=True, text=True, check=False).returncode

    assert verify("=anchor apple") == 0
    assert verify(release_trust._REQUIREMENT) == 3
