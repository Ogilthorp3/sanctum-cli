"""The daily upkeep of an installed Mac: services that run, certificates that never end, small logs.

macOS can lose a service, the local certificates last 1 year, the background services write their
logs without end, and nobody looks after a private Mac. So ``sanctum haus heartbeat``, a job that runs every 5 minutes,
calls :func:`run`. Each part works at most once a day. A problem stays visible until its part works
again.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from sanctum_cli import brain

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

CA_NAME = "Sanctum Local CA"
CA_DAYS = 1825
LEAF_DAYS = 365
RENEW = dt.timedelta(days=30)  # less time left than this: make new certificates
ANY_HOUR = dt.timedelta(days=14)  # less than this: do not wait for the night
NIGHT = range(2, 5)  # 02:00 to 05:00 local time, because a renewal restarts the brain

PROXY = "haus.sanctum.proxyd"
BRAIN = brain.SERVICE
# The services that show the certificate of this Mac. They read the files only at their start.
PORTS = {PROXY: 4040, BRAIN: 1337, "haus.sanctum.mlx-coder": 3301}
# These services read only ca.crt, so only a new CA concerns them.
CA_READERS = ("haus.sanctum.triage", "haus.sanctum.watchdog", "haus.sanctum.yoda-signal")
STOPPED = "stopped"
# Only root can restart a service of the system, such as the proxy after `sanctum service-user install`.
AS_ROOT = "sudo launchctl kickstart -k system/"

LOG_BYTES = 10_000_000
PROXY_LOG_DAYS = 30
_PROXY_LOG = re.compile(r"proxyd\.log\.(\d{4}-\d{2}-\d{2})")


# ── The files ────────────────────────────────────────────────────────


def _paths(certs_dir: Path) -> dict[str, Path]:
    return {
        "ca_cert": certs_dir / "ca.crt",
        "ca_key": certs_dir / "ca.key",
        "server_cert": certs_dir / "server.crt",
        "server_key": certs_dir / "server.key",
        "client_cert": certs_dir / "client.crt",
        "client_key": certs_dir / "client.key",
    }


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(
    common_name: str,
    key: ec.EllipticCurvePrivateKey,
    ca_key: ec.EllipticCurvePrivateKey,
    days: int,
    usage: x509.ObjectIdentifier | None = None,
) -> bytes:
    """A certificate of the local CA (ECDSA P-384 / SHA-384). Without ``usage``: of the CA itself."""
    is_ca = usage is None
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(_name(CA_NAME))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(
            x509.BasicConstraints(ca=is_ca, path_length=0 if is_ca else None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=is_ca,
                crl_sign=is_ca,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        # Python 3.13 and newer refuse a CA without these 2, and a CA stays for 5 years.
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
    )
    if usage is not None:
        builder = builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
    if usage == ExtendedKeyUsageOID.SERVER_AUTH:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                    x509.IPAddress(ipaddress.IPv6Address("::1")),
                ]
            ),
            critical=False,
        )
    return builder.sign(ca_key, hashes.SHA384()).public_bytes(serialization.Encoding.PEM)


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _key_mode(old_key: Path) -> int:
    """Only the owner can read a new key.

    1 exception: the proxy of ``sanctum service-user install`` is another user. When its group could
    read the old key, it can read the new one too. Else the proxy could not start again.
    """
    try:
        old, folder = old_key.stat(), old_key.parent.stat()
    except OSError:
        return 0o600
    # A new file gets the group of its folder. A key that everybody could read was open to it too.
    shared = old.st_mode & stat.S_IROTH or (
        old.st_mode & stat.S_IRGRP and old.st_gid == folder.st_gid
    )
    return 0o640 if shared and _system_has(PROXY) else 0o600


def _new_leaves(
    paths: dict[str, Path], ca_key: ec.EllipticCurvePrivateKey, days: int
) -> list[tuple[Path, bytes, int]]:
    """A new client and a new server certificate, each one after its key.

    A stop between the 2 files leaves an old certificate that does not fit its key, and the next
    run sees that. The server certificate is last: a service that shows it has all the others too.
    """
    files: list[tuple[Path, bytes, int]] = []
    for side, common_name, usage in (
        ("client", "sanctum-client", ExtendedKeyUsageOID.CLIENT_AUTH),
        ("server", "localhost", ExtendedKeyUsageOID.SERVER_AUTH),
    ):
        key, key_file = ec.generate_private_key(ec.SECP384R1()), paths[f"{side}_key"]
        files.append((key_file, _pem_key(key), _key_mode(key_file)))
        files.append(
            (paths[f"{side}_cert"], _certificate(common_name, key, ca_key, days, usage), 0o644)
        )
    return files


def _all_new(paths: dict[str, Path], ca_days: int, leaf_days: int) -> list[tuple[Path, bytes, int]]:
    """A new CA, and the certificates that it signs."""
    ca_key = ec.generate_private_key(ec.SECP384R1())
    return [
        (paths["ca_key"], _pem_key(ca_key), 0o600),
        (paths["ca_cert"], _certificate(CA_NAME, ca_key, ca_key, ca_days), 0o644),
        *_new_leaves(paths, ca_key, leaf_days),
    ]


def _write_in_order(files: list[tuple[Path, bytes, int]]) -> None:
    """Write every file under another name first. Then each one gets its name, in this order."""
    renames = [(path.with_name(f"{path.name}.new"), path) for path, _, _ in files]
    try:
        for (tmp, _), (_, content, mode) in zip(renames, files, strict=True):
            tmp.unlink(missing_ok=True)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
        for tmp, path in renames:
            tmp.replace(path)
    finally:
        for tmp, _ in renames:
            tmp.unlink(missing_ok=True)


def mint_local_pki(
    certs_dir: Path,
    *,
    force: bool = False,
    leaf_days: int = LEAF_DAYS,
    ca_days: int = CA_DAYS,
) -> dict[str, Path]:
    """Mint a unique per-machine ECDSA P-384 mTLS CA + loopback certs (idempotent, zero RSA)."""
    paths = _paths(certs_dir)
    if not force and all(path.is_file() for name, path in paths.items() if name != "ca_key"):
        return paths
    certs_dir.mkdir(parents=True, exist_ok=True)
    _write_in_order(_all_new(paths, ca_days, leaf_days))
    return paths


# ── When they need new ones ──────────────────────────────────────────


@dataclass(frozen=True)
class Certificates:
    """The certificates of this Mac, as :func:`check_certificates` found them."""

    ends: dt.datetime  # the end of the first one
    due: bool  # time for new ones
    urgent: bool  # do not wait for the night
    signer: ec.EllipticCurvePrivateKey | None = None  # None: the next ones need a new CA too
    cannot: str = ""  # why Sanctum does not make new ones, for the user


def _read_certificate(path: Path) -> x509.Certificate | None:
    """``None`` when the file is not there, or holds something else."""
    try:
        return x509.load_pem_x509_certificate(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None


def _read_key(path: Path) -> ec.EllipticCurvePrivateKey | None:
    """``None`` when the file is not there, or holds something else."""
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (FileNotFoundError, TypeError, ValueError):  # TypeError: it has a passphrase
        return None
    return key if isinstance(key, ec.EllipticCurvePrivateKey) else None


def _fits(
    cert: x509.Certificate | None, key: ec.EllipticCurvePrivateKey | None, ca: x509.Certificate
) -> bool:
    """True when the certificate belongs to this key, and this CA signed it."""
    if cert is None or key is None or cert.public_key() != key.public_key():
        return False
    return _signed(ca, cert)


def _signed(ca: x509.Certificate, cert: x509.Certificate) -> bool:
    try:
        cert.verify_directly_issued_by(ca)
    except (InvalidSignature, TypeError, ValueError):
        return False
    return True


def check_certificates(certs_dir: Path, now: dt.datetime | None = None) -> Certificates | None:
    """The certificates on the disk. ``None`` when there are none.

    Sanctum renews only what it made: the CA has our name, and its key is there.
    """
    now = now or dt.datetime.now(dt.UTC)
    paths = _paths(certs_dir)
    if not paths["ca_cert"].is_file():
        return None
    ca = x509.load_pem_x509_certificate(paths["ca_cert"].read_bytes())
    leaves = {side: _read_certificate(paths[f"{side}_cert"]) for side in ("client", "server")}
    there = [ca, *(leaf for leaf in leaves.values() if leaf is not None)]
    ends = min(cert.not_valid_after_utc for cert in there)
    due, urgent = ends - now < RENEW, ends - now < ANY_HOUR
    when = f"{'end' if ends > now else 'ended'} on {ends:%Y-%m-%d}"
    where = "The certificates in ~/.sanctum/certs"

    if ca.subject != _name(CA_NAME) or any(cert.issuer != _name(CA_NAME) for cert in there):
        cannot = (
            f"{where} {when}. Sanctum did not make them, so it does not renew them. "
            "Replace them, then run `sanctum haus start`."
        )
        return Certificates(ends, due, urgent, cannot=cannot)

    ca_key = _read_key(paths["ca_key"])
    fit = all(_fits(leaf, _read_key(paths[f"{side}_key"]), ca) for side, leaf in leaves.items())
    if ca_key is None:
        cannot = (
            f"{where} {when if due else 'do not fit together'}. Sanctum cannot renew them, because "
            "ca.key is not there. Move that folder away, then run `sanctum haus install`."
        )
        return Certificates(ends, due or not fit, urgent or not fit, cannot=cannot)

    own_key = ca_key.public_key() == ca.public_key()
    early = any(cert.not_valid_before_utc > now for cert in there)  # made with a wrong clock
    # Python 3.13 and newer refuse certificates without these 2.
    names_its_key = {x509.SubjectKeyIdentifier.oid, x509.AuthorityKeyIdentifier.oid} <= {
        extension.oid for extension in ca.extensions
    }
    wrong = early or not fit or not own_key or not names_its_key
    good_ca = (
        own_key
        and names_its_key
        and ca.not_valid_before_utc <= now
        and ca.not_valid_after_utc - now >= dt.timedelta(days=LEAF_DAYS)
    )
    return Certificates(ends, due or wrong, urgent or wrong, signer=ca_key if good_ca else None)


def renew_certificates(certs_dir: Path, found: Certificates) -> None:
    """Make a new server and a new client certificate, and a new CA when the old one ends soon."""
    paths = _paths(certs_dir)
    if found.signer is None:
        _write_in_order(_all_new(paths, CA_DAYS, LEAF_DAYS))
    else:
        _write_in_order(_new_leaves(paths, found.signer, LEAF_DAYS))


def renew_at_install(certs_dir: Path) -> tuple[bool, str]:
    """Renew at any hour, because the install restarts the services anyway.

    Returns (fine, 1 sentence for the user). The sentence is empty when there was nothing to do.
    """
    try:
        found = check_certificates(certs_dir)
        if found is None or not found.due:
            return True, ""
        if found.cannot:
            return False, found.cannot
        renew_certificates(certs_dir, found)
    except (OSError, ValueError) as exc:
        return False, f"Sanctum could not renew the local certificates: {exc}"
    return True, f"Renewed the local certificates. The new ones last {LEAF_DAYS} days."


# ── The services that hold them ──────────────────────────────────────


def restart(labels: Iterable[str]) -> dict[str, str]:
    """Restart services of the user's session. Per label: empty, ``STOPPED``, or what launchctl said.

    ``STOPPED`` means that launchd does not know the service, for example after
    ``sanctum haus stop``. It reads the files of now when somebody starts it.
    """
    outcome: dict[str, str] = {}
    for label in labels:
        try:
            done = subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            outcome[label] = str(exc)
            continue
        said = (done.stderr or "").strip()
        if done.returncode == 0:
            outcome[label] = ""
        elif done.returncode == 113 or "Could not find service" in said:
            outcome[label] = STOPPED
        else:
            outcome[label] = said or f"launchctl ended with code {done.returncode}"
    return outcome


def _shown(port: int) -> x509.Certificate | None:
    """The certificate that a service shows now. ``None`` when nothing answers there."""
    try:
        pem = ssl.get_server_certificate(("127.0.0.1", port), timeout=2.0)
        return x509.load_pem_x509_certificate(pem.encode("ascii"))
    except (OSError, ValueError):
        return None


def _time_left(
    labels: Iterable[str], now: dt.datetime, certs_dir: Path
) -> dict[str, dt.timedelta]:
    """How long the certificate of each service still lasts, when it answers with one of ours.

    No time at all when the CA on the disk did not sign it. Then no client accepts it.
    """
    ca = _read_certificate(certs_dir / "ca.crt")
    shown = {label: _shown(PORTS[label]) for label in labels if label in PORTS}
    return {
        label: cert.not_valid_after_utc - now if ca and _signed(ca, cert) else dt.timedelta()
        for label, cert in shown.items()
        if cert is not None and cert.issuer == _name(CA_NAME)
    }


def _system_has(label: str) -> bool:
    """True when launchd has this service for the whole Mac. :func:`restart` cannot reach it there."""
    try:
        done = subprocess.run(
            ["launchctl", "print", f"system/{label}"], capture_output=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _waits_for_the_user(now: dt.datetime, certs_dir: Path) -> str:
    """The services of the system that still show an old certificate, each with the command."""
    return " ".join(
        f"The certificates are new, but {label} still shows an old one. It is a service of the "
        f"system, so Sanctum cannot restart it. Run `{AS_ROOT}{label}`."
        for label, left in _time_left(PORTS, now, certs_dir).items()
        if left < RENEW and _system_has(label)
    )


def _proxy_answers(timeout_s: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while _shown(PORTS[PROXY]) is None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)
    return True


def _restart_and_ask(
    labels: list[str], now: dt.datetime, certs_dir: Path, *, has_brain: bool
) -> str:
    """Let the services read the new files. Empty when a connection works again."""
    outcome = restart(labels)
    refused = [f"{label} ({said})" for label, said in outcome.items() if said not in ("", STOPPED)]
    if refused:
        return (
            f"The certificates are new, but macOS did not restart {', '.join(refused)}. "
            "Run `sanctum haus start`."
        )
    if waiting := _waits_for_the_user(now, certs_dir):
        return waiting
    running = {label for label in PORTS if outcome.get(label) != STOPPED}
    if has_brain and {PROXY, BRAIN} <= running:
        try:
            brain.wait_for_answer(timeout_s=brain.START_TIMEOUT_S)
        except brain.BrainError as exc:
            return (
                f"The certificates are new, but the local brain does not answer: {exc}. "
                "Run `sanctum haus start`, then `sanctum self-test --only yoda`."
            )
    elif PROXY in running and not _proxy_answers():
        return (
            f"The certificates are new, but the proxy on port {PORTS[PROXY]} does not answer. "
            "Run `sanctum haus start`."
        )
    old = [label for label, left in _time_left(labels, now, certs_dir).items() if left < RENEW]
    if old:
        return (
            f"The certificates are new, but {', '.join(old)} still shows an old one after a "
            "restart. Look in its settings which certificate file it reads."
        )
    return ""


def _care_for_certificates(
    root: Path, now: dt.datetime, *, has_brain: bool, failed_before: bool
) -> str | None:
    """Renew the certificates in time. ``None``: there is work, but not at this hour."""
    found = check_certificates(root / "certs", now)
    if found is None:
        return ""
    night = now.hour in NIGHT
    if found.due:
        if found.cannot:
            return found.cannot
        if not (night or found.urgent):
            return None
        renew_certificates(root / "certs", found)
        labels = [*PORTS, *(CA_READERS if found.signer is None else ())]
    else:
        # After a run that stopped halfway, a service can still hold the old certificate.
        left_now = _time_left(PORTS, now, root / "certs")
        old = {label: left for label, left in left_now.items() if left < RENEW}
        if not old and not failed_before:
            return ""
        if old and not night and min(old.values()) >= ANY_HOUR:
            return None
        labels = list(old)
    return _restart_and_ask(labels, now, root / "certs", has_brain=has_brain)


# ── The logs ─────────────────────────────────────────────────────────


def _cut(path: Path, size: int) -> None:
    """Keep the end of a log as NAME.log.1, then cut the log to 0 bytes in place.

    launchd opens the log of a job to append (``lsof +fg`` shows the flag AP), and the job keeps it
    open. So the job goes on at the new end. In a new file with the old name nobody would write.
    A line that comes between the copy and the cut is lost.
    """
    old = path.with_name(f"{path.name}.1")
    tmp = path.with_name(f"{path.name}.1.new")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), "r+b") as log:
        mode = stat.S_IMODE(os.fstat(log.fileno()).st_mode)
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as copy:
                # Not more than the limit: a log of many months can be larger than the free space.
                log.seek(max(0, size - LOG_BYTES))
                shutil.copyfileobj(log, copy)
            tmp.replace(old)
        finally:
            tmp.unlink(missing_ok=True)
        os.ftruncate(log.fileno(), 0)


def cut_if_large(path: Path) -> None:
    """Cut this log when it is over 10 MB."""
    info = path.lstat()
    if stat.S_ISREG(info.st_mode) and info.st_size > LOG_BYTES:
        _cut(path, info.st_size)


def _care_for_logs(root: Path, now: dt.datetime) -> str:
    """Cut each log over 10 MB, and remove the logs that the proxy made more than 30 days ago."""
    failed = []
    for path in sorted((root / "logs").glob("*.log")):
        try:
            cut_if_large(path)
        except OSError as exc:
            failed.append(f"{path.name} ({exc.strerror})")
    # The proxy also writes 1 file of its own each day, and it never removes one.
    oldest = (now - dt.timedelta(days=PROXY_LOG_DAYS)).date().isoformat()
    for path in sorted((Path.home() / ".openclaw" / "logs").glob("proxyd.log.*")):
        day = _PROXY_LOG.fullmatch(path.name)
        try:
            if day and day[1] < oldest and stat.S_ISREG(path.lstat().st_mode):
                path.unlink()
        except OSError as exc:
            failed.append(f"{path.name} ({exc.strerror})")
    return f"Sanctum could not cut or remove these logs: {', '.join(failed)}." if failed else ""


# ── Once a day ───────────────────────────────────────────────────────


def _state_file(root: Path) -> Path:
    return root / "state" / "upkeep.json"


def _read_state(root: Path) -> dict[str, dict[str, str]]:
    """Per part: the day of the last run, and its problem. The problem is empty when all is well."""
    try:
        data = json.loads(_state_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry for name, entry in data.items() if isinstance(entry, dict)}


def _write_state(root: Path, state: dict[str, dict[str, str]]) -> None:
    path = _state_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.new")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _open_problems(state: dict[str, dict[str, str]]) -> list[str]:
    return [entry["problem"] for entry in state.values() if entry.get("problem")]


def show_on_screen(text: str, title: str = "Sanctum") -> None:
    """A message on the screen, because nobody reads the log of a background job.

    The words are arguments, never a part of the script.
    """
    script = "display notification (item 2 of argv) with title (item 1 of argv)"
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["/usr/bin/osascript", "-e", "on run argv", "-e", script, "-e", "end run", title, text],
            capture_output=True,
            timeout=20,
            check=False,
        )


def run(
    root: Path,
    *,
    has_brain: bool,
    services: Callable[[], str] = lambda: "",
    now: dt.datetime | None = None,
) -> list[str]:
    """Do the work of today, once. Returns the open problems, also those of an earlier run.

    ``services`` looks after the services, and returns the problem that is left, or "".
    """
    now = now or dt.datetime.now().astimezone()
    today = now.date().isoformat()
    state = _read_state(root)

    def certificates() -> str | None:
        failed_before = bool(state.get("certificates", {}).get("problem"))
        return _care_for_certificates(root, now, has_brain=has_brain, failed_before=failed_before)

    parts: dict[str, Callable[[], str | None]] = {
        "services": services,
        "certificates": certificates,
        "logs": lambda: _care_for_logs(root, now),
    }

    def look_again(name: str, problem: str) -> bool:
        """Can this problem of today be gone, without a word to Sanctum?"""
        if name == "services":  # macOS can take a lost service back, for example after a restart
            return bool(problem)
        return AS_ROOT in problem and not _waits_for_the_user(now, root / "certs")

    for name, work in parts.items():
        before = state.get(name, {}) if state.get(name, {}).get("day") == today else {}
        if before and not look_again(name, before.get("problem", "")):
            continue
        try:
            problem = work()
        except Exception as exc:  # whatever went wrong, the user must read it
            problem = f"The daily upkeep of the {name} failed: {exc}"
        if problem is None or (before and problem == before["problem"]):
            continue
        state[name] = {"day": today, "problem": problem}
        speak = True
        try:
            _write_state(root, state)
        except OSError:
            # For example on a full disk. Nothing remembers this run, so the next one, 5 minutes
            # from now, does the same work again. It must not say the same again.
            speak = now.hour % 4 == 0 and now.minute < 5
        if problem and speak:
            show_on_screen(problem)
    return _open_problems(state)


def check_again(root: Path) -> None:
    """Let the next heartbeat look at an open problem at once, because the user repaired something."""
    state = _read_state(root)
    if _open_problems(state):
        with contextlib.suppress(OSError):  # then the next day looks at it
            _write_state(root, {name: {**entry, "day": ""} for name, entry in state.items()})


def report(root: Path, now: dt.datetime | None = None) -> tuple[Certificates | None, list[str]]:
    """For ``sanctum haus status``: the certificates, and the open problems.

    Without the services, because the status asks launchd about them itself.
    """
    state = _read_state(root)
    state.pop("services", None)
    problems = _open_problems(state)
    try:
        found = check_certificates(root / "certs", now)
    except (OSError, ValueError) as exc:
        return None, problems or [f"Sanctum cannot read the certificates: {exc}"]
    if found is not None and found.urgent and not problems:  # then no heartbeat did it
        problems = [
            found.cannot
            or f"The local certificates (until {found.ends:%Y-%m-%d}) need new ones, and nothing "
            "made them. Run `sanctum haus heartbeat`."
        ]
    return found, problems
