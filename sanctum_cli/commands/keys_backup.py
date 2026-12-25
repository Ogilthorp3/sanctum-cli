"""``sanctum keys backup <path>`` — export sanctum Keychain entries to an
encrypted bundle.

Council-doctrine for the trust gate (uninstall + reinstall): operator can
walk away cleanly because they have a portable, encrypted bundle of their
credentials. Reinstall is a single ``sanctum keys restore <path>``. The bundle
also names the backup store, so that a new Mac opens the backups of a lost one.

The bundle (v2):
  - is assembled strictly in-memory as a tar.gz (zero plaintext files on disk)
  - is encrypted with AES-256-GCM + PBKDF2-HMAC-SHA256 (600,000 iterations)
    and a versioned AEAD-bound header (``SANCTUMKB\\x02``)
  - asks the operator for a passphrase interactively (twice, confirms)
  - is written atomically at mode ``0600``
  - includes a manifest with service names + timestamps (no values), and with the address of
    the store as it is: on your own server it can have a password in it
"""

from __future__ import annotations

import getpass
import io
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NoReturn

import typer
import yaml
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.text import Text

from sanctum_cli import config, keychain
from sanctum_cli.backends import b2
from sanctum_cli.errors import ConfigError, LocalError

console = Console()

MAGIC_V2 = b"SANCTUMKB\x02"
PBKDF2_ITERATIONS_V2 = 600_000
_SALT_LEN = 16
_NONCE_LEN = 12
_HEADER_LEN_V2 = len(MAGIC_V2) + 4 + _SALT_LEN + _NONCE_LEN  # 42 bytes

_MAX_MEMBERS = 256
_MAX_MEMBER_BYTES = 1024 * 1024
_MAX_TOTAL_BYTES = 4 * 1024 * 1024
_SAFE_KEYCHAIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


# (service, account) — the account matters: most live under 'sanctum', but the
# restic passphrase lives under 'sanctum-backup'. Names verified against the real
# write sites (backends/b2.py, onboard.py, config.py) — the old list had drifted:
# 'gemini-api-key' was never written (it's google-ai-api-key) and
# 'b2-application-key-id' should be 'b2-account-id', so BOTH were silently absent
# from the bundle. The restic passphrase was missing entirely — without it a DR
# bundle can't decrypt the very backups it pairs with.
KEYCHAIN_SERVICES = [
    ("openrouter-api-key", "sanctum"),
    ("openrouter-mgmt-key", "sanctum"),
    ("openrouter-mgmt-key-backup", "sanctum"),
    ("anthropic-api-key", "sanctum"),
    ("google-ai-api-key", "sanctum"),          # was gemini-api-key (never written)
    ("r2-account-id", "sanctum"),
    ("r2-access-key-id", "sanctum"),
    ("r2-secret-access-key", "sanctum"),
    ("b2-account-id", "sanctum"),              # was b2-application-key-id
    ("b2-application-key", "sanctum"),
    ("sanctum-backup-key", "sanctum-backup"),  # restic passphrase — decrypts the backups
]
BACKUP_KEY = "sanctum-backup-key"
_STORE_KEYS = ("r2-", "b2-", BACKUP_KEY)  # they open the backup store; the others are for the AI
_ON_GOOGLE_DRIVE = "rclone:"


def _read_keychain(service: str, account: str = "sanctum") -> str | None:
    try:
        return keychain.read(account=account, service=service)
    except keychain.KeychainEntryMissingError:
        return None


def _addresses(store: config.CloudBackup | None) -> list[str]:
    """The addresses for the screen. A store with a new password is still the same store."""
    slots = (store.primary, store.secondary) if store else ()
    return [config.redact_password(slot.repo) for slot in slots if slot]


def _stop(exc: ConfigError) -> NoReturn:
    """Nobody can read or change the settings: say why, and what to do."""
    console.print(Text.assemble(("error:", "bold red"), f" {exc.message}"), soft_wrap=True)
    if exc.fix:
        console.print(Text.assemble(("fix:", "dim"), f" {exc.fix}"), soft_wrap=True)
    raise typer.Exit(code=int(exc.exit_code)) from exc


def _store_of_this_mac() -> config.CloudBackup | None:
    """The backup store in the settings. A new Mac has none, and no settings at all."""
    if not config.instance_path().exists():
        return None
    try:
        store = config.load().cli.cloud_backup
    except ConfigError as exc:
        _stop(exc)
    return store if _addresses(store) else None


