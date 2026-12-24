"""macOS Keychain wrapper.

Credentials never live on disk in sanctum-cli; they are read from the
login Keychain via the ``security`` binary on every invocation. The
wrapper is the single place that shells out to ``security`` so the
boundary stays auditable.

Lock-state is reported transparently: if the Keychain is locked,
``read()`` raises ``KeychainLocked`` rather than blocking on a GUI
prompt — callers can surface this to the user with a fix suggestion.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess

from sanctum_cli.errors import LocalError

SECURITY_BIN = "/usr/bin/security"
TIMEOUT_S = 120  # macOS can ask a person if `security` may use an entry. That takes a password


class KeychainLockedError(LocalError):
    """Keychain returned status 36 (auth required)."""


class KeychainEntryMissingError(LocalError):
    """Requested generic-password account/service tuple does not exist."""


def _locked() -> bool:
    """Is the default Keychain locked? macOS tells it without a window."""
    state = ctypes.c_uint32()
    try:
        macos = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        failed = macos.SecKeychainGetStatus(None, ctypes.byref(state))  # None is the default one
    except (OSError, AttributeError):  # a macOS that has this function no more
        return False
    return not failed and not state.value & 1


def _locked_error() -> KeychainLockedError:
    return KeychainLockedError("Keychain is locked", fix="unlock with: security unlock-keychain")


def must_be_open() -> None:
    """For a command that makes something elsewhere first, and has only the Keychain to keep it."""
    if _locked():
        raise _locked_error()


def ask(cmd: list[str], *, input: str = "") -> subprocess.CompletedProcess[str]:
    """Run ``security``, but not while the Keychain is locked.

    macOS would open a window for the password then, and ``security`` would wait for the answer. A
    kill at that moment can take down the service behind all Keychains (seen 1 time, on macOS 27).
    """
    if _locked():
        return subprocess.CompletedProcess(cmd, 36, "", "the Keychain is locked")
    try:
        return subprocess.run(
            cmd, input=input, capture_output=True, text=True, timeout=TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired as exc:
        msg = "security CLI timed out"
        raise LocalError(
            msg,
            fix="run it again. When macOS asks, type the password of your Mac and choose Always Allow",
        ) from exc


def _ensure_security_bin() -> None:
    if not shutil.which(SECURITY_BIN):
        msg = f"missing required binary: {SECURITY_BIN}"
        raise LocalError(
            msg,
            fix="install Xcode Command Line Tools: xcode-select --install",
        )


def read(account: str, service: str) -> str:
    """Read a generic-password entry. Strips trailing newline.

    Returns ``security find-generic-password -w`` stdout verbatim (without
    attempting heuristic hex decoding): macOS ``security -w`` emits hex for
    non-ASCII or multiline values regardless of whether ``-w`` or ``-X`` was
    used on write, and cannot be distinguished from genuine hex API keys or
    tokens without risking silent corruption of real hex credentials.

    Raises ``KeychainEntryMissing`` if the (account, service) tuple is
    not present, ``KeychainLocked`` if the Keychain is locked, and
    ``LocalError`` for any other ``security`` failure.
    """
    _ensure_security_bin()
    result = ask([SECURITY_BIN, "find-generic-password", "-a", account, "-s", service, "-w"])

    if result.returncode == 0:
        return result.stdout.rstrip("\n")
    if result.returncode == 44:  # SecKeychainItem not found
        msg = f"Keychain entry missing: account={account!r}, service={service!r}"
        raise KeychainEntryMissingError(
            msg,
            fix=f'security add-generic-password -a "{account}" -s "{service}" -w',
        )
    if result.returncode == 36:  # errSecAuthFailed / locked
        raise _locked_error()
    stderr = result.stderr.strip() or "unknown error"
    msg = f"security CLI failed (rc={result.returncode}): {stderr}"
    raise LocalError(msg)


def _escape_security_interactive_arg(text: str) -> str:
    """Validate and quote an argument for ``security -i`` stdin commands."""
    if any(ch in text for ch in ("\r", "\n", "\0")):
        msg = "keychain account/service must not contain newlines or NUL"
        raise LocalError(msg)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write(account: str, service: str, value: str, *, update: bool = True) -> None:
    """Write a generic-password entry via ``security -i`` (never puts secret in argv).

    Encodes ``value`` as UTF-8 hex via ``-X`` (or ``-w ""`` when empty) so
    single-line interactive stdin parsing handles quotes, backslashes, and
    shell metacharacters safely. Note that macOS ``security find-generic-password
    -w`` returns hex for non-ASCII/multiline items identically for ``-w`` and
    ``-X`` writes; callers expecting lossless ``read()`` round-trips should
    store printable single-line ASCII secrets.
    """
    _ensure_security_bin()
    acct_tok = _escape_security_interactive_arg(account)
    svc_tok = _escape_security_interactive_arg(service)
    hex_val = value.encode("utf-8").hex()
    val_flag = f"-X {hex_val}" if hex_val else '-w ""'
    update_flag = " -U" if update else ""
    cmd_line = f"add-generic-password -a {acct_tok} -s {svc_tok} {val_flag}{update_flag}\n"
    result = ask([SECURITY_BIN, "-i"], input=cmd_line)

    if result.returncode == 0:
        return
    if result.returncode == 36:
        raise _locked_error()
    stderr = result.stderr.strip() or "unknown error"
    msg = f"Keychain write failed: {stderr}"
    raise LocalError(msg)


def exists(account: str | None, service: str) -> bool:
    """Is the entry there? Asks without its value, so macOS opens no window, also when it is locked."""
    whose = [] if account is None else ["-a", account]
    cmd = [SECURITY_BIN, "find-generic-password", *whose, "-s", service]
    try:
        look = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return look.returncode == 0
