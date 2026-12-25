"""CLI tests for the ``sanctum tailnet`` group.

Every impure boundary in ``commands.tailnet`` is a module-level seam; these tests
patch those seams (never a live tailscale/API/keychain) and assert on the command
behaviour. The load-bearing safety assertion is that ``apply`` WITHOUT ``--apply``
fires the non-mutating validate but NEVER the mutating push.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from sanctum_cli import config, keychain
from sanctum_cli.cli import app
from sanctum_cli.commands import crypto_cmd, node, tailnet
from sanctum_cli.net.tailnet import (
    AclDrift,
    CredState,
    PeerReach,
    SpineState,
    TrifectaState,
)

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()

_MOD = "sanctum_cli.commands.tailnet"


class _Api:
    """Recording stub for ``_api_request``: logs (method, path), returns canned
    responses (default 200/``{}``)."""

    def __init__(self, responses: dict[tuple[str, str], tuple[int, str]] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.responses = responses or {}

    def __call__(
        self,
        method: str,
        path: str,
        token: str,
        *,
        body: str | None = None,
        content_type: str | None = None,
        accept: str | None = None,
    ) -> tuple[int, str]:
        self.calls.append((method, path))
        return self.responses.get((method, path), (200, "{}"))


# ─── doctor ───────────────────────────────────────────────────────────


def test_doctor_renders_degraded_pane_with_acl_gap() -> None:
    with (
        patch(f"{_MOD}._resolve_peer", return_value="alice-mbp"),
        patch(f"{_MOD}._probe_spine", return_value=SpineState(True, "tailnet-abc.ts.net")),
        patch(f"{_MOD}._probe_peer", return_value=PeerReach("alice-mbp", True, False)),
        patch(f"{_MOD}._probe_cred", return_value=CredState(401, "keychain api-key")),
        patch(f"{_MOD}._probe_drift", return_value=AclDrift(None, "no cred")),
        patch(f"{_MOD}._probe_trifecta", return_value=TrifectaState(False, None, False)),
    ):
        result = runner.invoke(app, ["tailnet", "doctor"])
    assert result.exit_code == 0, result.stdout
    assert "DEGRADED" in result.stdout
    assert "ACL gap" in result.stdout


def test_doctor_json_all_green() -> None:
    with (
        patch(f"{_MOD}._resolve_peer", return_value="alice-mbp"),
        patch(f"{_MOD}._probe_spine", return_value=SpineState(True, "")),
        patch(f"{_MOD}._probe_peer", return_value=PeerReach("alice-mbp", True, True)),
        patch(f"{_MOD}._probe_cred", return_value=CredState(200, "keychain oauth")),
        patch(f"{_MOD}._probe_drift", return_value=AclDrift(True, "matches")),
        patch(f"{_MOD}._probe_trifecta", return_value=TrifectaState(True, None, True)),
    ):
        result = runner.invoke(app, ["tailnet", "doctor", "--json"])
    assert result.exit_code == 0, result.stdout
    data = json.loads(result.stdout)
    assert data["overall"] == "GREEN"
    assert len(data["rows"]) == 5


def test_doctor_without_configured_peer_marks_peer_unknown() -> None:
    with (
        patch(f"{_MOD}._resolve_peer", return_value=None),
        patch(f"{_MOD}._probe_spine", return_value=SpineState(True, "")),
        patch(f"{_MOD}._probe_cred", return_value=CredState(200, "keychain oauth")),
        patch(f"{_MOD}._probe_drift", return_value=AclDrift(True, "matches")),
        patch(f"{_MOD}._probe_trifecta", return_value=TrifectaState(True, None, True)),
    ):
        result = runner.invoke(app, ["tailnet", "doctor", "--json"])
    assert result.exit_code == 0, result.stdout
    data = json.loads(result.stdout)
    peer_row = next(r for r in data["rows"] if r["label"] == "Peer reach")
    assert peer_row["status"] == "UNKNOWN"


def test_ssh_defaults_user_to_current_os_user(monkeypatch: pytest.MonkeyPatch) -> None:
    import getpass

    monkeypatch.setattr(getpass, "getuser", lambda: "operator")
    calls: list[tuple[str, str, list[str]]] = []

    def fake_ts_ssh(host: str, user: str, remote: list[str]) -> int:
        calls.append((host, user, remote))
        return 0

    with patch(f"{_MOD}._run_tailscale_ssh", fake_ts_ssh):
        result = runner.invoke(app, ["tailnet", "ssh", "alice-mbp"])
    assert result.exit_code == 0, result.stdout
    assert calls == [("alice-mbp", "operator", [])]


def test_doctor_never_crashes_when_every_probe_fails() -> None:
    """A raising probe degrades its row to UNKNOWN; the pane still renders (exit 0)."""
    boom = MagicMock(side_effect=RuntimeError("probe blew up"))
    with (
        patch(f"{_MOD}._probe_spine", boom),
        patch(f"{_MOD}._probe_peer", boom),
        patch(f"{_MOD}._probe_cred", boom),
        patch(f"{_MOD}._probe_drift", boom),
        patch(f"{_MOD}._probe_trifecta", boom),
    ):
        result = runner.invoke(app, ["tailnet", "doctor"])
    assert result.exit_code == 0, result.stdout
    assert "UNKNOWN" in result.stdout


# ─── doctor: what nobody set up is no fault ───────────────────────────


@pytest.fixture
def new_mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Mac that never had Tailscale. The probes are the real ones."""
    for name in (
        "SANCTUM_TAILNET_PEER",
        "SANCTUM_PROVIDERS_FILE",
        "TS_OAUTH_CLIENT_ID",
        "TS_OAUTH_SECRET",
        "TS_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tailnet, "_ifconfig_text", lambda: "en0:\n\tinet 192.168.1.42 netmask")
    monkeypatch.setattr(tailnet, "_tailscale_bin", lambda: None)
    monkeypatch.setattr(tailnet, "_magicdns_suffix", lambda: "")
    monkeypatch.setattr(tailnet, "_LAUNCH_DAEMONS", tmp_path, raising=False)
    monkeypatch.setattr(tailnet, "_api_request", _Api())
    monkeypatch.setattr(crypto_cmd, "_resolve_tailscale", lambda: None)
    monkeypatch.setattr(keychain, "exists", lambda _account, _service: False)
    return tmp_path


def _doctor(*options: str) -> tuple[str, dict[str, tuple[str, str]]]:
    result = runner.invoke(app, ["tailnet", "doctor", "--json", *options])
    assert result.exit_code == 0, result.output
    data: dict[str, Any] = json.loads(result.stdout)
    return data["overall"], {r["label"]: (r["status"], r["detail"]) for r in data["rows"]}


def test_a_mac_without_tailscale_has_no_fault(new_mac: Path) -> None:
    overall, rows = _doctor()
    assert overall == "NOT SET UP"
    assert len(rows) == 5 and {status for status, _ in rows.values()} == {"NOT_SET_UP"}
    assert rows["Tailnet"][1].endswith("To set it up, run: sanctum setup")

    shown = runner.invoke(app, ["tailnet", "doctor"])
    assert shown.exit_code == 0, shown.output
    assert "Tailnet — NOT SET UP" in shown.stdout and "NOT_SET_UP" not in shown.stdout
    assert "DOWN" not in shown.stdout and "DEGRADED" not in shown.stdout


@pytest.mark.parametrize(
    "trace",
    [
        *("program", "peer", "settings", "policy", "launchd", "api key", "keychain", "custody"),
        *("studio", "100.64.0.9", "studio.tailnet-abc.ts.net"),
    ],
)
def test_a_tailscale_that_was_set_up_and_is_away_is_a_fault(
    new_mac: Path, monkeypatch: pytest.MonkeyPatch, trace: str
) -> None:
    next_step = "sanctum setup"
    match trace:
        case "program":
            monkeypatch.setattr(crypto_cmd, "_resolve_tailscale", lambda: "/a/tailscale")
            next_step = "sudo tailscale up"
        case "peer":
            monkeypatch.setenv("SANCTUM_TAILNET_PEER", "alice-mbp")
        case "settings":
            config.instance_path().write_text("tailnet: {peer: alice-mbp}\n", encoding="utf-8")
        case "policy":
            monkeypatch.setattr(tailnet, "_DEFAULT_ACL_PATH", new_mac / "acl.hujson")
            (new_mac / "acl.hujson").write_text("{}", encoding="utf-8")
        case "launchd":  # an update of Homebrew can take the program away, and this file stays
            (new_mac / "homebrew.mxcl.tailscale.plist").write_text("", encoding="utf-8")
        case "api key":
            monkeypatch.setenv("TS_API_KEY", "a-key")
        case "keychain":
            monkeypatch.setattr(keychain, "exists", lambda _a, name: name.startswith("tailscale-"))
        case "custody":
            providers = new_mac / "providers.yaml"
            providers.write_text("sync_mirrors: {tailscale_oauth_id: {}}\n", encoding="utf-8")
            monkeypatch.setenv("SANCTUM_PROVIDERS_FILE", str(providers))
        case _:  # another Mac, as `sanctum node adopt` writes it
            node.register_node("studio", host=trace, user="alex")
    overall, rows = _doctor()
    assert overall == "DEGRADED"
    assert rows["Tailnet"][0] == "DOWN" and rows["Tailnet"][1].endswith(next_step)


def test_this_mac_and_one_in_the_home_network_need_no_tailnet(new_mac: Path) -> None:
    assert runner.invoke(app, ["node", "ensure-hub"]).exit_code == 0
    node.register_node("studio", host="192.168.1.5", user="alex")
    assert _doctor()[0] == "NOT SET UP"


def test_the_doctor_looks_at_a_peer_that_the_user_names(new_mac: Path) -> None:
    """Also without Tailscale: the user asks about this one."""
    overall, rows = _doctor("--peer", "alice-mbp")
    assert overall == "DEGRADED"
    assert rows["Peer alice-mbp"][0] == "DOWN"


def test_a_credential_that_nobody_made_is_no_fault(
    new_mac: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tailscale works without one. Only the policy of a tailnet needs it."""
    monkeypatch.setattr(tailnet, "_ifconfig_text", lambda: "\tinet 100.64.0.7 netmask")
    overall, rows = _doctor()
    assert overall == "GREEN"
    assert rows["Tailnet"][0] == "OK"
    assert rows["API credential"][0] == rows["Key storage"][0] == "NOT_SET_UP"
    assert "sanctum tailnet creds" in rows["API credential"][1]

    # Somebody made one, and it is gone.
    monkeypatch.setattr(tailnet, "_providers_row_present", lambda: True)
    overall, rows = _doctor()
    assert overall == "DEGRADED"
    assert rows["API credential"][0] == "DOWN" and rows["Key storage"][0] == "ATTENTION"


# ─── the place of the policy ──────────────────────────────────────────


@pytest.mark.parametrize("place", ["none", "settings", "option"])
def test_a_missing_policy_names_its_place_and_how_to_name_another(
    new_mac: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    looked_at = ".sanctum/tailnet/acl.hujson"  # with the other settings of Sanctum
    option: list[str] = []
    if place == "settings":
        looked_at = str(new_mac / "my.hujson")
        config.instance_path().write_text(f"tailnet: {{acl_path: {looked_at}}}", encoding="utf-8")
    if place == "option":
        looked_at = str(new_mac / "other.hujson")
        option = ["--acl", looked_at]
    result = runner.invoke(app, ["tailnet", "apply", *option])
    assert result.exit_code == 4, result.output
    assert f"{looked_at}\n" in result.output
    assert "--acl <path>" in result.output and "tailnet.acl_path in instance.yaml" in result.output

    if place != "option":  # the doctor has no option for it
        monkeypatch.setattr(tailnet, "_ifconfig_text", lambda: "\tinet 100.64.0.7 netmask")
        status, detail = _doctor()[1]["ACL drift"]
        assert status == "UNKNOWN" and f"{looked_at}. " in detail
        assert "tailnet.acl_path in instance.yaml" in detail


# ─── apply ────────────────────────────────────────────────────────────


def test_apply_dry_run_fires_no_push(tmp_path: Path) -> None:
    acl = tmp_path / "acl.hujson"
    acl.write_text('{"acls":[]}', encoding="utf-8")
    api = _Api({("POST", "tailnet/-/acl/validate"): (200, "{}")})
    with (
        patch(f"{_MOD}._resolve_token", return_value=("tok", "test")),
        patch(f"{_MOD}._api_request", api),
    ):
        result = runner.invoke(app, ["tailnet", "apply", "--acl", str(acl)])
    assert result.exit_code == 0, result.stdout
    assert ("POST", "tailnet/-/acl/validate") in api.calls
    assert ("POST", "tailnet/-/acl") not in api.calls  # the mutating push NEVER fired
    assert "dry-run" in result.stdout


def test_apply_pushes_and_verifies(tmp_path: Path) -> None:
    acl = tmp_path / "acl.hujson"
    body = '{"acls":[]}'
    acl.write_text(body, encoding="utf-8")
    api = _Api(
        {
            ("POST", "tailnet/-/acl/validate"): (200, "{}"),
            ("GET", "tailnet/-/acl"): (200, body),  # backup + post-verify re-read
            ("POST", "tailnet/-/acl"): (200, "{}"),
        }
    )
    with (
        patch(f"{_MOD}._resolve_token", return_value=("tok", "test")),
        patch(f"{_MOD}._api_request", api),
    ):
        result = runner.invoke(app, ["tailnet", "apply", "--apply", "--acl", str(acl)])
    assert result.exit_code == 0, result.stdout
    assert ("POST", "tailnet/-/acl") in api.calls  # the push fired
    assert "APPLIED" in result.stdout
    assert "verified" in result.stdout


def test_apply_without_credential_fails(tmp_path: Path) -> None:
    acl = tmp_path / "acl.hujson"
    acl.write_text('{"acls":[]}', encoding="utf-8")
    with patch(f"{_MOD}._resolve_token", return_value=(None, "none")):
        result = runner.invoke(app, ["tailnet", "apply", "--acl", str(acl)])
    assert result.exit_code != 0


def test_apply_fails_validation(tmp_path: Path) -> None:
    acl = tmp_path / "acl.hujson"
    acl.write_text('{"acls":[]}', encoding="utf-8")
    api = _Api({("POST", "tailnet/-/acl/validate"): (400, "bad policy")})
    with (
        patch(f"{_MOD}._resolve_token", return_value=("tok", "test")),
        patch(f"{_MOD}._api_request", api),
    ):
        result = runner.invoke(app, ["tailnet", "apply", "--apply", "--acl", str(acl)])
    assert result.exit_code != 0
    assert ("POST", "tailnet/-/acl") not in api.calls  # never pushed after a failed validate


# ─── creds ────────────────────────────────────────────────────────────


def test_creds_stores_when_both_scopes_present() -> None:
    api = _Api()  # default 200 for both /acl and /devices → both scopes present
    store = MagicMock()
    with (
        patch(f"{_MOD}._open_url"),
        patch(f"{_MOD}._mint_oauth_token", return_value="tok"),
        patch(f"{_MOD}._api_request", api),
        patch(f"{_MOD}._store_creds", store),
    ):
        result = runner.invoke(app, ["tailnet", "creds"], input="my-client-id\nmy-secret\n")
    assert result.exit_code == 0, result.stdout
    store.assert_called_once_with("my-client-id", "my-secret")


def test_creds_refuses_and_stores_nothing_when_scope_missing() -> None:
    api = _Api({("GET", "tailnet/-/devices"): (403, "")})  # devices scope missing
    store = MagicMock()
    with (
        patch(f"{_MOD}._open_url"),
        patch(f"{_MOD}._mint_oauth_token", return_value="tok"),
        patch(f"{_MOD}._api_request", api),
        patch(f"{_MOD}._store_creds", store),
    ):
        result = runner.invoke(app, ["tailnet", "creds"], input="cid\ncsec\n")
    assert result.exit_code != 0
    store.assert_not_called()  # keychain untouched when a scope is missing


def test_creds_fails_when_token_mint_fails() -> None:
    store = MagicMock()
    with (
        patch(f"{_MOD}._open_url"),
        patch(f"{_MOD}._mint_oauth_token", return_value=None),
        patch(f"{_MOD}._store_creds", store),
    ):
        result = runner.invoke(app, ["tailnet", "creds"], input="cid\ncsec\n")
    assert result.exit_code != 0
    store.assert_not_called()


def test_classify_daemon_skew_aligned_and_skewed() -> None:
    from sanctum_cli.net.status import RowStatus
    from sanctum_cli.net.tailnet import classify_daemon_skew

    status_ok, detail_ok = classify_daemon_skew("1.104.2", "1.104.2-te26db7a57")
    assert status_ok == RowStatus.OK
    assert "1.104.2" in detail_ok

    status_skew, detail_skew = classify_daemon_skew("1.104.2", "1.102.5-1-t5fb2a81b0")
    assert status_skew == RowStatus.ATTENTION
    assert "bootout" in detail_skew and "bootstrap" in detail_skew

    status_unk, _ = classify_daemon_skew("", "1.104.2")
    assert status_unk == RowStatus.UNKNOWN