def _store_for_the_file() -> dict[str, Any]:
    """The address of the store. On a new Mac the keys alone open nothing."""
    store = _store_of_this_mac()
    return store.model_dump(exclude_none=True) if store else {}


def _store_in_the_file(manifest: dict[str, Any]) -> config.CloudBackup | None:
    """The store that the key file names. A file from an older version names none."""
    try:
        store = config.CloudBackup.model_validate(manifest.get("cloud_backup"))
    except ValidationError:
        return None
    return store if _addresses(store) else None


def _give_this_mac(store: config.CloudBackup) -> None:
    """Write the store into the settings. What is there already stays.

    A store on Google Drive needs a login that is not in the file, so its setup writes it."""
    path = config.instance_path()
    config.ensure(path)
    data = config.load_raw(path)
    cli = data["cli"] = data.get("cli") or {}
    there = cli["cloud_backup"] = cli.get("cloud_backup") or {}
    for name, value in store.model_dump(exclude_none=True).items():
        if not there.get(name) and not value.get("repo", "").startswith(_ON_GOOGLE_DRIVE):
            there[name] = value
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    if config.redact_password(text) != text:  # the other users of this Mac do not get the password
        now = path.stat()
        # Another group than the user's own is the one of `sanctum service-user`. It reads this file.
        path.chmod(now.st_mode & (0o700 if now.st_gid == os.getgid() else 0o770))
    config._replace_file(path, text.encode("utf-8"), backup=path.read_bytes())


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def _encrypt_v2(tar_gz_bytes: bytes, passphrase: str) -> bytes:
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    header = MAGIC_V2 + struct.pack(">I", PBKDF2_ITERATIONS_V2) + salt + nonce
    key = _derive_key(passphrase, salt, PBKDF2_ITERATIONS_V2)
    ciphertext = AESGCM(key).encrypt(nonce, tar_gz_bytes, associated_data=header)
    return header + ciphertext


def _decrypt_v2(envelope: bytes, passphrase: str) -> bytes:
    if len(envelope) < _HEADER_LEN_V2 + 16:
        raise InvalidTag("truncated v2 bundle")
    header = envelope[:_HEADER_LEN_V2]
    offset = len(MAGIC_V2)
    (iterations,) = struct.unpack(">I", header[offset : offset + 4])
    if iterations < PBKDF2_ITERATIONS_V2:
        raise InvalidTag("weak PBKDF2 iteration count in v2 header")
    salt = header[offset + 4 : offset + 4 + _SALT_LEN]
    nonce = header[offset + 4 + _SALT_LEN : _HEADER_LEN_V2]
    ciphertext = envelope[_HEADER_LEN_V2:]
    key = _derive_key(passphrase, salt, iterations)
    return AESGCM(key).decrypt(nonce, ciphertext, associated_data=header)


def _decrypt_legacy_v1(path: Path, passphrase: str) -> bytes:
    """Decrypt a legacy ``Salted__`` OpenSSL AES-256-CBC bundle in memory via fd pipe."""
    if not shutil.which("openssl"):
        console.print("[red]openssl binary missing — cannot decrypt legacy bundle.[/]")
        raise typer.Exit(code=1)
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, (passphrase + "\n").encode("utf-8"))
        os.close(w_fd)
        w_fd = -1
        proc = subprocess.run(
            [
                "openssl",
                "enc",
                "-d",
                "-aes-256-cbc",
                "-pbkdf2",
                "-in",
                str(path),
                "-pass",
                f"fd:{r_fd}",
            ],
            pass_fds=(r_fd,),
            capture_output=True,
            check=False,
        )
    finally:
        if w_fd != -1:
            os.close(w_fd)
        os.close(r_fd)
    if proc.returncode != 0:
        console.print("[red]Decryption failed[/] — wrong passphrase or corrupt bundle.")
        raise typer.Exit(code=1)
    return proc.stdout


