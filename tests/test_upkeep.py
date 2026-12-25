"""A Mac that nobody looks after: its certificates do not end, and its logs stay small."""

from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from cryptography import x509
from typer.testing import CliRunner

from sanctum_cli import upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import haus_cmd

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()
DAY = dt.timedelta(days=1)
NOW = dt.datetime.now().astimezone()
NIGHT = (NOW + DAY).replace(hour=3, minute=0)  # tomorrow: today, the certificates may be younger
NOON = (NOW + DAY).replace(hour=12, minute=0)
WORDS = {"choices": [{"message": {"content": "Ready."}}], "usage": {"completion_tokens": 2}}
CODER = "haus.sanctum.mlx-coder"


@pytest.fixture
def certs() -> Path:
    return Path.home() / ".sanctum" / "certs"


@pytest.fixture(autouse=True)
def _waiting_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock that a sleep moves, so that 5 minutes of waiting take no time."""
    slept: list[float] = []
    real = time.monotonic
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(slept))


def content(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def end_of(path: Path) -> dt.datetime:
    return x509.load_pem_x509_certificate(path.read_bytes()).not_valid_after_utc


def is_whole(certs: Path) -> bool:
    """Every certificate fits its key, and the CA on the disk signed both."""
    ca = x509.load_pem_x509_certificate((certs / "ca.crt").read_bytes())
    for side in ("client", "server"):
        cert = x509.load_pem_x509_certificate((certs / f"{side}.crt").read_bytes())
        try:
            cert.verify_directly_issued_by(ca)
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(
                certs / f"{side}.crt", certs / f"{side}.key"
            )
        except Exception:
            return False
    return True


# ── The services of a Mac, and launchctl ─────────────────────────────


class Service:
    """A stand-in for a Rust service. It reads its certificate only when it starts."""

    def __init__(self, certs: Path, *, asks_for_a_certificate: bool = False) -> None:
        self.certs = certs
        self.asks = asks_for_a_certificate
        self.reply: tuple[int, Any] = (200, WORDS)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        service = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                status, body = service.reply
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.start()
        self.server.socket = self.context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def port(self) -> int:
        return self.server.server_port

    def start(self) -> None:
        self.context.load_cert_chain(self.certs / "server.crt", self.certs / "server.key")
        if self.asks:
            self.context.load_verify_locations(self.certs / "ca.crt")
            self.context.verify_mode = ssl.CERT_REQUIRED

    def shows(self) -> dt.datetime:
        pem = ssl.get_server_certificate(("127.0.0.1", self.port))
        return x509.load_pem_x509_certificate(pem.encode()).not_valid_after_utc

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Mac:
    """The services that launchd knows, and what the tool asked of macOS."""

    def __init__(self, certs: Path) -> None:
        self.proxy = Service(certs)
        self.brain = Service(certs, asks_for_a_certificate=True)
        self.loaded: dict[str, Service | None] = {
            upkeep.PROXY: self.proxy,
            upkeep.BRAIN: self.brain,
            "haus.sanctum.triage": None,
            "haus.sanctum.watchdog": None,
        }
        self.system: set[str] = set()  # what `sanctum service-user install` gave to the system
        self.refuses: set[str] = set()
        self.restarted: list[str] = []
        self.messages: list[str] = []

    def run(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "/usr/bin/osascript":
            self.messages.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["launchctl", "print"]:  # does launchd have this service?
            domain, *_, label = argv[2].split("/")
            known = label in (self.system if domain == "system" else self.loaded)
            return subprocess.CompletedProcess(argv, 0 if known else 113, "", "")
        assert argv[:3] == ["launchctl", "kickstart", "-k"], argv
        label = argv[3].split("/")[-1]
        if label in self.refuses:
            return subprocess.CompletedProcess(argv, 5, "", "Input/output error")
        if label not in self.loaded:
            said = f'Could not find service "{label}" in domain for user gui: 501'
            return subprocess.CompletedProcess(argv, 113, "", said)
        self.restarted.append(label)
        service = self.loaded[label]
        if service is not None:
            service.start()
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def mac(certs: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mac]:
    """A normal install whose certificates end in 20 days."""
    haus_cmd.mint_local_pki(certs, leaf_days=20)
    model = Path.home() / "models" / "mlx" / "some-model"
    model.mkdir(parents=True)
    (model / "model.safetensors").touch()
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0", "model_dir": str(model)})
    state = Mac(certs)
    monkeypatch.setattr(upkeep.subprocess, "run", state.run)
    monkeypatch.setattr(
        upkeep, "PORTS", {upkeep.PROXY: state.proxy.port, upkeep.BRAIN: state.brain.port, CODER: 1}
    )
    monkeypatch.setenv("SANCTUM_PROXYD_URL", f"https://127.0.0.1:{state.proxy.port}")
    monkeypatch.setenv("SANCTUM_PROXYD_CA", str(certs / "ca.crt"))
    monkeypatch.setattr(haus_cmd, "post_r2d2_heartbeat", lambda: True)
    yield state
    state.proxy.close()
    state.brain.close()


def heartbeat(monkeypatch: pytest.MonkeyPatch, now: dt.datetime) -> Any:
    """``sanctum haus heartbeat``, as the background job starts it at this hour."""
    real = upkeep.run
    with monkeypatch.context() as patch:
        patch.setattr(upkeep, "run", lambda root, **options: real(root, **options, now=now))
        return runner.invoke(app, ["haus", "heartbeat"])


# ── New certificates ─────────────────────────────────────────────────


def test_new_leaves_come_from_the_ca_that_is_there(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=29)
    before = content(certs)
    found = upkeep.check_certificates(certs)
    assert found is not None and found.due and not found.urgent
    upkeep.renew_certificates(certs, found)
    after = content(certs)
    assert after.keys() == before.keys()  # no temporary file stays
    assert {name for name in after if after[name] == before[name]} == {"ca.crt", "ca.key"}
    assert is_whole(certs)
    for side in ("client", "server"):
        assert end_of(certs / f"{side}.crt") > dt.datetime.now(dt.UTC) + 364 * DAY
        assert (certs / f"{side}.key").stat().st_mode & 0o777 == 0o600
    found = upkeep.check_certificates(certs)
    assert found is not None and not found.due


@pytest.mark.parametrize("days", [31, 365])
def test_young_certificates_stay(certs: Path, days: int) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=days)
    before = content(certs)
    assert upkeep.renew_at_install(certs) == (True, "")
    assert content(certs) == before


def test_a_ca_that_ends_before_the_new_leaves_is_new_too(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=20, ca_days=300)
    before = content(certs)
    assert upkeep.renew_at_install(certs)[0]
    after = content(certs)
    assert not any(after[name] == before[name] for name in before)
    assert is_whole(certs)
    assert end_of(certs / "ca.crt") > dt.datetime.now(dt.UTC) + 1800 * DAY


def test_a_ca_of_somebody_else_stays(certs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(upkeep, "CA_NAME", "The CA of my company")
        haus_cmd.mint_local_pki(certs, leaf_days=200)
        far = content(certs)
        haus_cmd.mint_local_pki(certs, leaf_days=5, force=True)
        near = content(certs)
    assert upkeep.run(certs.parent, has_brain=False, now=NIGHT) != []
    assert content(certs) == near
    fine, said = upkeep.renew_at_install(certs)
    assert not fine
    assert "Sanctum did not make them" in said

    for name, data in far.items():  # there is still time: nothing to say
        (certs / name).write_bytes(data)
    assert upkeep.renew_at_install(certs) == (True, "")
    assert content(certs) == far


def test_without_the_key_of_the_ca_the_user_reads_what_to_do(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=200)
    (certs / "ca.key").unlink()
    assert upkeep.renew_at_install(certs) == (True, "")

    haus_cmd.mint_local_pki(certs, leaf_days=5, force=True)
    (certs / "ca.key").unlink()
    before = content(certs)
    fine, said = upkeep.renew_at_install(certs)
    assert not fine
    assert "ca.key is not there" in said and "sanctum haus install" in said
    assert content(certs) == before


@pytest.mark.parametrize(("ca_days", "files"), [(1825, 4), (300, 6)])
def test_a_stop_in_the_middle_is_repaired_by_the_next_run(
    certs: Path, monkeypatch: pytest.MonkeyPatch, ca_days: int, files: int
) -> None:
    """The power goes off after some of the files. The next run sees each such state."""
    real = Path.replace
    for stop in range(files):
        haus_cmd.mint_local_pki(certs, leaf_days=20, ca_days=ca_days, force=True)
        found = upkeep.check_certificates(certs)
        assert found is not None
        renamed: list[Path] = []

        def replace(
            self: Path, target: Path, renamed: list[Path] = renamed, stop: int = stop
        ) -> Path:
            if len(renamed) == stop:
                raise KeyboardInterrupt
            renamed.append(target)
            return real(self, target)

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(Path, "replace", replace)
            upkeep.renew_certificates(certs, found)
        (certs / "server.key.new").write_bytes(b"half a file")

        found = upkeep.check_certificates(certs)
        assert found is not None and found.due, f"after {stop} files"
        upkeep.renew_certificates(certs, found)
        found = upkeep.check_certificates(certs)
        assert found is not None and not found.due
        assert is_whole(certs), f"after {stop} files"


@pytest.mark.parametrize("name", ["client.crt", "client.key", "server.crt", "server.key", "ca.key"])
def test_a_file_that_does_not_fit_the_others_is_repaired(
    certs: Path, tmp_path: Path, name: str
) -> None:
    """For example after somebody copied half of the folder of another Mac."""
    ca = haus_cmd.mint_local_pki(certs)["ca_cert"].read_bytes()
    haus_cmd.mint_local_pki(tmp_path / "other")
    (certs / name).write_bytes((tmp_path / "other" / name).read_bytes())
    found = upkeep.check_certificates(certs)
    assert found is not None and found.urgent
    assert upkeep.renew_at_install(certs)[0]
    assert is_whole(certs)
    # Only a CA whose key is gone is replaced.
    assert ((certs / "ca.crt").read_bytes() == ca) == (name != "ca.key")


def test_a_full_disk_changes_nothing(certs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=20)
    before = content(certs)

    def full(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(upkeep.os, "fsync", full)
    fine, said = upkeep.renew_at_install(certs)
    assert not fine
    assert "No space left on device" in said
    assert content(certs) == before


def test_a_certificate_from_a_wrong_clock_is_replaced(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs)
    assert not upkeep.check_certificates(certs).due  # type: ignore[union-attr]
    before = dt.datetime.now(dt.UTC) - 2 * DAY
    found = upkeep.check_certificates(certs, before)  # then they begin in 2 days
    assert found is not None and found.urgent and found.signer is None


def connect_like_a_newer_python(mac: Mac, certs: Path) -> None:
    """From Python 3.13 on, every TLS client checks like this."""
    context = ssl.create_default_context(cafile=str(certs / "ca.crt"))
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    with (
        socket.create_connection(("127.0.0.1", mac.proxy.port), timeout=5) as raw,
        context.wrap_socket(raw, server_hostname="localhost") as tls,
    ):
        assert tls.version() == "TLSv1.3"


def test_newer_versions_of_python_accept_the_certificates(mac: Mac, certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, force=True)
    mac.proxy.start()
    connect_like_a_newer_python(mac, certs)


@pytest.mark.parametrize("missing", [x509.SubjectKeyIdentifier, x509.AuthorityKeyIdentifier])
def test_a_ca_that_newer_versions_of_python_refuse_is_replaced(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch, missing: type
) -> None:
    real = x509.CertificateBuilder.add_extension

    def add(self: Any, extension: Any, critical: bool) -> Any:
        return self if isinstance(extension, missing) else real(self, extension, critical)

    with monkeypatch.context() as patch:
        patch.setattr(x509.CertificateBuilder, "add_extension", add)
        haus_cmd.mint_local_pki(certs, force=True)
    mac.proxy.start()
    mac.brain.start()
    mac.loaded["haus.sanctum.yoda-signal"] = None
    with pytest.raises(ssl.SSLCertVerificationError):
        connect_like_a_newer_python(mac, certs)

    res = heartbeat(monkeypatch, NOON)
    assert res.exit_code == 0, res.output
    connect_like_a_newer_python(mac, certs)
    assert mac.restarted == [*mac.loaded]  # also the ones that only read the CA
    assert is_whole(certs)
    found = upkeep.check_certificates(certs)
    assert found is not None and not found.due


# ── The heartbeat renews them ────────────────────────────────────────


def test_the_heartbeat_renews_at_night_and_the_services_show_it(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = content(certs)
    res = heartbeat(monkeypatch, NOON)
    assert res.exit_code == 0, res.output
    assert content(certs) == before
    assert mac.restarted == []

    res = heartbeat(monkeypatch, NIGHT)
    assert res.exit_code == 0, res.output
    assert content(certs) != before
    # The coder is not loaded on this Mac, and the CA is the old one.
    assert mac.restarted == [upkeep.PROXY, upkeep.BRAIN]
    for service in (mac.proxy, mac.brain):
        assert service.shows() == end_of(certs / "server.crt") > NOW + 300 * DAY
    assert mac.messages == []

    done = content(certs)
    for when in (NIGHT, NOON, NIGHT + DAY):
        assert heartbeat(monkeypatch, when).exit_code == 0
    assert content(certs) == done
    assert len(mac.restarted) == 2


def test_in_the_last_14_days_it_does_not_wait_for_the_night(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=13, force=True)
    res = heartbeat(monkeypatch, NOON)
    assert res.exit_code == 0, res.output
    assert end_of(certs / "server.crt") > NOW + 300 * DAY
    assert upkeep.PROXY in mac.restarted


def test_a_new_ca_also_restarts_the_services_that_only_read_it(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=13, ca_days=300, force=True)
    assert heartbeat(monkeypatch, NOON).exit_code == 0
    assert mac.restarted == [*mac.loaded]


def test_a_service_that_still_holds_the_old_certificate_is_restarted(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run of yesterday made the files, and then the Mac lost its power or launchctl failed."""
    found = upkeep.check_certificates(certs)
    assert found is not None
    upkeep.renew_certificates(certs, found)
    mac.brain.start()
    assert heartbeat(monkeypatch, NOON).exit_code == 0
    assert mac.restarted == []
    assert heartbeat(monkeypatch, NIGHT).exit_code == 0
    assert mac.restarted == [upkeep.PROXY]
    assert mac.proxy.shows() == end_of(certs / "server.crt")


