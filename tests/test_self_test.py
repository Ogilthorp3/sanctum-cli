"""Tests for ``sanctum self-test`` — Phase 2 Task 2.3 of Family Pass v1.0.

The command runs a fleet of probes. We don't want to depend on a real
running Sanctum during unit tests, so we patch the probe registry to a
controlled set + verify the runner's contract:

  - per-probe lines render
  - the summary panel renders
  - exit code is 0 iff every probe passed, 1 if any failed
  - --json emits machine-readable output
  - --only filters by substring
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import self_test as st


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def all_pass_probes(monkeypatch):
    """Force every probe in the registry to return passed=True."""
    fake = [
        st.Probe("alpha probe", lambda: st.ProbeResult(True, "ok")),
        st.Probe("beta probe", lambda: st.ProbeResult(True, "ok")),
        st.Probe("gamma probe", lambda: st.ProbeResult(True, "ok")),
    ]
    monkeypatch.setattr(st, "PROBES", fake)
    return fake


@pytest.fixture
def one_fail_probes(monkeypatch):
    fake = [
        st.Probe("alpha probe", lambda: st.ProbeResult(True, "ok")),
        st.Probe("beta probe", lambda: st.ProbeResult(False, "intentional test failure")),
        st.Probe("gamma probe", lambda: st.ProbeResult(True, "ok")),
    ]
    monkeypatch.setattr(st, "PROBES", fake)
    return fake


def test_all_pass_exits_zero(runner, all_pass_probes):
    result = runner.invoke(app, ["self-test"])
    assert result.exit_code == 0
    assert "alpha probe" in result.output
    assert "beta probe" in result.output
    assert "gamma probe" in result.output


def test_all_pass_panel_says_healthy(runner, all_pass_probes):
    result = runner.invoke(app, ["self-test"])
    # Headline is tier-aware: "Sanctum CLI is healthy" or "Sanctum haus is healthy".
    # Either form indicates a passing run.
    assert "is healthy" in result.output
    assert "3/3" in result.output


def test_one_fail_exits_one(runner, one_fail_probes):
    result = runner.invoke(app, ["self-test"])
    assert result.exit_code == 1


def test_one_fail_panel_says_failed(runner, one_fail_probes):
    result = runner.invoke(app, ["self-test"])
    assert "failed" in result.output
    assert "intentional test failure" in result.output


def test_json_output_all_pass(runner, all_pass_probes):
    result = runner.invoke(app, ["self-test", "--json"])
    assert result.exit_code == 0
    # Extract the JSON block from output (Rich wraps it); parse leniently.
    start = result.output.find("{")
    payload = json.loads(result.output[start : result.output.rfind("}") + 1])
    assert payload["total"] == 3
    assert payload["passed"] == 3
    assert payload["failed"] == 0
    assert len(payload["probes"]) == 3


def test_json_tier_is_cli_without_role_or_haus_markers(runner, all_pass_probes, monkeypatch):
    monkeypatch.setattr(st, "_haus_tier_installed", lambda: False)
    result = runner.invoke(app, ["self-test", "--json"])
    start = result.output.find("{")
    payload = json.loads(result.output[start : result.output.rfind("}") + 1])
    assert payload["tier"] == "CLI"


def test_json_output_one_fail(runner, one_fail_probes):
    result = runner.invoke(app, ["self-test", "--json"])
    assert result.exit_code == 1
    start = result.output.find("{")
    payload = json.loads(result.output[start : result.output.rfind("}") + 1])
    assert payload["passed"] == 2
    assert payload["failed"] == 1


def test_only_filter_matches_substring(runner, all_pass_probes):
    result = runner.invoke(app, ["self-test", "--only", "beta"])
    assert result.exit_code == 0
    assert "beta probe" in result.output
    assert "alpha probe" not in result.output
    assert "gamma probe" not in result.output


def test_only_filter_matches_nothing(runner, all_pass_probes):
    result = runner.invoke(app, ["self-test", "--only", "no-such-probe"])
    # Zero matches → zero probes → still exits 0 (vacuously true).
    assert result.exit_code == 0


def test_json_with_no_matching_probe_keeps_the_full_shape(runner, all_pass_probes, monkeypatch):
    """Consumers read ``tier`` (and the counts) from every --json run, even an empty one."""
    monkeypatch.setattr(st, "_haus_tier_installed", lambda: False)
    result = runner.invoke(app, ["self-test", "--json", "--only", "no-such-probe"])
    assert result.exit_code == 0
    payload = json.loads(result.output[result.output.find("{") : result.output.rfind("}") + 1])
    assert payload == {
        "tier": "CLI",
        "total": 0,
        "passed": 0,
        "failed": 0,
        "not_applicable": 0,
        "duration_ms": 0.0,
        "probes": [],
    }


@pytest.mark.parametrize("only", ["config valid", "backup snapshot"])
def test_a_mac_with_only_the_command_line_has_no_fault(runner, monkeypatch, only: str) -> None:
    """``sanctum update`` ended with "self-test failed" when nothing was set up yet."""
    monkeypatch.setattr(st, "_haus_tier_installed", lambda: False)
    result = runner.invoke(app, ["self-test", "--only", only])
    assert result.exit_code == 0, result.output
    assert "sanctum onboard" in " ".join(result.output.split())


def test_a_haus_without_its_settings_is_a_fault(runner, monkeypatch) -> None:
    monkeypatch.setattr(st, "_haus_tier_installed", lambda: True)
    result = runner.invoke(app, ["self-test", "--only", "config valid"])
    assert result.exit_code == 1, result.output
    assert "instance config not found" in " ".join(result.output.split())


def test_haus_only_probe_returns_na_on_cli_only_install(runner, monkeypatch, tmp_path):
    """Verify that the _haus_only wrapper short-circuits to n/a when no
    haus-tier artifacts exist on disk. Simulates the friend's fresh
    Mac that ran `brew install sanctum-cli + sanctum onboard --recipe
    family` without ever deploying cathedrals/proxyd/R2D2."""

    # Point _haus_tier_installed at a fresh-fake home with no haus markers. No role
    # is declared: conftest points SANCTUM_INSTANCE_FILE at an empty fake home.
    monkeypatch.setattr(
        st,
        "_haus_tier_installed",
        lambda: False,
    )

    inner_called = {"value": False}

    def expensive_probe() -> st.ProbeResult:
        inner_called["value"] = True
        return st.ProbeResult(False, "should never run on cli-only")

    fake_probe = st._haus_only("test-probe", expensive_probe)
    result = fake_probe()

    assert result.not_applicable is True
    assert result.passed is True  # n/a counts as passing for exit-code purposes
    assert inner_called["value"] is False, "inner probe must NOT run when n/a"
    assert "CLI-only" in result.reason


def test_probe_that_raises_is_caught_as_fail(runner, monkeypatch):
    """A probe that throws an exception should fail-but-not-crash."""

    def boom() -> st.ProbeResult:
        raise RuntimeError("boom")

    fake = [
        st.Probe("alpha probe", lambda: st.ProbeResult(True, "ok")),
        st.Probe("exploding probe", boom),
    ]
    monkeypatch.setattr(st, "PROBES", fake)
    result = runner.invoke(app, ["self-test"])
    assert result.exit_code == 1
    assert "exploding probe" in result.output
    assert "boom" in result.output


def test_probe_proxy_key_passes_when_provisioned(monkeypatch):
    """CLI-7: the proxy-key probe passes when a real key resolves."""
    from sanctum_cli.commands import council

    monkeypatch.setattr(council, "proxy_key_provisioned", lambda: True)
    res = st.probe_proxy_key()
    assert res.passed is True
    assert "provisioned" in res.detail


def test_probe_proxy_key_fails_with_fallback_detail_when_unprovisioned(monkeypatch):
    """CLI-7: when the key is unresolved the probe FAILS with a FALLBACK row —
    making the silent-auth failure visible before proxyd enforces."""
    from sanctum_cli.commands import council

    monkeypatch.setattr(council, "proxy_key_provisioned", lambda: False)
    res = st.probe_proxy_key()
    assert res.passed is False
    assert "FALLBACK" in res.detail


def test_proxy_key_probe_is_registered_in_the_fleet():
    """The probe is wired into PROBES so self-test actually runs it."""
    assert any("proxy key" in p.name.lower() for p in st.PROBES)


def test_probe_node_identity_haus_tier_requires_foundation_node(monkeypatch):
    from pathlib import Path

    from sanctum_cli.commands import haus_cmd

    monkeypatch.setattr(st, "_haus_tier_installed", lambda: True)
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)
    monkeypatch.setattr(Path, "is_file", lambda self: str(self) == "/usr/local/bin/node")
    monkeypatch.setattr(
        st,
        "_codesign_check",
        lambda _p: (True, True, "TeamIdentifier=HX7739G8FX"),
    )
    ok = st.probe_node_identity()
    assert ok.passed is True
    assert "HX7739G8FX" in ok.detail

    # Non-Foundation node fails on haus tier
    monkeypatch.setattr(st, "_codesign_check", lambda _p: (False, True, "Signature=adhoc"))
    bad = st.probe_node_identity()
    assert bad.passed is False

    # Missing /usr/local/bin/node fails on haus tier
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    missing = st.probe_node_identity()
    assert missing.passed is False


def test_probe_node_identity_cli_only_allows_homebrew_or_na(monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(st, "_haus_tier_installed", lambda: False)
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: str(self) == "/opt/homebrew/bin/node",
    )
    monkeypatch.setattr(st, "_codesign_check", lambda _p: (False, True, "Signature=adhoc"))
    brew_res = st.probe_node_identity()
    assert brew_res.passed is True
    assert brew_res.not_applicable is False
    assert "/opt/homebrew/bin/node" in brew_res.detail

    # Absent node on CLI-only tier -> n/a (not fail)
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    monkeypatch.setattr(st.shutil, "which", lambda _name: None)
    na_res = st.probe_node_identity()
    assert na_res.passed is True
    assert na_res.not_applicable is True


def test_node_is_optional_after_the_public_install(monkeypatch):
    from pathlib import Path

    from sanctum_cli.commands import haus_cmd
    from sanctum_cli.commands import yoda as yoda_cmd

    there = {"rust-suite.json"}
    monkeypatch.setattr(st, "_haus_tier_installed", lambda: True)
    monkeypatch.setattr(Path, "is_file", lambda self: self.name in there)
    monkeypatch.setattr(st.shutil, "which", lambda _name: None)
    monkeypatch.setattr(st, "_codesign_check", lambda _p: (False, True, "Signature=adhoc"))

    res = st.probe_node_identity()
    assert res.passed is True, res.detail
    assert res.not_applicable is True

    # Yoda on Signal runs on Node, and its setup installs the Homebrew build.
    monkeypatch.setattr(yoda_cmd, "is_yoda_signal_installed", lambda: True)
    res = st.probe_node_identity()
    assert res.passed is False
    assert "brew install node" in res.detail
    there.add("node")
    assert st.probe_node_identity().passed is True

    # The operator's own hub stays strict, also when it has a state file of the suite.
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)
    assert st.probe_node_identity().passed is False


def test_after_an_uninstall_each_red_line_names_the_install(monkeypatch, tmp_path):
    """The settings stay, and they say hub. What the suite does not need stays optional."""
    from pathlib import Path

    settings = Path.home() / ".sanctum/instance.yaml"
    settings.write_text("instance:\n  name: Mac\n  slug: mac\n  role: hub\n", encoding="utf-8")
    real = Path.is_file  # the Mac that runs the tests can have a Node and services of its own
    monkeypatch.setattr(Path, "is_file", lambda self: self.is_relative_to(tmp_path) and real(self))

    results = {p.name: p.check() for p in st.PROBES if p.name != "network reachability"}
    red = {name: result.detail for name, result in results.items() if not result.passed}
    assert list(red) == [
        "Yoda cathedral (:1337)",
        "Coder cathedral (:3301)",
        "proxyd routing (:4040)",
        "proxy key provisioned",
        "Force Flow (:4077)",
        "background services",
        "chitti samskara (:2188)",
        "R2D2 supervisor heartbeat",
    ]
    for said in red.values():
        assert "`sanctum haus install`" in said
        assert "haus start" not in said


def test_probe_r2d2_heartbeat_attaches_ipc_bearer_token(monkeypatch, tmp_path):
    """chitti enforces control-plane IPC Bearer auth; probe_r2d2_heartbeat sends it."""
    secrets_dir = tmp_path / ".sanctum" / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "control-plane-ipc.token").write_text("test-ipc-tok\n", encoding="utf-8")
    monkeypatch.delenv("SANCTUM_CONTROL_PLANE_IPC_TOKEN", raising=False)
    monkeypatch.setattr(st.Path, "home", lambda: tmp_path)

    seen_auth: list[str | None] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self) -> bytes:
            return json.dumps({"actions": [{"attempts": 5, "success_rate": 1.0}]}).encode()

    def _fake_urlopen(req, timeout=2.5):
        seen_auth.append(req.get_header("Authorization"))
        return _FakeResp()

    monkeypatch.setattr(st.urllib.request, "urlopen", _fake_urlopen)
    res = st.probe_r2d2_heartbeat()
    assert res.passed is True
    assert "attempts=5" in res.detail
    assert seen_auth == ["Bearer test-ipc-tok"]
