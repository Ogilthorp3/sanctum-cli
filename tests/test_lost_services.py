"""A service of the suite does not get lost, and when one does, the user reads its name.

The pressure valve of the suite up to rust-v1.0.12 stopped the memory vault during each start of the
brain. Nothing started the vault again, and every check said that all is well.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli import config, service_user, upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import agent, doctor, dragon, haus_cmd, self_test
from sanctum_cli.hive import tb5_cluster

runner = CliRunner()
VALVE = "haus.sanctum.pressure-valve"
VAULT = "haus.sanctum.memory-vault"
BRAIN = "haus.sanctum.mlx"
OTHERS = {BRAIN, "haus.sanctum.proxyd", "haus.sanctum.r2d2"}


class Launchd:
    """The jobs that launchd has, and the ones that it does not take."""

    def __init__(self) -> None:
        self.agents = Path.home() / "Library" / "LaunchAgents"
        self.has: set[str] = set()
        self.refuses: set[str] = set()
        self.slow: dict[str, int] = {}  # its process ends only after so many looks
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
        if known and self.slow.get(label, 0) > 0:
            self.slow[label] -= 1
            return haus_cmd.STILL_ENDING if verb == "bootout" else 0
        if verb == "bootout" or label in self.slow:
            self.has.discard(label)
            return 0 if known and verb == "bootout" else 113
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

    def for_agent(args: list[str]) -> None:
        assert state(*args) == 0, args

    monkeypatch.setattr(agent, "_run_launchctl", for_agent)
    monkeypatch.setattr(agent, "PLIST_LOCATIONS", [state.agents])
    return state


@pytest.fixture
def whole(launchd: Launchd) -> Launchd:
    """The same Mac after the first heartbeat of this version: every service runs."""
    assert heartbeat()[0] == 0
    launchd.started.clear()
    return launchd


@pytest.fixture
def on_screen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(upkeep, "_show_on_screen", said.append)
    return said


def said_by(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit)
    return result.exit_code, " ".join(result.output.split())


def heartbeat() -> tuple[int, str]:
    return said_by("haus", "heartbeat")


def next_day() -> None:
    path = Path.home() / ".sanctum" / "state" / "upkeep.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({k: {**v, "day": "2000-01-01"} for k, v in state.items()}))


def the_feed_names_this_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"release_tag": "rust-v1.0.12", "tar_sha256": "a" * 64}
    haus_cmd.save_rust_state({**haus_cmd.load_rust_state(), **state})
    latest = {"rust_tag": "rust-v1.0.12", "rust_sha256": "a" * 64, "rust_url": "", "min_macos": "14"}
    monkeypatch.setattr(haus_cmd, "fetch_latest_rust_release", lambda **_k: latest)
    monkeypatch.setattr(haus_cmd, "_ask_suite", lambda *_a, **_k: (True, "the proxy answers"))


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
    assert f"Not running: {VAULT}. `sanctum haus start` starts it." in said_by("haus", "status")[1]

    code, output = said_by("haus", "start")  # it is refused again, so there is a next step
    assert code == 1
    assert f"macOS did not start 1 service(s): {VAULT}. Restart the Mac" in output
    assert "run `sanctum haus install`" in output

    launchd.refuses.clear()
    assert said_by("haus", "start")[0] == 0
    assert heartbeat()[0] == 0
    assert VAULT in launchd.has


@pytest.mark.parametrize("by", ["the restart of the Mac", "the heartbeat", "agent start"])
def test_the_problem_ends_when_the_service_runs_again(
    launchd: Launchd, on_screen: list[str], by: str
) -> None:
    launchd.refuses.add(VAULT)
    assert heartbeat()[0] == 1
    launchd.refuses.clear()
    if by == "the restart of the Mac":
        launchd.has.add(VAULT)
        assert "did not start" not in said_by("haus", "status")[1]  # before the next heartbeat
    elif by == "agent start":
        assert said_by("agent", "start", VAULT)[0] == 0
    assert heartbeat()[0] == 0  # on the same day
    assert VAULT in launchd.has
    assert len(on_screen) == 1
    info = json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert info["lost_services"] == info["upkeep_problems"] == []


# ── A service that is away on purpose ────────────────────────────────


def test_a_service_that_the_user_stopped_stays_stopped(
    whole: Launchd, on_screen: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    the_feed_names_this_suite(monkeypatch)
    assert said_by("agent", "stop", BRAIN)[0] == 0
    next_day()
    assert heartbeat()[0] == 0
    assert said_by("haus", "update")[0] == 0
    assert whole.started == [] == on_screen
    status = said_by("haus", "status")[1]
    why = f"topped on purpose: {BRAIN}. `sanctum haus start` starts it."
    assert f"S{why}" in status
    assert "Not running" not in status
    probe = self_test.probe_background_services()
    assert probe.passed
    assert probe.detail == f"s{why} macOS has the others"

    assert said_by("haus", "start")[0] == 0
    assert BRAIN in whole.has
    whole.has.discard(BRAIN)  # nobody stopped it this time
    assert haus_cmd.lost_services() == [BRAIN]


@pytest.mark.parametrize("command", ["start", "restart"])
def test_a_start_by_hand_ends_the_stop(whole: Launchd, command: str) -> None:
    assert said_by("agent", "stop", BRAIN)[0] == 0
    assert agent.stopped_by_user() == {BRAIN}
    assert said_by("agent", command, BRAIN)[0] == 0
    assert agent.stopped_by_user() == set()


def test_after_a_restart_of_the_mac_the_stop_is_over(
    whole: Launchd, on_screen: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert said_by("agent", "stop", BRAIN)[0] == 0
    monkeypatch.setattr(agent, "_this_start", lambda: "the next start of the Mac")
    next_day()
    assert heartbeat()[0] == 0
    assert whole.started == [BRAIN]


def test_after_a_login_the_note_of_the_stop_is_old(
    whole: Launchd, on_screen: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS starts every service then, also without a restart of the Mac. A service that gets lost
    later is not one that the user stopped."""
    assert said_by("agent", "stop", BRAIN)[0] == 0
    whole.has.add(BRAIN)
    assert heartbeat()[0] == 0
    assert agent.stopped_by_user() == {BRAIN}  # its process can still be ending
    os.utime(agent.stopped_path(), (0, 0))
    with monkeypatch.context() as hangs:  # launchctl gives no answer, and that says nothing
        hangs.setattr(haus_cmd, "_launchctl", lambda *_a: -1)
        haus_cmd._forget_old_stops()
    assert agent.stopped_by_user() == {BRAIN}
    assert heartbeat()[0] == 0
    assert agent.stopped_by_user() == set()


