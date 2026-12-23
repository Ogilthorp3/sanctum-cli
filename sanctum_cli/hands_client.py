"""Door 2 client: Sanctum Hands (``haus.sanctum.hands``) over Unix domain socket.

Talks exclusively over a ``0600`` local ``AF_UNIX`` socket (never TCP), enforces
owner-only token file permissions, and provides an independent kill switch that
never relies on the daemon being responsive.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx

from sanctum_cli.errors import LocalError, NetworkError, ProviderError, SanctumError, UserError

HANDS_BUNDLE_ID = "haus.sanctum.hands"
INSTALLED_APP_PATH = Path("/Library/Application Support/Sanctum/Hands/Sanctum Hands.app")
VALID_ACTIONS = frozenset({"click", "press", "set_value", "focus", "select"})


def default_socket_path() -> Path:
    env = os.environ.get("SANCTUM_HANDS_SOCKET")
    if env:
        return Path(env)
    preferred = Path.home() / ".sanctum" / "run" / "hands" / "sanctum-hands.sock"
    legacy = Path.home() / ".sanctum" / "run" / "sanctum-hands.sock"
    if preferred.exists() or not legacy.exists():
        return preferred
    return legacy


def default_token_path() -> Path:
    env = os.environ.get("SANCTUM_HANDS_TOKEN_FILE")
    return Path(env) if env else Path.home() / ".sanctum" / "secrets" / "sanctum-hands.token"


def default_audit_log_path() -> Path:
    env = os.environ.get("SANCTUM_HANDS_AUDIT_LOG")
    return Path(env) if env else Path.home() / ".openclaw" / "logs" / "sanctum-hands-access.jsonl"


def default_safari_flag_path() -> Path:
    return Path.home() / ".sanctum" / "config" / "hands-disable-safari"


def set_safari_enabled(*, enabled: bool, flag_path: Path | None = None) -> dict[str, Any]:
    """Toggle Mothma's config-flag Safari kill switch without touching code or sudo."""
    path = flag_path or default_safari_flag_path()
    if enabled:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("disabled\n", encoding="utf-8")
        path.chmod(0o600)
    return {"ok": True, "safari_enabled": enabled, "flag_path": str(path)}


def default_whatsapp_flag_path() -> Path:
    return Path.home() / ".sanctum" / "config" / "hands-disable-whatsapp"


def set_whatsapp_enabled(*, enabled: bool, flag_path: Path | None = None) -> dict[str, Any]:
    """Toggle the config-flag WhatsApp kill switch without touching code or sudo."""
    path = flag_path or default_whatsapp_flag_path()
    if enabled:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("disabled\n", encoding="utf-8")
        path.chmod(0o600)
    return {"ok": True, "whatsapp_enabled": enabled, "flag_path": str(path)}


def read_hands_token(token_path: Path | None = None) -> str:
    """Read the local Bearer token, refusing symlinks or world-readable files."""
    path = token_path or default_token_path()
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise LocalError(
            "this command needs the Sanctum Hands program, which is not in the download yet",
            fix=f"with your own copy of it, put its token at {path} (rights 0600)",
        ) from exc

    if not stat.S_ISREG(st.st_mode):
        raise LocalError(
            f"Sanctum Hands token path is not a regular file: {path}",
            fix="Replace symlinks or special files with a 0600 regular token file.",
        )
    if (st.st_mode & 0o004) != 0:
        raise LocalError(
            f"Refusing world-readable token file {path} (mode {oct(stat.S_IMODE(st.st_mode))}).",
            fix=f"Run: chmod 600 {path}",
        )

    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise LocalError(
            f"Sanctum Hands token at {path} is shorter than 32 characters.",
            fix="Regenerate a 32-byte hex token with openssl rand -hex 32.",
        )
    return token


