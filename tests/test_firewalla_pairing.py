"""Firewalla bridge pairing — fail-closed validation + config write.

Military-grade contract: onboarding may declare the bridge "paired" ONLY when
an AUTHENTICATED probe genuinely succeeds. A 401 (wrong token), a 000
(unreachable), or a malformed 200 must NOT be written as enabled — the headline
family feature (curfews) silently does nothing on an unpaired bridge, so a
false "paired" is worse than an honest "not paired".
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import yaml

from sanctum_cli.commands import onboard, screen_time

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _mock_transport(monkeypatch: pytest.MonkeyPatch, *, status: int | None, body: object) -> None:
    """Patch httpx.get to simulate the bridge. status=None → connection error."""

    def fake_get(url, **kwargs):  # type: ignore[no-untyped-def]
        if status is None:
            raise httpx.ConnectError("simulated unreachable")
        req = httpx.Request("GET", url)
        import json as _j

        content = _j.dumps(body).encode() if body is not None else b"not json"
        return httpx.Response(status, request=req, content=content)

    monkeypatch.setattr("httpx.get", fake_get)


def test_pairing_paired_on_authenticated_200(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_transport(monkeypatch, status=200, body=[{"mac": "AA:BB:CC:DD:EE:01", "name": "x"}])
    r = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984", "good-token")
    assert r.state == "paired"
    assert r.ok is True


def test_pairing_fail_closed_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_transport(monkeypatch, status=401, body={"error": "unauthorized"})
    r = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984", "wrong-token")
    assert r.state == "auth_rejected"
    assert r.ok is False


def test_pairing_fail_closed_on_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_transport(monkeypatch, status=None, body=None)
    r = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984", "tok")
    assert r.state == "unreachable"
    assert r.ok is False


def test_pairing_fail_closed_on_malformed_200(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_transport(monkeypatch, status=200, body=None)  # 200 but not JSON
    r = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984", "tok")
    assert r.ok is False
    assert r.state in ("bad_response", "unreachable")


def test_pairing_empty_token_is_unpaired(monkeypatch: pytest.MonkeyPatch) -> None:
    # No probe should even be attempted without a token.
    r = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984", "")
    assert r.ok is False
    assert r.state == "no_token"


def test_set_firewalla_bridge_writes_only_on_paired(tmp_path: Path) -> None:
    inst = tmp_path / "instance.yaml"
    inst.write_text("instance:\n  name: X\n  slug: x\nservices:\n  proxyd:\n    port: 4040\n", encoding="utf-8")
    secrets = tmp_path / "fw-token"
    onboard.set_firewalla_bridge(
        path=inst,
        token="t0ken",
        device_ip="10.0.0.1",
        device_mac="AA:BB:CC:DD:EE:80",
        port=1984,
        token_file=secrets,
    )
    data = yaml.safe_load(inst.read_text(encoding="utf-8"))
    fb = data["services"]["firewalla_bridge"]
    assert fb["enabled"] is True
    assert fb["port"] == 1984
    assert fb["device_ip"] == "10.0.0.1"
    assert fb["device_mac"] == "AA:BB:CC:DD:EE:80"
    assert data["services"]["proxyd"]["port"] == 4040  # sibling untouched
    # token goes to the secrets file (mode 600), never into instance.yaml
    assert "t0ken" not in inst.read_text(encoding="utf-8")
    assert secrets.read_text(encoding="utf-8").strip() == "t0ken"
    assert (secrets.stat().st_mode & 0o777) == 0o600


def test_pairing_rejects_non_http_and_userinfo_and_disables_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_kwargs: list[dict[str, object]] = []

    def fake_get(url, **kwargs):  # type: ignore[no-untyped-def]
        seen_kwargs.append(dict(kwargs))
        req = httpx.Request("GET", url)
        return httpx.Response(200, request=req, json=[])

    monkeypatch.setattr("httpx.get", fake_get)

    for bad_url in ("file:///etc/passwd", "ftp://127.0.0.1:1984", "http://u:p@127.0.0.1:1984"):
        r = screen_time.validate_firewalla_pairing(bad_url, "tok")
        assert r.ok is False
        assert r.state == "bad_response"
    assert seen_kwargs == []

    r_ok = screen_time.validate_firewalla_pairing("http://127.0.0.1:1984/", "tok")
    assert r_ok.ok is True
    assert seen_kwargs == [{"headers": {"Authorization": "Bearer tok"}, "timeout": 10.0, "follow_redirects": False}]


# ── the wizard asks only when a bridge answers ─────────────────────────────────


def _asked(monkeypatch: pytest.MonkeyPatch, *, answers: bool) -> tuple[bool, list[str], str]:
    from sanctum_cli.commands import onboard

    questions: list[str] = []
    monkeypatch.setenv("FIREWALLA_BRIDGE_URL", "http://192.0.2.7:1984")
    monkeypatch.setattr(onboard, "_listens", lambda url: answers and url == "http://192.0.2.7:1984")
    monkeypatch.setattr(
        onboard.Confirm, "ask", staticmethod(lambda text, **k: bool(questions.append(text)))
    )
    with onboard.console.capture() as said:
        paired = onboard._run_firewalla_pairing(yes=False)
    return paired, questions, " ".join(said.get().split())


def test_wizard_does_not_ask_about_a_bridge_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired, questions, said = _asked(monkeypatch, answers=False)
    assert (paired, questions) == (False, [])
    assert "no Firewalla bridge answers at http://192.0.2.7:1984" in said


def test_wizard_asks_when_a_bridge_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    paired, questions, said = _asked(monkeypatch, answers=True)
    assert paired is False
    assert len(questions) == 1
    assert "curfews stay inert" in said