@pytest.mark.parametrize(
    ("looks", "wait_s", "said"),
    [(3, 5, f"✓ booted out {BRAIN}"), (99, 0, f"{BRAIN} is still ending")],
)
def test_a_service_can_need_some_seconds_to_end(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, looks: int, wait_s: int, said: str
) -> None:
    """That was an error for the user, and the next day the service was back."""
    whole.slow[BRAIN] = looks
    monkeypatch.setattr(haus_cmd, "JOB_END_WAIT_S", wait_s)
    monkeypatch.setattr(haus_cmd.time, "sleep", lambda _s: None)
    assert said_by("agent", "stop", BRAIN) == (0, said)
    assert agent.stopped_by_user() == {BRAIN}
    assert (BRAIN in whole.has) is (looks == 99)


@pytest.mark.parametrize(
    ("code", "exit_code", "said"),
    [
        (3, 0, f"✓ {BRAIN} was stopped already"),
        (113, 0, f"✓ {BRAIN} was stopped already"),
        (haus_cmd.NO_REPLY, 0, f"{BRAIN} is still ending"),
        (1, 4, "failed (rc=1)"),
    ],
)
def test_a_stop_says_what_launchd_did(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, code: int, exit_code: int, said: str
) -> None:
    """A second stop was an error, and it left no note. So the next day the service was back."""
    monkeypatch.setattr(
        haus_cmd, "_launchctl", lambda verb, *rest: code if verb == "bootout" else whole(verb, *rest)
    )
    ended, output = said_by("agent", "stop", BRAIN)
    assert ended == exit_code, output
    assert said in output
    assert agent.stopped_by_user() == ({BRAIN} if exit_code == 0 else set())


