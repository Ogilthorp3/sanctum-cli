"""The paired Home Assistant reaches the local engine, and a job waits for the old one to end.

Until 1.0.23 the wizard stored an owner token that no program of the suite could use: nothing
told Force Flow the address or the phone. And a service that needs seconds to stop was gone
after an update, because launchd refuses a new job while the old process still ends.
"""

from __future__ import annotations

import json
import plistlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import typer
import yaml
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import gtm_cmd, haus_cmd
from sanctum_cli.devices import ha_green
from sanctum_cli.errors import LocalError

if TYPE_CHECKING:
    from collections.abc import Callable

LABEL = "haus.sanctum.force-flow"
NO_PHONE = "Home Assistant is paired, but no phone gets alerts yet. Choose one: `sanctum onboard`"


def _pair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, block: Any) -> None:
    inst = tmp_path / "instance.yaml"
    inst.write_text(yaml.safe_dump({"services": {"ha_green": block}}), encoding="utf-8")
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(inst))


# ── what a pairing gives ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("block", "wanted"),
    [
        (
            {"enabled": True, "url": "https://ha.example/", "phone": "mobile_app_ada"},
            ha_green.Pairing("https://ha.example", "mobile_app_ada"),
        ),
        ({"enabled": True, "url": "http://ha.example:8123"}, ha_green.Pairing("http://ha.example:8123")),
        # 1.0.23 and older recorded only the host and the port.
        ({"enabled": True, "host": "192.0.2.4", "port": 8123}, ha_green.Pairing("http://192.0.2.4:8123")),
        ({"enabled": True, "host": "ha.example", "port": 443}, ha_green.Pairing("https://ha.example:443")),
        ({"enabled": True, "host": "ha.example"}, ha_green.Pairing("http://ha.example:8123")),
        ({"enabled": True, "host": "2001:db8::4", "port": 80}, ha_green.Pairing("http://[2001:db8::4]:80")),
        # The name goes into a URL path of the engine: nothing else is taken for a phone.
        ({"enabled": True, "url": "http://ha.example", "phone": "x/../y"}, ha_green.Pairing("http://ha.example")),
        ({"enabled": False, "url": "http://ha.example"}, None),
        ({"enabled": True}, None),
        ({"enabled": True, "url": "http://user:pass@ha.example"}, None),
        ("ha.example", None),
    ],
)
def test_pairing_reads_what_the_wizard_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: Any, wanted: Any
) -> None:
    _pair(monkeypatch, tmp_path, block)
    assert ha_green.pairing() == wanted


def test_an_unusable_instance_file_is_no_pairing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inst = tmp_path / "instance.yaml"
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(inst))
    assert ha_green.pairing() is None
    inst.write_text("services: [", encoding="utf-8")
    assert ha_green.pairing() is None


def test_the_address_of_the_pairing_comes_after_the_explicit_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HA_GREEN_URL", raising=False)
    monkeypatch.setattr(ha_green, "_read_endpoints", dict)
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(tmp_path / "nothing.yaml"))
    assert ha_green._ha_url() == "http://homeassistant.local:8123"
    _pair(monkeypatch, tmp_path, {"enabled": True, "url": "http://192.0.2.4:8123"})
    assert ha_green._ha_url() == "http://192.0.2.4:8123"
    endpoints = {"services": {"ha": {"url": "http://192.0.2.5:8123"}}}
    monkeypatch.setattr(ha_green, "_read_endpoints", lambda: endpoints)
    assert ha_green._ha_url() == "http://192.0.2.5:8123"
    monkeypatch.setenv("HA_GREEN_URL", "http://192.0.2.6:8123")
    assert ha_green._ha_url() == "http://192.0.2.6:8123"


def test_an_address_without_a_port_has_the_port_of_its_scheme() -> None:
    assert ha_green._url_host_port("https://ha.example") == ("ha.example", 443)
    assert ha_green._url_host_port("http://ha.example") == ("ha.example", 80)
    assert ha_green._url_host_port("http://ha.example:8123") == ("ha.example", 8123)
    assert ha_green._url_host_port("nonsense") == ("homeassistant.local", 8123)


