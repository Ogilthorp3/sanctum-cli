"""Backblaze B2 setup wizard.

Productizes the manual B2 + restic onboarding into a guided flow:
    1. Pre-flight (restic installed; Keychain unlocked; cloud_backup not
       already configured).
    2. Open browser to the B2 application-keys page; operator pastes
       keyID + applicationKey, validated by regex live.
    3. Authorize against the B2 API to verify the keys and discover the
       account-level apiUrl.
    4. Create the per-host restic bucket via the B2 API
       (bucketName=sanctum-restic-<hostname>-<random>), or use the one from
       before again. Steps 6 and 7 are only for a new one.
    5. Stash both credentials + a generated restic passphrase in
       Keychain.
    6. Run ``restic init`` against ``b2:bucket:/`` with env-injected
       credentials.
    7. Round-trip canary: tiny backup + restore + diff.
    8. Atomically update ``~/.sanctum/instance.yaml`` with a ``.bak``.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import tempfile
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import typer

if TYPE_CHECKING:
    from collections.abc import Callable
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from sanctum_cli import config, keychain
from sanctum_cli.errors import LocalError, SanctumError, UserError

console = Console()

B2_KEY_ID_RE = re.compile(r"^[0-9a-fA-F]{25}$")
# K and 3 digits, then 27 more: https://www.backblaze.com/apidocs/b2-create-key
B2_APP_KEY_RE = re.compile(r"^K[0-9]{3}[0-9a-zA-Z+/_-]{27,}$")
BUCKET_NAME_MAX = 50
STORE_PREFIX = "sanctum-restic-"

KEYCHAIN_SERVICE_KEY_ID = "b2-account-id"
KEYCHAIN_SERVICE_APP_KEY = "b2-application-key"
KEYCHAIN_SERVICE_RESTIC = "sanctum-backup-key"
KEYCHAIN_ACCOUNT = "sanctum"  # for new B2 credentials
# Restic passphrase keeps the legacy account name from the bash-era backup
# script so existing installs find the entry without rotation. New installs
# get the same account so behaviour is consistent.
KEYCHAIN_ACCOUNT_RESTIC = "sanctum-backup"

B2_AUTH_URL = "https://api.backblazeb2.com/b2api/v3/b2_authorize_account"
APP_KEYS_URL = "https://secure.backblaze.com/app_keys.htm"
B2_HTTP_TIMEOUT_S = 10
RESTIC_TIMEOUT_S = 30
# https://restic.readthedocs.io/en/stable/075_scripting.html#exit-codes
RESTIC_NO_STORE = 10
RESTIC_WRONG_KEY = 12
RESTIC_NEEDED = (0, 17, 1)  # the first one that has both
SLOTS = ("primary", "secondary")


@dataclass(frozen=True, slots=True)
class _B2AuthResult:
    account_id: str
    api_url: str


@dataclass(frozen=True, slots=True)
class _SetupResult:
    bucket_name: str
    keychain_service_key_id: str
    keychain_service_app_key: str
    keychain_service_restic: str
    keychain_account: str


NO_ACCOUNT_YET = "  No account yet? Type [cyan]later[/]."


class NoAccountYetError(UserError):
    """The user has nothing to paste, or wants no new store. The first setup goes on without a backup."""


class OldResticError(UserError):
    """This restic has no exit code for a wrong key, so the setup would blame the network."""


# ─── Pre-flight ─────────────────────────────────────────────────────


def old_restic() -> OldResticError | None:
    """What to say when the restic of this Mac is too old. None when it is not, or does not say."""
    restic = shutil.which("restic")
    if not restic:
        return None
    try:
        done = subprocess.run(
            [restic, "version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    version = re.match(r"restic (\d+)\.(\d+)\.(\d+)", done.stdout)
    if version is None or tuple(int(part) for part in version.groups()) >= RESTIC_NEEDED:
        return None
    needed = ".".join(str(part) for part in RESTIC_NEEDED)
    msg = f"this Mac has {version[0]}, and Sanctum needs {needed} or newer"
    return OldResticError(msg, fix="Update restic. With Homebrew: `brew upgrade restic`")


def _preflight(cfg: config.Config, lost: dict[str, str]) -> None:
    # "Already configured" is reported BEFORE the restic precheck: a user who
    # has a primary target wired has nothing to do here, so telling them to
    # install restic would be a misdirecting fix. Only when a slot is free do
    # we insist on the restic binary the wizard will actually drive.
    if free_slot(cfg, lost) != "primary":
        msg = "cloud_backup.primary already configured"
        raise UserError(
            msg,
            fix=(
                "to add a second target or replace the existing one, edit "
                "~/.sanctum/instance.yaml directly"
            ),
        )
    if not shutil.which("restic"):
        msg = "restic not installed"
        raise UserError(msg, fix="brew install restic && re-run `sanctum cloud setup`")
    if old := old_restic():
        raise old


# ─── B2 API ─────────────────────────────────────────────────────────


def _b2_authorize(key_id: str, app_key: str) -> _B2AuthResult:
    """Probe B2 with keyID:appKey. Returns the account-level apiUrl."""
    try:
        r = httpx.get(
            B2_AUTH_URL, auth=(key_id, app_key), timeout=B2_HTTP_TIMEOUT_S
        )
    except httpx.HTTPError as exc:
        msg = f"B2 authorize-account network failure: {exc}"
        raise UserError(msg, fix="check network connectivity to api.backblazeb2.com") from exc
    if r.status_code == 401:
        msg = "B2 rejected credentials (401)"
        raise UserError(msg, fix="re-create the application key in the B2 console and retry")
    if r.status_code != 200:
        msg = f"B2 authorize-account returned HTTP {r.status_code}: {r.text[:120]}"
        raise UserError(msg)
    payload = r.json()
    api_info = payload.get("apiInfo") or {}
    storage = api_info.get("storageApi") or {}
    api_url = storage.get("apiUrl") or payload.get("apiUrl")
    account_id = payload.get("accountId")
    if not api_url or not account_id:
        msg = "B2 authorize response missing apiUrl/accountId"
        raise LocalError(msg)
    return _B2AuthResult(account_id=account_id, api_url=api_url)


def _b2_post(
    auth: _B2AuthResult, call: str, key_id: str, app_key: str, **body: str
) -> httpx.Response:
    """1 call to the B2 API."""
    # Re-auth to get a session token (the GET above doesn't expose it cleanly across SDK versions).
    try:
        r0 = httpx.get(B2_AUTH_URL, auth=(key_id, app_key), timeout=B2_HTTP_TIMEOUT_S)
        r0.raise_for_status()
    except httpx.HTTPError as exc:
        msg = f"B2 re-auth failed: {exc}"
        raise UserError(msg) from exc
    token = r0.json().get("authorizationToken")
    if not token:
        msg = "B2 authorize response missing authorizationToken"
        raise LocalError(msg)
    try:
        return httpx.post(
            f"{auth.api_url}/b2api/v3/{call}",
            headers={"Authorization": token},
            json={"accountId": auth.account_id, **body},
            timeout=B2_HTTP_TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        msg = f"B2 {call} network failure: {exc}"
        raise UserError(msg) from exc


def _b2_list_buckets(auth: _B2AuthResult, key_id: str, app_key: str) -> list[str]:
    """The names of the buckets in this account."""
    r = _b2_post(auth, "b2_list_buckets", key_id, app_key)
    if r.status_code != 200:
        msg = f"B2 does not let this key list the buckets (HTTP {r.status_code})"
        raise UserError(msg, fix="make a key with access to all buckets, then try again")
    return [bucket["bucketName"] for bucket in r.json().get("buckets", [])]


def _b2_create_bucket(auth: _B2AuthResult, bucket: str, key_id: str, app_key: str) -> None:
    """Create a private bucket. No-op if it already exists with the same owner."""
    r = _b2_post(
        auth, "b2_create_bucket", key_id, app_key, bucketName=bucket, bucketType="allPrivate"
    )
    if r.status_code == 200:
        return
    payload = r.json() if r.content else {}
    code = payload.get("code", "")
    if code == "duplicate_bucket_name":
        # Bucket already exists in our account — proceed.
        return
    msg = f"B2 create-bucket failed (HTTP {r.status_code}): {payload.get('message', r.text[:120])}"
    raise UserError(msg)


# ─── Helpers ────────────────────────────────────────────────────────


def _gen_bucket_name() -> str:
    host = socket.gethostname().split(".", 1)[0].lower()
    host = re.sub(r"[^a-z0-9-]", "-", host)[:20]
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    candidate = f"{STORE_PREFIX}{host}-{suffix}"
    return candidate[:BUCKET_NAME_MAX]


def _gen_passphrase() -> str:
    return secrets.token_hex(32)


def _ensure_keychain_entry(
    service: str, account: str, value: str, *, replace: bool
) -> None:
    """Write a generic-password entry via ``keychain.write`` (stdin, no argv secret)."""
    keychain.write(account=account, service=service, value=value, update=replace)


def _restic_env(key_id: str, app_key: str, passphrase: str) -> dict[str, str]:
    env = dict(os.environ)
    env["B2_ACCOUNT_ID"] = key_id
    env["B2_ACCOUNT_KEY"] = app_key
    env["RESTIC_PASSWORD"] = passphrase
    return env


def _restic_init(repo: str, env: dict[str, str]) -> None:
    proc = subprocess.run(
        ["restic", "-r", repo, "init"],
        capture_output=True,
        text=True,
        timeout=RESTIC_TIMEOUT_S,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        last = (proc.stderr.strip().splitlines() or ["restic init failed"])[-1]
        msg = f"restic init failed: {last}"
        raise UserError(msg)


def _round_trip(repo: str, env: dict[str, str]) -> None:
    """Tiny backup + restore + diff to prove the wiring."""
    with tempfile.TemporaryDirectory(prefix="sanctum-canary-") as src_str:
        src = Path(src_str)
        canary = src / "canary.txt"
        canary.write_text("sanctum-cloud-setup-canary\n", encoding="utf-8")
        backup = subprocess.run(
            ["restic", "-r", repo, "backup", str(canary), "--tag", "canary"],
            capture_output=True,
            text=True,
            timeout=RESTIC_TIMEOUT_S,
            check=False,
            env=env,
        )
        if backup.returncode != 0:
            last = (backup.stderr.strip().splitlines() or ["backup failed"])[-1]
            msg = f"canary backup failed: {last}"
            raise UserError(msg)
        with tempfile.TemporaryDirectory(prefix="sanctum-restore-") as dst_str:
            restore = subprocess.run(
                [
                    "restic",
                    "-r",
                    repo,
                    "restore",
                    "latest",
                    "--target",
                    dst_str,
                    "--tag",
                    "canary",
                ],
                capture_output=True,
                text=True,
                timeout=RESTIC_TIMEOUT_S,
                check=False,
                env=env,
            )
            if restore.returncode != 0:
                last = (restore.stderr.strip().splitlines() or ["restore failed"])[-1]
                msg = f"canary restore failed: {last}"
                raise UserError(msg)
            # The restored file lives at <dst>/<original-absolute-path>
            restored = Path(dst_str) / canary.relative_to(canary.anchor)
            if not restored.exists() or restored.read_text() != canary.read_text():
                msg = "canary round-trip diff mismatch"
                raise LocalError(msg)


# ─── A store from before ────────────────────────────────────────────


def _opens(repo: str, env: dict[str, str]) -> bool | None:
    """Does this key open the store? ``None``: there is no store, only an empty bucket.

    It only reads, so the newest backup stays the newest.
    """
    from sanctum_cli.restic import address_for  # it imports this file

    try:
        proc = subprocess.run(
            ["restic", *address_for(repo), "cat", "config", "--no-lock"],
            capture_output=True,
            text=True,
            timeout=RESTIC_TIMEOUT_S,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        said = f"no answer within {RESTIC_TIMEOUT_S} seconds"
    else:
        if proc.returncode == RESTIC_NO_STORE:
            return None
        if proc.returncode in (0, RESTIC_WRONG_KEY):
            return proc.returncode == 0
        said = (proc.stderr.strip().splitlines() or ["restic gave no reason"])[-1]
    msg = f"could not look into your store {repo}: {said}"
    raise UserError(msg, fix="check your internet connection, then try again")


def _store_to_use_again(
    cfg: config.Config, stores: dict[str, str], env: dict[str, str]
) -> str | None:
    """The store that Sanctum made in this account before, when the user wants it back.

    ``stores`` gives the address for each bucket name. Only its own key opens a store. Without
    the key in the Keychain, the key file is the way: it brings the files back too."""
    cb = cfg.cli.cloud_backup
    in_use = [slot.repo for slot in (cb.primary, cb.secondary) if slot] if cb else []
    old = {
        name: repo
        for name, repo in stores.items()  # the first folder on Google Drive has no ending
        if f"{name}-".startswith(STORE_PREFIX) and repo not in in_use
    }
    if not old:
        return None
    try:
        key = keychain.read(account=KEYCHAIN_ACCOUNT_RESTIC, service=KEYCHAIN_SERVICE_RESTIC)
    except keychain.KeychainEntryMissingError:
        key = "there is no key"  # it opens nothing, but restic says if there is a store
    opens = {name: _opens(repo, {**env, "RESTIC_PASSWORD": key}) for name, repo in old.items()}
    ours = [name for name, it_does in opens.items() if it_does]
    # A setup that broke before `restic init` leaves an empty bucket. Nothing is lost in it.
    old = {name: repo for name, repo in old.items() if opens[name] is not None}
    for name in ours:
        if Confirm.ask(
            f"\n  Your account has a store from Sanctum: [cyan]{name}[/]. Use it again?", default=True
        ):
            console.print(
                "  Your old backups are in it. [cyan]sanctum backup snapshots[/] shows them, and\n"
                "  [cyan]sanctum backup restore ID ~/Restored[/] brings the files of one back."
            )
            return name
    if ours or not old:
        return None
    if not lost_stores(cfg):  # else the user gave the yes when the setup began
        offer_a_new_store(list(old.values()))
    return None


def stop_for_the_key_file() -> None:
    """The keys of a store are gone. The key file is the best way back, so end here for it."""
    if Confirm.ask("  Do you have the file from `sanctum keys backup`?", default=False):
        console.print(
            "  This command brings the keys and the store back:\n"
            "    [cyan]sanctum keys restore FILE[/]"
        )
        raise typer.Exit(code=0)


def lost_stores(cfg: config.Config) -> dict[str, str]:
    """The stores in the settings whose key is gone: the slot and the address of each.

    A key that does not open its store is as good as none. A Keychain that is locked, or a store
    that does not answer, is no lost key."""
    from sanctum_cli.restic import restic_env_for_repo  # it imports this file

    lost: dict[str, str] = {}
    for slot in SLOTS:
        store = getattr(cfg.cli.cloud_backup, slot, None)
        if store is None:
            continue
        try:
            keychain.read(account=store.keychain.account, service=store.keychain.service)
        except keychain.KeychainEntryMissingError:
            lost[slot] = store.repo
            continue
        except LocalError:
            continue
        with contextlib.suppress(SanctumError, OSError):  # without an answer, nobody knows
            if _opens(store.repo, restic_env_for_repo(store)) is False:
                lost[slot] = store.repo
    return lost


def free_slot(cfg: config.Config, lost: dict[str, str]) -> str | None:
    """The place in the settings for a new store. A store whose key is gone does not keep its place."""
    for slot in SLOTS:
        if slot in lost or getattr(cfg.cli.cloud_backup, slot, None) is None:
            return slot
    return None


def let_go(lost: dict[str, str], *, persist: bool) -> None:
    """Take the ``lost_stores`` out of the settings, right before the new key comes.

    Later than that, the old store would look like one with a key, and nobody would get the offer
    again. Earlier, a setup that ends with "later" would leave a Mac that misses no store."""
    if lost and persist:
        from sanctum_cli.commands import backup_schedule  # it imports this file

        before = config.drop_cloud_backup_slots(config.instance_path(), list(lost))
        backup_schedule.forget(list(lost))
        what = "store" if len(lost) == 1 else "stores"
        console.print(
            f"  Your settings no longer name the old {what}. A copy of the old settings: {before}",
            soft_wrap=True,
        )


def offer_a_new_store(stores: list[str]) -> None:
    """The key of these stores is not on this Mac. Ends the setup without a yes by hand.

    The old stores stay as they are: their key can still turn up."""
    from sanctum_cli.restic import cloud_of  # it imports this file

    stores = [config.redact_password(store) for store in stores]
    if not _at_a_terminal():
        msg = f"this Mac does not have the key to {', '.join(stores)}"
        raise UserError(
            msg,
            fix=(
                "bring the key back with `sanctum keys restore FILE`. Is the file lost too? Then run "
                "this command in a terminal, without a pipe: it offers a new store"
            ),
        )
    places = "\n".join(f"    [cyan]{escape(store)}[/]" for store in stores)
    console.print(
        f"\n  This Mac does not have the key to:\n{places}\n"
        "  Nobody can open a store without its key.",
        soft_wrap=True,
    )
    if not all(cloud_of(store) for store in stores):
        console.print(
            "  Did you make a store yourself? Its key is the password that you gave it.\n"
            "  [cyan]sanctum doctor[/] says how to type it again."
        )
    stop_for_the_key_file()
    console.print(
        "  Without the key, the files in there stay closed for ever, for us too.\n"
        "  They stay where they are. This Mac does not change or delete anything there."
    )
    has_one = keychain.exists(KEYCHAIN_ACCOUNT_RESTIC, KEYCHAIN_SERVICE_RESTIC)
    key = "the backup key of this Mac" if has_one else "a new key"
    if not Confirm.ask(f"  Make a new store with {key}?", default=False):
        msg = "no backup yet"
        raise NoAccountYetError(
            msg,
            fix=(
                "find the file from `sanctum keys backup`, and run `sanctum keys restore FILE`. "
                "For a new store, run this command again, and type y at the question about it"
            ),
        )
    console.print(
        "  When the setup is done, save a copy of the key outside this Mac:\n"
        "    [cyan]sanctum keys backup FILE[/]"
    )


def _at_a_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


# ─── Persistence ────────────────────────────────────────────────────


def _persist_to_instance_yaml(
    instance_path: Path,
    bucket: str,
    keychain_service_restic: str,
    keychain_account: str,
) -> None:
    """Point ``cli.cloud_backup.primary`` at the new B2 repo, keeping a ``.bak.<stamp>``.

    Every other key is kept. :func:`config.set_cloud_backup_slot` does the
    write: a file that cannot be read or built, or whose ``cli`` /
    ``cli.cloud_backup`` is not a block of keys, raises ``ConfigError`` and is
    left as it was.
    """
    config.set_cloud_backup_slot(
        instance_path,
        "primary",
        repo=f"b2:{bucket}",
        keychain_service=keychain_service_restic,
        keychain_account=keychain_account,
    )


# ─── Wizard ─────────────────────────────────────────────────────────


def _ask_for_the_key(*, auto_open: bool) -> tuple[str, str]:
    """The user makes a key at Backblaze and pastes it here."""
    keychain.must_be_open()
    console.print(
        f"\n[bold]Step 1.[/] Open the B2 application-keys page and either "
        f"create a new key (recommended: 'Allow access to all buckets, "
        f"capabilities: Read+Write+Delete+List') or reuse an existing one.\n"
        f"[dim]{APP_KEYS_URL}[/]"
    )
    if auto_open:
        webbrowser.open(APP_KEYS_URL)
    console.print(NO_ACCOUNT_YET)
    key_id = _prompt_validated(
        "keyID (25 hex chars)",
        validator=lambda v: bool(B2_KEY_ID_RE.match(v.strip())),
        hint="expected 25 hex characters",
    )
    app_key = _prompt_validated(
        "applicationKey (begins with K, 31 characters or more)",
        validator=lambda v: bool(B2_APP_KEY_RE.match(v.strip())),
        hint="expected pattern Kxxx<base64-ish chars>",
        password=True,
    )
    return key_id, app_key


def _keep_the_key(key_id: str, app_key: str, *, replace: bool = True) -> None:
    _ensure_keychain_entry(KEYCHAIN_SERVICE_KEY_ID, KEYCHAIN_ACCOUNT, key_id, replace=replace)
    _ensure_keychain_entry(KEYCHAIN_SERVICE_APP_KEY, KEYCHAIN_ACCOUNT, app_key, replace=replace)


def renew_key(repo: str, *, auto_open: bool = True) -> None:
    """The store is in the settings, but its B2 key is not in the Keychain: take a new one."""
    take_new_key(repo, *_ask_for_the_key(auto_open=auto_open))


def take_new_key(repo: str, key_id: str, app_key: str) -> None:
    """Keep this key for a store that is in the settings, but only if it reaches the store."""
    if not (B2_KEY_ID_RE.match(key_id) and B2_APP_KEY_RE.match(app_key)):
        msg = "this is not a whole B2 key"
        fix = "the keyID has 25 characters, and the applicationKey 31 or more. Copy both again"
        raise UserError(msg, fix=fix)
    auth = _b2_authorize(key_id, app_key)
    check_the_store_is_there(repo, _b2_list_buckets(auth, key_id, app_key))
    _keep_the_key(key_id, app_key)


def check_the_store_is_there(repo: str, buckets: list[str]) -> None:
    """A key of another account is a good key too, but it does not reach this store."""
    if not set(re.split("[:/]", repo)) & set(buckets):
        msg = f"the account of this key does not have your store {repo}"
        raise UserError(msg, fix="make a key in the account that has it, then try again")


def run_wizard(
    *,
    auto_open: bool = True,
    persist: bool = True,
) -> _SetupResult:
    """Top-level B2 wizard. Idempotent within reason; safe to abort and re-run.

    ``auto_open`` controls webbrowser.open calls (disabled in tests).
    ``persist`` controls writing to instance.yaml (disabled in tests).
    """
    cfg = config.load()
    lost = lost_stores(cfg)
    _preflight(cfg, lost)
    if lost:
        offer_a_new_store(list(lost.values()))

    console.print(
        Panel.fit(
            "[bold]Sanctum cloud-setup wizard — Backblaze B2[/]\n\n"
            "We'll wire a restic repo against your B2 account: paste a key, "
            "auto-create a bucket, init the repo, run a tiny round-trip test, "
            "and update [cyan]~/.sanctum/instance.yaml[/].",
            border_style="cyan",
        )
    )

    # 1 and 2. The operator creates / finds a key in the B2 console, and pastes it
    key_id, app_key = _ask_for_the_key(auto_open=auto_open)

    # 3. Auth probe
    console.print("\n[bold]Step 2.[/] Probing B2 with the supplied key …")
    auth = _b2_authorize(key_id, app_key)
    console.print(f"  [green]✓[/] authorized account {auth.account_id} (apiUrl={auth.api_url})")

    # 4. Bucket: the one from before, or a new one
    stores = {name: f"b2:{name}" for name in _b2_list_buckets(auth, key_id, app_key)}
    old = _store_to_use_again(cfg, stores, _restic_env(key_id, app_key, ""))
    bucket = old or _gen_bucket_name()
    if not old:
        console.print(f"\n[bold]Step 3.[/] Creating private bucket [cyan]{bucket}[/] …")
        _b2_create_bucket(auth, bucket, key_id, app_key)
        console.print("  [green]✓[/] bucket ready")

    # 5. Stash credentials in Keychain (incl. fresh restic passphrase)
    console.print("\n[bold]Step 4.[/] Storing credentials + restic passphrase in Keychain …")
    passphrase = _gen_passphrase()
    replace = Confirm.ask(
        "  overwrite existing entries if present?", default=True
    )
    _keep_the_key(key_id, app_key, replace=replace)
    let_go(lost, persist=persist)
    if not keychain.exists(KEYCHAIN_ACCOUNT_RESTIC, KEYCHAIN_SERVICE_RESTIC):
        _ensure_keychain_entry(
            KEYCHAIN_SERVICE_RESTIC, KEYCHAIN_ACCOUNT_RESTIC, passphrase, replace=False
        )
    else:
        passphrase = keychain.read(
            account=KEYCHAIN_ACCOUNT_RESTIC, service=KEYCHAIN_SERVICE_RESTIC
        )
        console.print("  [dim]reusing existing sanctum-backup-key from Keychain[/]")

    if not old:
        # 6. restic init
        console.print("\n[bold]Step 5.[/] Initializing restic repo …")
        repo = f"b2:{bucket}"
        env = _restic_env(key_id, app_key, passphrase)
        _restic_init(repo, env)
        console.print("  [green]✓[/] repo initialized")

        # 7. Round-trip canary
        console.print("\n[bold]Step 6.[/] Round-trip test (backup + restore + diff) …")
        _round_trip(repo, env)
        console.print("  [green]✓[/] canary survived round-trip")

    # 8. Persist
    if persist:
        console.print("\n[bold]Step 7.[/] Updating ~/.sanctum/instance.yaml …")
        _persist_to_instance_yaml(
            config.instance_path(),
            bucket=bucket,
            keychain_service_restic=KEYCHAIN_SERVICE_RESTIC,
            keychain_account=KEYCHAIN_ACCOUNT_RESTIC,
        )
        console.print("  [green]✓[/] cli.cloud_backup.primary set; .bak file written")
    else:
        console.print(
            "\n[bold]Step 7.[/] [yellow]Skipped persistence (--no-persist).[/] "
            "To wire this up manually, add to your instance.yaml:"
        )
        console.print(
            f"  cli:\n    cloud_backup:\n      primary:\n        kind: restic\n"
            f"        repo: b2:{bucket}\n        keychain:\n"
            f"          service: {KEYCHAIN_SERVICE_RESTIC}\n          account: {KEYCHAIN_ACCOUNT_RESTIC}"
        )

    summary = Table.grid(padding=(0, 2))
    summary.add_column(style="bold cyan")
    summary.add_column()
    summary.add_row("bucket", bucket)
    summary.add_row("repo", f"b2:{bucket}")
    summary.add_row("keychain (b2 keyID)", f"{KEYCHAIN_SERVICE_KEY_ID} / {KEYCHAIN_ACCOUNT}")
    summary.add_row("keychain (b2 appKey)", f"{KEYCHAIN_SERVICE_APP_KEY} / {KEYCHAIN_ACCOUNT}")
    summary.add_row("keychain (restic)", f"{KEYCHAIN_SERVICE_RESTIC} / {KEYCHAIN_ACCOUNT_RESTIC}")
    console.print()
    console.print(Panel.fit(summary, title="[bold green]done[/]", border_style="green"))

    return _SetupResult(
        bucket_name=bucket,
        keychain_service_key_id=KEYCHAIN_SERVICE_KEY_ID,
        keychain_service_app_key=KEYCHAIN_SERVICE_APP_KEY,
        keychain_service_restic=KEYCHAIN_SERVICE_RESTIC,
        keychain_account=KEYCHAIN_ACCOUNT_RESTIC,
    )


def _prompt_validated(
    label: str,
    *,
    validator: Callable[[str], bool],
    hint: str,
    password: bool = False,
    max_attempts: int = 3,
) -> str:
    again = "run this command again when you are ready"
    for attempt in range(1, max_attempts + 1):
        value = Prompt.ask(f"  {label}", password=password).strip()
        if value.lower() == "later":
            msg = "no backup yet"
            raise NoAccountYetError(msg, fix=again)
        if validator(value):
            return value
        console.print(f"  [red]invalid format[/] — {hint} (attempt {attempt}/{max_attempts})")
    msg = f"too many invalid attempts for {label}"
    raise NoAccountYetError(msg, fix=again)