def _uds_request(
    method: str,
    endpoint: str,
    *,
    payload: dict[str, Any] | None = None,
    socket_path: Path | None = None,
    token: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    sock = socket_path or default_socket_path()
    if not sock.exists():
        raise NetworkError(
            f"Sanctum Hands does not run: there is no socket at {sock}",
            fix="start it: launchctl kickstart gui/$(id -u)/haus.sanctum.hands",
        )

    headers: dict[str, str] = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"

    transport = httpx.HTTPTransport(uds=str(sock))
    try:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            resp = client.request(
                method,
                f"http://hands.local{endpoint}",
                headers=headers,
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise NetworkError(
            f"Failed to reach Sanctum Hands over {sock}: {exc}",
            fix="Check launchctl print gui/$(id -u)/haus.sanctum.hands or run sanctum hands doctor.",
        ) from exc

    try:
        data: Any = resp.json()
    except ValueError as exc:
        raise ProviderError(
            f"Sanctum Hands returned non-JSON response (HTTP {resp.status_code})."
        ) from exc

    if not isinstance(data, dict):
        raise ProviderError(f"Unexpected Sanctum Hands response shape (HTTP {resp.status_code}).")

    if resp.status_code >= 400:
        err_code = str(data.get("error") or f"http_{resp.status_code}")
        raise ProviderError(
            f"Sanctum Hands denied {method} {endpoint} (HTTP {resp.status_code}): {err_code}",
            fix=_fix_hint_for_error(err_code),
        )
    return data


def _fix_hint_for_error(code: str) -> str:
    hints = {
        "lease_required": "Arm a Touch ID lease first with: sanctum hands arm <bundle-id>",
        "lease_expired": "Re-arm a fresh Touch ID lease with: sanctum hands arm <bundle-id>",
        "lease_revoked": "Lease was disarmed. Re-arm with: sanctum hands arm <bundle-id>",
        "lease_caller_mismatch": "Only the caller that armed the lease may use it.",
        "denylisted_bundle": "That bundle is permanently denylisted by HandsLaw.lean.",
        "not_allowlisted": "Only compiled signed-identity allowlisted apps may be armed.",
        "target_pid_drift": "Target process changed PID. Re-arm a fresh lease.",
        "target_identity_drift": "Target code signature changed. Re-arm after inspecting the app.",
        "ax_element_pid_escape": "Refused AX element outside the armed target PID.",
        "web_host_required": "Pass --host <exact-https-domain> when arming Safari (e.g. --host developer.apple.com).",
        "web_origin_mismatch": "Active Safari tab origin drifted; lease was revoked. Re-arm with Touch ID on the target page.",
        "safari_chrome_escape": "Safari actions are confined strictly inside AXWebArea (toolbar/tabs/address bar blocked).",
        "safari_disabled_by_flag": "Safari access is disabled by config flag. Run: sanctum hands safari-on",
        "chat_target_required": "Pass --chat <exact-chat-name> when arming WhatsApp (e.g. --chat \"ShapesXR Board\").",
        "chat_target_mismatch": "Active WhatsApp chat did not match armed --chat; lease was revoked. Open that chat and re-arm with Touch ID.",
        "whatsapp_disabled_by_flag": "WhatsApp access is disabled by config flag. Run: sanctum hands whatsapp-on",
        "action_budget_exceeded": "Lease action cap exhausted and revoked. Re-arm with Touch ID if needed.",
        "secure_field_blocked": "Password and secure fields are permanently blocked.",
        "audit_log_unavailable": "Audit log could not be written; Sanctum Hands failed closed.",
        "biometric_denied": "Touch ID prompt was cancelled or rejected.",
        "caller_unauthorized": "Verify ~/.sanctum/secrets/sanctum-hands.token matches the daemon.",
    }
    return hints.get(code, "Run sanctum hands doctor to inspect daemon state and audit log.")


def hands_health(
    *,
    socket_path: Path | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    return _uds_request("GET", "/health", socket_path=socket_path, timeout=timeout)


def hands_arm(
    bundle_id: str,
    *,
    ttl_seconds: int = 60,
    pid: int | None = None,
    host: str | None = None,
    chat: str | None = None,
    socket_path: Path | None = None,
    token_path: Path | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    cleaned = bundle_id.strip()
    if not cleaned:
        raise UserError("bundle_id must not be empty.")
    if ttl_seconds < 10 or ttl_seconds > 180:
        raise UserError("ttl_seconds must be between 10 and 180 seconds.")
    token = read_hands_token(token_path)
    body: dict[str, Any] = {"bundle_id": cleaned, "ttl_seconds": ttl_seconds}
    if pid is not None:
        if pid <= 0:
            raise UserError("pid must be a positive integer.")
        body["pid"] = pid
    if host is not None and host.strip():
        body["host"] = host.strip()
    if chat is not None and chat.strip():
        body["chat"] = chat.strip()
    return _uds_request(
        "POST",
        "/hands/arm",
        payload=body,
        socket_path=socket_path,
        token=token,
        timeout=timeout,
    )


def hands_disarm(
    *,
    socket_path: Path | None = None,
    token_path: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    token = read_hands_token(token_path)
    return _uds_request(
        "POST",
        "/hands/disarm",
        payload={},
        socket_path=socket_path,
        token=token,
        timeout=timeout,
    )


def hands_tree(
    *,
    max_nodes: int = 120,
    socket_path: Path | None = None,
    token_path: Path | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    if max_nodes < 1 or max_nodes > 400:
        raise UserError("max_nodes must be between 1 and 400.")
    token = read_hands_token(token_path)
    return _uds_request(
        "POST",
        "/hands/tree",
        payload={"max_nodes": max_nodes},
        socket_path=socket_path,
        token=token,
        timeout=timeout,
    )


HANDS_MESSAGING_CHANNELS: dict[str, str] = {
    "net.whatsapp.WhatsApp": "whatsapp",
    "com.apple.mail": "email",
    "com.apple.MobileSMS": "imessage",
}


def enforce_hands_turing_gate(
    text: str,
    *,
    channel: str,
    message_kind: str = "human_voice",
    explicit_skip: bool = False,
    crm_bin: Path | None = None,
) -> dict[str, Any]:
    """Fail-closed Lean 4 VOICE.md Turing Gate for messaging bundles in Sanctum Hands."""
    binary = crm_bin
    if binary is None:
        env_bin = os.environ.get("SANCTUM_CRM_BIN")
        if env_bin:
            binary = Path(env_bin)
        else:
            cand = Path.home() / ".sanctum" / "bin" / "sanctum-crm"
            which_crm = shutil.which("sanctum-crm")
            binary = cand if cand.is_file() else (Path(which_crm) if which_crm else cand)
    if not binary.is_file():
        raise UserError(
            f"Lean 4 VOICE.md Turing Gate binary missing: {binary}",
            fix="Ensure ~/.sanctum/bin/sanctum-crm is installed before sending via Sanctum Hands.",
        )
    cmd = [str(binary), "turing", "check", "--channel", channel, "--text", "-", "--json"]
    if message_kind == "system_machine":
        cmd.append("--system-machine")
    if explicit_skip:
        cmd.append("--skip-turing")
    proc = subprocess.run(cmd, input=text, capture_output=True, text=True, check=False, timeout=15)
    parsed: dict[str, Any] = {}
    if (proc.stdout or "").strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = {}
    if proc.returncode == 0 and parsed.get("ok") is True:
        return parsed
    detail = parsed.get("error") or (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    raise UserError(
        f"Blocked by Lean 4 VOICE.md Turing Gate ({channel}): {detail}",
        fix="Rewrite in the operator's concise VOICE.md style (no em dashes, no AI fluff, no chat memos).",
    )


def hands_act(
    ref: str,
    action: str,
    *,
    value: str | None = None,
    message_kind: str = "human_voice",
    explicit_skip: bool = False,
    socket_path: Path | None = None,
    token_path: Path | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    if not ref.strip():
        raise UserError("Element ref must not be empty.")
    if action not in VALID_ACTIONS:
        raise UserError(
            f"Unsupported action '{action}'.",
            fix=f"Choose one of: {', '.join(sorted(VALID_ACTIONS))}",
        )
    if action == "set_value" and value:
        status = hands_health(socket_path=socket_path, timeout=min(timeout, 5.0))
        lease = status.get("active_lease") if isinstance(status, dict) else None
        bundle = str((lease or {}).get("target_bundle") or "")
        channel = HANDS_MESSAGING_CHANNELS.get(bundle)
        if channel:
            enforce_hands_turing_gate(
                value,
                channel=channel,
                message_kind=message_kind,
                explicit_skip=explicit_skip,
            )
    token = read_hands_token(token_path)
    body: dict[str, Any] = {"ref": ref.strip(), "action": action}
    if value is not None:
        body["value"] = value
    return _uds_request(
        "POST",
        "/hands/act",
        payload=body,
        socket_path=socket_path,
        token=token,
        timeout=timeout,
    )


def hands_kill(
    *,
    socket_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Independent 2am kill switch: bootout LaunchAgent, SIGKILL, reset TCC, unlink socket."""
    sock = socket_path or default_socket_path()
    uid = os.getuid()
    commands = [
        ["/bin/launchctl", "bootout", f"gui/{uid}/{HANDS_BUNDLE_ID}"],
        ["/usr/bin/pkill", "-9", "-x", "SanctumHands"],
        ["/usr/bin/tccutil", "reset", "Accessibility", HANDS_BUNDLE_ID],
    ]
    steps: list[dict[str, Any]] = []
    for cmd in commands:
        if dry_run:
            steps.append({"command": " ".join(cmd), "status": "dry_run"})
            continue
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
        steps.append(
            {
                "command": " ".join(cmd),
                "returncode": proc.returncode,
                "status": "ok" if proc.returncode == 0 else "noop_or_already_stopped",
            }
        )

    socket_removed = False
    legacy_sock = Path.home() / ".sanctum" / "run" / "sanctum-hands.sock"
    targets = [sock]
    if socket_path is None and legacy_sock != sock:
        targets.append(legacy_sock)
    if dry_run:
        steps.append({"command": f"rm -f {sock}", "status": "dry_run"})
    else:
        for t in targets:
            if t.exists() or t.is_symlink():
                t.unlink(missing_ok=True)
                socket_removed = True
        steps.append(
            {
                "command": f"rm -f {sock}",
                "status": "removed" if socket_removed else "already_absent",
            }
        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "bundle_id": HANDS_BUNDLE_ID,
        "socket_path": str(sock),
        "steps": steps,
    }


def read_hands_audit(
    *,
    tail: int = 20,
    refusals_only: bool = False,
    audit_log: Path | None = None,
) -> list[dict[str, Any]]:
    """Read recent fail-closed Door 2 JSONL audit entries."""
    log_path = audit_log or default_audit_log_path()
    if not log_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        decision = str(obj.get("decision") or "")
        if refusals_only and not decision.startswith("deny"):
            continue
        rows.append(obj)
    limit = max(1, min(tail, 500))
    return rows[-limit:]


def hands_doctor(
    *,
    socket_path: Path | None = None,
    token_path: Path | None = None,
    audit_log: Path | None = None,
    installed_app_path: Path | None = None,
) -> dict[str, Any]:
    """Inspect Sanctum Hands installation, permissions, socket safety, and live health."""
    sock = socket_path or default_socket_path()
    tok = token_path or default_token_path()
    audit = audit_log or default_audit_log_path()
    app_path = installed_app_path or INSTALLED_APP_PATH

    token_ok = False
    token_detail = "missing"
    try:
        read_hands_token(tok)
        token_ok = True
        token_detail = f"0600 regular file ({tok})"
    except SanctumError as exc:
        token_detail = exc.message

    sock_exists = sock.exists()
    sock_mode_safe = False
    if sock_exists:
        try:
            st = os.lstat(sock)
            sock_mode_safe = stat.S_ISSOCK(st.st_mode) and (st.st_mode & 0o077) == 0
        except OSError:
            sock_mode_safe = False

    health: dict[str, Any] | None = None
    daemon_reachable = False
    health_error: str | None = None
    if sock_exists:
        try:
            health = hands_health(socket_path=sock, timeout=1.5)
            daemon_reachable = True
        except SanctumError as exc:
            health_error = exc.message

    return {
        "bundle_id": HANDS_BUNDLE_ID,
        "installed_app_path": str(app_path),
        "installed_app_exists": app_path.exists(),
        "socket_path": str(sock),
        "socket_exists": sock_exists,
        "socket_mode_safe": sock_mode_safe,
        "token_path": str(tok),
        "token_ok": token_ok,
        "token_detail": token_detail,
        "audit_log_path": str(audit),
        "audit_log_exists": audit.exists(),
        "daemon_reachable": daemon_reachable,
        "health": health,
        "health_error": health_error,
    }