# ── the phones that Home Assistant knows ───────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "wanted"),
    [
        (
            200,
            [
                {"domain": "light", "services": {"mobile_app_lamp": {}}},
                {"domain": "notify", "services": {"mobile_app_zoe": {}, "notify": {}, "mobile_app_ada": {}}},
                "nonsense",
            ],
            ["mobile_app_ada", "mobile_app_zoe"],
        ),
        (200, [{"domain": "notify", "services": ["mobile_app_ada"]}], []),
        (200, {"message": "API running."}, []),
        (401, [{"domain": "notify", "services": {"mobile_app_ada": {}}}], []),
    ],
)
def test_phone_services(monkeypatch: pytest.MonkeyPatch, status: int, body: Any, wanted: list[str]) -> None:
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["Authorization"]))
        return httpx.Response(status, json=body)

    monkeypatch.setattr(ha_green, "_ha_transport", lambda: httpx.MockTransport(answer))
    assert ha_green.phone_services(url="http://ha.example:8123", token="tok") == wanted
    assert seen == [("http://ha.example:8123/api/services", "Bearer tok")]


# ── the job of Force Flow ──────────────────────────────────────────────────────


def _force_flow_env(tmp_path: Path) -> dict[str, str]:
    specs = haus_cmd.build_launchagent_specs(
        home=tmp_path, model_dir=tmp_path / "model", adapter_dir=None, ram_gb=16
    )
    (env,) = (spec["EnvironmentVariables"] for spec in specs if spec["Label"] == LABEL)
    others = [spec for spec in specs if spec["Label"] != LABEL]
    assert not any("FORCE_FLOW_HA" in json.dumps(spec["EnvironmentVariables"]) for spec in others)
    return dict(env)


def test_an_install_gives_force_flow_the_pairing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(tmp_path / "nothing.yaml"))
    plain = _force_flow_env(tmp_path)
    assert set(plain) == {"HOME", "PATH"}
    _pair(monkeypatch, tmp_path, {"enabled": True, "url": "http://ha.example:8123", "phone": "mobile_app_ada"})
    assert _force_flow_env(tmp_path) == {
        **plain,
        "FORCE_FLOW_HA_URL": "http://ha.example:8123",
        "FORCE_FLOW_HA_NOTIFY_SERVICE": "mobile_app_ada",
    }
    _pair(monkeypatch, tmp_path, {"enabled": True, "url": "http://ha.example:8123"})
    assert _force_flow_env(tmp_path) == {**plain, "FORCE_FLOW_HA_URL": "http://ha.example:8123"}


