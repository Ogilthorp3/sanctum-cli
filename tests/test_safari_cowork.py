"""Unit and adversarial tests for Sanctum Safari Co-Work (``sanctum safari``)."""

from __future__ import annotations

import json
import stat
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import safari_cowork
from sanctum_cli.cli import app
from sanctum_cli.errors import LocalError, NetworkError, UserError

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _make_node(
    node: str,
    *,
    is_local: bool = False,
    reachable: bool = True,
    width: int = 3024,
    height: int = 1964,
    display_name: str = "Built-in Liquid Retina XDR",
    locked: bool | None = False,
    tb5_connected: bool = False,
    same_lan: bool = False,
    safari_running: bool = True,
    safari_js_ready: bool = True,
    safari_tabs: int = 3,
    ssh_host: str | None = None,
) -> safari_cowork.ScreenNode:
    disp = (
        safari_cowork.DisplayInfo(
            name=display_name,
            width=width,
            height=height,
            pixels=width * height,
            main=True,
            online=True,
        )
        if width and height
        else None
    )
    return safari_cowork.ScreenNode(
        node=node,
        ssh_host=None if is_local else (ssh_host or f"operator@{node}"),
        is_local=is_local,
        reachable=reachable,
        display=disp,
        locked=locked,
        tb5_connected=tb5_connected,
        same_lan=same_lan,
        lan_subnets=["10.0.0.0/24"] if (is_local or same_lan) else [],
        safari_running=safari_running,
        safari_js_ready=safari_js_ready,
        safari_tabs=safari_tabs,
    )


def test_parse_displays_json_prettifies_builtin_and_picks_largest() -> None:
    raw = json.dumps(
        {
            "SPDisplaysDataType": [
                {
                    "spdisplays_ndrvs": [
                        {
                            "_name": "Offline Monitor",
                            "_spdisplays_pixels": "7680 x 4320",
                            "spdisplays_online": "spdisplays_no",
                        },
                        {
                            "_name": "Color LCD",
                            "_spdisplays_pixels": "3024 x 1964",
                            "spdisplays_display_type": "spdisplays_built-in-liquid-retina-xdr",
                            "spdisplays_online": "spdisplays_yes",
                            "spdisplays_main": "spdisplays_yes",
                        },
                        {
                            "_name": "Pro Display XDR",
                            "_spdisplays_pixels": "6016 x 3384",
                            "spdisplays_display_type": "spdisplays_2dbacklitlcd",
                            "spdisplays_online": "spdisplays_yes",
                            "spdisplays_main": "spdisplays_no",
                        },
                    ]
                }
            ]
        }
    )
    displays = safari_cowork.parse_displays_json(raw)
    assert len(displays) == 2
    assert displays[0].name == "Pro Display XDR"
    assert displays[0].pixels == 6016 * 3384
    assert displays[0].megapixels == 20.4
    assert displays[1].name == "Built-in Liquid Retina XDR"
    assert displays[1].pixels == 3024 * 1964


def test_parse_network_signals_separates_tb5_lan_and_tailscale() -> None:
    ifconfig_dump = """\
lo0: flags=8049<UP,LOOPBACK,RUNNING>
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING>
\tinet 10.0.0.227 netmask 0xffffff00 broadcast 10.0.0.255
\tstatus: active
utun4: flags=8051<UP,POINTOPOINT,RUNNING>
\tinet 100.64.0.5 --> 100.64.0.5 netmask 0xffffffff
bridge0: flags=8863<UP,BROADCAST,SMART,RUNNING>
\tinet 10.0.5.2 netmask 0xffffff00 broadcast 10.0.5.255
\tstatus: active
"""
    tb5_up, lans = safari_cowork.parse_network_signals(ifconfig_dump)
    assert tb5_up is True
    assert lans == ["10.0.0.0/24"]

    # Inactive bridge0 must not report TB5 active
    inactive_tb5, lans2 = safari_cowork.parse_network_signals(
        ifconfig_dump.replace("status: active\n", "status: inactive\n")
    )
    assert inactive_tb5 is False
    assert lans2 == ["10.0.0.0/24"]


def test_pick_best_screen_promotes_tb5_xdr_even_when_idle_locked() -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964, locked=False)
    hub = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=True,
        same_lan=True,
        locked=True,
    )
    choice = safari_cowork.pick_best_screen([laptop, hub])
    assert choice.chosen.node == "hub"
    assert "tb5+lan" in choice.reason
    assert "3.4x" in choice.reason


def test_pick_best_screen_refuses_remote_tailnet_when_on_the_road() -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964, locked=False)
    hub = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=False,
        same_lan=False,
        locked=False,
    )
    choice = safari_cowork.pick_best_screen([laptop, hub])
    assert choice.chosen.node == "mbp"
    assert "not co-located" in choice.reason