def test_a_failure_is_visible_until_it_is_repaired(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac.proxy.reply = (503, {"error": "the model does not load"})
    for now in (NIGHT, NIGHT, NOON):
        res = heartbeat(monkeypatch, now)
        assert res.exit_code == 1
        assert "The certificates are new, but the local brain does not answer" in res.output
    assert len(mac.messages) == 1  # 1 message on the screen in a day
    assert "the model does not load" in mac.messages[0]
    assert "the local brain does not answer" in runner.invoke(app, ["haus", "status"]).output
    info = json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert len(info["upkeep_problems"]) == 1

    res = heartbeat(monkeypatch, NIGHT + DAY)  # still no answer
    assert res.exit_code == 1
    assert len(mac.messages) == 2

    # The user repairs it and starts the services. He does not wait for the next day.
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{upkeep.PROXY}.plist").touch()
    mac.proxy.reply = (200, WORDS)
    assert runner.invoke(app, ["haus", "start"]).exit_code == 0
    assert heartbeat(monkeypatch, NOON + DAY).exit_code == 0
    assert "does not answer" not in runner.invoke(app, ["haus", "status"]).output


def test_on_a_full_disk_a_problem_is_shown_6_times_a_day(
    certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There the state cannot be written, and the heartbeat runs 288 times a day."""
    haus_cmd.mint_local_pki(certs, leaf_days=5)
    (certs / "ca.key").unlink()
    shown: list[str] = []
    monkeypatch.setattr(upkeep, "show_on_screen", shown.append)

    def a_day() -> None:
        shown.clear()
        for minutes in range(1, 24 * 60, 5):
            now = NIGHT.replace(hour=0) + dt.timedelta(minutes=minutes)
            (problem,) = care(now)
            assert "ca.key is not there" in problem

    def full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(upkeep, "_write_state", full)
        a_day()
    assert len(shown) == 6
    a_day()
    assert len(shown) == 1

    monkeypatch.setattr(upkeep, "_write_state", full)
    upkeep.check_again(certs.parent)  # so `sanctum haus start` starts the services there too


def test_the_words_on_the_screen_are_arguments_of_the_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(upkeep.subprocess, "run", lambda args, **_: seen.append(args))
    text = '" & (do shell script "id") & "'
    upkeep.show_on_screen(text)
    upkeep.show_on_screen(text, "Sanctum backup")
    assert [args[-2:] for args in seen] == [["Sanctum", text], ["Sanctum backup", text]]
    assert seen[0][:-2] == seen[1][:-2]
    assert "notification (item 2 of argv) with title (item 1 of argv)" in seen[0][4]
    assert "do shell script" not in "".join(seen[0][:-2])


def test_a_service_that_macos_does_not_restart_is_named(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac.refuses.add(upkeep.PROXY)
    res = heartbeat(monkeypatch, NIGHT)
    assert res.exit_code == 1
    text = " ".join(res.output.split())
    assert f"macOS did not restart {upkeep.PROXY} (Input/output error)" in text
    mac.refuses.clear()
    assert heartbeat(monkeypatch, NIGHT + DAY).exit_code == 0
    assert mac.proxy.shows() > NOW + 300 * DAY


@pytest.mark.parametrize("ca_days", [1825, 300], ids=["old CA", "new CA"])
@pytest.mark.parametrize("twice", [False, True], ids=["only there", "also in the session"])
def test_a_proxy_of_the_system_waits_for_the_user(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch, twice: bool, ca_days: int
) -> None:
    """After ``sanctum service-user install``. It said "still shows an old one after a restart"."""
    haus_cmd.mint_local_pki(certs, leaf_days=20, ca_days=ca_days, force=True)
    mac.proxy.start()
    mac.system.add(upkeep.PROXY)
    del mac.loaded[upkeep.PROXY]
    if twice:  # a second proxy that never gets the port
        mac.loaded[upkeep.PROXY] = None

    command = f"sudo launchctl kickstart -k system/{upkeep.PROXY}"
    for when in (NIGHT, NIGHT, NOON):
        res = heartbeat(monkeypatch, when)
        assert res.exit_code == 1
        said = " ".join(res.output.split())
        assert f"The certificates are new, but {upkeep.PROXY} still shows an old one. " in said
        assert f"so Sanctum cannot restart it. Run `{command}`." in said
    assert len(mac.messages) == 1 and command in mac.messages[0]
    assert command in res.output  # in 1 line, for copy and paste
    assert command in runner.invoke(app, ["haus", "status"]).output
    assert end_of(certs / "server.crt") > NOW + 300 * DAY > mac.proxy.shows()
    assert mac.restarted.count(upkeep.PROXY) == int(twice)

    assert heartbeat(monkeypatch, NIGHT + DAY).exit_code == 1
    assert len(mac.messages) == 2  # 1 message on the screen in a day

    mac.proxy.start()  # the user did it, and the next heartbeat sees that
    assert heartbeat(monkeypatch, NOON + DAY).exit_code == 0
    assert upkeep.PROXY not in runner.invoke(app, ["haus", "status"]).output
    assert len(mac.messages) == 2


def test_after_a_new_ca_a_young_certificate_is_old_too(
    mac: Mac, certs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No client accepts it any more, although it lasts for months."""
    haus_cmd.mint_local_pki(certs, force=True)
    mac.proxy.start()
    mac.system.add(upkeep.PROXY)
    del mac.loaded[upkeep.PROXY]
    other = haus_cmd.mint_local_pki(tmp_path / "other")["ca_key"]
    (certs / "ca.key").write_bytes(other.read_bytes())  # so Sanctum makes a new CA
    for _ in range(2):
        res = heartbeat(monkeypatch, NOON)
        assert res.exit_code == 1
        assert f"Run `sudo launchctl kickstart -k system/{upkeep.PROXY}`." in res.output
    assert len(mac.messages) == 1

    mac.proxy.start()  # the user did it
    assert heartbeat(monkeypatch, NOON).exit_code == 0


def test_a_proxy_of_the_user_is_not_called_one_of_the_system(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mac.proxy, "start", lambda: None)  # its settings name another file
    res = heartbeat(monkeypatch, NIGHT)
    assert res.exit_code == 1
    assert "still shows an old one after a restart. Look in its settings" in res.output
    assert "sudo" not in res.output


def test_a_dead_job_of_the_system_does_not_ask_for_the_user(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.0.22 could leave such a job. The proxy that works is in the session of the user."""
    mac.system.add(upkeep.PROXY)
    assert heartbeat(monkeypatch, NIGHT).exit_code == 0
    assert mac.proxy.shows() > NOW + 300 * DAY


@pytest.mark.parametrize(
    ("mode", "of_the_system"),
    # 604: the service is not in the group of the keys, and everybody else could read them.
    [(0o640, True), (0o640, False), (0o604, True), (0o600, True)],
)
def test_a_proxy_of_the_system_can_read_the_new_keys_too(
    mac: Mac, certs: Path, mode: int, of_the_system: bool
) -> None:
    """It runs as another user. Without the keys, it would not start again."""
    haus_cmd.mint_local_pki(certs, leaf_days=20, ca_days=300, force=True)
    if of_the_system:
        mac.system.add(upkeep.PROXY)
    keys = [certs / f"{name}.key" for name in ("client", "server", "ca")]
    for key in keys:
        key.chmod(mode)
    assert upkeep.renew_at_install(certs)[0]
    # Who can read the key of the CA can make certificates, so that one never stays open.
    opens = of_the_system and mode != 0o600
    now = [0o640, 0o640, 0o600] if opens else [0o600, 0o600, 0o600]
    assert [key.stat().st_mode & 0o777 for key in keys] == now


def test_without_a_model_the_proxy_must_answer(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0"})
    mac.proxy.reply = (503, {"error": "nobody may ask the brain"})
    assert heartbeat(monkeypatch, NIGHT).exit_code == 0

    monkeypatch.setitem(upkeep.PORTS, upkeep.PROXY, 1)  # a closed port
    haus_cmd.mint_local_pki(Path.home() / ".sanctum" / "certs", leaf_days=20, force=True)
    res = heartbeat(monkeypatch, NIGHT + DAY)
    assert res.exit_code == 1
    assert "does not answer" in " ".join(res.output.split())


def test_a_silent_chitti_does_not_stop_the_upkeep(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        assert end_of(certs / "server.crt") > NOW + 300 * DAY  # the upkeep does not wait for chitti
        pauses.append(seconds)

    monkeypatch.setattr(haus_cmd, "post_r2d2_heartbeat", lambda: False)
    monkeypatch.setattr(haus_cmd.time, "sleep", pause)
    res = heartbeat(monkeypatch, NIGHT)
    assert res.exit_code == 1
    assert "chitti (:2188) unreachable" in " ".join(res.output.split())
    assert pauses == [1, 2, 4, 8]


def test_the_heartbeat_waits_for_a_chitti_that_starts_in_the_same_second(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers, pauses = [False, False, True], []
    monkeypatch.setattr(haus_cmd, "post_r2d2_heartbeat", lambda: answers.pop(0))
    monkeypatch.setattr(haus_cmd.time, "sleep", pauses.append)
    res = heartbeat(monkeypatch, NIGHT)
    assert res.exit_code == 0
    assert "Posted heartbeat to chitti (:2188)" in " ".join(res.output.split())
    assert "unreachable" not in res.output
    assert (answers, pauses) == ([], [1, 2])


# ── The logs ─────────────────────────────────────────────────────────


@pytest.fixture
def logs() -> Path:
    folder = Path.home() / ".sanctum" / "logs"
    folder.mkdir()
    return folder


def care(now: dt.datetime = NIGHT) -> list[str]:
    return upkeep.run(Path.home() / ".sanctum", has_brain=False, now=now)


def test_a_log_over_10_mb_is_cut_while_its_service_writes_on(logs: Path) -> None:
    log, small = logs / "proxyd.log", logs / "chitti.log"
    log.write_bytes(b"old line\n" + b"x" * 10_000_000)
    log.chmod(0o600)
    small.write_bytes(b"x" * 10_000_000)
    (logs / "proxyd.log.1").write_text("the copy of last month")
    with log.open("ab", buffering=0) as service:  # as launchd opens it: always at the end
        service.write(b"last line\n")
        assert care() == []
        assert log.stat().st_size == 0
        service.write(b"the next line\n")
    assert log.read_bytes() == b"the next line\n"
    kept = (logs / "proxyd.log.1").read_bytes()
    assert len(kept) == 10_000_000  # the end, because a log of months can fill the disk
    assert kept.endswith(b"xxx" + b"last line\n")
    assert (logs / "proxyd.log.1").stat().st_mode & 0o777 == 0o600
    assert small.stat().st_size == 10_000_000
    assert {path.name for path in logs.iterdir()} == {"proxyd.log", "proxyd.log.1", "chitti.log"}


def test_the_logs_wait_for_the_next_day(logs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upkeep, "LOG_BYTES", 10)
    log = logs / "a.log"
    for now, size in ((NIGHT, 0), (NOON, 20), (NIGHT + DAY, 0)):
        log.write_bytes(b"x" * 20)
        assert care(now) == []
        assert log.stat().st_size == size


def test_only_real_files_are_cut(
    logs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upkeep, "LOG_BYTES", 10)
    mine = tmp_path / "my diary"
    mine.write_bytes(b"x" * 20)
    (logs / "link.log").symlink_to(mine)
    (logs / "folder.log").mkdir()
    os.mkfifo(logs / "pipe.log")
    (logs / "notes.txt").write_bytes(b"x" * 20)
    before = sorted(logs.iterdir())
    assert care() == []
    assert mine.read_bytes() == b"x" * 20
    assert (logs / "notes.txt").read_bytes() == b"x" * 20
    assert sorted(logs.iterdir()) == before


def test_a_log_that_cannot_be_cut_is_named_and_the_others_are_cut(
    logs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upkeep, "LOG_BYTES", 10)
    for name in ("a.log", "b.log", "c.log"):
        (logs / name).write_bytes(b"x" * 20)
    (logs / "b.log").chmod(0o400)
    (problem,) = care()
    assert "b.log (Permission denied)" in problem
    assert [(logs / name).stat().st_size for name in ("a.log", "b.log", "c.log")] == [0, 20, 0]

    def full(_source: Any, target: Any) -> None:
        target.write(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(upkeep.shutil, "copyfileobj", full)
    (logs / "a.log").write_bytes(b"x" * 20)
    (problem,) = care(NIGHT + DAY)
    assert "a.log (No space left on device)" in problem
    assert (logs / "a.log").stat().st_size == 20  # no copy, so no cut
    assert (logs / "a.log.1").read_bytes() == b"x" * 10  # the older copy is still whole
    assert not list(logs.glob("*.new"))


def test_the_old_daily_logs_of_the_proxy_go(tmp_path: Path) -> None:
    folder = Path.home() / ".openclaw" / "logs"
    folder.mkdir(parents=True)

    def name(days: int) -> str:
        return f"proxyd.log.{(NIGHT - days * DAY):%Y-%m-%d}"

    for path in (name(0), name(30), name(31), name(400), "proxyd.log", "proxyd.log.old", "my.log"):
        (folder / path).write_text("line\n")
    (folder / name(500)).symlink_to(tmp_path)
    assert care() == []
    assert {path.name for path in folder.iterdir()} == {
        name(0), name(30), "proxyd.log", "proxyd.log.old", "my.log", name(500)
    }  # fmt: skip


# ── Where Sanctum keeps its hands off ────────────────────────────────


def _operator_hub(root: Path) -> None:
    (root / "secrets").mkdir()
    (root / "secrets" / "ha-token").touch()
    (root / "launchagents" / "live").mkdir(parents=True)
    (root / "launchagents" / "live" / "haus.sanctum.signal-cli.plist").touch()


def _satellite(root: Path) -> None:
    (root / "instance.yaml").write_text("instance:\n  role: satellite\n", encoding="utf-8")


def _pinned(root: Path) -> None:
    (root / "bin").mkdir()
    (root / "bin" / "sanctum-mlx.manifest.json").touch()


@pytest.mark.parametrize("kind", [_operator_hub, _satellite, _pinned])
def test_an_operator_hub_and_a_satellite_are_left_alone(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch, kind: Any
) -> None:
    kind(certs.parent)
    haus_cmd.mint_local_pki(certs, leaf_days=5, force=True)
    (certs.parent / "logs").mkdir()
    (certs.parent / "logs" / "a.log").write_bytes(b"x" * 10_000_001)
    before = content(certs)
    for command in ("run", "report", "check_again", "check_certificates", "renew_at_install"):
        monkeypatch.setattr(upkeep, command, lambda *_a, **_k: pytest.fail("it looked"))
    assert runner.invoke(app, ["haus", "heartbeat"]).exit_code == 0
    assert runner.invoke(app, ["haus", "start"]).exit_code == 0
    assert json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert content(certs) == before
    assert mac.restarted == []
    assert (certs.parent / "logs" / "a.log").stat().st_size == 10_000_001
    assert not (certs.parent / "state" / "upkeep.json").exists()


# ── sanctum haus install and sanctum haus status ─────────────────────


@pytest.fixture
def quick_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sanctum haus install`` without downloads, Keychain or LaunchAgents."""
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 16)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])


