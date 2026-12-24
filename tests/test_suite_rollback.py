"""A new Rust suite that does not work on a Mac goes out again, and the old one comes back."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli import brain, upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import haus_cmd

if TYPE_CHECKING:
    from collections.abc import Callable

runner = CliRunner()
BANK = "refusal_dirs_38_v2.safetensors"


class Suite:
    """A Rust suite in the shape of a release. A ``broken`` one has programs that do not work."""

    def __init__(self, number: int, *extra: str, broken: str = "") -> None:
        self.tag = f"rust-v{number}.0.0"
        self.files = {
            name: f"{name} of {self.tag}{' BROKEN' if name == broken else ''}".encode()
            for name in ("sanctum-mlx", "proxyd", "castellan", BANK, *extra)
        }
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name, data in self.files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.archive = buffer.getvalue()
        self.sha256 = hashlib.sha256(self.archive).hexdigest()


class Mac:
    """A Mac with a suite, a model, launchd, and a feed that names the newest suite."""

    def __init__(self) -> None:
        self.root = Path.home() / ".sanctum"
        self.bin = self.root / "bin"
        self.model = Path.home() / "models" / "some-model"
        self.model.mkdir(parents=True)
        (self.model / "model.safetensors").touch()
        self.newest = Suite(1)
        self.downloads: list[str] = []
        self.running: dict[str, bytes] = {}
        self.stopped: tuple[str, ...] = ()
        self.brain_can_work = True

    def feed(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/latest.json":
            suite = self.newest
            url = f"https://hive.test/{suite.tag}.tar.gz"
            body = {"rust_tag": suite.tag, "rust_url": url, "rust_sha256": suite.sha256}
            return httpx.Response(200, json=body)
        self.downloads.append(request.url.path)
        return httpx.Response(200, content=self.newest.archive)

    def launchctl(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == ["launchctl", "kickstart", "-k"], argv
        program = dict(haus_cmd.CORE_LAUNCHAGENTS).get(argv[3].split("/")[-1])
        if program is None or program in self.stopped:
            return subprocess.CompletedProcess(argv, 113, "", "Could not find service")
        if (self.bin / program).is_file():
            self.running[program] = (self.bin / program).read_bytes()
        return subprocess.CompletedProcess(argv, 0, "", "")

    def works(self, program: str) -> bool:
        return b"BROKEN" not in self.running.get(program, b"BROKEN")

    def ask(self, **_kwargs: Any) -> brain.Answer:
        if self.brain_can_work and self.works("sanctum-mlx") and self.works("proxyd"):
            return brain.Answer(text="Ready.", seconds=1.5)
        raise brain.BrainError("HTTP 503: the model does not load")

    def install(self, suite: Suite) -> None:
        self.bin.mkdir(parents=True, exist_ok=True)
        for name, data in suite.files.items():
            (self.bin / name).write_bytes(data)
        haus_cmd.save_rust_state(
            {
                "release_tag": suite.tag,
                "tar_sha256": suite.sha256,
                "binaries": sorted(suite.files),
                "model_dir": str(self.model),
                "tier": "9b",
            }
        )
        for label, _ in haus_cmd.CORE_LAUNCHAGENTS:
            self.launchctl(["launchctl", "kickstart", "-k", f"gui/501/{label}"])

    def update(self, suite: Suite, *, force: bool = False) -> tuple[bool, str]:
        self.newest = suite
        return haus_cmd.update_rust_suite_if_needed(
            force=force, transport=httpx.MockTransport(self.feed)
        )

    def has(self, suite: Suite) -> bool:
        """The programs and the state are the ones of this suite, and no file of another is there."""
        state = haus_cmd.load_rust_state()
        there = {path.name: path.read_bytes() for path in self.bin.iterdir()}
        bank = (self.root / "ablation" / BANK).read_bytes()
        return (
            there == suite.files
            and bank == suite.files[BANK]
            and state["release_tag"] == suite.tag
            and state["tar_sha256"] == suite.sha256
            and state["binaries"] == sorted(suite.files)
            and state["tier"] == "9b"
        )

    def keeps(self, suite: Suite | None) -> bool:
        """``suite-before`` holds this suite, whole, and nothing else."""
        folder = self.root / "state" / "suite-before"
        if suite is None:
            return not folder.exists()
        there = {path.name: path.read_bytes() for path in folder.iterdir()}
        state = json.loads(there.pop("rust-suite.json"))
        return there == suite.files and state["release_tag"] == suite.tag


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> Mac:
    state = Mac()
    monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", "https://hive.test")
    monkeypatch.setattr(upkeep.subprocess, "run", state.launchctl)
    monkeypatch.setattr(brain, "wait_for_answer", state.ask)
    monkeypatch.setattr(haus_cmd, "proxyd_health", lambda **_: state.works("proxyd"))
    slept: list[float] = []
    real = time.monotonic
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(slept))
    return state


def stop_at(
    monkeypatch: pytest.MonkeyPatch, name: str, error: BaseException, work: Callable[[], object]
) -> None:
    """Do the work, and end it right before a file gets this name."""
    real = Path.replace

    def replace(self: Path, target: Path) -> Path:
        if Path(target).name == name and Path(target).parent.name == "bin":
            raise error
        return real(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        work()


# ── An update that does not work ─────────────────────────────────────


@pytest.mark.parametrize("broken", ["sanctum-mlx", "proxyd"])
def test_a_suite_that_does_not_work_goes_out_again(mac: Mac, broken: str) -> None:
    old, bad = Suite(1, "only-in-1"), Suite(2, "only-in-2", broken=broken)
    mac.install(old)
    ok, said = mac.update(bad)
    assert not ok
    assert "rust-v2.0.0 does not work on this Mac: the local brain does not answer" in said
    assert "the model does not load" in said
    assert "Sanctum put rust-v1.0.0 back, and the local brain answered in 1.5s" in said
    assert mac.has(old)
    assert mac.running["sanctum-mlx"] == old.files["sanctum-mlx"]
    assert mac.keeps(None)

    # The rule: the next update leaves it out, and says so.
    mac.downloads.clear()
    for _ in range(2):
        ok, said = mac.update(bad)
        assert ok
        assert said.startswith("still rust-v1.0.0. `sanctum update` leaves out rust-v2.0.0")
        assert "`sanctum haus update --force` installs rust-v2.0.0 anyway" in said
    assert mac.downloads == []
    assert mac.has(old)


def test_certificates_that_are_due_are_new_before_the_brain_starts(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the next heartbeat makes them, and restarts the brain while the update waits for it."""
    certs = mac.root / "certs"
    haus_cmd.mint_local_pki(certs, leaf_days=5, ca_days=300)
    restarted: dict[str, bool] = {}

    def launchctl(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        found = upkeep.check_certificates(certs)
        restarted[argv[3].split("/")[-1]] = found is not None and not found.due
        return mac.launchctl(argv, **options)

    mac.install(Suite(1))
    monkeypatch.setattr(upkeep.subprocess, "run", launchctl)
    assert mac.update(Suite(2))[0]
    assert set(restarted) == {*dict(haus_cmd.CORE_LAUNCHAGENTS), "haus.sanctum.yoda-signal"}
    assert all(restarted.values())


def test_the_next_newer_suite_is_installed_again(mac: Mac) -> None:
    mac.install(Suite(1))
    assert not mac.update(Suite(2, broken="proxyd"))[0]
    repaired = Suite(2)  # the same tag, and another archive
    assert mac.update(repaired)[0]
    assert mac.has(repaired)
    assert haus_cmd.refused_suite(haus_cmd.load_rust_state()) == {}


def test_force_installs_a_suite_that_was_left_out(mac: Mac) -> None:
    old, odd = Suite(1), Suite(2, broken="sanctum-mlx")
    mac.install(old)
    assert not mac.update(odd)[0]
    odd.files["sanctum-mlx"] = b"works after a repair of the Mac"
    mac.newest = odd
    mac.works = lambda _program: True  # type: ignore[method-assign]
    ok, said = mac.update(odd, force=True)
    assert ok, said
    assert haus_cmd.load_rust_state()["release_tag"] == odd.tag
    assert mac.keeps(old)


def test_when_the_old_suite_gives_no_answer_either_the_new_one_is_not_blamed(mac: Mac) -> None:
    old, new = Suite(1), Suite(2)
    mac.install(old)
    mac.brain_can_work = False  # the disk with the model is full, for example
    ok, said = mac.update(new)
    assert not ok
    assert "So rust-v2.0.0 is probably not the cause" in said
    assert "sanctum haus start" in said  # the next steps
    assert mac.has(old)
    mac.brain_can_work = True
    assert mac.update(new)[0]
    assert mac.has(new)


def test_without_a_model_the_proxy_decides(mac: Mac) -> None:
    old, bad = Suite(1), Suite(2, broken="proxyd")
    mac.install(old)
    (mac.model / "model.safetensors").unlink()
    mac.stopped = ("sanctum-mlx",)  # a brain without a model has nothing to do
    ok, said = mac.update(bad)
    assert not ok
    assert "the proxy on port 4040 does not answer" in said
    assert "Sanctum put rust-v1.0.0 back, and the proxy answers" in said
    assert mac.has(old)

    fine = Suite(3, broken="sanctum-mlx")  # nobody can ask a brain that is not there
    ok, said = mac.update(fine)
    assert ok, said
    assert "and the proxy answers" in said
    assert mac.has(fine)


def test_a_proxy_that_was_down_before_decides_nothing(mac: Mac) -> None:
    mac.install(Suite(1, broken="proxyd"))
    (mac.model / "model.safetensors").unlink()
    new = Suite(2, broken="proxyd")
    assert mac.update(new)[0]
    assert mac.has(new)


@pytest.mark.parametrize("program", ["proxyd", "sanctum-mlx"])
def test_a_stopped_service_is_not_asked(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    mac.install(Suite(1))
    mac.stopped = (program,)
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_k: pytest.fail("it asked"))
    new = Suite(2)
    ok, said = mac.update(new)
    assert ok
    assert "A service that must answer is stopped" in said and "`sanctum haus start`" in said
    assert mac.has(new)


# ── An update that nobody waited for ─────────────────────────────────


def close_the_terminal(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, work: Callable[[], object], *, after: int = 0
) -> None:
    """Do the work, and end it while it waits for an answer. ``after`` questions get theirs."""
    asked: list[float] = []

    def ask(*_args: Any, **_kwargs: Any) -> brain.Answer:
        asked.append(0)
        if len(asked) > after:
            raise KeyboardInterrupt
        return mac.ask()

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(brain, "wait_for_answer", ask)
        patch.setattr(time, "sleep", ask)  # the wait for the proxy
        work()


@pytest.mark.parametrize("model", [True, False])
def test_the_next_update_asks_the_suite_that_nobody_has_seen_work(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, model: bool
) -> None:
    old, bad = Suite(1), Suite(2, broken="proxyd")
    mac.install(old)
    if not model:
        (mac.model / "model.safetensors").unlink()
    close_the_terminal(mac, monkeypatch, lambda: mac.update(bad))
    assert mac.has(bad)
    ok, said = mac.update(bad)
    assert not ok
    assert "rust-v2.0.0 does not work on this Mac: the " in said
    assert "Sanctum put rust-v1.0.0 back, and the " in said
    assert mac.has(old)
    assert mac.update(bad)[1].startswith("still rust-v1.0.0")


def test_a_suite_that_answers_the_next_update_stays(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = Suite(1), Suite(2)
    mac.install(old)
    close_the_terminal(mac, monkeypatch, lambda: mac.update(new))
    assert mac.update(new) == (True, "already up-to-date (rust-v2.0.0)")
    assert mac.has(new)
    assert mac.keeps(old)
    monkeypatch.setattr(brain, "wait_for_answer", lambda **_k: pytest.fail("it asked again"))
    assert mac.update(new)[0]


def test_the_next_update_asks_a_suite_that_came_back_too(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = Suite(1), Suite(2)
    mac.install(old)
    assert mac.update(new)[0]
    close_the_terminal(mac, monkeypatch, haus_cmd.haus_rollback)
    assert mac.has(old)
    mac.running = dict(new.files)  # as if it closed before the services started again
    mac.brain_can_work = False
    ok, said = mac.update(new)
    assert not ok
    assert said.startswith("still rust-v1.0.0")
    assert "But the local brain does not answer" in said
    mac.brain_can_work = True
    ok, said = mac.update(new)
    assert ok
    assert said.endswith("The local brain answered in 1.5s")
    assert mac.running["sanctum-mlx"] == old.files["sanctum-mlx"]


def test_an_old_suite_without_an_answer_does_not_hold_up_a_newer_one(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac.install(Suite(1, broken="sanctum-mlx"))
    bad, newer = Suite(2, broken="sanctum-mlx"), Suite(3)
    close_the_terminal(mac, monkeypatch, lambda: mac.update(bad), after=1)
    assert mac.update(newer)[0]
    assert mac.has(newer)


def test_the_suite_that_worked_is_kept_until_a_newer_one_has_worked(mac: Mac) -> None:
    good, bad = Suite(1), Suite(3, broken="sanctum-mlx")
    mac.install(good)
    mac.stopped = ("sanctum-mlx",)  # so nobody sees the next 2 suites work
    assert mac.update(Suite(2))[0]
    assert "`sanctum haus rollback` puts rust-v1.0.0 back" in mac.update(bad)[1]
    assert mac.keeps(good)
    ok, said = mac.update(bad)
    nobody = haus_cmd.nobody_to_ask([])
    assert "`sanctum haus start` starts it" in nobody
    assert (ok, said) == (True, f"already up-to-date (rust-v3.0.0). {nobody}")
    mac.stopped = ()
    assert "Sanctum put rust-v1.0.0 back" in mac.update(bad)[1]
    assert mac.has(good)


@pytest.mark.parametrize("has_brain", [True, False])
def test_another_service_that_is_away_is_named(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, has_brain: bool
) -> None:
    """The brain answers, or nobody can. Then the update and the way back said that all is well."""
    problem = "macOS did not start haus.sanctum.memory-vault. Run `sanctum haus start`."
    old, new = Suite(1), Suite(2)
    mac.install(old)
    if not has_brain:
        mac.stopped = ("sanctum-mlx",)
    monkeypatch.setattr(haus_cmd, "lost_services", lambda: ["haus.sanctum.memory-vault"])
    monkeypatch.setattr(haus_cmd, "load_job", lambda *_a: False)  # macOS refuses it
    ok, said = mac.update(new)
    assert not ok
    assert said.startswith("upgraded rust-v1.0.0 -> rust-v2.0.0")
    assert said.endswith(problem)
    assert ("The local brain answered" in said or "the local brain answered" in said) is has_brain
    assert mac.has(new)  # it is no fault of the suite

    res = runner.invoke(app, ["haus", "rollback"])
    output = " ".join(res.output.split())
    assert res.exit_code == 1, output
    assert problem in output
    assert ("The local brain answered" in output) is has_brain
    assert "nobody to ask" not in said + output
    assert mac.has(old)


# ── What is kept ─────────────────────────────────────────────────────


def test_an_update_keeps_1_older_suite_without_more_space(mac: Mac) -> None:
    first, second, third = Suite(1, "only-in-1"), Suite(2), Suite(3)
    mac.install(first)
    old_file = (mac.bin / "proxyd").stat().st_ino
    ok, said = mac.update(second)
    assert ok
    assert "`sanctum haus rollback` puts rust-v1.0.0 back" in said
    assert (mac.bin / "proxyd").read_bytes() == second.files["proxyd"]
    assert mac.keeps(first)
    kept = mac.root / "state" / "suite-before" / "proxyd"
    assert kept.stat().st_ino == old_file  # a second name, not a copy

    assert mac.update(third)[0]
    assert mac.keeps(second)
    assert [path.name for path in kept.parent.parent.glob("suite-*")] == ["suite-before"]


def test_a_disk_without_hard_links_gets_copies(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(haus_cmd.os, "link", refuse)
    old = Suite(1)
    mac.install(old)
    assert mac.update(Suite(2))[0]
    assert mac.keeps(old)
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert mac.has(old)


def test_an_error_in_the_middle_puts_the_old_programs_back(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = Suite(1)
    mac.install(old)
    results: list[tuple[bool, str]] = []
    full = OSError(28, "No space left on device")
    stop_at(monkeypatch, "castellan", full, lambda: results.append(mac.update(Suite(2))))
    ((ok, said),) = results
    assert not ok
    assert "No space left on device" in said
    assert "You still have rust-v1.0.0" in said
    assert {p.name: p.read_bytes() for p in mac.bin.glob("[a-z]*")} == old.files
    assert haus_cmd.load_rust_state()["release_tag"] == old.tag


@pytest.mark.parametrize("sha256", ["known", "unknown"])
def test_an_update_that_was_cut_off_does_not_spoil_the_older_suite(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, sha256: str
) -> None:
    """The power goes off after half of the files. The second try must not keep a mix of both."""
    old, new = Suite(1), Suite(2)
    if sha256 == "unknown":
        old.sha256 = ""
    mac.install(old)
    with pytest.raises(KeyboardInterrupt):
        stop_at(monkeypatch, "castellan", KeyboardInterrupt(), lambda: mac.update(new))
    assert (mac.bin / "proxyd").read_bytes() == new.files["proxyd"]
    assert mac.update(new)[0]
    assert mac.has(new)
    assert mac.keeps(old)


def test_when_the_old_programs_cannot_come_back_the_next_step_is_named(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = Suite(1)
    mac.install(old)
    real = haus_cmd._put_suite_back

    def fail() -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(haus_cmd, "_put_suite_back", fail)
    ok, said = mac.update(Suite(2, broken="proxyd"))
    assert not ok
    assert "could not put rust-v1.0.0 back: [Errno 5] Input/output error" in said
    assert "`sanctum haus rollback` tries it again" in said
    monkeypatch.setattr(haus_cmd, "_put_suite_back", real)
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert mac.has(old)


def test_a_program_that_left_the_suite_goes_away_and_the_way_back_brings_it(mac: Mac) -> None:
    old, new = Suite(1, "only-in-1", "a-link"), Suite(2)
    mac.install(old)
    (mac.bin / "mine").write_text("a program of the user")
    (mac.bin / "a-link").unlink()
    (mac.bin / "a-link").symlink_to(mac.bin / "mine")
    assert mac.update(new)[0]
    assert sorted(path.name for path in mac.bin.iterdir()) == sorted([*new.files, "a-link", "mine"])
    kept = mac.root / "state" / "suite-before" / "only-in-1"
    assert kept.read_bytes() == old.files["only-in-1"]
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert (mac.bin / "only-in-1").read_bytes() == old.files["only-in-1"]


def test_a_program_that_only_got_other_capitals_stays(mac: Mac) -> None:
    """For the disk of a Mac it is the same file, so the update removed the new program."""
    old, new = Suite(1, "Sanctum-Extra"), Suite(2, "sanctum-extra")
    mac.install(old)
    assert mac.update(new)[0]
    assert (mac.bin / "sanctum-extra").read_bytes() == new.files["sanctum-extra"]
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert (mac.bin / "Sanctum-Extra").read_bytes() == old.files["Sanctum-Extra"]


@pytest.mark.parametrize("other", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_on_a_mac_that_others_look_after_no_program_goes_away(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    mac.install(Suite(1, "only-in-1"))
    monkeypatch.setattr(haus_cmd, other, lambda: True)
    assert mac.update(Suite(2), force=True)[0]
    assert (mac.bin / "only-in-1").is_file()


def test_a_program_that_cannot_go_away_does_not_stop_the_update(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac.install(Suite(1, "only-in-1"))
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == mac.bin / "only-in-1":
            raise PermissionError(1, "Operation not permitted")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert mac.update(Suite(2))[0]
    assert haus_cmd.load_rust_state()["release_tag"] == "rust-v2.0.0"


def test_only_plain_names_from_the_state_are_touched(mac: Mac) -> None:
    mac.install(Suite(1))
    mine = mac.root / "secrets" / "mine"
    mine.parent.mkdir()
    mine.write_text("a secret")
    state = haus_cmd.load_rust_state()
    odd = ["../secrets/mine", "", ".", "..", str(mine), 7, None]
    haus_cmd.save_rust_state({**state, "binaries": [*state["binaries"], *odd]})
    assert mac.update(Suite(2))[0]
    haus_cmd.save_rust_state({**haus_cmd.load_rust_state(), "binaries": odd})
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert mine.read_text() == "a secret"
    assert haus_cmd.suite_files({"binaries": "sanctum-mlx"}) == []


# ── sanctum haus rollback ────────────────────────────────────────────


def test_rollback_goes_back_and_says_the_rule(mac: Mac) -> None:
    old, new = Suite(1, "only-in-1"), Suite(2, "only-in-2")
    mac.install(old)
    assert mac.update(new)[0]
    with (mac.bin / "proxyd").open("rb") as in_use:  # the running program keeps its own file
        res = runner.invoke(app, ["haus", "rollback"])
        assert in_use.read() == new.files["proxyd"]
    assert res.exit_code == 0, res.output
    text = " ".join(res.output.split())
    assert "The programs of rust-v1.0.0 are back" in text
    assert "The local brain answered in 1.5s" in text
    assert "`sanctum update` leaves out rust-v2.0.0" in text
    assert mac.has(old)
    assert mac.running["proxyd"] == old.files["proxyd"]
    assert mac.keeps(None)
    assert mac.update(new)[1].startswith("still rust-v1.0.0")

    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 1
    assert "no older Rust suite" in res.output
    assert mac.has(old)


def test_a_rollback_without_an_answer_ends_with_an_error(mac: Mac) -> None:
    mac.install(Suite(1))
    assert mac.update(Suite(2))[0]
    mac.brain_can_work = False
    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 1
    assert "The local brain does not answer" in " ".join(res.output.split())
    assert "sanctum haus start" in res.output


def test_a_rollback_while_the_services_are_stopped(mac: Mac) -> None:
    old = Suite(1)
    mac.install(old)
    assert mac.update(Suite(2))[0]
    mac.stopped = ("proxyd", "sanctum-mlx")
    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 0, res.output
    assert "A service that must answer is stopped" in " ".join(res.output.split())
    assert mac.has(old)


@pytest.fixture
def cut_off(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> tuple[Suite, Suite]:
    """The power went off after half of a rollback. Some programs are old, and some are new."""
    old, new = Suite(1), Suite(2, "only-in-2")
    mac.install(old)
    assert mac.update(new)[0]
    rollback = haus_cmd._put_suite_back
    with pytest.raises(KeyboardInterrupt):
        stop_at(monkeypatch, "proxyd", KeyboardInterrupt(), rollback)
    assert (mac.bin / "castellan").read_bytes() == old.files["castellan"]
    assert (mac.bin / "proxyd").read_bytes() == new.files["proxyd"]
    return old, new


def test_a_rollback_that_was_cut_off_can_be_finished(
    mac: Mac, cut_off: tuple[Suite, Suite]
) -> None:
    old, new = cut_off
    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 0, res.output
    assert "leaves out rust-v2.0.0" in " ".join(res.output.split())
    assert mac.has(old)
    assert mac.update(new)[1].startswith("still rust-v1.0.0")


def test_a_rollback_that_was_cut_off_does_not_spoil_the_older_suite(
    mac: Mac, cut_off: tuple[Suite, Suite]
) -> None:
    """The next update must keep the whole old suite, and not the mix that is there now."""
    old, _ = cut_off
    third = Suite(3)
    assert mac.update(third)[0]
    assert mac.keeps(old)
    assert (mac.bin / "proxyd").read_bytes() == third.files["proxyd"]
    assert runner.invoke(app, ["haus", "rollback"]).exit_code == 0
    assert {name: (mac.bin / name).read_bytes() for name in old.files} == old.files


def test_an_update_finishes_a_rollback_that_was_cut_off(
    mac: Mac, cut_off: tuple[Suite, Suite], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = cut_off
    feed = httpx.MockTransport(mac.feed)
    assert haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=feed)[0]
    assert mac.keeps(old)  # a dry run moves nothing

    def fail() -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(haus_cmd, "_put_suite_back", fail)
        ok, said = mac.update(new)
    assert not ok
    assert "not updated. Sanctum could not put rust-v1.0.0 back: [Errno 28] No space" in said

    ok, said = mac.update(new)
    assert ok, said
    assert said.startswith("still rust-v1.0.0. `sanctum update` leaves out rust-v2.0.0")
    assert said.endswith("The local brain answered in 1.5s")
    assert mac.has(old)
    assert mac.running["proxyd"] == old.files["proxyd"]


def test_a_rollback_that_nobody_can_finish_does_not_hold_up_a_newer_suite(
    mac: Mac, cut_off: tuple[Suite, Suite]
) -> None:
    (mac.root / "state" / "suite-before" / "castellan").unlink()
    newer = Suite(3)
    assert mac.update(newer)[0]
    assert {name: (mac.bin / name).read_bytes() for name in newer.files} == newer.files


def test_a_rollback_without_a_state_file_names_no_suite_that_it_does_not_know(mac: Mac) -> None:
    old = Suite(1)
    mac.install(old)
    assert mac.update(Suite(2))[0]
    haus_cmd.rust_state_path().write_text("not json")
    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 0, res.output
    assert "None" not in res.output
    assert haus_cmd.load_rust_state()["release_tag"] == old.tag
    assert (mac.bin / "proxyd").read_bytes() == old.files["proxyd"]


def test_an_older_suite_with_a_missing_file_is_not_put_back(mac: Mac) -> None:
    mac.install(Suite(1))
    new = Suite(2)
    assert mac.update(new)[0]
    (mac.root / "state" / "suite-before" / "proxyd").unlink()
    res = runner.invoke(app, ["haus", "rollback"])
    assert res.exit_code == 1
    assert "not complete: proxyd" in " ".join(res.output.split())
    assert mac.has(new)


def test_the_status_names_the_older_suite_and_the_one_that_was_left(mac: Mac) -> None:
    mac.install(Suite(1))
    assert "rollback" not in runner.invoke(app, ["haus", "status"]).output
    assert mac.update(Suite(2))[0]
    text = " ".join(runner.invoke(app, ["haus", "status"]).output.split())
    assert "Before: rust-v1.0.0. `sanctum haus rollback` puts it back." in text
    runner.invoke(app, ["haus", "rollback"])
    text = " ".join(runner.invoke(app, ["haus", "status"]).output.split())
    assert "`sanctum update` leaves out rust-v2.0.0" in text
    info = json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert (info["suite_before"], info["suite_left_out"]) == (None, "rust-v2.0.0")


# ── sanctum haus install ─────────────────────────────────────────────


@pytest.fixture
def install(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """``sanctum haus install`` for a Mac with an older install. Only the programs are real."""
    real = haus_cmd.download_and_install_rust_suite
    feed = {"transport": httpx.MockTransport(mac.feed)}
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 16)
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *a, **k: real(*a, **{**feed, **k})
    )

    def run(suite: Suite, exit_code: int = 0) -> str:
        mac.newest = suite
        release = {
            "rust_tag": suite.tag,
            "rust_url": f"https://hive.test/{suite.tag}.tar.gz",
            "rust_sha256": suite.sha256,
            "min_macos": "26.0",
        }
        with monkeypatch.context() as patch:
            patch.setattr(haus_cmd, "rust_release_to_install", lambda: (release, None))
            res = runner.invoke(app, ["haus", "install", "--skip-model", "--skip-boot"])
        assert res.exit_code == exit_code, res.output
        return " ".join(res.output.split())

    return run


def test_an_install_that_stops_in_the_middle_puts_the_old_programs_back(
    mac: Mac, install: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    old = Suite(1)
    mac.install(old)
    said: list[str] = []
    full = OSError(28, "No space left on device")
    stop_at(monkeypatch, "castellan", full, lambda: said.append(install(Suite(2), exit_code=1)))
    assert "No space left on device. You still have rust-v1.0.0" in said[0]
    assert (mac.bin / "proxyd").read_bytes() == old.files["proxyd"]


def test_an_install_finishes_a_rollback_that_was_cut_off(
    mac: Mac,
    cut_off: tuple[Suite, Suite],
    install: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = cut_off

    def fail() -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(haus_cmd, "_put_suite_back", fail)
        text = install(new, exit_code=1)
    assert "The install stopped. Sanctum could not put rust-v1.0.0 back: [Errno 28] No " in text
    assert "`sanctum haus rollback` tries it again" in text

    assert "Keeping the installed Rust suite rust-v1.0.0" in install(new)
    assert mac.has(old)
    assert mac.keeps(None)


def test_an_install_keeps_the_suite_from_before_and_a_repeated_one_does_not_push_it_out(
    mac: Mac, install: Callable[..., str]
) -> None:
    old, new = Suite(1), Suite(2)
    mac.install(old)
    for _ in range(2):
        install(new)
        assert haus_cmd.load_rust_state()["release_tag"] == new.tag
        assert mac.keeps(old)


def test_an_install_removes_the_programs_that_left_the_suite(
    mac: Mac, install: Callable[..., str]
) -> None:
    old, new = Suite(1, "only-in-1"), Suite(2)
    mac.install(old)
    install(new)
    assert sorted(path.name for path in mac.bin.iterdir()) == sorted(new.files)
    assert mac.keeps(old)


def test_an_install_does_not_bring_back_the_suite_that_was_left(
    mac: Mac, install: Callable[..., str]
) -> None:
    old, bad = Suite(1), Suite(2, broken="proxyd")
    mac.install(old)
    assert "does not work on this Mac" in mac.update(bad)[1]
    mac.downloads.clear()
    for _ in range(2):  # the second run reads the state that the first one wrote
        text = install(bad)
        assert "Keeping the installed Rust suite rust-v1.0.0" in text
        assert "this Mac went back to it from rust-v2.0.0" in text
    assert mac.downloads == []
    assert (mac.bin / "proxyd").read_bytes() == old.files["proxyd"]
    install(Suite(3))
    assert haus_cmd.load_rust_state()["release_tag"] == "rust-v3.0.0"
    assert haus_cmd.refused_suite(haus_cmd.load_rust_state()) == {}