def test_pick_best_screen_refuses_locked_lan_only_peer_but_accepts_unlocked() -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964, locked=False)
    hub_locked = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=False,
        same_lan=True,
        locked=True,
    )
    assert safari_cowork.pick_best_screen([laptop, hub_locked]).chosen.node == "mbp"

    hub_unlocked = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=False,
        same_lan=True,
        locked=False,
    )
    assert safari_cowork.pick_best_screen([laptop, hub_unlocked]).chosen.node == "hub"


def test_pick_best_screen_ignores_headless_peer() -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964)
    satellite = _make_node("satellite", width=0, height=0, same_lan=True, locked=False)
    assert safari_cowork.pick_best_screen([laptop, satellite]).chosen.node == "mbp"


def test_validate_cowork_url_and_node_reject_injection() -> None:
    assert (
        safari_cowork.validate_cowork_url("https://sanctum.run/preview/ab/")
        == "https://sanctum.run/preview/ab/"
    )
    for bad_url in (
        "",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pass@sanctum.run/",
        "https://sanctum.run/\nwhoami",
        "not-a-url",
    ):
        with pytest.raises(UserError):
            safari_cowork.validate_cowork_url(bad_url)

    for bad_node in ("-oProxyCommand=id", "hub;rm -rf /", "evil host", "../hub"):
        with pytest.raises(UserError):
            safari_cowork.validate_node_name(bad_node)


def test_resolve_ssh_target_requires_declared_roster_node() -> None:
    roster = {"hub": {"tailscale_name": "hub", "ssh_user": "operator"}}
    assert safari_cowork.resolve_ssh_target("hub", roster) == "operator@hub"
    with pytest.raises(UserError):
        safari_cowork.resolve_ssh_target("rogue-host", roster)
    with pytest.raises(UserError):
        safari_cowork.resolve_ssh_target("bad", {"bad": {"host": "-oProxyCommand=id"}})


def test_state_and_audit_enforce_0600_and_refuse_symlinks(tmp_path: Path) -> None:
    state_file = tmp_path / "safari-cowork.json"
    st = safari_cowork.CoworkSessionState(
        node="hub",
        ssh_host="operator@hub",
        window=1,
        tab=11,
        url="https://sanctum.run/preview/ab/",
        title="A/B Studio",
        display="Pro Display XDR (6016x3384, 20.4 MP)",
        colocation="tb5+lan",
        source_node="mbp",
        source_window=1,
        source_tab=5,
        pinned_at="2026-12-17T18:00:00Z",
        updated_at="2026-12-17T18:00:00Z",
    )
    safari_cowork.save_cowork_state(st, state_path=state_file)
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    loaded = safari_cowork.load_cowork_state(state_path=state_file)
    assert loaded == st

    # Refuse symlink overwrite
    link_state = tmp_path / "evil-link.json"
    link_state.symlink_to(state_file)
    with pytest.raises(LocalError):
        safari_cowork.save_cowork_state(st, state_path=link_state)

    # Audit log 0600 + symlink refusal
    audit_file = tmp_path / "audit.jsonl"
    safari_cowork.append_cowork_audit(action="cast", node="hub", ok=True, audit_log=audit_file)
    assert stat.S_IMODE(audit_file.stat().st_mode) == 0o600
    link_audit = tmp_path / "evil-audit.jsonl"
    link_audit.symlink_to(audit_file)
    with pytest.raises(LocalError):
        safari_cowork.append_cowork_audit(action="cast", node="hub", ok=True, audit_log=link_audit)


