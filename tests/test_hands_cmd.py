"""Unit and Unix-domain-socket integration tests for ``sanctum hands`` (Door 2)."""

from __future__ import annotations

import json
import os
import socket
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import hands_client
from sanctum_cli.cli import app
from sanctum_cli.errors import LocalError, ProviderError

runner = CliRunner()


class _FakeHandsUdsServer:
    """Minimal POSIX AF_UNIX HTTP server mimicking Sanctum Hands."""

    def __init__(self, sock_path: Path, expected_token: str) -> None:
        self.sock_path = sock_path
        self.expected_token = expected_token
        self.armed = False
        self.target_bundle = "com.apple.dt.Xcode"
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock_path.unlink(missing_ok=True)
        self._sock.bind(str(self.sock_path))
        self.sock_path.chmod(0o600)
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()
        self.sock_path.unlink(missing_ok=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        raw = b""
        conn.settimeout(1.0)
        while b"\r\n\r\n" not in raw:
            chunk = conn.recv(4096)
            if not chunk:
                break
            raw += chunk
        if b"\r\n\r\n" not in raw:
            return
        head, body = raw.split(b"\r\n\r\n", 1)
        lines = head.decode("utf-8", errors="replace").split("\r\n")
        method, path, *_ = lines[0].split(" ")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        cl = int(headers.get("content-length", "0") or "0")
        while len(body) < cl:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
        req_json = json.loads(body.decode("utf-8")) if body else {}
        self.requests.append((method, path, req_json))

        if method == "GET" and path == "/health":
            payload: dict[str, Any] = {
                "status": "ok",
                "bundle_id": "haus.sanctum.hands",
                "transport": "unix_domain_socket",
                "policy_sha256": "abc123def4567890",
                "ax_trusted": True,
                "lease_state": "armed" if self.armed else "locked",
                "remaining_seconds": 55 if self.armed else 0,
            }
            if self.armed:
                payload["active_lease"] = {
                    "lease_id": "lease-1",
                    "target_bundle": self.target_bundle,
                    "target_pid": 4242,
                    "target_cdhash_prefix": "deadbeef12345678",
                    "remaining_seconds": 55,
                }
            self._send(conn, 200, payload)
            return

        if headers.get("authorization") != f"Bearer {self.expected_token}":
            self._send(conn, 401, {"error": "caller_unauthorized"})
            return

        if method == "POST" and path == "/hands/arm":
            bundle = req_json.get("bundle_id")
            if bundle == "com.apple.systempreferences":
                self._send(conn, 403, {"error": "denylisted_bundle"})
                return
            self.armed = True
            self.target_bundle = str(bundle or "com.apple.dt.Xcode")
            self._send(
                conn,
                200,
                {
                    "ok": True,
                    "lease_id": "lease-1",
                    "target_bundle": bundle,
                    "target_pid": 4242,
                    "ttl_seconds": req_json.get("ttl_seconds", 60),
                },
            )
            return

        if method == "POST" and path == "/hands/disarm":
            self.armed = False
            self._send(conn, 200, {"ok": True, "lease_state": "revoked"})
            return

        if method == "POST" and path == "/hands/tree":
            if not self.armed:
                self._send(conn, 403, {"error": "lease_required"})
                return
            self._send(
                conn,
                200,
                {
                    "ok": True,
                    "lease_id": "lease-1",
                    "target_bundle": "com.apple.dt.Xcode",
                    "target_pid": 4242,
                    "nodes": [{"ref": "e1", "role": "AXButton", "title": "Build"}],
                },
            )
            return

        if method == "POST" and path == "/hands/act":
            if not self.armed:
                self._send(conn, 403, {"error": "lease_required"})
                return
            self._send(conn, 200, {"ok": True, "lease_id": "lease-1", "detail": "clicked e1"})
            return

        self._send(conn, 404, {"error": "not_found"})

    @staticmethod
    def _send(conn: socket.socket, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode()
        resp = (
            f"HTTP/1.1 {code} OK\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode() + raw
        conn.sendall(resp)


@pytest.fixture()
def fake_hands(tmp_path: Path) -> tuple[Path, Path, _FakeHandsUdsServer]:
    # macOS sun_path limit is 104 bytes; keep socket under /tmp.
    sock_path = Path(f"/tmp/sh-cli-{os.getpid()}-{uuid.uuid4().hex[:6]}.sock")
    token_path = tmp_path / "hands.token"
    token = "a" * 64
    token_path.write_text(token + "\n", encoding="utf-8")
    token_path.chmod(0o600)
    srv = _FakeHandsUdsServer(sock_path, token)
    srv.start()
    try:
        yield sock_path, token_path, srv
    finally:
        srv.stop()


def test_read_token_refuses_world_readable(tmp_path: Path) -> None:
    tok = tmp_path / "bad.token"
    tok.write_text("b" * 64, encoding="utf-8")
    tok.chmod(0o644)
    with pytest.raises(LocalError, match="world-readable"):
        hands_client.read_hands_token(tok)


def test_read_token_refuses_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.token"
    real.write_text("c" * 64, encoding="utf-8")
    real.chmod(0o600)
    link = tmp_path / "link.token"
    link.symlink_to(real)
    with pytest.raises(LocalError, match="not a regular file"):
        hands_client.read_hands_token(link)


def test_uds_lifecycle_arm_tree_act_disarm(
    fake_hands: tuple[Path, Path, _FakeHandsUdsServer],
) -> None:
    sock, tok, _srv = fake_hands

    # 1. Idle status & idle tree refusal
    health = hands_client.hands_health(socket_path=sock)
    assert health["lease_state"] == "locked"
    with pytest.raises(ProviderError, match="lease_required"):
        hands_client.hands_tree(socket_path=sock, token_path=tok)

    # 2. Denylisted System Settings refused
    with pytest.raises(ProviderError, match="denylisted_bundle"):
        hands_client.hands_arm("com.apple.systempreferences", socket_path=sock, token_path=tok)

    # 3. Arm allowlisted app -> tree -> act -> disarm
    armed = hands_client.hands_arm("com.apple.dt.Xcode", ttl_seconds=45, socket_path=sock, token_path=tok)
    assert armed["lease_id"] == "lease-1"
    tree = hands_client.hands_tree(socket_path=sock, token_path=tok)
    assert tree["nodes"][0]["ref"] == "e1"
    act = hands_client.hands_act("e1", "click", socket_path=sock, token_path=tok)
    assert act["detail"] == "clicked e1"
    disarmed = hands_client.hands_disarm(socket_path=sock, token_path=tok)
    assert disarmed["lease_state"] == "revoked"


def test_cli_doctor_status_and_kill_dry_run(
    fake_hands: tuple[Path, Path, _FakeHandsUdsServer],
) -> None:
    sock, tok, _srv = fake_hands

    doc = runner.invoke(
        app,
        ["hands", "doctor", "--socket", str(sock), "--token-file", str(tok), "--json"],
    )
    assert doc.exit_code == 0, doc.output
    data = json.loads(doc.output)
    assert data["daemon_reachable"] is True
    assert data["socket_mode_safe"] is True
    assert data["token_ok"] is True

    kill = runner.invoke(
        app,
        ["hands", "kill", "--dry-run", "--socket", str(sock), "--json"],
    )
    assert kill.exit_code == 0, kill.output
    kdata = json.loads(kill.output)
    assert kdata["dry_run"] is True
    assert any("tccutil reset Accessibility haus.sanctum.hands" in s["command"] for s in kdata["steps"])


def test_hands_audit_filters_refusals(tmp_path: Path) -> None:
    log_path = tmp_path / "hands-audit.jsonl"
    rows = [
        {
            "ts": "2026-12-13T21:00:00Z",
            "action": "arm",
            "targetBundle": "com.apple.dt.Xcode",
            "decision": "allow",
            "policySha256": "abc123456789",
        },
        {
            "ts": "2026-12-13T21:00:05Z",
            "action": "arm",
            "targetBundle": "com.apple.Safari",
            "decision": "deny:not_allowlisted",
            "policySha256": "abc123456789",
        },
    ]
    log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    all_res = runner.invoke(app, ["hands", "audit", "--audit-log", str(log_path), "--json"])
    assert all_res.exit_code == 0, all_res.output
    assert len(json.loads(all_res.output)) == 2

    ref_res = runner.invoke(
        app, ["hands", "audit", "--refusals", "--audit-log", str(log_path), "--json"]
    )
    assert ref_res.exit_code == 0, ref_res.output
    parsed = json.loads(ref_res.output)
    assert len(parsed) == 1
    assert parsed[0]["decision"] == "deny:not_allowlisted"


def test_hands_arm_passes_exact_host_and_safari_flag_toggle(
    fake_hands: tuple[Path, Path, _FakeHandsUdsServer],
    tmp_path: Path,
) -> None:
    sock, tok, srv = fake_hands
    res = runner.invoke(
        app,
        [
            "hands",
            "arm",
            "com.apple.Safari",
            "--host",
            "developer.apple.com",
            "--ttl",
            "90",
            "--socket",
            str(sock),
            "--token-file",
            str(tok),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    arm_calls = [req for m, p, req in srv.requests if m == "POST" and p == "/hands/arm"]
    assert arm_calls[-1]["host"] == "developer.apple.com"
    assert arm_calls[-1]["bundle_id"] == "com.apple.Safari"

    flag = tmp_path / "hands-disable-safari"
    off = runner.invoke(app, ["hands", "safari-off", "--flag-path", str(flag), "--json"])
    assert off.exit_code == 0, off.output
    assert flag.exists()
    assert json.loads(off.output)["safari_enabled"] is False

    on = runner.invoke(app, ["hands", "safari-on", "--flag-path", str(flag), "--json"])
    assert on.exit_code == 0, on.output
    assert not flag.exists()
    assert json.loads(on.output)["safari_enabled"] is True


def test_hands_arm_passes_exact_chat_and_whatsapp_flag_toggle(
    fake_hands: tuple[Path, Path, _FakeHandsUdsServer],
    tmp_path: Path,
) -> None:
    sock, tok, srv = fake_hands
    res = runner.invoke(
        app,
        [
            "hands",
            "arm",
            "net.whatsapp.WhatsApp",
            "--chat",
            "ShapesXR Board",
            "--ttl",
            "90",
            "--socket",
            str(sock),
            "--token-file",
            str(tok),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    arm_calls = [req for m, p, req in srv.requests if m == "POST" and p == "/hands/arm"]
    assert arm_calls[-1]["chat"] == "ShapesXR Board"
    assert arm_calls[-1]["bundle_id"] == "net.whatsapp.WhatsApp"

    flag = tmp_path / "hands-disable-whatsapp"
    off = runner.invoke(app, ["hands", "whatsapp-off", "--flag-path", str(flag), "--json"])
    assert off.exit_code == 0, off.output
    assert flag.exists()
    assert json.loads(off.output)["whatsapp_enabled"] is False

    on = runner.invoke(app, ["hands", "whatsapp-on", "--flag-path", str(flag), "--json"])
    assert on.exit_code == 0, on.output
    assert not flag.exists()
    assert json.loads(on.output)["whatsapp_enabled"] is True

    assert "--chat" in hands_client._fix_hint_for_error("chat_target_required")
    assert "revoked" in hands_client._fix_hint_for_error("chat_target_mismatch")
    assert "whatsapp-on" in hands_client._fix_hint_for_error("whatsapp_disabled_by_flag")


def test_default_socket_path_prefers_isolated_hands_dir_with_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("SANCTUM_HANDS_SOCKET", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    preferred = tmp_path / ".sanctum" / "run" / "hands" / "sanctum-hands.sock"
    legacy = tmp_path / ".sanctum" / "run" / "sanctum-hands.sock"

    # Neither exists yet -> returns new isolated preferred path
    assert hands_client.default_socket_path() == preferred

    # Legacy exists (pre-upgrade) -> falls back seamlessly without breaking CLI
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("", encoding="utf-8")
    assert hands_client.default_socket_path() == legacy

    # Preferred exists (post-upgrade) -> prefers isolated hands dir
    preferred.parent.mkdir(parents=True, exist_ok=True)
    preferred.write_text("", encoding="utf-8")
    assert hands_client.default_socket_path() == preferred


def test_hands_act_enforces_lean4_turing_gate_on_whatsapp_and_mail(
    fake_hands: tuple[Path, Path, _FakeHandsUdsServer],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_crm = tmp_path / "fake-sanctum-crm"
    fake_crm.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "text = sys.stdin.read()\n"
        "bad = ('—' in text) or ('leverage' in text.lower()) or ('**' in text)\n"
        "if bad:\n"
        "    print(json.dumps({'ok': False, 'error': 'score 55/100; flags=em_dash'}))\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'ok': True, 'total_fidelity': 96, 'lean_kernel_verified': True}))\n",
        encoding="utf-8",
    )
    fake_crm.chmod(0o755)
    monkeypatch.setenv("SANCTUM_CRM_BIN", str(fake_crm))
    sock, tok, srv = fake_hands
    hands_client.hands_arm(
        "net.whatsapp.WhatsApp",
        chat="ShapesXR Board",
        socket_path=sock,
        token_path=tok,
    )
    # Failing AI slop / em dash / chat memo must be refused BEFORE hitting /hands/act
    with pytest.raises(hands_client.UserError, match=r"Blocked by Lean 4 VOICE\.md Turing Gate"):
        hands_client.hands_act(
            "e1",
            "set_value",
            value="1. **Great discussion!** — let's leverage synergy 🚀",
            socket_path=sock,
            token_path=tok,
        )
    assert not any(p == "/hands/act" for _, p, _ in srv.requests)

    # Authentic concise WhatsApp message passes Lean 4 Turing Gate and reaches /hands/act
    res = hands_client.hands_act(
        "e1",
        "set_value",
        value="Hey Inga, makes sense to me, let's hold numbers until after lunch.",
        socket_path=sock,
        token_path=tok,
    )
    assert res["ok"] is True
    assert any(p == "/hands/act" for _, p, _ in srv.requests)


def test_without_the_program_it_says_so() -> None:
    """It named a script of a private repository."""
    res = runner.invoke(app, ["hands", "arm", "com.apple.Notes"])
    assert res.exit_code != 0
    text = " ".join(res.output.split())
    assert "which is not in the download yet" in text
    assert "install-hands.sh" not in text