def _extract_in_memory_bundle(tar_gz_bytes: bytes) -> dict[str, bytes]:
    """Validate and extract ``sanctum-keys/*`` entries strictly in memory."""
    files: dict[str, bytes] = {}
    seen_names: set[str] = set()
    total_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_gz_bytes), mode="r:gz") as tf:
            for count, member in enumerate(tf, start=1):
                if count > _MAX_MEMBERS:
                    console.print("[red]Bundle rejected:[/] too many tar members.")
                    raise typer.Exit(code=1)
                if (
                    member.issym()
                    or member.islnk()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                    or member.isdev()
                    or not (member.isdir() or member.isreg())
                ):
                    console.print(
                        f"[red]Bundle rejected:[/] unsafe tar member type ({member.name!r})."
                    )
                    raise typer.Exit(code=1)

                name = member.name
                if not name or "\x00" in name or "\\" in name:
                    console.print("[red]Bundle rejected:[/] invalid tar member name.")
                    raise typer.Exit(code=1)
                clean = name.rstrip("/")
                raw_parts = clean.split("/")
                posix = PurePosixPath(clean)
                canonical = posix.as_posix()
                if (
                    not clean
                    or clean.startswith("/")
                    or posix.is_absolute()
                    or any(part in ("..", ".", "") for part in raw_parts)
                    or clean != canonical
                ):
                    console.print(
                        f"[red]Bundle rejected:[/] unsafe tar member path ({name!r})."
                    )
                    raise typer.Exit(code=1)
                if canonical in seen_names:
                    console.print(
                        f"[red]Bundle rejected:[/] duplicate tar member ({canonical!r})."
                    )
                    raise typer.Exit(code=1)
                seen_names.add(canonical)

                if member.isdir():
                    if posix.parts != ("sanctum-keys",):
                        console.print(
                            f"[red]Bundle rejected:[/] unexpected directory ({name!r})."
                        )
                        raise typer.Exit(code=1)
                    continue

                if len(posix.parts) != 2 or posix.parts[0] != "sanctum-keys":
                    console.print(
                        f"[red]Bundle rejected:[/] unexpected tar path ({name!r})."
                    )
                    raise typer.Exit(code=1)

                if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
                    console.print(
                        f"[red]Bundle rejected:[/] member {name!r} exceeds size limit."
                    )
                    raise typer.Exit(code=1)

                extracted = tf.extractfile(member)
                if extracted is None:
                    console.print(
                        f"[red]Bundle rejected:[/] unreadable tar member ({name!r})."
                    )
                    raise typer.Exit(code=1)
                with extracted:
                    data = extracted.read(_MAX_MEMBER_BYTES + 1)
                if len(data) > _MAX_MEMBER_BYTES:
                    console.print(
                        f"[red]Bundle rejected:[/] member {name!r} exceeds size limit."
                    )
                    raise typer.Exit(code=1)
                total_bytes += len(data)
                if total_bytes > _MAX_TOTAL_BYTES:
                    console.print("[red]Bundle rejected:[/] total extracted size exceeds limit.")
                    raise typer.Exit(code=1)

                files[posix.parts[1]] = data
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        console.print(f"[red]Corrupt or invalid bundle archive:[/] {exc}")
        raise typer.Exit(code=1) from exc
    return files


def _give_the_file_its_name(tmp: Path, out: Path, data: bytes) -> None:
    """Make ``out`` from the finished file ``tmp``. ``FileExistsError`` when ``out`` is there."""
    try:
        os.link(tmp, out)
    except FileExistsError:
        raise
    except OSError:  # a USB stick (exFAT, FAT) has no hard links: write the file there directly
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())  # the user can pull the stick out at once
        except BaseException:
            out.unlink(missing_ok=True)
            raise


