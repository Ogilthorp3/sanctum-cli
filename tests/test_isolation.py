"""The guards of ``conftest.py`` hold: a test cannot reach the Mac that runs it."""

from __future__ import annotations

import _socket
import http.client
import os
import pwd
import socket
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def stranger() -> Iterator[int]:
    """The port of a listener that no test opened, like a service of this Mac."""
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)  # below the guard
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    yield sock.getsockname()[1]
    sock.close()


def test_a_service_that_already_runs_here_is_out_of_reach(stranger: int) -> None:
    with pytest.raises(ConnectionRefusedError, match=f"no test opened port {stranger}"):
        socket.create_connection(("127.0.0.1", stranger), timeout=2)
    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", stranger)) != 0
    with pytest.raises(ConnectionRefusedError):
        http.client.HTTPConnection("127.0.0.1", stranger, timeout=2).request("GET", "/")


def test_the_network_is_off() -> None:
    with socket.socket() as sock, pytest.raises(OSError, match="tests have no network"):
        sock.connect(("192.0.2.1", 443))


def test_a_port_that_the_test_opened_works() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        socket.create_connection(server.getsockname(), timeout=2).close()


@pytest.mark.parametrize(
    "command",
    [
        ["/bin/launchctl", "list"],
        ["/usr/bin/security", "list-keychains"],
        ["/usr/bin/osascript", "-e", "beep"],
        ["launchctl", "list"],
        ["security", "find-generic-password", "-s", "x"],
    ],
)
def test_the_tools_of_this_mac_do_not_start(command: list[str]) -> None:
    res = subprocess.run(command, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert res.stdout == ""
    assert res.stderr == f"a test reached for the real {Path(command[0]).name}\n"


def test_a_script_of_a_test_gets_the_stand_in_too(tmp_path: Path) -> None:
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\nlaunchctl list\n", encoding="utf-8")
    res = subprocess.run(["/bin/sh", str(script)], capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert res.stderr == "a test reached for the real launchctl\n"


def test_a_fake_tool_of_the_test_does_start(tmp_path: Path) -> None:
    fake = tmp_path / "launchctl"
    fake.write_text("#!/bin/sh\necho fake\n", encoding="utf-8")
    fake.chmod(0o755)
    by_path = subprocess.run([str(fake)], capture_output=True, text=True, check=True)
    by_name = subprocess.run(
        ["launchctl"], capture_output=True, text=True, check=True, env={"PATH": str(tmp_path)}
    )
    assert by_path.stdout == by_name.stdout == "fake\n"


def test_defaults_bound_at_import_are_not_in_the_real_home() -> None:
    from sanctum_cli import config, haus, proxyd

    real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for path in (proxyd.DEFAULT_CA, config.DEFAULT_INSTANCE_FILE, haus._CA_CERT, Path.home()):
        assert not path.is_relative_to(real / ".sanctum")