class _Launchd:
    """A launchd that keeps a label for ``ending`` more questions after ``bootout``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, loaded: bool = True, ending: int = 0) -> None:
        self.loaded, self.ending, self.willing = loaded, ending, True
        self.calls: list[str] = []
        self.clock = 0.0
        monkeypatch.setattr(haus_cmd, "_launchctl", self)
        monkeypatch.setattr(haus_cmd.time, "monotonic", lambda: self.clock)
        monkeypatch.setattr(haus_cmd.time, "sleep", self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.clock += seconds

    def __call__(self, verb: str, *_args: str) -> int:
        self.calls.append(verb)
        if verb == "bootout":
            gone = not self.loaded
            self.loaded = self.loaded and self.ending > 0
            return 3 if gone else 0
        there = self.loaded
        if there and self.ending:
            self.ending -= 1
            self.loaded = self.ending > 0
        if verb == "print":
            return 0 if there else 113
        if verb == "kickstart":
            return 0 if there and not self.ending else 37 if there else 113
        if there or not self.willing:
            return 5
        self.loaded, self.ending = True, 0
        return 0


def test_a_job_that_ends_at_once_is_loaded_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    launchd = _Launchd(monkeypatch)
    assert haus_cmd.load_job(Path("x.plist"), LABEL) is True
    assert launchd.calls == ["bootout", "bootstrap"]
    assert launchd.clock == 0


@pytest.mark.parametrize("ending", [1, 2, 7, 40])
def test_a_job_that_ends_slowly_is_loaded_when_it_is_gone(
    monkeypatch: pytest.MonkeyPatch, ending: int
) -> None:
    launchd = _Launchd(monkeypatch, ending=ending)
    assert haus_cmd.load_job(Path("x.plist"), LABEL) is True
    assert launchd.loaded
    assert launchd.clock <= ending / 2


def test_a_job_that_never_ends_is_a_refusal_after_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    launchd = _Launchd(monkeypatch, ending=10_000)
    assert haus_cmd.load_job(Path("x.plist"), LABEL) is False
    assert haus_cmd.JOB_END_WAIT_S <= launchd.clock <= haus_cmd.JOB_END_WAIT_S + 1


def test_a_job_that_launchd_does_not_want_is_a_refusal_without_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launchd = _Launchd(monkeypatch, loaded=False)
    launchd.willing = False
    assert haus_cmd.load_job(Path("x.plist"), LABEL) is False
    assert launchd.clock == 0


def _core(monkeypatch: pytest.MonkeyPatch, home: Path, *installed: str) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    for label in installed:
        (agents / f"{label}.plist").touch()


def test_stop_and_then_start_brings_a_slow_service_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _core(monkeypatch, tmp_path, LABEL)
    launchd = _Launchd(monkeypatch, ending=9)
    haus_cmd.haus_stop()
    haus_cmd.haus_start()
    assert launchd.loaded
    assert "Started/reloaded 1 Sanctum Rust services" in capsys.readouterr().out


def test_start_restarts_a_running_service_in_its_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _core(monkeypatch, tmp_path, LABEL)
    launchd = _Launchd(monkeypatch)
    haus_cmd.haus_start()
    assert launchd.calls == ["kickstart"]


def test_start_names_the_services_that_did_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _core(monkeypatch, tmp_path, LABEL, "haus.sanctum.mlx")
    monkeypatch.setattr(haus_cmd, "start_job", lambda plist, label: label != "haus.sanctum.mlx")
    with pytest.raises(typer.Exit) as stopped:
        haus_cmd.haus_start()
    assert stopped.value.exit_code == 1
    said = " ".join(capsys.readouterr().out.split())
    assert "Started/reloaded 1 Sanctum Rust services" in said
    assert "macOS did not start 1 service(s): haus.sanctum.mlx." in said


def test_start_without_a_suite_names_the_command_that_installs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After ``sanctum uninstall`` it said "Started/reloaded 0 services" with a green mark."""
    _core(monkeypatch, tmp_path)
    with pytest.raises(typer.Exit) as stopped:
        haus_cmd.haus_start()
    assert stopped.value.exit_code == 1
    said = " ".join(capsys.readouterr().out.split())
    assert said == "✗ There is no Rust suite on this Mac. `sanctum haus install` installs it."


def test_stop_counts_a_service_that_is_still_ending(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    codes = iter([0, 36])
    monkeypatch.setattr(haus_cmd, "_launchctl", lambda *args: next(codes, 3))
    haus_cmd.haus_stop()
    assert "Stopped 2 Sanctum Rust services" in capsys.readouterr().out


def _spec(program: Path, **env: str) -> dict[str, Any]:
    return {"Label": LABEL, "ProgramArguments": [str(program)], "EnvironmentVariables": env}


def test_a_refused_job_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    program = tmp_path / "program"
    program.touch()
    monkeypatch.setattr(haus_cmd, "load_job", lambda plist, label: False)
    written = haus_cmd.write_and_bootstrap_launchagents([_spec(program)], agents_dir=tmp_path / "agents")
    assert [plist.name for plist in written] == [f"{LABEL}.plist"]
    said = " ".join(capsys.readouterr().out.split())
    assert f"macOS did not take 1 service(s): {LABEL}" in said
    assert "sanctum haus start" in said


def _suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, runs: bool) -> tuple[Path, list[bool]]:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    program = tmp_path / "sanctum-force-flow"
    program.touch()
    plist = tmp_path / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(
        plistlib.dumps(_spec(program, HOME="/h", FORCE_FLOW_HA_URL="http://old", FORCE_FLOW_HA_NOTIFY_SERVICE="old"))
    )
    _pair(monkeypatch, tmp_path, {"enabled": True, "url": "http://ha.example:8123"})
    for name in ("is_operator_haus", "is_fleet_satellite_or_pinned"):
        monkeypatch.setattr(haus_cmd, name, lambda: False)
    monkeypatch.setattr(haus_cmd, "is_rust_suite_installed", lambda: True)
    monkeypatch.setattr(haus_cmd, "_launchctl", lambda *args: 0 if runs else 113)
    loads: list[bool] = []
    monkeypatch.setattr(haus_cmd, "load_job", lambda path, label: bool(loads.append(True)) or True)
    return plist, loads