def keys_backup_command(
    out: Annotated[
        Path,
        typer.Argument(
            help="Where to write the encrypted bundle (e.g. ~/Documents/sanctum-keys-2026-05-22.tar.gz.enc).",
        ),
    ],
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt."),
    ] = False,
) -> list[str]:
    """Export sanctum Keychain entries to an AES-256-GCM-encrypted bundle.

    Returns the names of the entries in the bundle."""
    out = out.expanduser().absolute()
    if out.exists() or out.is_symlink():
        console.print(f"[red]refusing to overwrite[/] {out}")
        raise typer.Exit(code=1)
    store = _store_for_the_file()

    console.print()
    console.print(Panel.fit(
        f"[bold]sanctum keys backup → {out}[/]\n\n"
        f"Will export up to {len(KEYCHAIN_SERVICES)} sanctum Keychain entries "
        f"and the address of your backup store "
        f"into an AES-256-GCM-encrypted tar bundle. The bundle is portable: copy "
        f"it to another Mac, run [cyan]sanctum keys restore <path>[/], enter "
        f"the same passphrase.",
        border_style="cyan",
    ))
    console.print()

    if not yes and not typer.confirm("Continue?", default=True):
        raise typer.Exit(code=0)

    # Prompt for the passphrase twice; PBKDF2-SHA256 (600k) derives the AEAD key.
    p1 = getpass.getpass("Passphrase for the bundle: ")
    p2 = getpass.getpass("Confirm passphrase: ")
    if p1 != p2:
        console.print("[red]passphrases differ — aborting[/]")
        raise typer.Exit(code=1)
    if len(p1) < 12:
        console.print("[red]passphrase must be at least 12 characters[/]")
        raise typer.Exit(code=1)

    manifest: dict[str, Any] = {
        "created": datetime.now(UTC).isoformat(),
        "host": os.uname().nodename,
        "services": [],
        "cloud_backup": store,
    }
    bio = io.BytesIO()
    captured = 0
    with tarfile.open(fileobj=bio, mode="w:gz") as tf:
        root_info = tarfile.TarInfo("sanctum-keys")
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o700
        root_info.uid = 0
        root_info.gid = 0
        tf.addfile(root_info)

        for service, account in KEYCHAIN_SERVICES:
            value = _read_keychain(service, account)
            if value is None:
                continue
            val_bytes = value.encode("utf-8")
            info = tarfile.TarInfo(f"sanctum-keys/{service}")
            info.size = len(val_bytes)
            info.mode = 0o600
            info.uid = 0
            info.gid = 0
            tf.addfile(info, io.BytesIO(val_bytes))
            manifest["services"].append({
                "service": service,
                "account": account,  # restore must write it back to the right account
                "length": len(value),
                "prefix": value[:4] + "…" if len(value) > 8 else "***",
            })
            captured += 1

        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        m_info = tarfile.TarInfo("sanctum-keys/MANIFEST.json")
        m_info.size = len(manifest_bytes)
        m_info.mode = 0o600
        m_info.uid = 0
        m_info.gid = 0
        tf.addfile(m_info, io.BytesIO(manifest_bytes))

    if captured == 0:
        console.print(
            "[red]This Mac has no Sanctum keys in its Keychain.[/] No file was written."
        )
        raise typer.Exit(code=1)
    envelope = _encrypt_v2(bio.getvalue(), p1)

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "wb") as fh:
            fh.write(envelope)
        try:
            _give_the_file_its_name(tmp, out, envelope)
        except FileExistsError as exc:
            console.print(f"[red]refusing to overwrite[/] {out}")
            raise typer.Exit(code=1) from exc
    finally:
        tmp.unlink(missing_ok=True)

    saved = {entry["service"] for entry in manifest["services"]}
    here = _store_of_this_mac()
    slots = [slot for slot in (here.primary, here.secondary) if slot] if here else []
    closed = [config.redact_password(s.repo) for s in slots if s.keychain.service not in saved]
    warning = (
        "[yellow]The file does not have the password of this store:[/] "
        f"{escape(', '.join(closed))}\nNobody can open the store without it. "
        "Keep it in a safe place outside this Mac too.\n\n"
        if closed
        else ""
    )
    console.print()
    console.print(Panel(
        f"[bold green]Wrote {captured} key(s) to {out}[/]\n\n{warning}"
        f"File is encrypted (AES-256-GCM, PBKDF2-SHA256 600k). Mode 600. "
        f"Keep the passphrase somewhere safe (your password manager).\n\n"
        f"To restore on another machine:\n"
        f"  [cyan]sanctum keys restore {out.name}[/]",
        border_style="green",
        padding=(1, 2),
    ))
    return [entry["service"] for entry in manifest["services"]]


