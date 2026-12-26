"""Tests for the checks of the hive service principal."""

from __future__ import annotations

import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from sanctum_cli import service_user as su
from sanctum_cli.cli import app
from sanctum_cli.commands import service_user_cmd  # noqa: F401 — register
from sanctum_cli.errors import ConfigError

REAL_OPERATOR_HOME = su.operator_home  # conftest.py puts the fake home in its place


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def programs() -> None:
    """A hub that has the programs of the 3 system services."""
    folder = su.operator_home() / ".sanctum" / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("proxyd-launch", "force-flow-launch.sh", "sanctum-memory-vault"):
        (folder / name).touch()


def test_cli_only_not_applicable(monkeypatch, tmp_path):
    monkeypatch.setattr(su, "haus_tier_present", lambda: False)
    report = su.check_wave1()
    assert report.applicable is False
    assert report.ok is True


def test_wave1_fail_when_user_missing(monkeypatch):
    monkeypatch.setattr(su, "haus_tier_present", lambda: True)
    monkeypatch.setattr(su, "service_user_exists", lambda name="sanctum": False)
    monkeypatch.setattr(su, "_plist_username", lambda p: None)
    monkeypatch.setattr(su, "_process_owner", lambda p: None)
    monkeypatch.setattr(su, "_http_status", lambda *a, **k: 0)
    monkeypatch.setattr(su, "DAEMON_DIR", Path("/nonexistent/LaunchDaemons"))
    normal = su.check_wave1()
    assert (normal.applicable, normal.reason) == (False, "a normal install does not need it")
    monkeypatch.setattr(su, "missing_programs", list)
    report = su.check_wave1()
    assert report.applicable is True
    assert report.ok is False
    assert any("sanctum user exists" in i.name and not i.ok for i in report.items)


def test_status_command_cli_only(runner, monkeypatch):
    monkeypatch.setattr(su, "haus_tier_present", lambda: False)
    result = runner.invoke(app, ["service-user", "status"])
    assert result.exit_code == 0
    assert "n/a" in result.output or "not expected" in result.output


def test_check_exits_one_when_unhealthy(runner, monkeypatch):
    bad = su.Wave1Report(
        applicable=True,
        items=[su.CheckItem("sanctum user exists", False, "missing")],
    )
    monkeypatch.setattr(su, "check_wave1", lambda **k: bad)
    result = runner.invoke(app, ["service-user", "check"])
    assert result.exit_code == 1


def test_check_exits_zero_when_ok(runner, monkeypatch):
    good = su.Wave1Report(
        applicable=True,
        items=[su.CheckItem("all", True, "ok")],
    )
    monkeypatch.setattr(su, "check_wave1", lambda **k: good)
    result = runner.invoke(app, ["service-user", "check"])
    assert result.exit_code == 0


@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)])
def test_the_install_refuses_when_its_services_could_not_start(
    runner, monkeypatch, tmp_path, dry_run
):
    """The download of `sanctum haus install` has other programs. The install stopped the proxy,
    Force Flow and the memory vault there, and put 3 services in their place that cannot start."""
    monkeypatch.setattr(su, "DAEMON_DIR", tmp_path / "LaunchDaemons")
    monkeypatch.setattr(su.subprocess, "call", lambda _cmd: pytest.fail("it asked for the password"))
    result = runner.invoke(app, ["service-user", "install", *dry_run])
    said = " ".join(result.output.split())
    assert result.exit_code == 5
    assert "not on this Mac: proxyd-launch, force-flow-launch.sh, sanctum-memory-vault" in said
    assert "Nothing was changed" in said
    assert "a normal install does not need the service user" in said
    monkeypatch.setattr(su.os, "geteuid", lambda: 0)
    monkeypatch.setattr(su, "materialize_assets", lambda *_a: pytest.fail("it began"))
    with pytest.raises(ConfigError):
        su.install_wave1_as_root()


@pytest.fixture
def after_the_old_install(monkeypatch, tmp_path):
    """A normal Mac where somebody did what the doctor of 1.0.22 said."""
    daemons = tmp_path / "LaunchDaemons"
    daemons.mkdir()
    for label in su.WAVE1_LABELS:
        (daemons / f"{label}.plist").touch()
    monkeypatch.setattr(su, "DAEMON_DIR", daemons)
    monkeypatch.setattr(su, "haus_tier_present", lambda: True)
    files = " ".join(str(daemons / f"{label}.plist") for label in su.WAVE1_LABELS)
    return f"`sudo rm {files}`, then `sanctum haus install`"


