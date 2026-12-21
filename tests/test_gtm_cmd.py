"""Tests for `sanctum gtm` (Saatchi x Sid Lee x Surprise & Delight GTM Atelier)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands.gtm_cmd import EM_DASH, lint_gtm_copy

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def test_lint_gtm_copy_clean_post1() -> None:
    post = (
        "A system prompt is a polite request. Not a law.\n\n"
        "In @LeSanctum, give our home health agent shell access and 66 Lean 4 theorems kill the boot before token zero.\n\n"
        "Looking for one Mac builder to pair for 30 minutes and claim Seed #1: https://sanctum.run"
    )
    verdict = lint_gtm_copy(post, channel="x", part="post1")
    assert verdict["ok"] is True
    assert verdict["errors"] == []
    assert verdict["char_count"] <= 280
    assert verdict["x_char_count"] <= 280


def test_lint_gtm_copy_rejects_em_dash_slop_url_and_tos() -> None:
    bad = (
        f"Thrilled to announce {EM_DASH} visit https://sanctum.run and "
        "https://github.com/sanctum-haus/sanctum-cli via proxyd :3456 #LocalAI"
    )
    verdict = lint_gtm_copy(bad, channel="x", part="post1")
    assert verdict["ok"] is False
    joined = " | ".join(verdict["errors"])
    assert "em dash" in joined
    assert "AI-slop" in joined
    assert "outbound URL" in joined
    assert "ToS/opsec" in joined
    assert "hashtag" in joined

    strict_zero_url = lint_gtm_copy(
        "Visit https://sanctum.run today.",
        channel="x",
        part="post1",
        max_post1_urls=0,
    )
    assert strict_zero_url["ok"] is False
    assert "outbound URL" in " | ".join(strict_zero_url["errors"])


def test_cli_gtm_lint_json_pass_and_fail(tmp_path: Path) -> None:
    clean = "Three Macs in Quebec. 208 GB unified RAM. Seed #1 is open."
    res_ok = runner.invoke(app, ["gtm", "lint", "--text", clean, "--json"])
    assert res_ok.exit_code == 0, res_ok.output
    parsed_ok = json.loads(res_ok.stdout)
    assert parsed_ok["ok"] is True

    draft_file = tmp_path / "draft.txt"
    draft_file.write_text(f"Prompts are requests {EM_DASH} not law.", encoding="utf-8")
    res_bad = runner.invoke(app, ["gtm", "lint", str(draft_file), "--json"])
    assert res_bad.exit_code == 1
    parsed_bad = json.loads(res_bad.stdout)
    assert parsed_bad["ok"] is False