def offer_a_copy(*, yes: bool) -> bool:
    """The backup key is only in the Keychain of this Mac: help the user to save a copy elsewhere.

    True only when the user says that the file and its passphrase are in a safe place. The key
    itself is never shown. Without a terminal this prints 1 line and asks nothing."""
    name = f"sanctum-keys-{datetime.now(UTC):%Y-%m-%d}.enc"
    later = f"[cyan]sanctum keys backup ~/Desktop/{name}[/]"
    only_here = f"Your backup key is only on this Mac. Save a copy somewhere else: {later}"
    if yes or not (sys.stdin.isatty() and sys.stdout.isatty()):
        console.print(only_here, soft_wrap=True)
        return False

    console.print(
        "\n  [bold]Save your backup key[/]\n"
        "  Your backups are encrypted, and the key is only in the Keychain of this Mac.\n"
        "  Without a copy of the key, nobody can open your backups when this Mac is lost.\n\n"
        "  1. Choose a passphrase of 12 characters or more. Write it on paper, or put it in\n"
        "     a password manager that you can open without this Mac.\n"
        "  2. Sanctum locks the key in a file with this passphrase.\n"
        "  3. Put the file on a USB stick or on another computer.\n"
    )
    while True:
        answer = Prompt.ask(
            "  Where do you want the file? (type [cyan]later[/] to skip)",
            default=f"~/Desktop/{name}",
        ).strip()
        if answer.lower() == "later":
            break
        out = Path(answer).expanduser()
        if out.is_dir():
            out = out / name
        try:
            saved = keys_backup_command(out, yes=True)
        except typer.Exit:
            saved = []  # the command said why
        except (LocalError, OSError) as exc:
            console.print(f"[red]Sanctum could not write the file:[/] {exc}")
            saved = []
        if BACKUP_KEY in saved:
            if Confirm.ask(
                "  Is the file outside this Mac now, and the passphrase in a safe place?",
                default=False,
            ):
                return True
            console.print(f"  [yellow]Please do it soon.[/] The file is here: {out}")
            return False
        if saved:
            console.print("[red]The backup key is not in this file.[/] The Keychain did not give it.")
        if not Confirm.ask("  Try again?", default=True):
            break
    console.print(f"  [yellow]![/] {only_here}", soft_wrap=True)
    return False


def _write_keychain(service: str, account: str, value: str) -> bool:
    """Write Keychain entry via ``keychain.write`` (stdin, no argv secret)."""
    try:
        keychain.write(account=account, service=service, value=value, update=True)
    except LocalError:
        return False
    return True


