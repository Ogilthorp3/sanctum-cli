"""Hermetic unit tests for ``sanctum bug-report`` and ``sanctum ui``."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli import brain, config, hive_pulse
from sanctum_cli.cli import app
from sanctum_cli.commands import bug_report as bug_report_cmd
from sanctum_cli.commands import haus_cmd, onboard, ui_cmd
from sanctum_cli.commands.council import COUNCIL_SEAT_MODELS

runner = CliRunner()


def test_bug_report_redact_text_scrubs_all_secrets_and_pii() -> None:
    sample = (
        "anthropic=sk-ant-api03-secretvalue1234567890 "
        "or=sk-or-v1-abcdef1234567890abcdef "
        "xai=xai-SuperSecretToken9876543210 "
        "gh=ghp_1234567890abcdefghij1234567890 "  # secret-scan: allow synthetic redaction test fixture
        "google=AIzaSyA1234567890abcdefghijklmno "  # secret-scan: allow synthetic redaction test fixture
        "Authorization: Bearer super_secret_bearer_token_value "
        "email=alice@example.org phone=+15145551234 "
        "home=/Users/alice/.sanctum/config.yaml "
        "lan=192.168.1.42 ts=100.64.0.42 host=hub.tail000000.ts.net "
        "loopback=127.0.0.1:4040"
    )
    cleaned = bug_report_cmd.redact_text(sample)
    for leaked in (
        "sk-ant-api03",
        "sk-or-v1-",
        "xai-SuperSecret",
        "ghp_123456",
        "AIzaSyA12345",
        "super_secret_bearer_token_value",
        "alice@example.org",
        "+15145551234",
        "/Users/alice",
        "192.168.1.42",
        "100.64.0.42",
        "hub.tail000000.ts.net",
    ):
        assert leaked not in cleaned, f"leaked {leaked} in {cleaned}"
    assert "127.0.0.1:4040" in cleaned


def test_bug_report_hides_the_new_kind_of_a_google_key() -> None:
    key = "AQ." + "Ab8_-" * 10
    assert key[:12] not in bug_report_cmd.redact_text(f"401 for {key}, says Google")


@pytest.mark.parametrize("password", ["s3cret", "s3cret!", "s3/cr@et", "s3 cr@ et"])
def test_bug_report_hides_an_address_with_a_password(password: str) -> None:
    said = bug_report_cmd.redact_text(f"no answer from rest:https://me:{password}@example.com:8000/x")
    assert said == "no answer from rest:https://<REDACTED_ADDRESS>/x"
    said = bug_report_cmd.redact_text(f"no answer from rclone:nas,pass='{password}':x")
    assert said == "no answer from rclone:nas,pass=***:x"


def test_bug_report_cli_json_and_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        haus_cmd,
        "probe_core_services",
        lambda: {"proxyd (:4040 TLS)": True, "sanctum-mlx (:1337 mTLS)": False},
    )
    res_json = runner.invoke(
        app,
        ["bug-report", "--skip-self-test", "--json", "--summary", "test at /Users/bob"],
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["services"]["proxyd (:4040 TLS)"] == "UP"
    assert "/Users/bob" not in data["summary"]
    assert "/Users/<redacted>" in data["summary"]

    res_md = runner.invoke(
        app,
        ["bug-report", "--skip-self-test", "--no-open", "--no-copy", "-m", "crash test"],
    )
    assert res_md.exit_code == 0, res_md.output
    assert "Sanctum Redacted Bug Report" in res_md.output
    assert "github.com/sanctum-haus/sanctum-cli/issues/new" in res_md.output


def _self_test_that_takes(seconds: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stand-in for ``sanctum self-test --json`` on a Mac where the brain does not answer."""
    payload = {
        "tier": "haus",
        "passed": 6,
        "failed": 1,
        "not_applicable": 9,
        "probes": [
            {"name": "network reachability", "passed": True, "detail": "ok"},
            {
                "name": "Yoda cathedral (:1337)",
                "passed": False,
                "detail": "the port is open, but the brain does not answer: no answer within 60 seconds",
            },
        ],
    }

    real_run = subprocess.run

    def run(cmd, **kw):
        if cmd[1:] != ["self-test", "--json"]:
            return real_run(cmd, **kw)
        if kw["timeout"] < seconds:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return subprocess.CompletedProcess(cmd, 1, json.dumps(payload), "")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(haus_cmd, "probe_core_services", dict)
    monkeypatch.setattr(subprocess, "run", run)


