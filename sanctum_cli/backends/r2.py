"""Cloudflare R2 setup wizard.

R2 is the recommended default for Sanctum cloud backups: 10 GB free
storage, 1 M Class A + 10 M Class B ops/month free, and **zero egress
charges, ever**. The egress-free property is exactly what a backup
target wants — restore drills cost nothing.

The wizard collects three things from the operator:
  - Cloudflare account ID (32 hex chars, also visible in the dashboard URL)
  - R2 access key ID (32 hex chars)
  - R2 secret access key (64 hex chars)

Auth is probed via ListBuckets (S3 GET /) signed with SigV4. Bucket
creation is a single SigV4 PUT against the account endpoint. We do not
require rclone for R2 — restic talks to R2 directly via its native S3
backend, and ``boto3`` is too heavy for what amounts to two API calls.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import shutil
import socket
import string
import subprocess
import tempfile
import webbrowser
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm
from rich.table import Table

from sanctum_cli import config, keychain
from sanctum_cli.backends.b2 import (
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_ACCOUNT_RESTIC,
    KEYCHAIN_SERVICE_RESTIC,
    NO_ACCOUNT_YET,
    STORE_PREFIX,
    _ensure_keychain_entry,
    _gen_passphrase,
    _prompt_validated,
    _store_to_use_again,
    check_the_store_is_there,
    free_slot,
    let_go,
    lost_stores,
    offer_a_new_store,
    old_restic,
)
from sanctum_cli.errors import LocalError, UserError

console = Console()

# Cloudflare canonical formats:
#   Account ID:        32 lowercase hex chars
#   Access Key ID:     32 lowercase hex chars
#   Secret Access Key: 64 lowercase hex chars
R2_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
R2_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
BUCKET_NAME_MAX = 63

KEYCHAIN_SERVICE_R2_ACCESS_KEY = "r2-access-key-id"
KEYCHAIN_SERVICE_R2_SECRET = "r2-secret-access-key"

R2_DASHBOARD_URL = "https://dash.cloudflare.com/?to=/:account/r2/api-tokens"
HTTP_TIMEOUT_S = 10
RESTIC_TIMEOUT_S = 30


@dataclass(frozen=True, slots=True)
class _R2Creds:
    account_id: str
    access_key: str
    secret_key: str

    @property
    def endpoint(self) -> str:
        return f"https://{self.account_id}.r2.cloudflarestorage.com"


@dataclass(frozen=True, slots=True)
class _SetupResult:
    account_id: str
    bucket: str
    repo: str
    keychain_account: str


# ─── Pre-flight ─────────────────────────────────────────────────────


def _preflight(cfg: config.Config, lost: dict[str, str]) -> str:
    """Return the slot to populate: ``primary`` or ``secondary``.

    The "already configured" guard runs BEFORE the restic precheck: a user
    whose slots are full has nothing to do, so telling them to install restic
    would be a misdirecting fix. Only when there is a slot to populate do we
    insist on the restic binary the wizard will actually drive.
    """
    slot = free_slot(cfg, lost)
    if slot is None:
        msg = "both cloud_backup.primary and .secondary already configured"
        raise UserError(
            msg,
            fix=(
                "free a slot by editing ~/.sanctum/instance.yaml directly, then re-run"
            ),
        )
    if not shutil.which("restic"):
        msg = "restic not installed"
        raise UserError(msg, fix="brew install restic && re-run `sanctum cloud setup`")
    if old := old_restic():
        raise old
    return slot


# ─── SigV4 signing ──────────────────────────────────────────────────


def _sigv4_sign(
    creds: _R2Creds,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return headers (incl. Authorization) for an R2 S3 request.

    R2 ignores the region in the credential scope but expects ``auto``;
    using a different region works in practice but ``auto`` is the
    documented contract.
    """
    region = "auto"
    service = "s3"
    host = f"{creds.account_id}.r2.cloudflarestorage.com"

    payload_hash = hashlib.sha256(body).hexdigest()
    now = datetime.now(tz=UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v

    sorted_keys = sorted(headers)
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [method, path, "", canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    k_date = hmac.new(
        ("AWS4" + creds.secret_key).encode(), date_stamp.encode(), hashlib.sha256
    ).digest()
    k_region = hmac.new(k_date, region.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode(), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()

    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 "
        f"Credential={creds.access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    return headers


# ─── R2 API operations ──────────────────────────────────────────────


# Listing and making buckets needs the Admin permission. "Object Read & Write" only opens buckets
# that are there already: https://developers.cloudflare.com/r2/api/tokens/#permissions
TOKEN_PERMISSION = "Admin Read & Write"
_TOKEN_FIX = (
    f"make a new token in the R2 dashboard with the permission '{TOKEN_PERMISSION}'. "
    "'Object Read & Write' is not enough, because it cannot make the bucket. "
    "If the token has that permission, check the account ID"
)


def _list_buckets(creds: _R2Creds) -> list[str]:
    """Auth probe: returns bucket names. Raises UserError on auth failure."""
    headers = _sigv4_sign(creds, "GET", "/")
    try:
        r = httpx.get(creds.endpoint + "/", headers=headers, timeout=HTTP_TIMEOUT_S)
    except httpx.HTTPError as exc:
        msg = f"R2 ListBuckets network failure: {exc}"
        raise UserError(msg, fix="check connectivity to *.r2.cloudflarestorage.com") from exc
    if r.status_code == 403:
        msg = "R2 rejected credentials (403)"
        raise UserError(msg, fix=_TOKEN_FIX)
    if r.status_code != 200:
        msg = f"R2 ListBuckets returned HTTP {r.status_code}: {r.text[:160]}"
        raise UserError(msg)
    # Extract bucket names from the XML — minimal regex avoids an XML dep
    return re.findall(r"<Name>([^<]+)</Name>", r.text)


def _create_bucket(creds: _R2Creds, bucket: str) -> None:
    """Idempotent: BucketAlreadyOwnedByYou is treated as success."""
    headers = _sigv4_sign(creds, "PUT", f"/{bucket}")
    try:
        r = httpx.put(
            f"{creds.endpoint}/{bucket}", headers=headers, timeout=HTTP_TIMEOUT_S
        )
    except httpx.HTTPError as exc:
        msg = f"R2 CreateBucket network failure: {exc}"
        raise UserError(msg) from exc
    if r.status_code == 200:
        return
    if r.status_code == 409 and "BucketAlreadyOwnedByYou" in r.text:
        return
    if r.status_code == 403:
        msg = "R2 does not let this token make a bucket (403)"
        raise UserError(msg, fix=_TOKEN_FIX)
    msg = f"R2 CreateBucket failed (HTTP {r.status_code}): {r.text[:200]}"
    raise UserError(msg)


# ─── Helpers ────────────────────────────────────────────────────────


def _gen_bucket_name() -> str:
    host = socket.gethostname().split(".", 1)[0].lower()
    host = re.sub(r"[^a-z0-9-]", "-", host)[:20]
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    candidate = f"{STORE_PREFIX}{host}-{suffix}"
    return candidate[:BUCKET_NAME_MAX]


def _restic_env(creds: _R2Creds, passphrase: str) -> dict[str, str]:
    import os as _os

    env = dict(_os.environ)
    env["AWS_ACCESS_KEY_ID"] = creds.access_key
    env["AWS_SECRET_ACCESS_KEY"] = creds.secret_key
    env["AWS_DEFAULT_REGION"] = "auto"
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
    if proc.returncode == 0:
        return
    last = (proc.stderr.strip().splitlines() or ["restic init failed"])[-1]
    if "already initialized" in last.lower() or "config file already exists" in last.lower():
        return
    msg = f"restic init failed: {last}"
    raise UserError(msg)


def _round_trip(repo: str, env: dict[str, str]) -> None:
    """Tiny backup + restore + diff to prove the wiring."""
    with tempfile.TemporaryDirectory(prefix="sanctum-r2-canary-") as src_str:
        src = Path(src_str)
        canary = src / "canary.txt"
        canary.write_text("sanctum-r2-setup-canary\n", encoding="utf-8")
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
        with tempfile.TemporaryDirectory(prefix="sanctum-r2-restore-") as dst_str:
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
            restored = Path(dst_str) / canary.relative_to(canary.anchor)
            if not restored.exists() or restored.read_text() != canary.read_text():
                msg = "canary round-trip diff mismatch"
                raise LocalError(msg)


def _persist(
    instance_path: Path,
    *,
    slot: str,
    repo: str,
    keychain_service_restic: str,
    keychain_account: str,
) -> None:
    """Point ``cli.cloud_backup.<slot>`` at the new repo, keeping a ``.bak.<stamp>``.

    :func:`config.set_cloud_backup_slot` does the write: a file that cannot be
    read or built, or whose ``cli`` / ``cli.cloud_backup`` is not a block of
    keys, raises ``ConfigError`` and is left as it was.
    """
    config.set_cloud_backup_slot(
        instance_path,
        slot,
        repo=repo,
        keychain_service=keychain_service_restic,
        keychain_account=keychain_account,
    )


# ─── Wizard ─────────────────────────────────────────────────────────


def _ask_for_the_token(*, auto_open: bool, account_id: str = "") -> _R2Creds:
    """The user makes a token at Cloudflare and pastes it here."""
    keychain.must_be_open()
    console.print(
        f"\n[bold]Step 1.[/] Open the R2 API Tokens page and click "
        f"[cyan]Create API Token[/]. Choose the permission [bold]{TOKEN_PERMISSION}[/]: "
        f"Sanctum lists and makes buckets, and the other permissions cannot do that.\n"
        f"Is R2 new for your account? Then Cloudflare first shows a checkout, also for the free "
        f"10 GB, and it can ask for a payment card.\n"
        f"[dim]{R2_DASHBOARD_URL}[/]"
    )
    if auto_open:
        webbrowser.open(R2_DASHBOARD_URL)
    console.print(NO_ACCOUNT_YET)
    account_id = account_id or _prompt_validated(
        "Cloudflare account ID (32 hex chars — see the URL of the R2 dashboard)",
        validator=lambda v: bool(R2_HEX32_RE.match(v.strip().lower())),
        hint="32 lowercase hex characters",
    )
    access_key = _prompt_validated(
        "R2 access key ID (32 hex chars)",
        validator=lambda v: bool(R2_HEX32_RE.match(v.strip().lower())),
        hint="32 lowercase hex characters",
    )
    secret_key = _prompt_validated(
        "R2 secret access key (64 hex chars)",
        validator=lambda v: bool(R2_HEX64_RE.match(v.strip().lower())),
        hint="64 lowercase hex characters",
        password=True,
    )
    return _R2Creds(
        account_id=account_id.lower(),
        access_key=access_key.lower(),
        secret_key=secret_key.lower(),
    )


def _keep_the_token(creds: _R2Creds, *, replace: bool = True) -> None:
    _ensure_keychain_entry(
        KEYCHAIN_SERVICE_R2_ACCESS_KEY, KEYCHAIN_ACCOUNT, creds.access_key, replace=replace
    )
    _ensure_keychain_entry(
        KEYCHAIN_SERVICE_R2_SECRET, KEYCHAIN_ACCOUNT, creds.secret_key, replace=replace
    )


def renew_token(repo: str, *, auto_open: bool = True) -> None:
    """The store is in the settings, but its R2 token is not in the Keychain: take a new one."""
    creds = _ask_for_the_token(auto_open=auto_open, account_id=_account_of(repo))
    take_new_token(repo, creds.access_key, creds.secret_key)


def take_new_token(repo: str, access_key: str, secret_key: str) -> None:
    """Keep this token for a store that is in the settings, but only if it reaches the store."""
    creds = _R2Creds(_account_of(repo), access_key.lower(), secret_key.lower())
    if not (R2_HEX32_RE.match(creds.access_key) and R2_HEX64_RE.match(creds.secret_key)):
        msg = "this is not a whole R2 token"
        fix = "the access key ID has 32 characters, and the secret access key has 64. Copy both again"
        raise UserError(msg, fix=fix)
    check_the_store_is_there(repo, _list_buckets(creds))
    _keep_the_token(creds)


def _account_of(repo: str) -> str:
    """The Cloudflare account ID stands in the address of the store, with or without https://."""
    return re.split("[:/]", repo.partition(".")[0])[-1]


def run_wizard(*, auto_open: bool = True, persist: bool = True) -> _SetupResult:
    cfg = config.load()
    lost = lost_stores(cfg)
    target_slot = _preflight(cfg, lost)
    if lost:
        offer_a_new_store(list(lost.values()))

    console.print(
        Panel.fit(
            f"[bold]Sanctum cloud-setup wizard — Cloudflare R2[/]\n\n"
            f"R2 is the recommended default: 10 GB storage + 1 M Class A + 10 M Class B "
            f"free monthly, and [bold]no egress charges, ever[/]. Restore drills cost $0.\n\n"
            f"Three values to paste: Cloudflare account ID, R2 access key ID, R2 secret "
            f"access key. The wizard verifies them against R2, creates a private bucket, "
            f"initializes restic, runs a round-trip canary, and writes "
            f"[cyan]cli.cloud_backup.{target_slot}[/] in [cyan]~/.sanctum/instance.yaml[/].",
            border_style="cyan",
        )
    )

    # 1 and 2. The operator makes a token on the R2 page, and pastes it
    creds = _ask_for_the_token(auto_open=auto_open)

    # 3. Auth probe
    console.print("\n[bold]Step 2.[/] Probing R2 with the supplied credentials …")
    buckets = _list_buckets(creds)
    console.print(
        f"  [green]✓[/] credentials work · {len(buckets)} existing bucket(s) on this account"
    )

    # 4. Bucket: the one from before, or a new one
    stores = {name: f"s3:{creds.endpoint}/{name}" for name in buckets}
    old = _store_to_use_again(cfg, stores, _restic_env(creds, ""))
    bucket = old or _gen_bucket_name()
    if not old:
        console.print(f"\n[bold]Step 3.[/] Creating private bucket [cyan]{bucket}[/] …")
        _create_bucket(creds, bucket)
        console.print("  [green]✓[/] bucket ready")

    # 5. Keychain
    console.print("\n[bold]Step 4.[/] Storing credentials + restic passphrase in Keychain …")
    replace = Confirm.ask("  overwrite existing R2 entries if present?", default=True)
    _keep_the_token(creds, replace=replace)
    let_go(lost, persist=persist)
    if not keychain.exists(KEYCHAIN_ACCOUNT_RESTIC, KEYCHAIN_SERVICE_RESTIC):
        passphrase = _gen_passphrase()
        _ensure_keychain_entry(
            KEYCHAIN_SERVICE_RESTIC, KEYCHAIN_ACCOUNT_RESTIC, passphrase, replace=False
        )
    else:
        passphrase = keychain.read(
            account=KEYCHAIN_ACCOUNT_RESTIC, service=KEYCHAIN_SERVICE_RESTIC
        )
        console.print("  [dim]reusing existing sanctum-backup-key from Keychain[/]")

    repo = f"s3:{creds.endpoint}/{bucket}"
    if not old:
        # 6. restic init
        console.print(f"\n[bold]Step 5.[/] Initializing restic repo …\n  [dim]{repo}[/]")
        env = _restic_env(creds, passphrase)
        _restic_init(repo, env)
        console.print("  [green]✓[/] repo initialized")

        # 7. Round-trip canary
        console.print("\n[bold]Step 6.[/] Round-trip test (backup + restore + diff) …")
        _round_trip(repo, env)
        console.print("  [green]✓[/] canary survived round-trip")

    # 8. Persist
    if persist:
        console.print(f"\n[bold]Step 7.[/] Updating ~/.sanctum/instance.yaml ({target_slot}) …")
        _persist(
            config.instance_path(),
            slot=target_slot,
            repo=repo,
            keychain_service_restic=KEYCHAIN_SERVICE_RESTIC,
            keychain_account=KEYCHAIN_ACCOUNT_RESTIC,
        )
        console.print(f"  [green]✓[/] cli.cloud_backup.{target_slot} set; .bak file written")
    else:
        console.print(
            "\n[bold]Step 7.[/] [yellow]Skipped persistence (--no-persist).[/] To wire this manually:"
        )
        console.print(
            f"  cli:\n    cloud_backup:\n      primary:\n        kind: restic\n"
            f"        repo: {repo}\n        keychain:\n"
            f"          service: {KEYCHAIN_SERVICE_RESTIC}\n          account: {KEYCHAIN_ACCOUNT_RESTIC}"
        )

    summary = Table.grid(padding=(0, 2))
    summary.add_column(style="bold cyan")
    summary.add_column()
    summary.add_row("slot", target_slot)
    summary.add_row("account", creds.account_id)
    summary.add_row("bucket", bucket)
    summary.add_row("repo", repo)
    summary.add_row("keychain (R2 access key)", f"{KEYCHAIN_SERVICE_R2_ACCESS_KEY} / {KEYCHAIN_ACCOUNT}")
    summary.add_row("keychain (R2 secret)", f"{KEYCHAIN_SERVICE_R2_SECRET} / {KEYCHAIN_ACCOUNT}")
    summary.add_row("keychain (restic)", f"{KEYCHAIN_SERVICE_RESTIC} / {KEYCHAIN_ACCOUNT_RESTIC}")
    console.print()
    console.print(Panel.fit(summary, title="[bold green]done[/]", border_style="green"))

    return _SetupResult(
        account_id=creds.account_id,
        bucket=bucket,
        repo=repo,
        keychain_account=KEYCHAIN_ACCOUNT_RESTIC,
    )
