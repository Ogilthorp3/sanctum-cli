"""Unit tests for ``sanctum bench`` (sanctum-iq-bench canonical norm)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import bench_cmd

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def test_seats_preset_list_json() -> None:
    res = runner.invoke(app, ["bench", "seats", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert {"sovereign", "sovereign-direct", "cathedral", "quigon"} <= set(data)
    assert data["cathedral"]["mtls"] is True
    assert data["sovereign"]["vision"] is True
    assert data["quigon"]["deep_effort"] == "low"


def test_build_run_argv_from_seat_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    fake_bin = tmp_path / "bin" / "sanctum-iq-bench"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    argv = bench_cmd.build_run_argv(
        fake_bin,
        seat="quigon",
        label=None,
        endpoint=None,
        flavor=None,
        model="auto",
        mtls=False,
        vision=False,
        tiers="fast,deep",
        quick=True,
        deep_effort=None,
        out=str(tmp_path / "out.json"),
    )
    assert argv[:4] == [str(fake_bin), "run", "--label", "quigon-3301"]
    assert "--endpoint" in argv and "http://127.0.0.1:3301/v1" in argv
    assert "--flavor" in argv and "sanctum_mlx" in argv
    assert "--quick" in argv
    assert "--deep-effort" in argv and "low" in argv
    assert "--mtls" not in argv


def test_build_run_argv_rejects_unknown_seat(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown seat"):
        bench_cmd.build_run_argv(
            tmp_path / "sanctum-iq-bench",
            seat="nonexistent",
            label=None,
            endpoint=None,
            flavor=None,
            model="auto",
            mtls=False,
            vision=False,
            tiers="fast,deep",
            quick=False,
            deep_effort=None,
            out=None,
        )


def test_status_and_history_read_iq_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    bdir = tmp_path / "state" / "benchmarks"
    bdir.mkdir(parents=True)
    rec = {
        "timestamp": "2026-12-17T21:45:00-05:00",
        "label": "quigon-3301-fixed",
        "core_det_mean": 0.92,
        "core_perfect": 18,
        "core_total": 20,
        "fast_det_mean": 0.95,
        "deep_det_mean": 0.89,
    }
    (bdir / "iq-history.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    (bdir / "iq-latest.json").write_text(json.dumps(rec), encoding="utf-8")

    st = runner.invoke(app, ["bench", "status", "--json"])
    assert st.exit_code == 0, st.output
    st_doc = json.loads(st.output)
    assert st_doc["latest"]["label"] == "quigon-3301-fixed"

    hist = runner.invoke(app, ["bench", "history", "--json"])
    assert hist.exit_code == 0, hist.output
    rows = json.loads(hist.output)
    assert len(rows) == 1
    assert rows[0]["core_perfect"] == 18


def test_self_test_delegates_to_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    fake_bin = tmp_path / "bin" / "sanctum-iq-bench"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    with patch("subprocess.run") as m_run:
        m_run.return_value.returncode = 0
        res = runner.invoke(app, ["bench", "self-test"])
    assert res.exit_code == 0, res.output
    m_run.assert_called_once_with([str(fake_bin), "self-test"], check=False)


def test_missing_binary_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    monkeypatch.setattr(bench_cmd.shutil, "which", lambda _name: None)
    res = runner.invoke(app, ["bench", "self-test"])
    assert res.exit_code == 2


def test_without_the_program_it_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """It named a private repository."""
    monkeypatch.setenv("SANCTUM_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    res = runner.invoke(app, ["bench", "run", "--quick"])
    assert res.exit_code == 2
    text = " ".join(res.output.split())
    assert "sanctum-iq-bench program, which is not in the download yet" in text
    assert "sanctum-config" not in text