def test_a_new_pairing_restarts_force_flow_with_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=True)
    assert haus_cmd.refresh_force_flow_agent() is True
    # The old phone is gone too: this pairing has none.
    assert plistlib.loads(plist.read_bytes())["EnvironmentVariables"] == {
        "HOME": "/h",
        "FORCE_FLOW_HA_URL": "http://ha.example:8123",
    }
    assert loads == [True]


def test_a_stopped_force_flow_stays_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=False)
    assert haus_cmd.refresh_force_flow_agent() is False
    assert "http://ha.example:8123" in plist.read_text()
    assert loads == []


@pytest.mark.parametrize("who", ["is_operator_haus", "is_fleet_satellite_or_pinned", "is_rust_suite_installed"])
def test_a_job_of_another_lane_is_never_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=True)
    before = plist.read_bytes()
    monkeypatch.setattr(haus_cmd, who, lambda: who != "is_rust_suite_installed")
    assert haus_cmd.refresh_force_flow_agent() is False
    assert (plist.read_bytes(), loads) == (before, [])


def test_a_missing_or_broken_job_file_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=True)
    plist.write_text("not a plist")
    assert haus_cmd.refresh_force_flow_agent() is False
    plist.unlink()
    assert haus_cmd.refresh_force_flow_agent() is False
    assert loads == []


@pytest.fixture
def update(monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """The second half of ``sanctum update``, on a Mac with the newest suite."""
    monkeypatch.setattr(haus_cmd, "update_rust_suite_if_needed", lambda **_k: (True, "nothing new"))

    def run(*options: str) -> str:
        words = ["update", "--after-brew", "--skip-self-test", *options]
        res = CliRunner().invoke(app, words)
        assert res.exit_code == 0, res.output
        return " ".join(res.output.split())

    return run


def test_an_update_gives_force_flow_the_pairing_of_an_older_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, update: Callable[..., str]
) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=True)
    _pair(monkeypatch, tmp_path, {"enabled": True, "host": "ha.example", "port": 8123})
    before = plist.read_bytes()
    update("--dry-run")
    assert (plist.read_bytes(), loads) == (before, [])

    address = {"HOME": "/h", "FORCE_FLOW_HA_URL": "http://ha.example:8123"}
    for _ in range(2):  # the second time nothing is new, so Force Flow goes on
        assert update().count(NO_PHONE) == 1
        assert plistlib.loads(plist.read_bytes())["EnvironmentVariables"] == address
        assert loads == [True]

    _pair(monkeypatch, tmp_path, {"enabled": True, "host": "ha.example", "phone": "mobile_app_ada"})
    assert NO_PHONE not in update()
    phone = {"FORCE_FLOW_HA_NOTIFY_SERVICE": "mobile_app_ada"}
    assert plistlib.loads(plist.read_bytes())["EnvironmentVariables"] == {**address, **phone}
    assert loads == [True, True]


@pytest.mark.parametrize("who", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_an_update_leaves_the_alerts_of_another_lane_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, update: Callable[..., str], who: str
) -> None:
    plist, loads = _suite(tmp_path, monkeypatch, runs=True)
    before = plist.read_bytes()
    monkeypatch.setattr(haus_cmd, who, lambda: True)
    assert "phone" not in update()
    assert (plist.read_bytes(), loads) == (before, [])


def test_only_the_word_of_force_flow_itself_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(haus_cmd.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(haus_cmd.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    answers: list[Any] = [httpx.ConnectError("not up"), ["odd"], {"channels": {}}]

    def get(url: str, **_k: Any) -> httpx.Response:
        assert url == "http://127.0.0.1:4077/health"
        answer = answers.pop(0) if answers else final
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(haus_cmd.httpx, "get", get)
    final: Any = {"channels": {"iphone": {"reachable": True}}}
    assert haus_cmd.force_flow_reaches_phone() is True
    assert clock[0] == 3
    final = {"channels": {"iphone": {"reachable": False}}}
    assert haus_cmd.force_flow_reaches_phone() is False
    assert 18 <= clock[0] <= 20


# ── `sanctum gtm` on a Mac that does not have its program ──────────────────────


def test_gtm_names_no_folder_of_another_mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(gtm_cmd.shutil, "which", lambda name: None)
    monkeypatch.delenv("SANCTUM_GTM_BIN", raising=False)
    with pytest.raises(LocalError) as caught:
        gtm_cmd._delegate_or_fail(["pulse"])
    assert "not in the download" in caught.value.message
    assert "Projects" not in f"{caught.value.message} {caught.value.fix}"
