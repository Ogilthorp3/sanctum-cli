"""``sanctum net home`` when no check could run: no all-clear, and nothing is changed."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import home_net
from sanctum_cli.net.home import build_home_report


@pytest.fixture(autouse=True)
def _nothing_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    report = build_home_report(internet=None, wan=None, mss=None, armor=None, hub=None)
    monkeypatch.setattr(home_net, "collect_report", lambda: report)
    monkeypatch.setattr(home_net, "_ssh_fw", lambda *_a, **_k: pytest.fail("ssh without a measurement"))


def test_status_does_not_say_green() -> None:
    result = CliRunner().invoke(app, ["net", "home"])
    assert result.exit_code == 0, result.output
    assert "UNKNOWN" in result.output
    assert "GREEN" not in result.output


def test_improve_says_that_it_changed_nothing() -> None:
    result = CliRunner().invoke(app, ["net", "home", "improve"])
    assert result.exit_code == 1, result.output
    assert "Nothing was changed" in " ".join(result.output.split())
    assert "looks good" not in result.output
