"""A service of the suite does not get lost, and when one does, the user reads its name.

The pressure valve of the suite up to rust-v1.0.12 stopped the memory vault during each start of the
brain. Nothing started the vault again, and every check said that all is well.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli import upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import haus_cmd, self_test

runner = CliRunner()
VALVE = "haus.sanctum.pressure-valve"
VAULT = "haus.sanctum.memory-vault"
OTHERS = {"haus.sanctum.mlx", "haus.sanctum.proxyd", "haus.sanctum.r2d2"}


class Launchd:
    """The jobs that launchd has, and the ones that it does not take."""

    def __init__(self) -> None:
        self.agents = Path.home() / "Library" / "LaunchAgents"
        self.has: set[str] = set()
        self.refuses: set[str] = set()
        self.started: list[str] = []

    def install(self, *labels: str) -> None:
        self.agents.mkdir(parents=True, exist_ok=True)
        for label in labels:
            (self.agents / f"{label}.plist").touch()
            self.has.add(label)

    def __call__(self, verb: str, *rest: str) -> int:
        label = Path(rest[-1]).stem if verb == "bootstrap" else rest[-1].rsplit("/", 1)[-1]
        if verb == "bootstrap":
            if label in self.refuses or label in self.has:
                return 5
            self.has.add(label)
            self.started.append(label)
            return 0
        known = label in self.has
        if verb == "bootout":
            self.has.discard(label)
        return 0 if known else 113

    def has_a_job_for(self, label: str) -> bool:
        return label in self.has or (self.agents / f"{label}.plist").exists()


@pytest.fixture
def launchd(monkeypatch: pytest.MonkeyPatch) -> Launchd:
    """A Mac with a suite of an older version. The valve has stopped the vault."""
    state = Launchd()
    state.install(VALVE, VAULT, *OTHERS)
    state.has.discard(VAULT)
    (Path.home() / ".sanctum" / "bin").mkdir(parents=True)
    (Path.home() / ".sanctum" / "bin" / "sanctum-mlx").touch()
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.12"})
    monkeypatch.setattr(haus_cmd, "_launchctl", state)
    monkeypatch.setattr(haus_cmd, "JOB_END_WAIT_S", 0)
    monkeypatch.setattr(haus_cmd, "post_r2d2_heartbeat", lambda: True)
    monkeypatch.setattr(haus_cmd, "probe_core_services", dict)
    return state


@pytest.fixture
def on_screen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(upkeep, "_show_on_screen", said.append)
    return said


def heartbeat() -> tuple[int, str]:
    result = runner.invoke(app, ["haus", "heartbeat"])
    return result.exit_code, " ".join(result.output.split())


def test_the_next_heartbeat_repairs_what_the_valve_did(launchd: Launchd, on_screen: list[str]) -> None:
    assert heartbeat()[0] == 0
    assert not launchd.has_a_job_for(VALVE)
    assert launchd.has == {VAULT, *OTHERS}
    assert launchd.started == [VAULT]
    assert on_screen == []

    # Somebody works on that service today. The upkeep looks at it once a day.
    launchd.has.discard(VAULT)
    assert heartbeat()[0] == 0
    assert launchd.started == [VAULT]


def test_a_service_that_macos_does_not_take_is_named_until_it_runs(
    launchd: Launchd, on_screen: list[str]
) -> None:
    launchd.refuses.add(VAULT)
    said = f"macOS did not start {VAULT}. Run `sanctum haus start`."
    for _ in range(2):  # 1 message on the screen, and the problem stays in the output
        code, output = heartbeat()
        assert code == 1
        assert said in output
    assert on_screen == [said]
    assert said in " ".join(runner.invoke(app, ["haus", "status"]).output.split())

    launchd.refuses.clear()
    assert runner.invoke(app, ["haus", "start"]).exit_code == 0
    assert heartbeat()[0] == 0  # it looks again at once, and the problem is gone
    assert VAULT in launchd.has


def test_after_a_stop_the_upkeep_starts_nothing(launchd: Launchd, on_screen: list[str]) -> None:
    """The user stopped all services. Only a heartbeat by hand comes here then."""
    res = runner.invoke(app, ["haus", "stop"])
    assert "Stopped 4 Sanctum Rust services" in res.output  # the valve is one of them
    assert launchd.has == set()
    assert heartbeat()[0] == 0
    assert launchd.started == []
    assert on_screen == []


def test_a_start_removes_the_valve(launchd: Launchd) -> None:
    assert runner.invoke(app, ["haus", "start"]).exit_code == 0
    assert not launchd.has_a_job_for(VALVE)
    assert launchd.has == {VAULT, *OTHERS}


def test_an_install_removes_the_valve(launchd: Launchd, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 16)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    res = runner.invoke(app, ["haus", "install", "--skip-model", "--skip-boot"])
    assert res.exit_code == 0, res.output
    assert not launchd.has_a_job_for(VALVE)


@pytest.mark.parametrize("who", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_where_other_tools_look_after_the_services_nothing_changes(
    launchd: Launchd, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    monkeypatch.setattr(haus_cmd, who, lambda: True)
    before = set(launchd.has)
    assert heartbeat()[0] == 0
    haus_cmd._remove_retired_services()
    assert launchd.has_a_job_for(VALVE)
    assert launchd.has == before
    assert json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)["lost_services"] == []
    assert self_test.probe_background_services().not_applicable


def test_the_status_names_a_lost_service(launchd: Launchd) -> None:
    def status() -> str:
        return " ".join(runner.invoke(app, ["haus", "status"]).output.split())

    assert f"Not running: {VAULT}. `sanctum haus start` starts it." in status()
    info = json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert info["lost_services"] == [VAULT]

    launchd.has.clear()  # `sanctum haus stop` is no fault
    assert "Not running" not in status()


def test_the_self_test_names_a_lost_service(launchd: Launchd) -> None:
    lost = self_test.probe_background_services()
    assert not lost.passed
    assert lost.detail == f"{VAULT}. `sanctum haus start` starts it"

    launchd.has.add(VAULT)
    whole = self_test.probe_background_services()
    assert whole.passed
    assert whole.detail == "macOS has all 4 of them"  # the valve does not count

    launchd.has.clear()
    stopped = self_test.probe_background_services()
    assert not stopped.passed
    assert stopped.detail == "nothing runs. `sanctum haus start` starts it"


@pytest.mark.parametrize(("status", "runs"), [(200, True), (503, True), (None, False)])
def test_a_proxy_that_answers_runs(
    monkeypatch: pytest.MonkeyPatch, status: int | None, runs: bool
) -> None:
    """After an error of the model behind it, its ``/health`` says 503 for some time. The status
    called it offline then, and ``sanctum yoda chat`` said that no engine runs."""

    def answer(_request: httpx.Request) -> httpx.Response:
        if status is None:
            msg = "refused"
            raise httpx.ConnectError(msg)
        return httpx.Response(status)

    client = httpx.Client
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(haus_cmd.httpx, "Client", lambda **_: client(transport=transport))
    assert haus_cmd.proxyd_health() is runs
    services = haus_cmd.probe_core_services()
    assert services["proxyd (:4040 TLS)"] is runs
    assert services["sanctum-mlx (:1337 mTLS)"] is (status == 200)  # elsewhere 503 is a fault


def test_the_self_test_asks_for_the_services() -> None:
    assert [probe.name for probe in self_test.PROBES].count("background services") == 1


def test_an_error_in_1_part_of_the_upkeep_does_not_stop_the_others(on_screen: list[str]) -> None:
    def broken() -> str:
        msg = "no launchctl"
        raise OSError(msg)

    root = Path.home() / ".sanctum"
    logs = root / "logs"
    logs.mkdir(parents=True)
    (logs / "chitti.log").write_bytes(b"x" * (upkeep.LOG_BYTES + 1))
    now = dt.datetime(2027, 3, 1, 12, tzinfo=dt.UTC)
    problems = upkeep.run(root, has_brain=False, services=broken, now=now)
    assert problems == ["The daily upkeep of the services failed: no launchctl"]
    assert on_screen == problems
    assert (logs / "chitti.log").stat().st_size == 0