def test_bug_report_waits_until_the_self_test_has_given_up_on_the_brain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The self-test gives a silent brain 60 seconds, and the other checks need some seconds too.
    A report that stops earlier says nothing about the fault that the user reports."""
    _self_test_that_takes(brain.SELF_TEST_TIMEOUT_S + 30, monkeypatch)
    report = bug_report_cmd.collect_redacted_report()
    assert [p["name"] for p in report["failed_probes"]] == ["Yoda cathedral (:1337)"]
    assert "does not answer" in report["failed_probes"][0]["detail"]
    assert "failed=1" in report["self_test"]


def test_bug_report_says_skipped_only_when_the_user_skipped_the_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _self_test_that_takes(10_000, monkeypatch)
    assert bug_report_cmd.collect_redacted_report(run_self_test=False)["self_test"] == "skipped"
    report = bug_report_cmd.collect_redacted_report()
    assert "skipped" not in report["self_test"]
    assert "no result" in report["self_test"]
    # The user must not think that the program hangs, and --json must stay JSON.
    human = runner.invoke(app, ["bug-report", "--no-open", "--no-copy"])
    assert "can take 2 minutes" in human.output
    machine = runner.invoke(app, ["bug-report", "--json"])
    assert "no result" in json.loads(machine.output)["self_test"]


def test_haus_resolve_client_cert(tmp_path: Path) -> None:
    # 1. Direct client.crt layout
    c1 = tmp_path / "c1"
    c1.mkdir()
    (c1 / "client.crt").write_text("CERT")
    (c1 / "client.key").write_text("KEY")
    assert haus_cmd._resolve_client_cert(c1) == (c1 / "client.crt", c1 / "client.key")

    # 2. Per-service certs/clients/*.crt layout (operator hub)
    c2 = tmp_path / "c2"
    (c2 / "clients").mkdir(parents=True)
    (c2 / "clients" / "svc.crt").write_text("CERT")
    (c2 / "clients" / "svc.key").write_text("KEY")
    assert haus_cmd._resolve_client_cert(c2) == (
        c2 / "clients" / "svc.crt",
        c2 / "clients" / "svc.key",
    )


#: What `sanctum haus seats --enable all` wrote until 1.0.22: the seat, and its program.
OLD = {
    "council-finance": "http://127.0.0.1:4200",
    "gemini-31-pro": "http://127.0.0.1:6543",
    "council-max-thinking": "http://127.0.0.1:3456",
}
OLD_JOBS = ("haus.sanctum.grok-oauth-proxy", "haus.sanctum.agy-proxy")


class ProxySettings:
    """The settings of the proxy after `sanctum haus install`."""

    def __init__(self) -> None:
        self.path = haus_cmd.sanctum_root() / "sanctum-proxy" / "config.yaml"
        haus_cmd.write_portable_proxyd_config(
            config_path=self.path, certs_dir=self.path.parent, api_model_name="m"
        )
        self.agents = Path.home() / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True, exist_ok=True)

    def read(self) -> dict[str, Any]:
        return yaml.safe_load(self.path.read_text(encoding="utf-8"))

    def move(self, seats: dict[str, str]) -> None:
        now = self.read()
        for seat, address in seats.items():
            now["model_aliases"].pop(seat, None)
            now["models"].append({"name": seat, "provider": "local", "api_base": address})
            now["fallbacks"][seat] = ["council-mlx"]
        self.path.write_text(yaml.safe_dump(now, sort_keys=False), encoding="utf-8")
        for label in OLD_JOBS:
            (self.agents / f"{label}.plist").touch()

    def jobs(self) -> list[str]:
        return sorted(p.stem for p in self.agents.glob("*.plist"))


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> ProxySettings:
    ended: list[tuple[str, ...]] = []
    monkeypatch.setattr(haus_cmd, "_launchctl", lambda *args: ended.append(args) or 0)
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda *_a: True)
    made = ProxySettings()
    made.ended = ended  # type: ignore[attr-defined]
    return made


def _seats(*words: str) -> tuple[int, str]:
    res = runner.invoke(app, ["haus", "seats", *words])
    return res.exit_code, " ".join(res.output.split())


@pytest.mark.parametrize("words", [[], ["--enable", "claude"], ["--json"], ["grok"]])
def test_the_command_for_seats_says_what_there_is_in_its_place(
    words: list[str], settings: ProxySettings
) -> None:
    """Until 1.0.22, `sanctum haus seats --enable` moved a council seat to a subscription."""
    code, said = _seats(*words)
    assert code == 1
    assert "`sanctum haus seats --enable` is gone" in said
    assert "use your own API key: `sanctum onboard`" in said
    assert said.endswith("Every seat answers on this Mac.")

    settings.move({"council-finance": OLD["council-finance"]})
    before = settings.path.read_bytes()
    code, said = _seats(*words)
    assert code == 1
    assert "Every seat" not in said
    assert "council-finance goes to http://127.0.0.1:4200" in said
    assert "`sanctum haus seats --back` brings it back" in said
    assert settings.path.read_bytes() == before, "it only tells"


def test_a_seat_that_moved_comes_back_with_1_command(settings: ProxySettings) -> None:
    """Without a download."""
    normal = settings.read()
    settings.move(OLD)
    assert haus_cmd.moved_seats() == OLD
    step = haus_cmd.next_step_of_a_seat("council-finance", httpx.ConnectError("no"))
    assert step == (
        "the settings of your proxy send this seat to http://127.0.0.1:4200. "
        "`sanctum haus seats --back` brings it back to this Mac"
    )
    code, said = _seats("--back")
    assert code == 0
    assert "council-finance, gemini-31-pro, council-max-thinking: the model on this Mac" in said
    for job in OLD_JOBS:
        assert f"The program for the subscription no longer starts: {job}" in said
    assert settings.read() == normal
    assert haus_cmd.moved_seats() == {}
    assert settings.jobs() == [], "nothing starts these programs at the login"
    assert [args[1].split("/")[-1] for args in settings.ended] == list(OLD_JOBS)  # type: ignore[attr-defined]
    assert _seats("--back") == (0, "Nothing was changed. Every seat answers on this Mac.")


def test_a_program_of_the_user_stays_where_the_user_put_it(settings: ProxySettings) -> None:
    mine = {"council-finance": "http://127.0.0.1:9000"}
    settings.move(mine | {"gemini-31-pro": OLD["gemini-31-pro"]})
    step = haus_cmd.next_step_of_a_seat("council-finance", httpx.ConnectError("no"))
    assert step == "the settings of your proxy send this seat to http://127.0.0.1:9000"
    assert "gemini-31-pro" in _seats("--back")[1]
    assert haus_cmd.moved_seats() == mine
    assert settings.read()["fallbacks"] == {"council-finance": ["council-mlx"]}
    said = _seats()[1]
    assert "council-finance goes to http://127.0.0.1:9000" in said
    assert "--back" not in said
    code, said = _seats("--back")
    assert (code, haus_cmd.moved_seats()) == (0, mine)
    assert said.startswith("Nothing was changed. council-finance goes to http://127.0.0.1:9000")


def test_only_the_3_old_seats_come_back(settings: ProxySettings) -> None:
    """A model of the user can stand at the same address, or have no address at all."""
    settings.move({"my-litellm": OLD["council-max-thinking"], "council-finance": OLD["council-finance"]})
    now = settings.read()
    now["models"].append({"name": "gemini-31-pro", "provider": "openrouter", "api_model": "x"})
    settings.path.write_text(yaml.safe_dump(now), encoding="utf-8")
    assert "gemini-31-pro goes to openrouter" in _seats()[1]
    code, said = _seats("--back")
    assert (code, "my-litellm" in said) == (0, False)
    assert haus_cmd.moved_seats() == {
        "my-litellm": OLD["council-max-thinking"],
        "gemini-31-pro": "openrouter",
    }
    assert settings.jobs() == ["haus.sanctum.agy-proxy"], "its seat did not come back"


@pytest.mark.parametrize("url", [None, OLD["gemini-31-pro"], "http://localhost:6543/"])
def test_a_program_that_the_chat_asks_goes_on(settings: ProxySettings, url: str | None) -> None:
    """Its address is a default, so it does not have to stand in the settings."""
    config.ensure()
    onboard.set_provider_config(gemini={"via": "proxy"} | ({"proxy_url": url} if url else {}))
    settings.move(OLD)
    code, said = _seats("--back")
    assert (code, haus_cmd.moved_seats()) == (0, {})
    assert settings.jobs() == ["haus.sanctum.agy-proxy"]
    assert "agy-proxy" not in said


def test_a_key_for_the_chat_needs_no_program(settings: ProxySettings) -> None:
    config.ensure()
    onboard.set_provider_config(gemini={"via": "direct"})
    settings.move(OLD)
    assert _seats("--back")[0] == 0
    assert settings.jobs() == []


def test_a_program_that_a_seat_of_the_user_asks_goes_on(settings: ProxySettings) -> None:
    settings.move(OLD | {"my-grok": OLD["council-finance"]})
    assert _seats("--back")[0] == 0
    assert haus_cmd.moved_seats() == {"my-grok": OLD["council-finance"]}
    assert settings.jobs() == ["haus.sanctum.grok-oauth-proxy"]


def test_a_mac_without_a_model_keeps_the_seats_that_answer(
    settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It said that the model on this Mac answers again. There was none."""
    settings.move(OLD)
    before = settings.path.read_bytes()
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda *_a: False)
    code, said = _seats("--back")
    assert code == 1
    assert said.startswith("Nothing was changed. council-finance goes to")
    assert said.endswith("It stays there: this Mac has no model that can answer in its place.")
    assert (settings.path.read_bytes(), settings.jobs()) == (before, sorted(OLD_JOBS))
    step = haus_cmd.next_step_of_a_seat("council-finance", httpx.ConnectError("no"))
    for text in (step, _seats()[1]):
        assert "--back" not in text