def keys_restore_command(
    path: Path,
    legacy: Annotated[
        bool,
        typer.Option(
            "--legacy",
            help="Allow decrypting legacy unauthenticated v1 (OpenSSL CBC) bundles.",
        ),
    ] = False,
) -> None:
    """Decrypt a `keys backup` bundle and write every entry back into this Mac's
    Keychain, each under the (service, account) recorded in the manifest.

    A Mac without a backup store gets the one that the file names. A Mac that has a store
    keeps it, with its keys: another key would lock it for good."""
    if not path.is_file():
        console.print(f"[red]No such bundle:[/] {path}")
        raise typer.Exit(code=1)
    raw = path.read_bytes()
    is_v2 = raw.startswith(MAGIC_V2)
    is_v1 = raw.startswith(b"Salted__")
    if not is_v2 and not is_v1:
        console.print("[red]Unrecognized or corrupt bundle format.[/]")
        raise typer.Exit(code=1)
    if is_v1 and not legacy:
        console.print(
            "[red]Legacy v1 bundle uses unauthenticated AES-256-CBC (10k PBKDF2).[/] "
            "Re-run with [bold]--legacy[/] to restore, then re-export with "
            "[cyan]sanctum keys backup[/]."
        )
        raise typer.Exit(code=1)

    p1 = getpass.getpass("Passphrase for the bundle: ")
    if is_v2:
        try:
            tar_gz_bytes = _decrypt_v2(raw, p1)
        except InvalidTag as exc:
            console.print(
                "[red]Decryption failed[/] — wrong passphrase or tampered/corrupt bundle."
            )
            raise typer.Exit(code=1) from exc
    else:
        console.print(
            "[bold yellow]WARNING:[/] Restoring legacy unauthenticated v1 (OpenSSL CBC) bundle. "
            "Re-export with [cyan]sanctum keys backup[/] after restoring."
        )
        tar_gz_bytes = _decrypt_legacy_v1(path, p1)

    files = _extract_in_memory_bundle(tar_gz_bytes)
    manifest_raw = files.get("MANIFEST.json")
    if manifest_raw is None:
        console.print("[red]Bundle has no MANIFEST.json[/] — cannot restore.")
        raise typer.Exit(code=1)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        console.print("[red]Bundle MANIFEST.json is corrupt[/] — cannot restore.")
        raise typer.Exit(code=1) from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("services"), list):
        console.print("[red]Bundle MANIFEST.json has invalid structure[/] — cannot restore.")
        raise typer.Exit(code=1)

    mine = _store_of_this_mac()
    theirs = _store_in_the_file(manifest) if is_v2 else None
    restored, failed, kept = 0, [], []
    for entry in manifest["services"]:
        if not isinstance(entry, dict):
            console.print("[red]Bundle MANIFEST.json has invalid entry[/] — cannot restore.")
            raise typer.Exit(code=1)
        service = entry.get("service")
        account = entry.get("account", "sanctum")
        if (
            not isinstance(service, str)
            or not _SAFE_KEYCHAIN_NAME_RE.fullmatch(service)
            or not isinstance(account, str)
            or not _SAFE_KEYCHAIN_NAME_RE.fullmatch(account)
        ):
            console.print(
                f"[red]Bundle rejected:[/] invalid service/account name ({service!r} / {account!r})."
            )
            raise typer.Exit(code=1)
        raw_val = files.get(service)
        if raw_val is None:
            failed.append(service)
            continue
        try:
            value = raw_val.decode("utf-8")
        except UnicodeDecodeError:
            failed.append(service)
            continue
        if (
            mine
            and service.startswith(_STORE_KEYS)
            and _read_keychain(service, account) not in (None, value)
        ):
            kept.append(service)
        elif _write_keychain(service, account, value):
            restored += 1
        else:
            failed.append(service)
    if theirs and not mine:
        try:
            _give_this_mac(theirs)
        except ConfigError as exc:
            _stop(exc)

    console.print()
    body = f"[bold green]Restored {restored} key(s) into the Keychain.[/]"
    if failed:
        body += f"\n[yellow]{len(failed)} failed:[/] {', '.join(failed)}"
    # A key that does not open the store here can open another one, so it stays too.
    lost = b2.lost_stores(config.load()) if BACKUP_KEY in kept else {}
    closed = [config.redact_password(store) for store in lost.values()]
    if kept:
        why = "this Mac has others" if closed else "the backup store of this Mac needs them"
        body += f"\n[yellow]Not changed, because {why}:[/] {', '.join(kept)}"
    body += "\n\n" + _what_next(_addresses(mine), _addresses(theirs), path, closed)
    console.print(Panel(body, border_style="green" if not failed else "yellow", padding=(1, 2)))


def _what_next(mine: list[str], theirs: list[str], file: Path, closed: list[str]) -> str:
    """How the files come back. They come first: after the next backup `latest` is a new one."""
    if not mine and not theirs:
        return (
            "This file does not name a backup store. [cyan]sanctum onboard[/] looks for one in your "
            "cloud account, and sets up the rest."
        )
    if closed or (mine and theirs and not set(mine) & set(theirs)):
        why = (
            f"The backup key of this Mac does not open this store:\n  {escape(closed[0])}\n\n"
            "Do you want to use the key of the file?\n"
            if closed
            else "This Mac has its own backup store, and Sanctum did not change that. The file is for "
            f"this one:\n  {escape(theirs[0])}\n\n"
            "Do you want to use the store of the file on this Mac?\n"
        )
        return (
            f"{why}  1. Save the keys that this Mac has now:\n"
            "     [cyan]sanctum keys backup ~/Desktop/keys-of-this-mac.enc[/]\n"
            "  2. Remove the part [cyan]cloud_backup:[/] from ~/.sanctum/instance.yaml.\n"
            f"  3. Run this again:\n     [cyan]sanctum keys restore {escape(str(file))}[/]"
        )
    login = ""
    if not mine and any(address.startswith(_ON_GOOGLE_DRIVE) for address in theirs):
        login = (
            "Google Drive needs your login again. Do this first:\n"
            "  [cyan]sanctum cloud setup --backend gdrive[/]\n\n"
        )
    return (
        f"{login}Do you need your old files? Get them before you go on:\n"
        "  [cyan]sanctum backup snapshots[/]\n"
        "  [cyan]sanctum backup restore latest ~/Restored[/]\n"
        "The first command shows your backups. The second brings back the files of the newest "
        "one, into the folder Restored.\n\n"
        "Then set up the rest:\n"
        "  [cyan]sanctum onboard[/]"
    )