def test_cast_eval_js_and_pull_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_file = tmp_path / "safari-cowork.json"
    audit_file = tmp_path / "audit.jsonl"
    node_id_file = tmp_path / ".node_id"
    node_id_file.write_text("mbp\n", encoding="utf-8")
    inst_file = tmp_path / "instance.yaml"
    inst_file.write_text(
        "nodes:\n  mbp:\n    tailscale_name: mbp\n  hub:\n    tailscale_name: hub\n    ssh_user: operator\n",
        encoding="utf-8",
    )

    laptop = _make_node("mbp", is_local=True, width=3024, height=1964)
    hub = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=True,
        same_lan=True,
    )
    monkeypatch.setattr(safari_cowork, "probe_screens", lambda **_kw: [laptop, hub])

    calls: list[tuple[bool, str | None, str, dict[str, Any]]] = []

    def fake_driver(
        *,
        is_local: bool,
        ssh_host: str | None,
        op: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        del timeout
        p = payload or {}
        calls.append((is_local, ssh_host, op, p))
        if op == "active_tab":
            return {
                "ok": True,
                "window": 1,
                "tab": 5 if is_local else 11,
                "title": "Design Studio",
                "url": "https://sanctum.run/preview/ab/",
            }
        if op == "open":
            return {
                "ok": True,
                "window": 1,
                "tab": 11 if not is_local else 6,
                "title": "Design Studio",
                "url": p["url"],
                "reused": False,
            }
        if op == "close_tab":
            return {"ok": True, "closed": True}
        if op == "js":
            return {"ok": True, "window": p["window"], "tab": p["tab"], "result": "Session Live"}
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr(safari_cowork, "run_safari_driver", fake_driver)

    # 1. Cast active local tab with --move
    res = safari_cowork.cast_session(
        move=True,
        state_path=state_file,
        audit_log=audit_file,
        instance_path=inst_file,
        node_id_path=node_id_file,
    )
    assert res["ok"] is True
    assert res["state"]["node"] == "hub"
    assert res["state"]["tab"] == 11
    assert res["source_closed"] is True

    # 2. Eval JS transparently routes to pinned remote hub tab 11 without logging secret JS
    secret_js = "document.querySelector('#secret-field').value = 'TOP-SECRET-TOKEN'"
    js_res = safari_cowork.eval_js(
        secret_js,
        state_path=state_file,
        audit_log=audit_file,
        instance_path=inst_file,
        node_id_path=node_id_file,
    )
    assert js_res["node"] == "hub"
    assert js_res["tab"] == 11
    assert js_res["result"] == "Session Live"
    audit_text = audit_file.read_text(encoding="utf-8")
    assert "TOP-SECRET-TOKEN" not in audit_text
    assert "sha256_16" in audit_text

    # 3. Pull session back to local mbp
    pull_res = safari_cowork.pull_session(
        close_remote=True,
        state_path=state_file,
        audit_log=audit_file,
        node_id_path=node_id_file,
    )
    assert pull_res["ok"] is True
    assert pull_res["from_node"] == "hub"
    assert pull_res["remote_closed"] is True
    assert pull_res["state"]["node"] == "mbp"


def test_cast_fails_cleanly_when_explicit_node_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964)
    offline = _make_node("hub", reachable=False, width=0, height=0)
    monkeypatch.setattr(safari_cowork, "probe_screens", lambda **_kw: [laptop, offline])
    with pytest.raises(NetworkError):
        safari_cowork.cast_session(url="https://sanctum.run/", to="hub")


def test_cli_screens_and_status_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    laptop = _make_node("mbp", is_local=True, width=3024, height=1964)
    hub = _make_node(
        "hub",
        width=6016,
        height=3384,
        display_name="Pro Display XDR",
        tb5_connected=True,
        same_lan=True,
    )
    monkeypatch.setattr(safari_cowork, "probe_screens", lambda **_kw: [laptop, hub])
    monkeypatch.setattr(safari_cowork, "default_state_path", lambda: tmp_path / "none.json")
    monkeypatch.setattr(safari_cowork, "local_node_id", lambda *_a, **_kw: "mbp")

    r_screens = runner.invoke(app, ["safari", "screens", "--json"])
    assert r_screens.exit_code == 0, r_screens.output
    data = json.loads(r_screens.output)
    assert data["chosen"] == "hub"
    assert data["colocation"] == "tb5+lan"

    r_status = runner.invoke(app, ["safari", "status", "--json"])
    assert r_status.exit_code == 0, r_status.output
    st_data = json.loads(r_status.output)
    assert st_data["pinned"] is False
    assert st_data["local_node"] == "mbp"


def test_remote_driver_uses_controlpath_none_and_base64_shell_safe_cmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeProc:
        returncode = 0
        stdout = '{"ok": true, "window": 1, "tab": 2, "result": "2"}\n'
        stderr = ""

    def fake_run(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return _FakeProc()

    monkeypatch.setattr(safari_cowork.subprocess, "run", fake_run)
    res = safari_cowork.run_safari_driver(
        is_local=False,
        ssh_host="operator@hub",
        op="js",
        payload={"expr": "document.querySelector('a[href=\"foo\"]').textContent", "window": 1, "tab": 2},
    )
    assert res["result"] == "2"
    cmd = captured["cmd"]
    assert "ControlPath=none" in cmd
    assert "ControlMaster=no" in cmd
    # Remote command string must contain zero newlines and keep JS strictly on stdin
    assert "\n" not in cmd[-1]
    assert "base64.b64decode" in cmd[-1]
    assert "document.querySelector" not in cmd[-1]
    assert "document.querySelector" in str(captured["input"])