def test_without_a_model_no_seat_answers_on_this_mac(
    settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _seats()[1].endswith("Every seat answers on this Mac.")
    monkeypatch.setattr(haus_cmd, "has_local_model", lambda *_a: False)
    assert "Every seat" not in _seats()[1]
    assert _seats("--back") == (0, "Nothing was changed.")


def test_a_disk_that_is_full_costs_no_settings(
    settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.move(OLD)
    before = settings.path.read_bytes()

    def full(*_a: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "replace", full)
    assert runner.invoke(app, ["haus", "seats", "--back"]).exit_code != 0
    assert (settings.path.read_bytes(), settings.jobs()) == (before, sorted(OLD_JOBS))


@pytest.mark.parametrize("text", [None, "[", "models: 3"])
def test_it_claims_nothing_about_settings_that_it_cannot_read(
    text: str | None, settings: ProxySettings
) -> None:
    settings.move(OLD)
    settings.path.unlink() if text is None else settings.path.write_text(text, encoding="utf-8")
    assert "Every seat" not in _seats()[1]
    assert _seats("--back") == (0, "Nothing was changed.")
    assert settings.path.exists() is (text is not None)
    assert settings.jobs() == sorted(OLD_JOBS)


#: The seats that the settings did not name until 1.0.24: Windu, Cilghal and Jocasta.
NO_NAME = ("council-secure", "cilghal-health", "council-crm")


@pytest.mark.parametrize("coder", [None, "coder"])
def test_the_settings_name_every_seat(coder: str | None, tmp_path: Path) -> None:
    """The proxy finds the brain for a seat without a name too, but then each answer starts with a
    technical line: "[sanctum-proxy] ROUTE council-secure → council-mlx"."""
    path = haus_cmd.write_portable_proxyd_config(
        config_path=tmp_path / "config.yaml", certs_dir=tmp_path, api_model_name="m", coder_model_name=coder
    )
    made = yaml.safe_load(path.read_text(encoding="utf-8"))
    models = {m["name"] for m in made["models"]}
    assert set(COUNCIL_SEAT_MODELS.values()) <= models | set(made["model_aliases"])
    assert not models & set(made["model_aliases"]), "1 name, 1 meaning"
    assert set(made["model_aliases"].values()) == {"council-mlx"}


def test_an_older_install_gets_the_names_that_it_misses(settings: ProxySettings) -> None:
    settings.move({"council-finance": OLD["council-finance"]})  # the user's own choice stays
    old = settings.read()
    for seat in NO_NAME:
        del old["model_aliases"][seat]
    settings.path.write_text(yaml.safe_dump(old, sort_keys=False), encoding="utf-8")

    assert haus_cmd.name_every_seat() is True
    now = settings.read()
    assert {seat: now["model_aliases"].pop(seat) for seat in NO_NAME} == dict.fromkeys(NO_NAME, "council-mlx")
    assert now == old, "nothing else changed"

    before = settings.path.stat()
    assert haus_cmd.name_every_seat() is False
    assert settings.path.stat() == before, "the second time, it does not write"


@pytest.mark.parametrize("house", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_a_house_names_its_seats_itself(
    house: str, settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = settings.read()
    for seat in NO_NAME:
        del old["model_aliases"][seat]
    settings.path.write_text(yaml.safe_dump(old, sort_keys=False), encoding="utf-8")
    before = settings.path.read_bytes()
    monkeypatch.setattr(haus_cmd, house, lambda: True)
    assert haus_cmd.name_every_seat() is False
    assert settings.path.read_bytes() == before


@pytest.mark.parametrize(
    "text", [None, "", "[", "models: 3", "model_aliases: [x]", "{models: [{name: other}], model_aliases: {}}"]
)
def test_it_names_nothing_in_settings_that_are_not_ours(text: str | None, settings: ProxySettings) -> None:
    """The last one has no brain of ours, so a name would point to nothing."""
    settings.path.unlink() if text is None else settings.path.write_text(text, encoding="utf-8")
    assert haus_cmd.name_every_seat() is False
    assert (settings.path.read_text(encoding="utf-8") if settings.path.exists() else None) == text


@pytest.mark.parametrize(
    ("words", "names"),
    [
        (["update", "--after-brew", "--skip-self-test"], True),
        (["update", "--dry-run"], False),
        (["haus", "heartbeat"], True),  # each day, also after a plain `brew upgrade`
    ],
)
def test_an_older_install_gets_the_names_by_itself(
    words: list[str], names: bool, settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = settings.read()
    del old["model_aliases"]["council-secure"]
    settings.path.write_text(yaml.safe_dump(old, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(haus_cmd, "is_rust_suite_installed", lambda: True)
    monkeypatch.setattr(haus_cmd, "update_rust_suite_if_needed", lambda **_k: (True, "nothing new"))
    monkeypatch.setattr(haus_cmd, "post_r2d2_heartbeat", lambda: True)
    monkeypatch.setattr(haus_cmd.upkeep, "run", lambda *_a, **_k: [])
    res = runner.invoke(app, words)
    assert res.exit_code == 0, res.output
    assert ("council-secure" in settings.read()["model_aliases"]) is names


@pytest.mark.parametrize("file", ["normal", "1.0.24", "gone", "[", "models: 3", "model_aliases: [x]"])
@pytest.mark.parametrize("seat", sorted(COUNCIL_SEAT_MODELS.values()))
def test_nobody_moved_a_seat_that_the_settings_do_not_name(
    seat: str, file: str, settings: ProxySettings
) -> None:
    """Until 1.0.24, the settings did not name the seats of Windu, Cilghal and Jocasta. While the
    brain loaded, the council told its user to remove the settings of the proxy."""
    if file == "gone":
        settings.path.unlink()
    elif file == "1.0.24":
        old = settings.read()
        for name in NO_NAME:
            del old["model_aliases"][name]
        settings.path.write_text(yaml.safe_dump(old, sort_keys=False), encoding="utf-8")
    elif file != "normal":
        settings.path.write_text(file, encoding="utf-8")
    problem = httpx.ConnectError("no")
    step = haus_cmd.next_step_of_a_seat(seat, problem)
    assert step == haus_cmd.next_step_of_the_brain("ConnectError: no")
    assert "settings of your proxy" not in step


@pytest.mark.parametrize("house", ["is_operator_haus", "is_fleet_satellite_or_pinned"])
def test_a_house_keeps_the_settings_of_its_proxy(
    house: str, settings: ProxySettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There the file sends every seat of a family, and Sanctum did not write it."""
    settings.move(OLD)
    before = settings.path.read_bytes()
    monkeypatch.setattr(haus_cmd, house, lambda: True)
    step = haus_cmd.next_step_of_a_seat("council-finance", httpx.ConnectError("no"))
    assert step == "the settings of your proxy send this seat to http://127.0.0.1:4200"
    alone = "On a hub and on a satellite, Sanctum leaves the settings of the proxy alone."
    assert _seats("--back") == (1, f"Nothing was changed. {alone}")
    code, said = _seats()
    assert (code, said.endswith(alone), "--back" in said) == (1, True, False)
    assert (settings.path.read_bytes(), settings.jobs()) == (before, sorted(OLD_JOBS))


def test_nothing_in_the_tool_offers_a_subscription() -> None:
    """https://code.claude.com/docs/en/legal-and-compliance: no claude.ai login in a product for others."""
    seen = {
        "the page": ui_cmd.render_dashboard_html(csrf_token="t"),
        "the help": runner.invoke(app, ["haus", "--help"]).output,
        "the README": (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8"),
    }
    for where, text in seen.items():
        for word in ("subscription", "flat-rate", "Claude Max", "Grok Sub", "Gemini Sub", "haus seats"):
            assert word.lower() not in text.lower(), (where, word)
    assert not set(OLD_JOBS) & {label for label, _ in haus_cmd.CORE_LAUNCHAGENTS}
    starts = ("sanctum-grok-proxy", "sanctum-agy-proxy", "claude-cli-proxy", "claude-max-api-proxy")
    code = {p: p.read_text(encoding="utf-8") for p in Path(haus_cmd.__file__).parents[1].rglob("*.py")}
    found = [(p.name, word) for p, text in code.items() for word in starts if word in text]
    assert found == [], "no job of ours starts a program for a subscription"


def test_ui_loopback_server_snapshot_and_csrf_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        haus_cmd,
        "probe_core_services",
        lambda: {"proxyd (:4040 TLS)": True, "sanctum-mlx (:1337 mTLS)": True},
    )
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: {"pool_mb": 51200, "used_mb": 20000, "headroom_mb": 31200})
    monkeypatch.setattr(ui_cmd, "dispatch_local_chat", lambda *, model, prompt: (True, f"echo:{model}:{prompt}", "proxyd :4040"))

    server, csrf = ui_cmd.create_ui_server(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=5.0) as client:
            r_html = client.get(f"{base}/")
            assert r_html.status_code == 200
            assert "SANCTUM LOCAL CONTROL" in r_html.text
            assert r_html.headers.get("X-Frame-Options") == "DENY"

            # Unauthenticated /api/snapshot must be rejected (403)
            assert client.get(f"{base}/api/snapshot").status_code == 403
            r_snap = client.get(f"{base}/api/snapshot", headers={"X-Sanctum-UI-Token": csrf})
            assert r_snap.status_code == 200
            snap = r_snap.json()
            assert snap["services_up"] == 2
            assert snap["castellan"]["pool_mb"] == 51200

            # Host / Origin / Sec-Fetch-Site anti-rebinding & cross-site guards
            assert client.get(f"{base}/", headers={"Host": f"evil.attacker.test:{port}"}).status_code == 403
            assert (
                client.get(
                    f"{base}/api/snapshot",
                    headers={"X-Sanctum-UI-Token": csrf, "Sec-Fetch-Site": "cross-site"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"{base}/api/chat",
                    headers={"X-Sanctum-UI-Token": csrf, "Origin": "https://evil.example"},
                    json={"model": "council-mlx", "prompt": "hi"},
                ).status_code
                == 403
            )

            # CSRF enforced on /api/bug-report and /api/chat
            assert client.get(f"{base}/api/bug-report").status_code == 403
            r_bug = client.get(f"{base}/api/bug-report", headers={"X-Sanctum-UI-Token": csrf})
            assert r_bug.status_code == 200
            assert "Sanctum" in r_bug.json()["markdown"] or "sanctum-cli" in r_bug.json()["markdown"]

            assert client.post(f"{base}/api/chat", json={"model": "council-mlx", "prompt": "hi"}).status_code == 403
            r_chat = client.post(
                f"{base}/api/chat",
                headers={"X-Sanctum-UI-Token": csrf, "Origin": f"http://127.0.0.1:{port}"},
                json={"model": "council-mlx", "prompt": "hi"},
            )
            assert r_chat.status_code == 200
            assert r_chat.json()["reply"] == "echo:council-mlx:hi"
    finally:
        server.shutdown()
        server.server_close()


def test_sovereign_seal_mint_svg_ui_and_bug_report_privacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "hive-pulse.json"
    monkeypatch.setenv(hive_pulse.ENV_HIVE_STATE, str(state_file))
    monkeypatch.setenv(hive_pulse.ENV_HIVE_URL, "https://hive.example.test")

    fake_seal = {
        "seat_number": 1,
        "tier": "seed-1",
        "title": "Seed #1 — First Beyond the Walls",
        "short_badge": "SEED #1",
        "motto": "First sovereign Mac to answer from beyond the Founder's Fleet.",
        "minted_at": "2026-11-27T04:00:00.000Z",
        "claim_code": "SEED1-ABCD-1234",
        "signature": "a" * 64,
        "public_hash": "0123456789abcdef",
        "verify_url": "https://hive.sanctum.run/verify-seal?code=SEED1-ABCD-1234",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/pulse":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "hive_nodes": 4,
                    "active_7d": 4,
                    "newly_minted": True,
                    "seal": fake_seal,
                    "zero_pii": True,
                },
            )
        if request.method == "GET" and request.url.path == "/verify-seal":
            code = request.url.params.get("code")
            if code == "SEED1-ABCD-1234":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "valid": True,
                        "seat_number": 1,
                        "tier": "seed-1",
                        "title": fake_seal["title"],
                        "chip": "Apple M4 Max",
                        "memory_gb": 128,
                        "country": "CA",
                        "minted_date": "2026-11-27",
                        "public_hash": fake_seal["public_hash"],
                    },
                )
            return httpx.Response(404, json={"ok": True, "valid": False})
        return httpx.Response(404, json={"ok": False})

    transport = httpx.MockTransport(handler)
    res = hive_pulse.join_hive(event="join", transport=transport)
    assert res["ok"] is True
    assert hive_pulse.seal_path().is_file()
    assert hive_pulse.seal_svg_path().is_file()

    svg_text = hive_pulse.seal_svg_path().read_text(encoding="utf-8")
    assert svg_text.startswith("<?xml")
    assert "Seed #1" in svg_text
    assert "SEED1-ABCD-1234" not in svg_text  # private claim_code never burned into public SVG

    # Verify remote claim code check
    verified = hive_pulse.verify_seal_remote("seed1-abcd-1234", transport=transport)
    assert verified["valid"] is True
    assert verified["seat_number"] == 1

    # Verify CLI `sanctum hive seal --json`
    cli_seal = runner.invoke(app, ["hive", "seal", "--json"])
    assert cli_seal.exit_code == 0, cli_seal.output
    parsed_seal = json.loads(cli_seal.output)
    assert parsed_seal["tier"] == "seed-1"

    # Verify `sanctum bug-report` surfaces public title but NEVER leaks claim_code
    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: {"proxyd (:4040 TLS)": True})
    rep = bug_report_cmd.collect_redacted_report(run_self_test=False)
    md = bug_report_cmd.render_markdown_report(rep)
    assert "Seed #1 — First Beyond the Walls" in md
    assert "SEED1-ABCD-1234" not in md

    # Verify `sanctum ui` returns public seal (without claim_code) + serves /api/seal.svg
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: None)
    server, csrf = ui_cmd.create_ui_server(port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            snap = client.get(
                f"http://127.0.0.1:{port}/api/snapshot",
                headers={"X-Sanctum-UI-Token": csrf},
            ).json()
            assert snap["seal"]["tier"] == "seed-1"
            assert "claim_code" not in snap["seal"]
            assert "signature" not in snap["seal"]

            r_svg = client.get(f"http://127.0.0.1:{port}/api/seal.svg")
            assert r_svg.status_code == 200
            assert "image/svg+xml" in r_svg.headers["content-type"]
            assert "<svg" in r_svg.text
            assert "beta_feedback.yml" in snap["feedback_url"]
            assert "Seed+%231" in snap["feedback_url"]
            assert "SEED1-ABCD-1234" not in snap["feedback_url"]
    finally:
        server.shutdown()
        server.server_close()


def test_ui_beta_feedback_url_chips_and_expand_card(monkeypatch: pytest.MonkeyPatch) -> None:
    url = ui_cmd.build_beta_feedback_url(
        cli_version="1.0.11",
        os_ver="macOS 26.0",
        chip="Apple M4 Pro",
        ram_gb=64,
        seal_title="Seed #1 — First Beyond the Walls",
    )
    assert url.startswith("https://github.com/sanctum-haus/sanctum-cli/issues/new?")
    assert "template=beta_feedback.yml" in url
    assert "sanctum-version=1.0.11" in url
    assert "Apple+M4+Pro" in url
    assert "Seed+%231" in url

    html = ui_cmd.render_dashboard_html(csrf_token="test-tok")
    assert 'id="btn-feedback"' in html
    assert "Say Hi / 1-Line Beta Feedback" in html
    assert html.count("data-prompt=") == 3
    assert 'id="next-card"' in html
    assert "sanctum yoda setup" in html
    assert "sanctum onboard --recipe family" in html
    assert "Every seat answers on this Mac, unless you changed the settings of the proxy" in html
    assert "answers stay" not in html

    monkeypatch.setattr(haus_cmd, "probe_core_services", lambda: {})
    monkeypatch.setattr(ui_cmd, "_fetch_castellan_status", lambda: None)
    snap = ui_cmd.collect_ui_snapshot()
    assert "feedback_url" in snap
    assert isinstance(snap["yoda_installed"], bool)
    assert isinstance(snap["backup_configured"], bool)
