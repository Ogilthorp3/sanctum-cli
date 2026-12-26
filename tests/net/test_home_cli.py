"""``sanctum net home`` when no check could run: no all-clear, and nothing is changed."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import home_net
from sanctum_cli.net.home import build_home_report


@pytest.fixture
def _nothing_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    report = build_home_report(internet=None, wan=None, mss=None, armor=None, hub=None)
    monkeypatch.setattr(home_net, "collect_report", lambda: report)
    monkeypatch.setattr(home_net, "_ssh_fw", lambda *_a, **_k: pytest.fail("ssh without a measurement"))


@pytest.mark.usefixtures("_nothing_measured")
def test_status_does_not_say_green() -> None:
    result = CliRunner().invoke(app, ["net", "home"])
    assert result.exit_code == 0, result.output
    assert "UNKNOWN" in result.output
    assert "GREEN" not in result.output


@pytest.mark.usefixtures("_nothing_measured")
def test_improve_says_that_it_changed_nothing() -> None:
    result = CliRunner().invoke(app, ["net", "home", "improve"])
    assert result.exit_code == 1, result.output
    assert "Nothing was changed" in " ".join(result.output.split())
    assert "looks good" not in result.output


@pytest.mark.parametrize(
    ("code", "said", "measured"),
    [
        (0, "-A FORWARD -j TCPMSS --set-mss 1400\n1\nSCRIPT=yes\n", (True, True)),
        (0, "0\nSCRIPT=no\n", (False, False)),
        (0, "SCRIPT=no\n", (False, None)),
        (124, "timed out", None),
        (127, "no firewalla ssh key", None),
        (255, "ssh: connect to host example.com port 22: Connection refused", None),
        (255, "Permission denied (publickey).", None),
    ],
)
def test_a_firewalla_that_does_not_answer_is_not_measured(
    monkeypatch: pytest.MonkeyPatch, code: int, said: str, measured: tuple[bool, bool | None] | None
) -> None:
    """ssh ends with 255 when the box is off or refuses the key. That was "no guard" before."""
    monkeypatch.setattr(home_net, "_ssh_fw", lambda *_a, **_k: (code, said))
    guard = home_net.probe_mss()
    assert (guard and (guard.mss_ok, guard.probing_ok)) == measured
