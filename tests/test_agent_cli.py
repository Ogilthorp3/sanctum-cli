"""Tests for ``sanctum agent`` — launchctl + plist boundaries mocked."""

from __future__ import annotations

import json
import plistlib
import subprocess
from typing import TYPE_CHECKING
from unittest.mock import patch

from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import agent

if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()


LAUNCHCTL_OUT = """\
PID\tStatus\tLabel
2741\t0\thaus.sanctum.admit
-\t0\thaus.sanctum.bridge
123\t0\thaus.sanctum.health-center
-\t-9\thaus.sanctum.lmstudio-bridge
-\t0\tcom.apple.something-else
"""


def _completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_compute_status_branches() -> None:
    assert agent._compute_status("123", "0") == "RUNNING"
    assert agent._compute_status("-", "0") == "LOADED"
    assert agent._compute_status("-", "-9") == "FAILED"
    assert agent._compute_status("-", "not-int") == "LOADED"


def test_list_filters_to_sanctum() -> None:
    with (
        patch("sanctum_cli.commands.agent.shutil.which", return_value="/bin/launchctl"),
        patch(
            "sanctum_cli.commands.agent.subprocess.run",
            return_value=_completed(stdout=LAUNCHCTL_OUT),
        ),
    ):
        result = runner.invoke(app, ["agent", "list", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    labels = [r["label"] for r in payload]
    assert "haus.sanctum.admit" in labels
    assert "haus.sanctum.lmstudio-bridge" in labels
    assert all(label.startswith("haus.sanctum.") for label in labels)
    assert any(r["status"] == "FAILED" for r in payload)


def test_status_for_loaded_agent_renders_path(
    tmp_path: Path,
) -> None:
    plist = tmp_path / "haus.sanctum.demo.plist"
    plist.write_bytes(
        b"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>haus.sanctum.demo</string>
<key>StandardOutPath</key><string>/tmp/demo.log</string>
</dict></plist>"""
    )

    def _which(name):  # type: ignore[no-untyped-def]
        # Force the plutil fallback so plistlib reads the plist directly.
        if "plutil" in name:
            return None
        return "/bin/launchctl"

    def _run(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        return _completed(stdout="PID\tStatus\tLabel\n42\t0\thaus.sanctum.demo\n")

    with (
        patch("sanctum_cli.commands.agent.shutil.which", side_effect=_which),
        patch("sanctum_cli.commands.agent.subprocess.run", side_effect=_run),
        patch("sanctum_cli.commands.agent.PLIST_LOCATIONS", [tmp_path]),
    ):
        result = runner.invoke(app, ["agent", "status", "haus.sanctum.demo"])
    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    assert "haus.sanctum.demo" in result.stdout
    assert "/tmp/demo.log" in result.stdout
    assert "RUNNING" in result.stdout


def test_status_missing_agent_user_error() -> None:
    with (
        patch("sanctum_cli.commands.agent.shutil.which", return_value="/bin/launchctl"),
        patch(
            "sanctum_cli.commands.agent.subprocess.run",
            return_value=_completed(stdout="PID\tStatus\tLabel\n"),
        ),
    ):
        result = runner.invoke(app, ["agent", "status", "haus.sanctum.ghost"])
    assert result.exit_code == 1
    combined = result.stdout + (result.stderr or "")
    assert "not loaded" in combined.lower() or "not in launchctl" in combined.lower()


def test_start_invokes_bootstrap(tmp_path: Path) -> None:
    plist = tmp_path / "haus.sanctum.demo.plist"
    plist.write_bytes(
        b"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>Label</key><string>haus.sanctum.demo</string></dict></plist>"""
    )
    calls: list[list[str]] = []

    def _run(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(cmd)
        return _completed()

    with (
        patch("sanctum_cli.commands.agent.subprocess.run", side_effect=_run),
        patch("sanctum_cli.commands.agent.PLIST_LOCATIONS", [tmp_path]),
    ):
        result = runner.invoke(app, ["agent", "start", "haus.sanctum.demo"])
    assert result.exit_code == 0
    assert any("bootstrap" in cmd for cmd in calls)


def test_start_failure_returns_local_error(tmp_path: Path) -> None:
    plist = tmp_path / "haus.sanctum.demo.plist"
    plist.write_bytes(
        b"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>Label</key><string>haus.sanctum.demo</string></dict></plist>"""
    )
    with (
        patch(
            "sanctum_cli.commands.agent.subprocess.run",
            return_value=_completed(returncode=5, stderr="cannot bootstrap"),
        ),
        patch("sanctum_cli.commands.agent.PLIST_LOCATIONS", [tmp_path]),
    ):
        result = runner.invoke(app, ["agent", "start", "haus.sanctum.demo"])
    assert result.exit_code == 4  # LOCAL_ERROR


def test_logs_tails_existing_file(tmp_path: Path) -> None:
    log = tmp_path / "demo.log"
    log.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    plist = tmp_path / "haus.sanctum.demo.plist"
    plist.write_bytes(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>haus.sanctum.demo</string>
<key>StandardOutPath</key><string>{log}</string>
</dict></plist>""".encode()
    )
    with patch("sanctum_cli.commands.agent.PLIST_LOCATIONS", [tmp_path]):
        result = runner.invoke(app, ["agent", "logs", "haus.sanctum.demo", "--lines", "2"])
    assert result.exit_code == 0
    assert "line3" in result.stdout
    assert "line4" in result.stdout
    assert "line1" not in result.stdout


def test_a_log_line_with_brackets_is_shown_as_it_is(tmp_path: Path) -> None:
    """The screen takes "[...]" for a color. The first line lost a word, the second ended the command."""
    lines = ["[metal::malloc] no memory", "[/health, /status] routes"]
    log, plist = tmp_path / "demo.log", tmp_path / "haus.sanctum.demo.plist"
    log.write_text("\n".join(lines), encoding="utf-8")
    plist.write_bytes(plistlib.dumps({"Label": "haus.sanctum.demo", "StandardOutPath": str(log)}))
    with (
        patch.object(agent, "PLIST_LOCATIONS", [tmp_path]),
        patch("sanctum_cli.commands.agent.shutil.which", return_value=None),
    ):
        result = runner.invoke(app, ["agent", "logs", "haus.sanctum.demo"])
        assert result.exit_code == 0, result.output
        for line in lines:
            assert line in result.output

        def one_more_line(_seconds: float) -> None:
            if "new" in log.read_text(encoding="utf-8"):
                raise KeyboardInterrupt
            with log.open("a", encoding="utf-8") as fh:
                fh.write("\n[/new::one] line\n")

        with patch("sanctum_cli.commands.agent.time.sleep", one_more_line):
            result = runner.invoke(app, ["agent", "logs", "haus.sanctum.demo", "--follow"])
    assert result.exit_code == 0, result.output
    assert "[/new::one] line" in result.output


def test_tail_lines_helper() -> None:
    import io

    fh = io.StringIO("a\nb\nc\nd\n")
    assert agent._tail_lines(fh, 2) == ["c\n", "d\n"]