@pytest.mark.parametrize(
    "command", [("check",), ("status",), ("install",), ("install", "--dry-run")]
)
def test_the_way_back_from_the_old_install_is_named(
    runner, monkeypatch, after_the_old_install, command
):
    """The self-test named an install that refuses, so nothing on the screen helped."""
    result = runner.invoke(app, ["service-user", *command])
    assert after_the_old_install in " ".join(result.output.split())
    assert "sudo sanctum service-user install" not in result.output


@pytest.mark.parametrize("columns", ["80", "100", "120"])
def test_the_checks_name_the_way_back_too(
    runner, monkeypatch, capsys, after_the_old_install, columns
):
    """In 1 piece. Cut into lines, a copy of the command removed 1 file or none."""
    from sanctum_cli.commands import doctor, self_test

    monkeypatch.setenv("COLUMNS", columns)
    probe = self_test.probe_service_user_wave1()
    assert not probe.passed
    assert probe.detail.endswith(f"Remove them: {after_the_old_install}")
    monkeypatch.setattr(doctor, "haus_tier_present", lambda: True)
    doctor._print_service_user_wave1()
    said = capsys.readouterr().out
    assert after_the_old_install in said
    assert "service-user install" not in said
    checks = [self_test.Probe("service user", self_test.probe_service_user_wave1)]
    monkeypatch.setattr(self_test, "PROBES", checks)
    assert after_the_old_install in runner.invoke(app, ["self-test"]).output


@pytest.mark.parametrize("label", su.WAVE1_LABELS)
def test_1_of_the_3_services_is_enough_for_the_self_test(monkeypatch, after_the_old_install, label):
    """After the first line of a cut command the self-test said that all is well."""
    from sanctum_cli.commands import haus_cmd, self_test

    monkeypatch.setattr(self_test, "_is_user_rust_hub", lambda: True)
    monkeypatch.setattr(haus_cmd, "is_rust_suite_installed", lambda: True)
    left = su.DAEMON_DIR / f"{label}.plist"
    for file in su.DAEMON_DIR.iterdir():
        if file != left:
            file.unlink()
    probe = self_test.probe_service_user_wave1()
    assert not probe.passed
    assert f"`sudo rm {left}`" in probe.detail
    left.unlink()
    assert self_test.probe_service_user_wave1().not_applicable


@pytest.mark.usefixtures("programs", "after_the_old_install")
def test_services_that_can_start_stay():
    assert su.way_back() == ""


@pytest.mark.parametrize("has_the_programs", [True, False])
def test_only_a_mac_with_the_programs_hears_how_to_declare_a_hub(
    request, capsys, monkeypatch, tmp_path, has_the_programs
):
    from sanctum_cli.commands import onboard

    monkeypatch.setattr(su, "DAEMON_DIR", tmp_path)  # the Mac of the maintainer is a hub
    if has_the_programs:
        request.getfixturevalue("programs")
    assert onboard._run_service_user_install(yes=False) is False
    assert ("declare it first" in capsys.readouterr().out) is has_the_programs


def test_an_operator_hub_keeps_its_services(monkeypatch, after_the_old_install):
    """There they belong to the system, also in the minute without 1 of their programs."""
    from sanctum_cli.commands import haus_cmd

    assert su.way_back() == after_the_old_install
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)
    assert su.way_back() == ""


def test_an_operator_hub_hears_of_a_missing_program(monkeypatch, after_the_old_install, programs):
    """The check said "a normal install does not need it", and that was its only sign."""
    from sanctum_cli.commands import haus_cmd

    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)
    for name, value in (("_plist_username", "sanctum"), ("_process_owner", "sanctum")):
        monkeypatch.setattr(su, name, lambda _of, value=value: value)
    monkeypatch.setattr(su, "service_user_exists", lambda *_a: True)
    monkeypatch.setattr(su, "_http_status", lambda *_a, **_k: 200)
    assert su.check_wave1().ok
    (su.operator_home() / ".sanctum" / "bin" / "sanctum-memory-vault").unlink()
    report = su.check_wave1()
    assert report.applicable
    [fault] = [item for item in report.items if not item.ok]
    assert (fault.name, fault.detail) == ("programs", "not on this Mac: sanctum-memory-vault")


def test_the_setup_does_not_offer_it_then(monkeypatch, capsys):
    from sanctum_cli.commands import onboard

    failing = su.Wave1Report(applicable=True, items=[su.CheckItem("sanctum user exists", False)])
    monkeypatch.setattr(su, "check_wave1", lambda **_k: failing)
    monkeypatch.setattr(onboard.typer, "confirm", lambda *_a, **_k: pytest.fail("it asked"))
    assert onboard._run_service_user_install(yes=False) is False
    assert "a normal install does not need it" in capsys.readouterr().out


