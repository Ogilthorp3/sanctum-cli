"""Unit tests for privacy-preserving node macro metrics collection."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

from sanctum_cli.mesh.metrics import (
    _resolve_executable,
    collect_local_macro_metrics,
    default_runner,
    detect_chip,
    detect_country,
    detect_ram_gb,
)
from sanctum_cli.mesh.types import NodeMacroMetrics


def test_detect_country_from_apple_locale() -> None:
    def fake_runner(argv: list[str]) -> str:
        if argv == ["defaults", "read", "-g", "AppleLocale"]:
            return "en_CA"
        raise RuntimeError("unexpected command")

    assert detect_country(fake_runner) == "CA"


def test_detect_country_fallback_env(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_runner(_argv: list[str]) -> str:
        raise RuntimeError("command failed")

    # LC_ALL outranks LANG; a host that sets it (GitHub's macOS runners set
    # en_US.UTF-8) would otherwise answer for the test.
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert detect_country(failing_runner) == "FR"

    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    assert detect_country(failing_runner) == "ZZ"


def test_detect_chip() -> None:
    def fake_runner(argv: list[str]) -> str:
        if argv == ["sysctl", "-n", "machdep.cpu.brand_string"]:
            return "Apple M4 Max"
        raise RuntimeError("unexpected command")

    assert detect_chip(fake_runner) == "Apple M4 Max"


def test_detect_ram_gb() -> None:
    def fake_runner(argv: list[str]) -> str:
        if argv == ["sysctl", "-n", "hw.memsize"]:
            return str(64 * (1024**3))
        raise RuntimeError("unexpected command")

    assert detect_ram_gb(fake_runner) == 64


def test_collect_local_macro_metrics() -> None:
    def fake_runner(argv: list[str]) -> str:
        if "AppleLocale" in argv:
            return "en_CA"
        if "machdep.cpu.brand_string" in argv:
            return "Apple M4 Pro"
        if "hw.memsize" in argv:
            return str(64 * (1024**3))
        return ""

    now = datetime(2026, 9, 15, 12, 0, 0, tzinfo=UTC)
    metrics = collect_local_macro_metrics(
        "ed25519:PUBKEY",
        eval_baseline=0.885,
        offline_ratio=0.9,
        champions_seeded=1,
        champions_adopted=2,
        runner=fake_runner,
        now=now,
    )
    assert metrics.node_id == "ed25519:PUBKEY"
    assert metrics.country == "CA"
    assert metrics.chip == "Apple M4 Pro"
    assert metrics.memory_gb == 64
    assert metrics.offline_ratio == 0.9
    assert metrics.eval_baseline == 0.885
    assert metrics.champions_seeded == 1
    assert metrics.champions_adopted == 2
    assert metrics.timestamp == "2026-09-15T12:00:00+00:00"

    # Roundtrip serialization
    data = metrics.to_dict()
    rebuilt = NodeMacroMetrics.from_dict(data)
    assert rebuilt == metrics


def test_resolve_executable_finds_usr_sbin_when_path_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LaunchAgents that omit /usr/sbin from PATH must still resolve /usr/sbin/sysctl."""
    import sys
    from pathlib import Path

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    if sys.platform == "darwin" and Path("/usr/sbin/sysctl").is_file():
        assert _resolve_executable("sysctl") == "/usr/sbin/sysctl"
        raw_mem = default_runner(["sysctl", "-n", "hw.memsize"])
        assert int(raw_mem) > 0
        assert detect_ram_gb() == round(int(raw_mem) / (1024**3))
        assert detect_ram_gb() >= 4
        assert detect_chip() != "arm"
    else:
        assert _resolve_executable("nonexistent-sanctum-bin-xyz") == "nonexistent-sanctum-bin-xyz"