@pytest.mark.parametrize("command", ["stop", "start", "restart", "logs"])
def test_a_name_that_is_no_service(whole: Launchd, command: str) -> None:
    code, output = said_by("agent", command, "nonsense")
    assert code == 1
    assert "`sanctum agent list` names the services of this Mac" in output
    assert agent.stopped_by_user() == set()


def test_the_names_of_the_status_work_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sanctum haus status` says ``proxyd`` and ``sanctum-memory``. Launchd has other names."""
    labels = {label for label, _ in haus_cmd.CORE_LAUNCHAGENTS}
    monkeypatch.setattr(haus_cmd, "_probe_http", lambda *_a, **_k: False)
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_k: False)
    shown = [name.split(" ")[0] for name in haus_cmd.probe_core_services()]
    assert len(shown) == 12
    assert {agent.full_label(name) for name in shown} <= labels
    assert agent.full_label("mlx") == agent.full_label("sanctum-mlx") == BRAIN
    assert agent.full_label("memory-vault") == agent.full_label("sanctum-memory") == VAULT
    assert agent.full_label("com.example.app") == "com.example.app"
    mine = Path.home() / "Library" / "LaunchAgents" / "haus.sanctum.sanctum-extra.plist"
    monkeypatch.setattr(agent, "PLIST_LOCATIONS", [mine.parent])
    mine.parent.mkdir(parents=True)
    mine.touch()
    assert agent.full_label("sanctum-extra") == "haus.sanctum.sanctum-extra"


def test_a_short_name_stops_and_starts_a_service(whole: Launchd) -> None:
    assert said_by("agent", "stop", "sanctum-mlx") == (0, f"✓ booted out {BRAIN}")
    assert agent.stopped_by_user() == {BRAIN}
    assert said_by("agent", "start", "mlx")[0] == 0
    assert BRAIN in whole.has
    assert agent.stopped_by_user() == set()


@pytest.mark.parametrize("name", ["MLX", "Mlx", "Sanctum-MLX", "haus.sanctum.MLX"])
def test_a_name_with_other_capitals_is_the_same_service(whole: Launchd, name: str) -> None:
    """The disk of a Mac found the file, and launchd did not know the name. So the user read that
    the brain was stopped already, while it ran on."""
    assert said_by("agent", "stop", name) == (0, f"✓ booted out {BRAIN}")
    assert BRAIN not in whole.has
    assert agent.stopped_by_user() == {BRAIN}
    assert said_by("agent", "start", name)[0] == 0
    assert BRAIN in whole.has
    assert agent.stopped_by_user() == set()


def test_the_list_names_a_stopped_service_too(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error for a wrong name sends the user to this list."""

    def running() -> list[agent.AgentRow]:
        return [agent.AgentRow(label, "7", "0", "RUNNING") for label in sorted(whole.has)]

    monkeypatch.setattr(agent, "_launchctl_list", running)
    everything = sorted(whole.has)
    assert said_by("agent", "stop", BRAIN)[0] == 0
    listed = json.loads(runner.invoke(app, ["agent", "list", "--json"]).output)
    assert [row["label"] for row in listed] == everything
    assert [row["label"] for row in listed if row["status"] == "STOPPED"] == [BRAIN]


def test_a_heartbeat_in_the_middle_of_a_stop_starts_nothing(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It took the services that were away already for lost, and started them again."""
    ended: list[str] = []

    def stop(verb: str, *rest: str) -> int:
        code = whole(verb, *rest)
        if verb == "bootout" and not ended:
            ended.append(rest[-1].rsplit("/", 1)[-1])
            assert haus_cmd._care_for_services() == ""
        return code

    monkeypatch.setattr(haus_cmd, "_launchctl", stop)
    assert said_by("haus", "stop")[0] == 0
    assert ended == ["haus.sanctum.r2d2"]  # the heartbeat itself is the first one to go
    assert whole.started == []
    assert whole.has == set()


def test_1_service_by_hand_after_a_stop_of_all(
    whole: Launchd, on_screen: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    the_feed_names_this_suite(monkeypatch)
    whole.has.discard("haus.sanctum.r2d2")  # it was away already
    assert said_by("haus", "stop")[0] == 0
    assert said_by("agent", "start", VAULT)[0] == 0
    next_day()
    assert heartbeat()[0] == 0
    assert said_by("haus", "update")[0] == 0
    assert whole.has == {VAULT}


@pytest.mark.parametrize("cluster_runs", [True, False])
def test_the_brain_makes_room_for_a_model_on_2_macs(
    whole: Launchd, on_screen: list[str], cluster_runs: bool
) -> None:
    """``sanctum hive tb5 up`` stops it, and 2 models at a time do not fit into the memory."""
    whole.has.discard(BRAIN)
    lease = {"active": True, "phase": "running", "parked_services": [BRAIN]}
    tb5_cluster.save_cluster_state({**lease, "pid": os.getpid() if cluster_runs else 0})
    next_day()
    assert heartbeat()[0] == 0
    assert (BRAIN in whole.has) is not cluster_runs
    code, output = said_by("haus", "start")
    assert code == 0
    assert (f"Not started: {BRAIN}." in output) is cluster_runs
    assert ("`sanctum hive tb5 down` ends it" in output) is cluster_runs
    assert (BRAIN in whole.has) is not cluster_runs


def park_the_brain(whole: Launchd) -> None:
    whole.has.discard(BRAIN)
    lease = {"active": True, "phase": "running", "parked_services": [BRAIN], "pid": os.getpid()}
    tb5_cluster.save_cluster_state(lease)


def test_the_way_back_of_a_parked_brain_is_another_one(whole: Launchd) -> None:
    """`sanctum haus start` leaves it out, so that step helps nobody."""
    assert said_by("agent", "stop", VAULT)[0] == 0
    park_the_brain(whole)
    both = (
        f"Stopped on purpose: {VAULT}. `sanctum haus start` starts it. "
        f"Makes room for a model on 2 Macs: {BRAIN}. `sanctum hive tb5 down` starts it."
    )
    assert both in said_by("haus", "status")[1]
    assert self_test.probe_background_services().detail == f"s{both[1:]} macOS has the others"
    assert "`sanctum hive tb5 down` starts it" in haus_cmd.nobody_to_ask([upkeep.PROXY, BRAIN])
    assert "`sanctum haus start` starts it" in haus_cmd.nobody_to_ask([upkeep.PROXY])


@pytest.mark.parametrize(
    ("probe", "label"),
    [
        ("yoda_cathedral", BRAIN),
        ("yoda_cathedral", upkeep.PROXY),
        ("coder_cathedral", "haus.sanctum.mlx-coder"),
        ("proxyd", upkeep.PROXY),
        ("force_flow", "haus.sanctum.force-flow"),
        ("chitti_samskara", "haus.sanctum.chitti"),
        ("r2d2_heartbeat", "haus.sanctum.r2d2"),
        ("r2d2_heartbeat", "haus.sanctum.chitti"),
    ],
)
def test_a_check_knows_a_service_that_the_user_stopped(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, probe: str, label: str
) -> None:
    """`sanctum self-test` was red for as long as the user wanted 1 service to rest."""
    whole.install(label)
    monkeypatch.setattr(self_test, "_tcp_reachable", lambda *_a: False)
    ask = getattr(self_test, f"probe_{probe}")
    assert not ask().passed  # it runs, and it does not answer
    assert said_by("agent", "stop", label)[0] == 0
    rests = ask()
    assert rests.passed
    assert rests.not_applicable
    assert rests.reason == f"stopped on purpose: {label}. `sanctum haus start` starts it"
    whole.has.clear()  # nothing at all runs, for example after `sanctum haus stop`
    assert not ask().passed


def test_the_doctor_knows_a_service_that_the_user_stopped(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole.install("haus.sanctum.force-flow")
    monkeypatch.setattr(doctor, "haus_tier_present", lambda: True)
    assert doctor._expected_services() == ["haus.sanctum.force-flow"]
    assert said_by("agent", "stop", "force-flow")[0] == 0
    assert doctor._expected_services() == []
    monkeypatch.setattr(haus_cmd, "has_daily_upkeep", lambda: False)
    assert doctor._expected_services() == ["haus.sanctum.force-flow"]


def test_the_doctor_does_not_excuse_the_server_of_the_user(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They gave the memory of our brain to their own server, and that one is down now."""
    silent = doctor.ProviderRow("mlx_local", "FAILED", None, "[Errno 61] Connection refused")
    monkeypatch.setattr(doctor, "_probe_providers", lambda _cfg: [silent])
    theirs = {"providers": {"mlx_local": {"endpoint": "http://127.0.0.1:1234"}}}
    settings = {"instance": {"name": "Home", "slug": "home"}, "cli": theirs}
    (Path.home() / ".sanctum" / "instance.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    cfg = config.ensure()
    assert said_by("agent", "stop", BRAIN)[0] == 0
    assert BRAIN not in whole.has
    assert doctor._providers(cfg) == [silent]


def test_the_list_names_each_service_that_is_stopped(whole: Launchd) -> None:
    """The daily backup and Yoda on Signal are no part of the suite. A stop took them off the list."""
    whole.install("haus.sanctum.daily-backup", "haus.sanctum.yoda-signal")
    for name in ("daily-backup", "yoda-signal", "mlx"):
        assert said_by("agent", "stop", name)[0] == 0
    code, said = said_by("agent", "list", "--json")
    assert code == 0
    stopped = {row["label"] for row in json.loads(said) if row["status"] == "STOPPED"}
    assert stopped == {"haus.sanctum.daily-backup", "haus.sanctum.yoda-signal", BRAIN}


@pytest.mark.parametrize("label", [BRAIN, upkeep.PROXY])
def test_the_doctor_does_not_call_a_brain_that_rests_a_fault(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    """The self-test said "stopped on purpose", and the doctor said FAILED."""
    silent = doctor.ProviderRow("mlx_local", "FAILED", None, "the proxy answered with HTTP 502")
    monkeypatch.setattr(doctor, "_probe_providers", lambda _cfg: [silent])
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda _state: True)
    cfg = config.ensure()
    assert doctor._providers(cfg) == [silent]
    assert said_by("agent", "stop", label)[0] == 0
    [rests] = doctor._providers(cfg)
    why = f"Stopped on purpose: {label}. `sanctum haus start` starts it."
    assert (rests.status, rests.detail) == ("REPORTING", why)
    whole.has.clear()  # nothing at all runs, for example after `sanctum haus stop`
    assert doctor._providers(cfg) == [silent]


def test_a_note_that_nobody_can_read_stops_nothing(whole: Launchd, on_screen: list[str]) -> None:
    note = Path.home() / ".sanctum" / "state" / "stopped-services.json"
    for text in ("", "[]", "{}", '{"start": 1}', '{"start": "x", "services": null}'):
        note.write_text(text, encoding="utf-8")
        assert agent.stopped_by_user() == set()


# ── What an update says about it ─────────────────────────────────────


@pytest.mark.parametrize("label", [VAULT, BRAIN])
def test_an_update_names_a_service_that_macos_does_not_take(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    the_feed_names_this_suite(monkeypatch)
    state = haus_cmd.load_rust_state()
    haus_cmd.save_rust_state({**state, haus_cmd.NO_ANSWER_YET: True})
    monkeypatch.setattr(haus_cmd, "_ask_suite", lambda *_a, **_k: pytest.fail("it cannot answer"))
    whole.has.discard(label)
    whole.refuses.add(label)
    code, output = said_by("haus", "update")
    assert code == 1
    assert f"macOS did not start {label}. Run `sanctum haus start`." in output


def test_an_update_does_not_ask_a_brain_that_rests(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It brought the vault back, and then it waited 5 minutes for a brain that nobody started."""
    the_feed_names_this_suite(monkeypatch)
    (tmp_path / "model.safetensors").touch()
    haus_cmd.save_rust_state({**haus_cmd.load_rust_state(), "model_dir": str(tmp_path)})
    assert said_by("agent", "stop", BRAIN)[0] == 0
    whole.has.discard(VAULT)
    asked: list[bool] = []
    monkeypatch.setattr(haus_cmd, "_ask_suite", lambda *_a, **_k: (asked.append(True), "it answers"))
    code, output = said_by("haus", "update")
    assert code == 0, output
    assert f"macOS had lost it: {VAULT}. A service that must answer is stopped" in output
    assert whole.has == {VAULT, *OTHERS} - {BRAIN}
    assert asked == []


def test_a_service_without_its_file_is_named(whole: Launchd, on_screen: list[str]) -> None:
    """A program that cleans up the Mac took the file. launchd cannot start the service then."""
    state = haus_cmd.load_rust_state()
    haus_cmd.save_rust_state({**state, "launchagents": [VALVE, VAULT, *OTHERS]})
    assert self_test.probe_background_services().passed
    (whole.agents / f"{VAULT}.plist").unlink()
    whole.has.discard(VAULT)
    said = f"The file that starts {VAULT} is gone. `sanctum haus install` writes it again."
    probe = self_test.probe_background_services()
    assert not probe.passed
    assert probe.detail == said
    assert said in said_by("haus", "status")[1]
    code, output = said_by("haus", "start")
    assert code == 1
    assert said in output
    next_day()
    assert heartbeat()[0] == 0
    assert on_screen == []  # perhaps the user did it, so there is no message each day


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


@pytest.mark.parametrize("has_its_job", [True, False])
def test_the_program_of_the_valve_goes_too(launchd: Launchd, has_its_job: bool) -> None:
    """An update by 1.0.22 leaves it on the disk, and the state of the new suite has no word of it."""
    program = haus_cmd.sanctum_root() / "bin" / "sanctum-pressure-valve"
    program.touch()
    state = haus_cmd.load_rust_state()
    haus_cmd.save_rust_state({**state, "binaries": ["sanctum-mlx", program.name]})
    haus_cmd._remove_retired_services()
    assert program.is_file()  # this suite still has it
    if has_its_job:
        launchd.install(VALVE)
    haus_cmd.save_rust_state({**state, "binaries": ["sanctum-mlx"]})
    haus_cmd._remove_retired_services()
    assert not program.exists()
    assert (program.parent / "sanctum-mlx").is_file()


@pytest.fixture
def nothing_to_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sanctum haus install`` without the network, and without new services."""
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 16)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])


@pytest.mark.usefixtures("nothing_to_download")
@pytest.mark.parametrize("starts_them", [True, False])
def test_an_install_removes_the_valve_and_ends_the_stop(launchd: Launchd, starts_them: bool) -> None:
    agent.save_stopped({BRAIN})
    code, output = said_by(
        "haus", "install", "--skip-model", *([] if starts_them else ["--skip-boot"])
    )
    assert code == 0, output
    assert not launchd.has_a_job_for(VALVE)
    assert agent.stopped_by_user() == (set() if starts_them else {BRAIN})


CODER = "haus.sanctum.mlx-coder"


@pytest.mark.usefixtures("nothing_to_download")
@pytest.mark.parametrize("with_a_model", [False, True])
@pytest.mark.parametrize("its_own_tools", [False, True])
def test_a_brain_without_a_model_gets_no_job(
    launchd: Launchd, monkeypatch: pytest.MonkeyPatch, with_a_model: bool, its_own_tools: bool
) -> None:
    """It ended at once, and macOS started it again every 15 seconds, for good."""
    launchd.install(BRAIN, CODER)
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 64)
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: its_own_tools)
    jobs: list[str] = []
    monkeypatch.setattr(
        haus_cmd,
        "write_and_bootstrap_launchagents",
        lambda specs, **_k: jobs.extend(spec["Label"] for spec in specs) or [],
    )
    if with_a_model:
        for model in (dragon.MODEL_27B, dragon.MODEL_9B):
            folder = Path.home() / "models" / "mlx" / model.split("/")[-1]
            folder.mkdir(parents=True)
            (folder / "model.safetensors").touch()
    code, output = said_by("haus", "install", "--skip-model", "--force")
    assert code == 0, output
    assert "haus.sanctum.proxyd" in jobs
    assert [label for label in jobs if label in (BRAIN, CODER)] == ([BRAIN, CODER] if with_a_model else [])
    stays = with_a_model or its_own_tools
    assert [launchd.has_a_job_for(label) for label in (BRAIN, CODER)] == [stays, stays]
    assert ("sanctum-mlx=no model yet" in output) is not with_a_model
    if not its_own_tools:
        reason = self_test.probe_coder_cathedral().reason
        assert ("there is no model on this Mac yet" in reason) is not with_a_model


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


@pytest.mark.parametrize("who", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_a_forced_update_starts_nothing_there(
    launchd: Launchd, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    the_feed_names_this_suite(monkeypatch)
    monkeypatch.setattr(haus_cmd, who, lambda: True)
    assert said_by("haus", "update", "--force")[0] == 0
    assert launchd.started == []
    before = set(launchd.has)
    for command in ("stop", "start"):
        said_by("haus", command)
    assert launchd.has == {*before, VAULT}  # the valve is as it was


def test_2_processes_can_remove_the_valve(launchd: Launchd, monkeypatch: pytest.MonkeyPatch) -> None:
    def another_was_faster(verb: str, *rest: str) -> int:
        (launchd.agents / f"{VALVE}.plist").unlink(missing_ok=True)
        return launchd(verb, *rest)

    monkeypatch.setattr(haus_cmd, "_launchctl", another_was_faster)
    haus_cmd._remove_retired_services()
    assert not launchd.has_a_job_for(VALVE)


def test_a_launchctl_that_hangs_says_nothing_about_a_service(monkeypatch: pytest.MonkeyPatch) -> None:
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{BRAIN}.plist").touch()

    def run(cmd: list[str], *, timeout: float, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(haus_cmd.subprocess, "run", run)
    assert haus_cmd.services_in_launchd() == {BRAIN: True}
    assert haus_cmd.lost_services() == []


def test_a_restart_waits_until_the_old_process_has_ended(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """launchd refuses the new job until then, and the service stayed away."""
    ends = iter([5, 5])

    def busy(verb: str, *rest: str) -> int:
        code = next(ends, 0) if verb == "bootstrap" else 0
        return code or whole(verb, *rest)

    monkeypatch.setattr(haus_cmd, "_launchctl", lambda *args: 0 if args[0] == "print" else busy(*args))
    monkeypatch.setattr(haus_cmd, "JOB_END_WAIT_S", 5)
    monkeypatch.setattr(haus_cmd.time, "sleep", lambda _s: None)
    assert said_by("agent", "restart", BRAIN) == (0, f"✓ restarted {BRAIN}")
    assert BRAIN in whole.has

    monkeypatch.setattr(haus_cmd, "load_job", lambda *_a: False)
    code, output = said_by("agent", "restart", BRAIN)
    assert code == 4
    assert f"macOS did not start {BRAIN}" in output


def test_the_status_knows_that_1_brain_is_enough(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under 60 GB the install makes no second brain. It is no service that failed."""
    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: {"mlx-coder (:3301 mTLS)": False})
    assert "not used" in said_by("haus", "status")[1]
    whole.install("haus.sanctum.mlx-coder")
    status = said_by("haus", "status")[1]
    assert "not used" not in status
    assert "offline" in status


def test_the_status_names_a_service_that_runs_and_does_not_answer(
    whole: Launchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`offline` alone says nothing about the next step."""
    probes = {"sanctum-mlx (:1337 mTLS)": False, "proxyd (:4040 TLS)": True}
    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: probes)
    line = (
        "No answer: sanctum-mlx. After a start that can take some minutes. No answer then? "
        "`sanctum agent logs sanctum-mlx` shows why, and `sanctum haus start` starts it again."
    )
    assert line in said_by("haus", "status")[1]
    assert said_by("agent", "stop", BRAIN)[0] == 0
    assert "No answer" not in said_by("haus", "status")[1]
    assert "Nothing runs" not in said_by("haus", "status")[1]
    whole.has.clear()
    status = said_by("haus", "status")[1]
    assert "Nothing runs. `sanctum haus start` starts the services." in status
    assert "No answer" not in status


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


def test_the_self_test_does_not_recommend_the_system_user(
    whole: Launchd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The download does not have its programs, and its install would stop 3 services that work."""
    monkeypatch.setattr(service_user, "DAEMON_DIR", tmp_path)
    probe = self_test.probe_service_user_wave1()
    assert probe.not_applicable
    assert probe.reason == "not set up, and a normal install does not need it"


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