def test_install_dry_run(runner, monkeypatch, tmp_path, programs):
    result = runner.invoke(app, ["service-user", "install", "--dry-run"])
    assert result.exit_code == 0
    assert "dry-run" in result.output
    assert not (su.operator_home() / ".sanctum/launchdaemons").exists()
    assert not (su.operator_home() / ".sanctum/scripts/service-user/README.md").exists()


@pytest.mark.parametrize(
    ("root", "names", "home"),
    [
        (False, {"USER": "alice"}, "HOME"),
        (False, {}, "HOME"),
        (True, {"SUDO_USER": "alice", "USER": "root"}, "/Users/alice"),
        (False, {"SUDO_USER": "alice", "USER": "sanctum"}, "/Users/alice"),  # sudo -u sanctum
        (True, {"USER": "alice"}, "/Users/alice"),  # a root shell of su
        (True, {"SUDO_USER": "root", "USER": "root"}, "HOME"),
        (True, {}, "HOME"),  # launchd
        (True, {"SUDO_USER": "somebody-who-left"}, "HOME"),
    ],
)
def test_only_root_and_sudo_ask_the_user_database(monkeypatch, root, names, home):
    """A test or a script with another HOME wrote into the real home folder."""
    for name in ("SUDO_USER", "USER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in names.items():
        monkeypatch.setenv(name, value)
    database = {name: SimpleNamespace(pw_dir=f"/Users/{name}") for name in ("alice", "root")}
    monkeypatch.setattr(su.pwd, "getpwnam", database.__getitem__)
    monkeypatch.setattr(su.os, "geteuid", lambda: 0 if root else 501)
    assert REAL_OPERATOR_HOME() == (Path.home() if home == "HOME" else Path(home))


def test_materialize_expands_operator_home(tmp_path, monkeypatch):
    monkeypatch.setattr(
        su,
        "_package_asset",
        lambda name: "HOME=@OPERATOR_HOME@\n",
    )
    dest = su.materialize_assets(tmp_path)
    text = (dest / "haus.sanctum.proxyd.plist").read_text()
    assert str(tmp_path) in text
    assert "@OPERATOR_HOME@" not in text


def test_onboard_operator_lists_service_user_gate():
    from sanctum_cli.commands import onboard

    assert "service-user-install" in onboard.RECIPE_GATES["operator"]
    assert "service-user-install" not in onboard.RECIPE_GATES["family"]
    assert "service-user-install" in onboard._CHAPTER_GATES["Your Network"]
    assert "service-user-install" in onboard._GATE_LABELS


def test_memory_vault_template_listens_on_loopback_only():
    import plistlib

    raw = su._package_asset("haus.sanctum.memory-vault.plist")
    pl = plistlib.loads(raw.encode())
    assert pl["EnvironmentVariables"]["MEMORY_VAULT_HOST"] == "127.0.0.1"


def test_run_install_uses_sudo_without_dash_e_and_python_dash_i(monkeypatch, programs):
    import sys

    seen: list[list[str]] = []
    monkeypatch.setattr(su.os, "geteuid", lambda: 501)
    monkeypatch.setattr(su.subprocess, "call", lambda cmd: seen.append(list(cmd)) or 0)
    assert su.run_install(dry_run=False) == 0
    assert len(seen) == 1
    cmd = seen[0]
    assert cmd[0] == "sudo"
    assert "-E" not in cmd
    assert "--" in cmd
    assert cmd[cmd.index("--") + 1] == sys.executable
    assert "-I" in cmd
    # Through the module entry point, whose refusals print error:/fix:, not a traceback.
    assert cmd[-3:] == ["-m", "sanctum_cli.service_user", "install"]


def test_the_old_jobs_of_the_user_do_not_come_back_at_the_next_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The one of the proxy stayed. After a login, 2 proxies fought for the same port."""
    system = tmp_path / "LaunchDaemons"
    system.mkdir()
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    for label in su.WAVE1_LABELS:
        (agents / f"{label}.plist").write_text("old", encoding="utf-8")
    monkeypatch.setattr(su, "DAEMON_DIR", system)
    monkeypatch.setattr(su, "_run", lambda *_a, **_kw: None)
    su._install_plists(tmp_path / "home")
    assert sorted(file.name for file in agents.iterdir()) == sorted(
        f"{label}.plist.disabled-wave1" for label in su.WAVE1_LABELS
    )
    assert {file.name for file in system.iterdir()} == {f"{label}.plist" for label in su.WAVE1_LABELS}


@pytest.mark.parametrize("label", su.WAVE1_LABELS)
def test_macos_does_not_slow_a_service_that_others_wait_for(label: str) -> None:
    """The proxy was a background process: on a busy Mac, macOS gives those almost no time."""
    job = plistlib.loads(su._package_asset(f"{label}.plist").encode("utf-8"))
    assert job.get("ProcessType", "Standard") != "Background"


def test_ensure_group_and_user_uses_locked_password_not_argv_token(monkeypatch, tmp_path):
    cmds: list[list[str]] = []
    monkeypatch.setattr(su.os, "geteuid", lambda: 0)
    monkeypatch.setattr(su, "service_user_exists", lambda name=su.SERVICE_USERNAME: False)

    def fake_run(cmd: list[str], **_kw):
        cmds.append(list(cmd))
        return su.subprocess.CompletedProcess(cmd, returncode=1 if cmd[0] == "sysadminctl" else 0, stdout="", stderr="")

    monkeypatch.setattr(su, "_run", fake_run)
    monkeypatch.setattr(su.Path, "mkdir", lambda *a, **k: None)
    monkeypatch.setattr(su.pwd, "getpwnam", lambda _n: (_ for _ in ()).throw(KeyError("none")))
    su._ensure_group_and_user()

    assert not any("-passwd" in c for c in cmds)
    assert ["dscl", ".", "-create", f"/Users/{su.SERVICE_USERNAME}", "Password", "*"] in cmds


def test_acl_operator_tree_never_recurses_on_sanctum_or_secrets(monkeypatch, tmp_path):
    sanctum = tmp_path / ".sanctum"
    for d in (
        "bin",
        "state",
        "secrets",
        "credentials",
        "private-state",
        "certs/clients",
    ):
        (sanctum / d).mkdir(parents=True, exist_ok=True)
    (sanctum / "secrets" / "command-center-session.key").write_text("secret", encoding="utf-8")
    (sanctum / "secrets" / "ha-token").write_text("svc-tok", encoding="utf-8")
    (sanctum / "certs" / "ca.key").write_text("ca-key", encoding="utf-8")
    needed = {"ca.crt", "server.crt", "server.key", "client.crt", "client.key"}
    for name in needed:
        (sanctum / "certs" / name).write_text(name, encoding="utf-8")

    cmds: list[list[str]] = []
    monkeypatch.setattr(su, "_run", lambda cmd, **_kw: cmds.append(list(cmd)) or su.subprocess.CompletedProcess(cmd, 0, "", ""))
    su._acl_operator_tree(tmp_path)

    for c in cmds:
        if "-R" in c:
            target = c[-1]
            assert target != str(sanctum)
            assert "secrets" not in target
            assert "credentials" not in target
            assert "private-state" not in target
            assert "certs" not in target

    touched_files = [c[-1] for c in cmds]
    assert not any("command-center-session.key" in p for p in touched_files)
    assert not any("ca.key" in p for p in touched_files)
    assert any(p.endswith("ha-token") for p in touched_files)
    # The proxy of the new user could not read its own key.
    opened = [c[-1] for c in cmds if c[:2] == ["chmod", "0640"]]
    assert needed == {Path(p).name for p in opened if Path(p).parent.name == "certs"}


def test_h13_acl_operator_tree_keeps_state_and_endocrine_non_group_writable(
    monkeypatch, tmp_path
) -> None:
    sanctum = tmp_path / ".sanctum"
    (sanctum / "state" / "endocrine").mkdir(parents=True, exist_ok=True)
    (sanctum / "state" / "proxyd").mkdir(parents=True, exist_ok=True)
    (sanctum / "state" / "endocrine" / "panel.json").write_text("{}", encoding="utf-8")

    cmds: list[list[str]] = []
    monkeypatch.setattr(
        su,
        "_run",
        lambda cmd, **_kw: cmds.append(list(cmd)) or su.subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    su._acl_operator_tree(tmp_path)

    state_str = str(sanctum / "state")
    endocrine_str = str(sanctum / "state" / "endocrine")
    proxyd_state_str = str(sanctum / "state" / "proxyd")

    # Top-level ~/.sanctum/state gets non-recursive 0750 (never -R, never g+w / g+rwX)
    assert ["chmod", "0750", state_str] in cmds
    for c in cmds:
        if "-R" in c:
            assert c[-1] != state_str
            assert not c[-1].startswith(endocrine_str)
        if c[-1] == state_str and c[0] == "chmod":
            assert "w" not in c[1]
        assert endocrine_str not in c[-1]

    # Dedicated service subdir state/proxyd is still shared cleanly
    assert ["chmod", "-R", "g+rwX", proxyd_state_str] in cmds