@pytest.mark.usefixtures("quick_install")
def test_an_install_renews_old_certificates_at_any_hour(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=20)
    ca = (certs / "ca.crt").read_bytes()
    install = ["haus", "install", "--skip-model", "--skip-boot"]
    res = runner.invoke(app, install)
    assert res.exit_code == 0, res.output
    assert "Renewed the local certificates" in res.output
    assert (certs / "ca.crt").read_bytes() == ca
    assert end_of(certs / "server.crt") > NOW + 300 * DAY

    before = content(certs)
    res = runner.invoke(app, install)
    assert "Renewed" not in res.output
    assert content(certs) == before


@pytest.mark.usefixtures("quick_install")
def test_an_install_with_a_new_ca_restarts_yoda_on_signal(
    mac: Mac, certs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other services start again in every install."""
    yoda = "haus.sanctum.yoda-signal"
    mac.loaded[yoda] = None
    others = [Path(f"{label}.plist") for label, _ in haus_cmd.CORE_LAUNCHAGENTS]
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: others)
    install = ["haus", "install", "--skip-model"]
    assert runner.invoke(app, install).exit_code == 0
    assert mac.restarted == []  # the certificates are new, and their CA is the old one

    certs.rename(certs.with_name("certs-away"))
    assert runner.invoke(app, [*install, "--skip-boot"]).exit_code == 0
    assert mac.restarted == []
    certs.rename(certs.with_name("certs-away-too"))
    assert runner.invoke(app, install).exit_code == 0
    assert mac.restarted == [yoda]


@pytest.mark.usefixtures("quick_install")
def test_a_forced_install_on_an_operator_hub_keeps_its_certificates(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs, leaf_days=5)
    _operator_hub(certs.parent)
    before = content(certs)
    res = runner.invoke(app, ["haus", "install", "--skip-model", "--skip-boot", "--force"])
    assert res.exit_code == 0, res.output
    assert content(certs) == before


def test_the_status_shows_the_end_of_the_certificates(certs: Path) -> None:
    haus_cmd.mint_local_pki(certs)
    day = f"{end_of(certs / 'server.crt'):%Y-%m-%d}"
    text = " ".join(runner.invoke(app, ["haus", "status"]).output.split())
    assert f"valid until {day}. Sanctum renews them itself." in text
    info = json.loads(runner.invoke(app, ["haus", "status", "--json"]).output)
    assert info["certificates_end"].startswith(day)
    assert info["upkeep_problems"] == []

    # The heartbeat does not run on this Mac, so somebody must hear it here.
    haus_cmd.mint_local_pki(certs, leaf_days=5, force=True)
    text = " ".join(runner.invoke(app, ["haus", "status"]).output.split())
    assert "nothing made them. Run `sanctum haus heartbeat`" in text
    assert "valid until" not in text


def test_a_mac_without_the_suite_has_nothing_to_look_after(certs: Path) -> None:
    assert upkeep.run(certs.parent, has_brain=False, now=NIGHT) == []
    assert upkeep.report(certs.parent) == (None, [])
    assert not certs.exists()
