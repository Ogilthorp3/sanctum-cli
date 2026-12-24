"""``sanctum haus`` — full Rust Sanctum Engine installer, PKI, configs & LaunchAgents.

Installs and manages ALL production Rust services from ``sanctum-rs`` (signed
Apple Silicon arm64 binaries + ``mlx.metallib``) into ``~/.sanctum/bin/``,
mints a unique per-machine mTLS PKI (``~/.sanctum/certs/``), downloads the local
Dragon model + Jedi-Trials-verified R1 champion LoRA, generates portable
``proxyd`` / ``instance.yaml`` configs, and installs macOS user LaunchAgents so
every Sanctum feature (``sanctum chat``, ``sanctum council``, ``sanctum brainstorm``,
Yoda on Signal via Rust ``proxyd :4040`` → ``sanctum-presidio`` → ``sanctum-mlx :1337``,
EventBus, RAM triage, Watchdog, Memory Vault) runs natively on any Apple Silicon Mac.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import httpx
import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from sanctum_cli import (
    brain,
    config,
    hive_pulse,
    keychain,
    model_pins,
    preflight,
    release_feed,
    release_trust,
    upkeep,
)
from sanctum_cli.commands import agent
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.errors import LocalError
from sanctum_cli.mesh.metrics import detect_chip, detect_ram_gb
from sanctum_cli.upkeep import mint_local_pki

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

console = Console()
app = typer.Typer(
    name="haus",
    help="Install, run, inspect, and update the full Sanctum Rust engine suite (sanctum-rs).",
    no_args_is_help=True,
)

ENV_RUST_STATE = "SANCTUM_RUST_STATE"
DEFAULT_RUST_TAG = "rust-v1.0.12"
DEFAULT_RUST_URL = (
    "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/"
    "rust-v1.0.12/sanctum-rust-suite-arm64.tar.gz"
)
DEFAULT_RUST_SHA256 = "77473652f74686281cf052b9110a226da72594f397a30140911fc3182bc9a299"
# The oldest macOS that can run the suite above. The field min_macos of the update feed wins.
DEFAULT_RUST_MIN_MACOS = "27.3"
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# How long an old process may take to end before launchd takes its successor.
JOB_END_WAIT_S = 60.0
STILL_ENDING = 36  # launchctl: the job goes, but its process needs some more seconds
NO_REPLY = -1  # launchctl did not answer in time, and that says nothing about the job


def _is_valid_sha256(digest: str | None) -> bool:
    return bool(digest and _SHA256_RE.fullmatch(digest.strip()))


def _is_allowed_release_url(
    url: str,
    *,
    extra_hosts: frozenset[str] = frozenset(),
    allow_custom_transport: bool = False,
    redirected: bool = False,
) -> bool:
    if allow_custom_transport:  # tests with their own transport
        parsed = urllib.parse.urlparse(url.strip())
        return bool(parsed.scheme == "https" and parsed.hostname and not parsed.username)
    return release_trust.is_release_url(url, redirected=redirected, extra_hosts=extra_hosts)

CATHEDRAL_PREWARM_TXT = (
    "<|im_start|>system\n"
    "You are a jedi in the Sanctum council. You think carefully, respond truthfully, "
    "and prefer concise honesty over comfortable hedging.\n"
    "<|im_end|>\n"
    "<|im_start|>user\n"
)

# Core always-on LaunchAgent services provisioned for a full Sanctum Hub
CORE_LAUNCHAGENTS: tuple[tuple[str, str], ...] = (
    ("haus.sanctum.presidio", "sanctum-presidio"),
    ("haus.sanctum.memory-vault", "sanctum-memory"),
    ("haus.sanctum.mlx", "sanctum-mlx"),
    ("haus.sanctum.mlx-coder", "sanctum-mlx"),
    ("haus.sanctum.proxyd", "proxyd"),
    ("haus.sanctum.force-flow", "sanctum-force-flow"),
    ("haus.sanctum.msg-bus", "sanctum-msg-bus"),
    ("haus.sanctum.chitti", "sanctum-chitti"),
    ("haus.sanctum.thalamus", "sanctum-thalamus"),
    ("haus.sanctum.triage", "sanctum-triage"),
    ("haus.sanctum.watchdog", "sanctumd"),
    ("haus.sanctum.castellan", "castellan"),
    ("haus.sanctum.chi", "sanctum-chi"),
    ("haus.sanctum.endocrine-gland", "sanctum"),
    ("haus.sanctum.r2d2", "sanctum"),
)

# Services that only older versions installed. The pressure valve was made for 1 Mac with 64 GB. It
# counts the file cache of macOS as used memory, so almost every other Mac looks like an emergency
# to it. It stopped the memory vault while the brain loaded its model, and nothing started the vault
# again. It could also freeze or kill a virtual machine of the user.
RETIRED_LAUNCHAGENTS = ("haus.sanctum.pressure-valve",)
RETIRED_PROGRAMS = ("sanctum-pressure-valve",)


def sanctum_root() -> Path:
    return Path.home() / ".sanctum"


def rust_state_path() -> Path:
    override = os.environ.get(ENV_RUST_STATE, "").strip()
    if override:
        return Path(override).expanduser()
    return sanctum_root() / "state" / "rust-suite.json"


def load_rust_state() -> dict[str, Any]:
    path = rust_state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_rust_state(data: dict[str, Any]) -> None:
    path = rust_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def is_rust_suite_installed() -> bool:
    st = load_rust_state()
    return bool(st.get("release_tag")) and (sanctum_root() / "bin" / "sanctum-mlx").is_file()


def uses_a_coder() -> bool:
    """False on a Mac with less than 60 GB: there 1 brain does all the work."""
    plist = Path.home() / "Library" / "LaunchAgents" / "haus.sanctum.mlx-coder.plist"
    return plist.is_file() or not is_rust_suite_installed()


def is_operator_haus() -> bool:
    """Protect a pre-existing production operator hub from accidental overwrite."""
    root = sanctum_root()
    return (
        (root / "secrets" / "ha-token").is_file()
        and (root / "launchagents" / "live" / "haus.sanctum.signal-cli.plist").is_file()
    )


def is_fleet_satellite_or_pinned() -> bool:
    """Protect a declared fleet satellite or manifest-pinned lane install from overwrite."""
    root = sanctum_root()
    return (
        config.instance_role(root / "instance.yaml") == "satellite"
        or (root / "bin" / "sanctum-mlx.manifest.json").is_file()
    )


def has_daily_upkeep() -> bool:
    """False on an operator hub and on a satellite: other tools look after their files."""
    return not (is_operator_haus() or is_fleet_satellite_or_pinned())


OPERATOR_HUB_SUITE_SKIP = (
    "skipped on this operator hub: its engines are deployed by their own lanes "
    "(`sanctum haus update --force` replaces them with the public suite)"
)

SATELLITE_SUITE_SKIP = (
    "skipped on this fleet satellite: its engines are managed by fleet_sync / manifest lanes "
    "(`sanctum haus update --force` replaces them with the public suite)"
)

NO_SUITE = "There is no Rust suite on this Mac. `sanctum haus install` installs it"


def fetch_latest_rust_release(
    *, transport: httpx.BaseTransport | None = None
) -> dict[str, str]:
    """The newest Rust suite of the update feed (``hive.sanctum.run/latest.json``).

    Raises :class:`release_feed.FeedError` when the feed does not name one that we can use.
    """
    endpoint = hive_pulse._endpoint()
    extra_hosts: frozenset[str] = frozenset()
    if transport is not None:
        ep_parsed = urllib.parse.urlparse(endpoint)
        if ep_parsed.scheme == "https" and ep_parsed.hostname:
            extra_hosts = frozenset({ep_parsed.hostname.lower()})
    data = release_feed.read(transport=transport)
    tag = str(data.get("rust_tag") or "").strip()
    url = str(data.get("rust_url") or "").strip()
    sha = str(data.get("rust_sha256") or "").strip()
    if not (
        tag.startswith("rust-")
        and release_feed.number(tag)
        and _is_valid_sha256(sha)
        and _is_allowed_release_url(url, extra_hosts=extra_hosts)
    ):
        msg = f"the update feed {endpoint}/latest.json names no Rust suite that this program accepts"
        raise release_feed.FeedError(msg)
    min_macos = str(data.get("min_macos") or "").strip()
    return {
        "rust_tag": tag,
        "rust_url": url,
        "rust_sha256": sha,
        "min_macos": min_macos if release_feed.number(min_macos) else DEFAULT_RUST_MIN_MACOS,
    }


def rust_release_to_install(
    *, transport: httpx.BaseTransport | None = None
) -> tuple[dict[str, str], str | None]:
    """The Rust suite for a new install, and 1 sentence when it is not the one of the feed.

    A new install may use the version that is built into this program. An update may not.
    """
    built_in = {
        "rust_tag": DEFAULT_RUST_TAG,
        "rust_url": DEFAULT_RUST_URL,
        "rust_sha256": DEFAULT_RUST_SHA256,
        "min_macos": DEFAULT_RUST_MIN_MACOS,
    }
    try:
        latest = fetch_latest_rust_release(transport=transport)
    except release_feed.FeedError as exc:
        return built_in, f"Using the built-in Rust suite {DEFAULT_RUST_TAG}, because {exc}."
    if release_feed.is_newer(DEFAULT_RUST_TAG, latest["rust_tag"]):
        return built_in, None
    return latest, None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_extract_tar_gz(tar_path: Path, dest: Path) -> list[str]:
    """Safely extract flat/nested Rust binaries + metallib into ``dest`` (no traversal)."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    installed: list[str] = []
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            base = Path(member.name).name
            if not base or base.startswith(".") or "/" in base or "\\" in base:
                continue
            target = (dest_resolved / base).resolve()
            if target.parent != dest_resolved:
                msg = f"unsafe tar entry rejected: {member.name}"
                raise ValueError(msg)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                continue
            tmp_target = dest_resolved / f".{base}.tmp"
            with src_fh, tmp_target.open("wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh)
            if base.endswith((".metallib", ".safetensors", ".txt", ".json")):
                tmp_target.chmod(0o644)
            else:
                tmp_target.chmod(0o755)
            tmp_target.replace(target)
            installed.append(base)
    return sorted(set(installed))


def _make_download_progress() -> Progress:
    """Live Rich byte/speed/ETA progress bar for multi-hundred-MB and multi-GB downloads."""
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=24),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=True,
        disable=bool(os.environ.get("PYTEST_CURRENT_TEST")),
    )


def download_and_install_rust_suite(
    url: str,
    expected_sha256: str,
    bin_dir: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    before_install: Callable[[], None] | None = None,
) -> tuple[str, list[str]]:
    """Download, verify (SHA-256 and Apple signature) and atomically install the Rust suite.

    ``before_install`` runs after all checks, right before the first file is replaced.
    """
    clean_sha = (expected_sha256 or "").strip()
    if not _is_valid_sha256(clean_sha):
        msg = "expected_sha256 must be a valid 64-character hex SHA-256 digest"
        raise ValueError(msg)
    if not _is_allowed_release_url(url, allow_custom_transport=transport is not None):
        msg = f"refusing untrusted or non-HTTPS Rust suite release URL: {url}"
        raise ValueError(msg)
    with tempfile.TemporaryDirectory(prefix="sanctum-rust-") as td:
        tar_path = Path(td) / "sanctum-rust-suite-arm64.tar.gz"
        with (
            httpx.Client(timeout=600.0, follow_redirects=True, transport=transport) as client,
            client.stream("GET", url) as resp,
        ):
            if transport is None and not _is_allowed_release_url(
                str(resp.url), redirected=True
            ):
                msg = f"refusing redirect to untrusted Rust suite release host: {resp.url}"
                raise ValueError(msg)
            resp.raise_for_status()
            total_len = int(resp.headers.get("content-length") or "0") or None
            with _make_download_progress() as progress, tar_path.open("wb") as out_fh:
                task_id = progress.add_task("sanctum-rust-suite-arm64.tar.gz", total=total_len)
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    out_fh.write(chunk)
                    progress.update(task_id, advance=len(chunk))

        actual_sha = _sha256_file(tar_path)
        if actual_sha.lower() != clean_sha.lower():
            msg = (
                f"SHA-256 mismatch for Rust suite: "
                f"expected {clean_sha[:16]}…, got {actual_sha[:16]}…"
            )
            raise ValueError(msg)

        if transport is None:
            # The hash comes from the same feed as the address. The signature does not.
            staged = Path(td) / "staged"
            release_trust.require_signed_suite(staged, _safe_extract_tar_gz(tar_path, staged))
        if before_install is not None:
            before_install()
        binaries = _safe_extract_tar_gz(tar_path, bin_dir)
        return actual_sha, binaries


# ── The way back to the suite from before ────────────────────────────


# In the state of the suite, while nobody has seen its programs work since they changed.
NO_ANSWER_YET = "no_answer_yet"


def _after_a_failed_download(exc: Exception) -> str:
    """The next step. Empty when the error names it already."""
    if isinstance(exc, httpx.HTTPStatusError):
        return (
            "The server answered with an error, so your connection works. Run "
            "[cyan]sanctum haus install[/] again later. When that does not help, run "
            "[cyan]sanctum bug-report[/]."
        )
    if isinstance(exc, httpx.HTTPError):
        return "Check your internet connection, then run [cyan]sanctum haus install[/] again."
    return ""


def kept_suite_dir() -> Path:
    return sanctum_root() / "state" / "suite-before"


def kept_suite() -> dict[str, Any]:
    """The state of the suite from before the last update. Empty when none is kept."""
    try:
        data = json.loads((kept_suite_dir() / "rust-suite.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_kept(state: dict[str, Any]) -> bool:
    """True when the kept suite is the one that this state names."""
    kept = kept_suite()
    return bool(kept) and all(kept.get(k) == state.get(k) for k in ("release_tag", "tar_sha256"))


def suite_files(state: dict[str, Any]) -> list[str]:
    """The files in ``~/.sanctum/bin`` that this state calls ours. Only plain names, never a path."""
    names = state.get("binaries")
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n and "/" not in n and not n.startswith(".")]


def _give_another_name(source: Path, target: Path) -> None:
    """A second name for the same file. A copy, where the disk cannot do that."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _keep_suite(new_sha256: str) -> None:
    """Keep the programs of now and their state, right before new programs replace them.

    A second name needs no space. The old program stays whole under it, because
    :func:`_safe_extract_tar_gz` never writes into a file that is there: it moves a new file over
    the old name. Only 1 older suite is kept, and a second install of the same suite does not push
    it out.

    When the state names the kept suite, an update or a rollback stopped in the middle. Then the
    programs are a mix of 2 suites, and the kept ones are the good ones. The same when nobody has
    seen the programs of now work.
    """
    state = load_rust_state()
    if _is_kept(state) or str(state.get("tar_sha256")).lower() == new_sha256.lower():
        return
    if state.get(NO_ANSWER_YET) and kept_suite():
        return
    bin_dir, kept = sanctum_root() / "bin", kept_suite_dir()
    ours = [bin_dir / name for name in suite_files(state)]
    ours = [path for path in ours if path.is_file() and not path.is_symlink()]
    if not ours:
        return
    new = kept.with_name("suite-before.new")
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    for path in ours:
        _give_another_name(path, new / path.name)
    state["binaries"] = [path.name for path in ours]
    (new / "rust-suite.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(kept, ignore_errors=True)
    new.replace(kept)


def _only_in(before: Iterable[str], now: Iterable[str]) -> list[str]:
    """The names that ``now`` does not have. For the disk of a Mac, ``A`` and ``a`` are 1 file."""
    there = {name.casefold() for name in now}
    return [name for name in before if name.casefold() not in there]


def _remove_programs_that_left(before: Iterable[str], now: list[str]) -> None:
    """Remove the programs that the new suite no longer has. ``suite-before`` still has them.

    Without this they stay for good: the state names only the programs of the new suite, and an
    uninstall removes only what the state names.
    """
    if not has_daily_upkeep():
        return
    for name in _only_in(before, now):
        path = sanctum_root() / "bin" / name
        if not path.is_symlink():
            with contextlib.suppress(OSError):  # a program too many stops nothing
                path.unlink(missing_ok=True)


def _put_suite_back() -> None:
    """Make the kept suite the installed one again, and remember to leave out the one that goes.

    The state changes first, so that :func:`_keep_suite` and a second try know what happened when
    this one stops in the middle.
    """
    kept, before, now = kept_suite_dir(), kept_suite(), load_rust_state()
    bin_dir, names = sanctum_root() / "bin", suite_files(before)
    missing = [name for name in names if not (kept / name).is_file()]
    if missing or not names:
        msg = f"the older suite is not complete: {', '.join(missing) or 'it has no files'}"
        raise RuntimeError(msg)
    if not _is_kept(now):
        now["went_back_from"] = {k: now.get(k) for k in ("release_tag", "tar_sha256", "binaries")}
        now.update({k: before.get(k) for k in (*now["went_back_from"], "updated_at")})
        now[NO_ANSWER_YET] = True
        save_rust_state(now)
    for name in names:
        target = bin_dir / name
        if target.is_file() and target.samefile(kept / name):
            continue
        # Never ".NAME.tmp": _safe_extract_tar_gz writes into a file of that name.
        tmp = bin_dir / f".{name}.back"
        tmp.unlink(missing_ok=True)
        _give_another_name(kept / name, tmp)
        tmp.replace(target)
    for name in _only_in(suite_files(refused_suite(now)), names):
        (bin_dir / name).unlink(missing_ok=True)
    _stage_ablation_banks(sanctum_root())
    (kept / "rust-suite.json").unlink()
    shutil.rmtree(kept, ignore_errors=True)


def _undo_half_an_update() -> str:
    """After an error in the middle, some programs can be new and others old. Says what it did."""
    state = load_rust_state()
    if not _is_kept(state):
        return ""  # no program was replaced yet
    try:
        _put_suite_back()
    except (OSError, RuntimeError) as exc:
        return _not_put_back(state, exc)
    return f". You still have {state['release_tag']}"


def _not_put_back(state: dict[str, Any], exc: Exception) -> str:
    return (
        f". Sanctum could not put {state.get('release_tag')} back: {exc}. "
        "`sanctum haus rollback` tries it again"
    )


def refused_suite(state: dict[str, Any]) -> dict[str, Any]:
    """The suite that this Mac went back from. Empty when there is none."""
    left = state.get("went_back_from")
    return left if isinstance(left, dict) and left.get("release_tag") else {}


def _is_refused(state: dict[str, Any], sha256: str) -> bool:
    """The SHA-256 decides: a repaired suite with the same tag is another suite."""
    return str(refused_suite(state).get("tar_sha256")).lower() == sha256.lower()


def _refusal(tag: str) -> str:
    return (
        f"`sanctum update` leaves out {tag} and installs the next newer suite. "
        f"`sanctum haus update --force` installs {tag} anyway."
    )


def _way_back_line() -> str:
    tag = kept_suite().get("release_tag")
    return f"\n[cyan]sanctum haus rollback[/] puts the suite from before back: {tag}." if tag else ""


def nobody_to_ask(needed: Iterable[str]) -> str:
    """What to say when a service that must answer rests."""
    wakes = "sanctum hive tb5 down" if parked_services() & set(needed) else "sanctum haus start"
    return f"A service that must answer is stopped, so there is nobody to ask. `{wakes}` starts it"


def _remove_retired_services() -> None:
    """Stop the services that only older versions installed, and remove their jobs and programs."""
    if not has_daily_upkeep():
        return
    # An update by 1.0.22 leaves the program there, and the state of the new suite has no word of it.
    if now := suite_files(load_rust_state()):
        _remove_programs_that_left(RETIRED_PROGRAMS, now)
    for label in RETIRED_LAUNCHAGENTS:
        _remove_job(label)


def _remove_job(label: str) -> None:
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if plist_path.is_file():
        _launchctl("bootout", f"gui/{os.getuid()}/{label}")
        plist_path.unlink(missing_ok=True)  # the heartbeat can do the same at this moment


def services_in_launchd() -> dict[str, bool]:
    """Each installed service of the suite, and whether launchd has it."""
    agents_dir, domain = Path.home() / "Library" / "LaunchAgents", f"gui/{os.getuid()}"
    installed = [label for label, _ in CORE_LAUNCHAGENTS if (agents_dir / f"{label}.plist").is_file()]
    return {label: _launchctl("print", f"{domain}/{label}") != 113 for label in installed}


def parked_services() -> set[str]:
    """The services that make room for a model on 2 Macs, until ``sanctum hive tb5 down``."""
    from sanctum_cli.hive.tb5_autodock import is_cluster_process_alive
    from sanctum_cli.hive.tb5_cluster import load_cluster_state

    lease = load_cluster_state()
    return set(lease.get("parked_services") or []) if is_cluster_process_alive(lease) else set()


def services_away() -> tuple[list[str], list[str]]:
    """The installed services that launchd does not have: the lost ones, and the ones that rest.

    A service rests when the user stopped it, or when it makes room for a model on 2 Macs. When
    launchd has none of them at all, the user ran ``sanctum haus stop``, and nothing is lost.
    """
    services = services_in_launchd()
    away = [label for label, there in services.items() if not there]
    if not away or len(away) == len(services):
        return [], []
    on_purpose = agent.stopped_by_user() | parked_services()
    return (
        [label for label in away if label not in on_purpose],
        [label for label in away if label in on_purpose],
    )


def lost_services() -> list[str]:
    return services_away()[0]


def why_they_rest(resting: list[str]) -> str:
    """The services that the user stopped, and the ones that make room, each with the way back."""
    parked = parked_services()
    stopped = ", ".join(label for label in resting if label not in parked)
    makes_room = ", ".join(label for label in resting if label in parked)
    lines = []
    if stopped:
        lines.append(f"Stopped on purpose: {stopped}. `sanctum haus start` starts it.")
    if makes_room:
        lines.append(
            f"Makes room for a model on 2 Macs: {makes_room}. `sanctum hive tb5 down` starts it."
        )
    return " ".join(lines)


def services_without_a_file() -> list[str]:
    """What ``sanctum haus install`` made, and whose file in LaunchAgents is gone since."""
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    made = load_rust_state().get("launchagents") or []
    return [
        label
        for label, _ in CORE_LAUNCHAGENTS
        if label in made and not (agents_dir / f"{label}.plist").is_file()
    ]


def file_is_gone(labels: list[str]) -> str:
    return f"The file that starts {', '.join(labels)} is gone. `sanctum haus install` writes it again."


def services_problem() -> str:
    """Which services macOS did not start although nobody wanted that, and the next step. Else ""."""
    lost = lost_services() if has_daily_upkeep() else []
    return f"macOS did not start {', '.join(lost)}. Run `sanctum haus start`." if lost else ""


def _forget_old_stops() -> None:
    """After a logout, the login starts every service again. Then the note of its stop is old.

    Not in the first minutes: launchd also has a service whose process is still ending.
    """
    stopped = agent.stopped_by_user()
    if not stopped or time.time() - agent.stopped_path().stat().st_mtime < 600:
        return
    domain = f"gui/{os.getuid()}"
    back = {label for label in stopped if _launchctl("print", f"{domain}/{label}") == 0}
    if back:
        agent.save_stopped(stopped - back)


def _start_lost_services() -> list[str]:
    """Start each lost service again, and return the labels of the ones that launchd took.

    Up to 1.0.22 an install or an update could lose the brain: launchd refused the new job, and
    nobody said so. And the pressure valve stopped the memory vault.
    """
    if not has_daily_upkeep():
        return []
    _remove_retired_services()
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    return [label for label in lost_services() if load_job(agents_dir / f"{label}.plist", label)]


def _care_for_services() -> str:
    """The daily upkeep of the services. Returns the problem that is left, or ""."""
    _start_lost_services()
    return services_problem()


def _nothing_new(state: dict[str, Any], said: str, *, dry_run: bool) -> tuple[bool, str]:
    """There is no newer suite to install. But the one that is here must run."""
    if dry_run:
        return True, said
    back = _start_lost_services()
    if back:
        said = f"{said}. Started again, because macOS had lost it: {', '.join(back)}"
    if problem := services_problem():
        return False, f"{said}. {problem}"
    if not back and not state.get(NO_ANSWER_YET):
        return True, said
    if not (are_awake(_needed(state)) if back else _restart_suite(state)):
        return True, f"{said}. {nobody_to_ask(_needed(state))}"
    works, answer = _ask_suite(state)
    if works:
        return True, f"{said}. {answer[:1].upper()}{answer[1:]}"
    return False, f"{said}. But {answer}.\n{brain.NEXT_STEPS}"


def _needed(state: dict[str, Any]) -> tuple[str, ...]:
    """The services that must run so that :func:`_ask_suite` can get an answer."""
    return (upkeep.PROXY, upkeep.BRAIN) if has_local_model(state) else (upkeep.PROXY,)


def are_awake(needed: Iterable[str]) -> bool:
    there = services_in_launchd()
    return all(there.get(label) for label in needed)


def _restart_suite(state: dict[str, Any]) -> bool:
    """Restart the core services. False when somebody stopped one that :func:`_ask_suite` needs.

    Certificates that need new ones get them now. Else the next heartbeat makes them, and restarts
    the brain while the user waits for its answer. A new CA concerns the services that read it too.
    """
    if has_daily_upkeep():
        upkeep.renew_at_install(sanctum_root() / "certs")
    _start_lost_services()
    outcome = upkeep.restart({**dict(CORE_LAUNCHAGENTS), **dict.fromkeys(upkeep.CA_READERS)})
    return all(outcome[label] != upkeep.STOPPED for label in _needed(state))


def _ask_suite(state: dict[str, Any], *, proxy_counts: bool = True) -> tuple[bool, str]:
    """Does the suite work? Yes or no, and the reason for the user.

    The brain must answer a question. A Mac without a model has no brain. There the proxy decides,
    because every other part talks through it.
    """
    if has_local_model(state):
        console.print(f"  [dim]{brain.WAITING}[/]")
        try:
            with console.status("[bold cyan]Waiting for the local brain…[/]", spinner="dots"):
                answer = brain.wait_for_answer(timeout_s=brain.START_TIMEOUT_S)
        except brain.BrainError as exc:
            return False, f"the local brain does not answer: {exc}"
        _it_answered()
        return True, f"the local brain answered in {answer.seconds:.1f}s"
    if not proxy_counts:
        return True, ""
    deadline = time.monotonic() + 60
    while not proxyd_health():
        if time.monotonic() >= deadline:
            return False, "the proxy on port 4040 does not answer"
        time.sleep(2)
    _it_answered()
    return True, "the proxy answers"


def _it_answered() -> None:
    """Take :data:`NO_ANSWER_YET` out of the state. When that fails, the next update asks again."""
    state = load_rust_state()
    if state.pop(NO_ANSWER_YET, None):
        with contextlib.suppress(OSError):
            save_rust_state(state)


def _finish_the_last_update(state: dict[str, Any]) -> str:
    """Do what an update or a rollback did not get to, because somebody stopped it.

    Returns why the update of now must end here, or "".
    """
    tag = state["release_tag"]
    if _is_kept(state):
        # It stopped between 2 files, so the programs can be a mix. The kept suite is whole.
        console.print(
            f"  [yellow]An update or a rollback stopped in the middle. Putting {tag} back…[/]"
        )
        try:
            with contextlib.suppress(RuntimeError):  # it is not whole, so only a newer one helps
                _put_suite_back()
        except OSError as exc:
            return f"not updated{_not_put_back(state, exc)}"
        state[NO_ANSWER_YET] = True
    elif state.get(NO_ANSWER_YET) and kept_suite() and _restart_suite(state):
        # It stopped before the answer, so nobody has seen this suite work.
        works, said = _ask_suite(state)
        if not works:
            return _go_back(state, f"{tag} is installed", said)
        state.pop(NO_ANSWER_YET)
    return ""


def _go_back(state: dict[str, Any], done: str, said: str, *, proxy_counts: bool = True) -> str:
    """The suite of this state does not work: put the one from before back. Says what happened."""
    new_tag, old_tag = state["release_tag"], kept_suite().get("release_tag")
    if not old_tag:
        return f"{done}, but {said}.\n{brain.NEXT_STEPS}"
    console.print(f"  [yellow]With {new_tag}, {escape(said)}. Putting {old_tag} back…[/]")
    try:
        _put_suite_back()
    except (OSError, RuntimeError) as exc:
        return f"{done}, but {said}{_not_put_back({'release_tag': old_tag}, exc)}"
    _restart_suite(state)
    old_works, old_said = _ask_suite(state, proxy_counts=proxy_counts)
    if old_works:
        return (
            f"{new_tag} does not work on this Mac: {said}.\n"
            f"Sanctum put {old_tag} back, and {old_said}. {_refusal(new_tag)}"
        )
    now = load_rust_state()
    for key in ("went_back_from", NO_ANSWER_YET):
        now.pop(key, None)
    save_rust_state(now)
    return (
        f"{done}, but {said}.\nSanctum put {old_tag} back, and there is no answer either. "
        f"So {new_tag} is probably not the cause.\n{brain.NEXT_STEPS}"
    )


def _write_secret_file(path: Path, content: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def ensure_local_tokens(secrets_dir: Path, *, sync_keychain: bool = False) -> None:
    """Create unique per-machine IPC & notify tokens if missing (0600)."""
    for name in ("control-plane-ipc.token", "force-flow-notify.token", "proxyd-api-key"):
        p = secrets_dir / name
        if not p.is_file():
            _write_secret_file(p, (secrets.token_hex(32) + "\n").encode("utf-8"), mode=0o600)
    if sync_keychain and platform.system() == "Darwin" and shutil.which("security"):
        key_path = secrets_dir / "proxyd-api-key"
        with contextlib.suppress(LocalError):  # the Keychain only gets a copy of the file
            probe = keychain.ask(["security", "find-generic-password", "-s", "sanctum-proxy-client", "-w"])
            if probe.returncode != 0 and key_path.is_file():
                token = key_path.read_text(encoding="utf-8").strip()
                if token:
                    hex_val = token.encode("utf-8").hex()
                    cmd_line = (
                        f'add-generic-password -a "sanctum" -s "sanctum-proxy-client" '
                        f"-X {hex_val} -U\n"
                    )
                    keychain.ask(["security", "-i"], input=cmd_line)


SANCTUM_FONT_CASKS: tuple[str, ...] = (
    "font-bricolage-grotesque",
    "font-instrument-sans",
    "font-ibm-plex-mono",
)


def ensure_sanctum_fonts(*, fonts_dir: Path | None = None) -> tuple[bool, str]:
    """Best-effort install of the 3 SIL OFL 1.1 Sanctum fonts locally via Homebrew."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False, "skipped in pytest"
    fdir = fonts_dir or (Path.home() / "Library" / "Fonts")
    if fdir.is_dir():
        existing = {p.name.lower() for p in fdir.iterdir()}
        has_all = (
            any("bricolage" in n for n in existing)
            and any("instrumentsans" in n or "instrument-sans" in n for n in existing)
            and any("ibmplexmono" in n or "ibm-plex-mono" in n for n in existing)
        )
        if has_all:
            return True, "already installed"
    brew = shutil.which("brew")
    if not brew:
        return False, "brew not found"
    env = {**os.environ, "HOMEBREW_NO_ASK": "1", "HOMEBREW_NO_AUTO_UPDATE": "1"}
    try:
        r = subprocess.run(
            [brew, "install", "--cask", *SANCTUM_FONT_CASKS],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            check=False,
        )
        if r.returncode == 0:
            return True, "installed via Homebrew"
        return False, (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:120]
    except Exception as exc:
        return False, str(exc)[:120]


def _stage_ablation_banks(root: Path) -> Path | None:
    """Copy the ablation vectors of the suite to their own folder. Returns the best one there."""
    best: Path | None = None
    # Prefer Arete-27B calibrated bank (dragon-3) when present; stage legacy Qwen3.8 bank too.
    for name in ("refusal_dirs_arete27b_v1.safetensors", "refusal_dirs_38_v2.safetensors"):
        src, dst = root / "bin" / name, root / "ablation" / name
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            dst.chmod(0o644)
        if best is None and dst.is_file():
            best = dst
    return best


def ensure_hub_support_files(root: Path) -> tuple[Path, Path | None]:
    """Initialize Memory Vault, cathedral prewarm, ablation vectors, .node_id, and boot-ready."""
    # 1. Memory Vault directory tree
    mem_dir = root / "memory"
    for sub in ("inbox/agy", "inbox/claude-code", "facts", "journal"):
        (mem_dir / sub).mkdir(parents=True, exist_ok=True)
    readme = mem_dir / "README.md"
    if not readme.is_file():
        readme.write_text(
            "# Sanctum Memory Vault\n\nDurable local-first memory vault served by `sanctum-memory` (:18097) and `memory-vault-mcp`.\n",
            encoding="utf-8",
        )

    # 2. Cathedral KV prewarm prompt
    prewarm_path = root / "prewarm" / "cathedral.txt"
    prewarm_path.parent.mkdir(parents=True, exist_ok=True)
    if not prewarm_path.is_file():
        prewarm_path.write_text(CATHEDRAL_PREWARM_TXT, encoding="utf-8")

    # 3. Stage ablation vectors for :6669 heretic/ablation seat if shipped in bin/
    ablation_path = _stage_ablation_banks(root)

    # 4. Node identity (.node_id) & boot-ready state
    node_id_path = root / ".node_id"
    if not node_id_path.is_file():
        slug = (
            "".join(c if c.isalnum() else "-" for c in platform.node().split(".")[0].lower()).strip("-")
            or "sanctum-hub"
        )
        node_id_path.write_text(slug + "\n", encoding="utf-8")
    boot_ready = root / "state" / "boot-ready.json"
    boot_ready.parent.mkdir(parents=True, exist_ok=True)
    if not boot_ready.is_file():
        boot_ready.write_text(
            json.dumps({"ready": True, "ts": dt.datetime.now(dt.UTC).isoformat()}) + "\n",
            encoding="utf-8",
        )
    return prewarm_path, ablation_path


class ModelFileError(RuntimeError):
    """A model file is not the one that this version of Sanctum names."""


def _download_pinned(
    model: model_pins.Model,
    file: model_pins.File,
    out_path: Path,
    label: str,
    transport: httpx.BaseTransport | None,
) -> None:
    part = out_path.with_name(out_path.name + ".part")
    digest, got = hashlib.sha256(), 0
    with (
        httpx.Client(timeout=600.0, follow_redirects=True, transport=transport) as client,
        client.stream(
            "GET", f"https://huggingface.co/{model.repo}/resolve/{model.revision}/{file.name}"
        ) as resp,
    ):
        if resp.status_code in (401, 403, 404, 410):  # moved, private or deleted
            raise RuntimeError(
                f"Hugging Face no longer gives {file.name} ({model.repo} at {model.revision[:8]}). "
                "A newer Sanctum can know another place: run `sanctum update`, then try again. "
                "When that does not help, run `sanctum bug-report`."
            )
        resp.raise_for_status()
        with _make_download_progress() as progress, part.open("wb") as fh:
            task_id = progress.add_task(label, total=file.size, visible=file.size >= 1_000_000)
            for chunk in resp.iter_bytes(chunk_size=4 * 1024 * 1024):
                got += len(chunk)
                if got > file.size:
                    break
                fh.write(chunk)
                digest.update(chunk)
                progress.update(task_id, advance=len(chunk))
    if got != file.size or digest.hexdigest() != file.sha256:
        part.unlink()
        raise ModelFileError(
            f"{file.name} is not the file that this version of Sanctum expects "
            f"({model.repo} at {model.revision[:8]}). The download was thrown away. "
            "Try again. When it happens a second time, run `sanctum bug-report`."
        )
    part.replace(out_path)


def download_hf_snapshot(
    repo_id: str,
    dest_dir: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> Path:
    """Put the pinned files of a model in ``dest_dir``.

    A file that is already there with the right SHA-256 is not fetched again. A download that
    differs from its pin never gets the name of a model file: :class:`ModelFileError`.
    """
    model = model_pins.MODELS[repo_id]
    dest_dir.mkdir(parents=True, exist_ok=True)
    for idx, file in enumerate(model.files, 1):
        label = f"[{idx}/{len(model.files)}] {file.name}"
        out_path = dest_dir / file.name
        if out_path.is_file() and out_path.stat().st_size == file.size:
            if file.size >= 100_000_000:
                console.print(f"  [dim]{label}: checking the copy on this Mac[/]")
            with out_path.open("rb") as fh:
                if hashlib.file_digest(fh, "sha256").hexdigest() == file.sha256:
                    continue
            console.print(f"  [yellow]{label}: the copy on this Mac is different. New download.[/]")
        elif file.size < 1_000_000:
            console.print(f"  [dim]{label}[/]")
        _download_pinned(model, file, out_path, label, transport)
    return dest_dir


def write_portable_proxyd_config(
    *,
    config_path: Path,
    certs_dir: Path,
    api_model_name: str,
    coder_model_name: str | None = None,
    force: bool = False,
) -> Path:
    """Generate portable ~/.sanctum/sanctum-proxy/config.yaml wired to local Rust sanctum-mlx."""
    if config_path.is_file() and not force:
        return config_path
    config_path.parent.mkdir(parents=True, exist_ok=True)
    models: list[dict[str, Any]] = [
        {
            "name": "council-mlx",
            "provider": "local",
            "api_model": api_model_name,
            "api_base": "https://127.0.0.1:1337",
            "mtls": True,
            "max_tokens": 32768,
            "ttfb_timeout_secs": 300,
            "read_timeout_secs": 600,
        }
    ]
    aliases: dict[str, str] = {
        "sanctum-dragon": "council-mlx",
        "council-brain": "council-mlx",
        "council-max-thinking": "council-mlx",
        "council-spacial": "council-mlx",
        "council-finance": "council-mlx",
        "council-heretic": "council-mlx",
        "council-local-think": "council-mlx",
        "gemini-31-pro": "council-mlx",
    }
    fallbacks: dict[str, list[str]] = {}
    if coder_model_name:
        models.append(
            {
                "name": "council-code",
                "provider": "local",
                "api_model": coder_model_name,
                "api_base": "https://127.0.0.1:3301",
                "mtls": True,
                "max_tokens": 32768,
                "ttfb_timeout_secs": 180,
                "read_timeout_secs": 300,
            }
        )
        fallbacks["council-code"] = ["council-mlx"]
    else:
        aliases["council-code"] = "council-mlx"

    cfg = {
        "host": "127.0.0.1",
        "port": 4040,
        "presidio_analyzer": "http://127.0.0.1:5002",
        "presidio_anonymizer": "http://127.0.0.1:5001",
        "presidio_scrub": True,
        "memory": {"enabled": False},
        "mtls_cert": str(certs_dir / "client.crt"),
        "mtls_key": str(certs_dir / "client.key"),
        "mtls_ca": str(certs_dir / "ca.crt"),
        "tls_cert": str(certs_dir / "server.crt"),
        "tls_key": str(certs_dir / "server.key"),
        "model_aliases": aliases,
        "fallbacks": fallbacks,
        "models": models,
    }
    config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return config_path


def write_portable_castellan_capacity(
    capacity_path: Path,
    *,
    ram_gb: int,
    force: bool = False,
) -> Path:
    """Write a portable ~/.sanctum/castellan/capacity.yaml (0644, non-group-writable)."""
    if capacity_path.is_file() and not force:
        return capacity_path
    capacity_path.parent.mkdir(parents=True, exist_ok=True)
    hostname = socket.gethostname() or "localhost"
    slug = "".join(c if c.isalnum() else "-" for c in hostname.split(".")[0].lower()).strip("-") or "hub"
    phys_mb = max(16384, int(ram_gb or 32) * 1024)
    reserved_mb = 8192 if phys_mb >= 32768 else 4096
    safety_mb = 4096 if phys_mb >= 32768 else 2048
    mlx_budget_mb = 20480 if phys_mb >= 32768 else 7168
    doc = {
        "version": 1,
        "hosts": {
            slug: {
                "hostname": hostname,
                "ram_physical_mb": phys_mb,
                "ram_reserved_mb": reserved_mb,
                "ram_safety_mb": safety_mb,
            }
        },
        "services": {
            "sanctum-mlx": {
                "description": "Local Sanctum MLX Rust cathedral (:1337 mTLS)",
                "ram_budget_mb": mlx_budget_mb,
                "exclusive_with": [],
                "priority": 100,
                "hosts": [slug],
                "process_pattern": "sanctum-mlx",
                "launchagent": "haus.sanctum.mlx",
            },
            "force-flow": {
                "ram_budget_mb": 128,
                "exclusive_with": [],
                "priority": 80,
                "hosts": [slug],
                "launchagent": "haus.sanctum.force-flow",
            },
            "sanctum-watchdog": {
                "ram_budget_mb": 128,
                "exclusive_with": [],
                "priority": 95,
                "hosts": [slug],
                "launchagent": "haus.sanctum.watchdog",
                "process_pattern": "sanctumd",
            },
            "sanctum-proxyd": {
                "description": "Rust LLM router & Presidio scrubber (:4040 TLS)",
                "ram_budget_mb": 256,
                "exclusive_with": [],
                "priority": 90,
                "hosts": [slug],
                "launchagent": "haus.sanctum.proxyd",
                "process_pattern": "proxyd",
            },
        },
        "critical_processes": ["sanctumd", "sanctum-mlx", "proxyd", "WindowServer", "launchd"],
    }
    _write_secret_file(
        capacity_path,
        yaml.safe_dump(doc, sort_keys=False).encode("utf-8"),
        mode=0o644,
    )
    return capacity_path


def _time_zone() -> str:
    """The time zone of the settings, else the one of this Mac. Empty when macOS does not say it."""
    if named := config.instance_value("instance.timezone"):
        return str(named)
    try:
        return str(Path("/etc/localtime").readlink()).partition("/zoneinfo/")[2]
    except OSError:
        return ""


def write_portable_msg_bus_config(config_path: Path, *, force: bool = False) -> Path:
    """Write a portable ~/.sanctum/msg-bus/config.yaml so sanctum-msg-bus boots cleanly."""
    if config_path.is_file() and not force:
        return config_path
    config_path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "quiet_hours": {
            "start": "22:00",
            "end": "08:00",
            "tz": _time_zone(),
        },
        "severities": {},
        "transports": {},
    }
    config_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return config_path


def ensure_hub_instance_yaml(instance_path: Path) -> None:
    """Ensure ~/.sanctum/instance.yaml exists with role: hub (unlocking full haus CLI commands)."""
    if instance_path.is_file():
        return
    instance_path.parent.mkdir(parents=True, exist_ok=True)
    host_slug = "".join(c if c.isalnum() else "-" for c in platform.node().split(".")[0].lower()).strip("-") or "sanctum-hub"
    doc = {
        "instance": {
            "name": f"{host_slug} Sanctum",
            "slug": host_slug,
            "role": "hub",
        },
        "cli": {
            "default_provider": "mlx_local",
        },
    }
    instance_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def build_launchagent_specs(
    *,
    home: Path,
    model_dir: Path,
    adapter_dir: Path | None,
    ram_gb: int,
    coder_model_dir: Path | None = None,
    ablation_path: Path | None = None,
    prewarm_path: Path | None = None,
    sanctum_bin: str | None = None,
) -> list[dict[str, Any]]:
    """Build portable macOS LaunchAgent plists for the full Rust Sanctum Hub stack."""
    bin_dir = home / ".sanctum" / "bin"
    certs_dir = home / ".sanctum" / "certs"
    log_dir = home / ".sanctum" / "logs"
    secrets_dir = home / ".sanctum" / "secrets"
    base_env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    }

    # RAM-aware Metal budgets (matching validated 64 GB hub and 16 GB satellite profiles)
    if ram_gb >= 60:
        cache_mb, mem_mb, wired_mb, slots = "1024", "26000", "18432", "4"
    elif ram_gb >= 30:
        cache_mb, mem_mb, wired_mb, slots = "512", "22000", "16384", "2"
    else:
        cache_mb, mem_mb, wired_mb, slots = "512", "10000", "8000", "2"

    mlx_args = [
        str(bin_dir / "sanctum-mlx"),
        "--model",
        str(model_dir),
    ]
    if adapter_dir is not None and (adapter_dir / "adapters.safetensors").is_file():
        mlx_args.extend(["--adapter-path", str(adapter_dir)])
    mlx_args.extend(
        [
            "--no-plain",
            "--tls-host",
            "127.0.0.1",
            "--tls-port",
            "1337",
            "--tls-cert",
            str(certs_dir / "server.crt"),
            "--tls-key",
            str(certs_dir / "server.key"),
            "--tls-client-ca",
            str(certs_dir / "ca.crt"),
            "--metal-cache-limit-mb",
            cache_mb,
            "--metal-memory-limit-mb",
            mem_mb,
            "--metal-wired-limit-mb",
            wired_mb,
            "--temp",
            "0.4",
            "--max-prompt-tokens",
            "32768",
            "--prompt-cache-slots",
            slots,
        ]
    )

    mlx_env = {
        **base_env,
        "RUST_LOG": "sanctum_mlx=info",
        "SANCTUM_MLX_FUSED_MLP": "1",
        "SANCTUM_MLX_FUSED_QKV": "1",
        "SANCTUM_MLX_KV_QUANT": "8",
        "SANCTUM_MLX_SSM_LADDER": "4",
        "SANCTUM_MLX_ANE_PREFILL": "1",
        "SANCTUM_MLX_ANE_FRACTION": "0.40",
    }
    if prewarm_path is not None:
        mlx_env["SANCTUM_MLX_PREWARM_FILE"] = str(prewarm_path)
    if ablation_path is not None and ram_gb >= 30:
        mlx_env["SANCTUM_MLX_ABLATION_DIRS"] = str(ablation_path)

    def _plist(
        label: str,
        args: list[str],
        env: dict[str, str] | None = None,
        log_name: str = "",
        workdir: Path | None = None,
        start_interval: int | None = None,
    ) -> dict[str, Any]:
        lf = str(log_dir / (log_name or f"{label}.log"))
        doc: dict[str, Any] = {
            "Label": label,
            "ProgramArguments": args,
            "EnvironmentVariables": env or base_env,
            "RunAtLoad": True,
            "ProcessType": "Standard",
            "StandardOutPath": lf,
            "StandardErrorPath": lf,
        }
        if start_interval is not None:
            doc["StartInterval"] = start_interval
        else:
            doc["KeepAlive"] = {"SuccessfulExit": False}
            doc["ThrottleInterval"] = 15
        if workdir is not None:
            doc["WorkingDirectory"] = str(workdir)
        return doc

    proxyd_dir = home / ".sanctum" / "sanctum-proxy"
    proxyd_env = {
        **base_env,
        "SANCTUM_PROXY_CONFIG": str(proxyd_dir / "config.yaml"),
    }
    thalamus_env = {
        **base_env,
        "RUST_LOG": "info",
        "THALAMUS_PORT": "1988",
    }
    memory_env = {
        **base_env,
        "SANCTUM_MEMORY_PORT": "18097",
        "SANCTUM_MEMORY_VAULT_DIR": str(home / ".sanctum" / "memory"),
        "SANCTUM_MEMORY_TOKEN_FILE": str(secrets_dir / "control-plane-ipc.token"),
    }
    castellan_dir = home / ".sanctum" / "castellan"
    castellan_cap = castellan_dir / "capacity.yaml"
    castellan_env = {
        **base_env,
        "CASTELLAN_STATE_DIR": str(castellan_dir),
    }

    specs: list[dict[str, Any]] = [
        _plist(
            "haus.sanctum.presidio",
            [str(bin_dir / "sanctum-presidio"), "--anonymizer-port", "5001", "--analyzer-port", "5002"],
            log_name="presidio.log",
        ),
        _plist(
            "haus.sanctum.memory-vault",
            [str(bin_dir / "sanctum-memory")],
            env=memory_env,
            log_name="memory-vault.log",
        ),
        _plist("haus.sanctum.mlx", mlx_args, env=mlx_env, log_name="sanctum-mlx.log"),
    ]

    if coder_model_dir is not None and ram_gb >= 60:
        coder_args = [
            str(bin_dir / "sanctum-mlx"),
            "--model",
            str(coder_model_dir),
            "--no-plain",
            "--tls-host",
            "127.0.0.1",
            "--tls-port",
            "3301",
            "--tls-cert",
            str(certs_dir / "server.crt"),
            "--tls-key",
            str(certs_dir / "server.key"),
            "--tls-client-ca",
            str(certs_dir / "ca.crt"),
            "--metal-cache-limit-mb",
            "512",
            "--metal-memory-limit-mb",
            "10000",
            "--metal-wired-limit-mb",
            "8000",
            "--temp",
            "0.4",
            "--max-prompt-tokens",
            "32768",
        ]
        coder_env = {
            **base_env,
            "RUST_LOG": "sanctum_mlx=info",
            "SANCTUM_MLX_LABEL": "coder",
            "SANCTUM_MLX_FUSED_MLP": "1",
            "SANCTUM_MLX_FUSED_QKV": "1",
            "SANCTUM_MLX_KV_QUANT": "8",
            "SANCTUM_MLX_SSM_LADDER": "8",
        }
        specs.append(
            _plist("haus.sanctum.mlx-coder", coder_args, env=coder_env, log_name="sanctum-mlx-coder.log")
        )

    specs.extend(
        [
            _plist(
                "haus.sanctum.proxyd",
                [str(bin_dir / "proxyd")],
                env=proxyd_env,
                log_name="proxyd.log",
                workdir=proxyd_dir,
            ),
            _plist(
                "haus.sanctum.force-flow",
                [str(bin_dir / "sanctum-force-flow")],
                env={**base_env, **_force_flow_ha_env()},
                log_name="force-flow.log",
                workdir=home / ".sanctum" / "force-flow",
            ),
            _plist(
                "haus.sanctum.msg-bus",
                [str(bin_dir / "sanctum-msg-bus")],
                log_name="msg-bus.log",
                workdir=home / ".sanctum" / "msg-bus",
            ),
            _plist("haus.sanctum.chitti", [str(bin_dir / "sanctum-chitti")], log_name="chitti.log"),
            _plist(
                "haus.sanctum.thalamus",
                [str(bin_dir / "sanctum-thalamus")],
                env=thalamus_env,
                log_name="thalamus.log",
            ),
            _plist(
                "haus.sanctum.triage",
                [str(bin_dir / "sanctum-triage"), "--interval", "30"],
                log_name="triage.log",
            ),
            _plist(
                "haus.sanctum.watchdog",
                [str(bin_dir / "sanctumd")],
                env=(
                    {**base_env, "TEMPLE_MLX_CODER_BASE": "https://127.0.0.1:3301"}
                    if coder_model_dir is not None and ram_gb >= 60
                    else None
                ),
                log_name="watchdog.log",
            ),
            _plist(
                "haus.sanctum.castellan",
                [str(bin_dir / "castellan"), "--capacity-file", str(castellan_cap), "daemon"],
                env=castellan_env,
                log_name="castellan.log",
            ),
            _plist("haus.sanctum.chi", [str(bin_dir / "sanctum-chi")], log_name="chi.log"),
        ]
    )

    resolved_cli = sanctum_bin or shutil.which("sanctum") or "/opt/homebrew/bin/sanctum"
    specs.append(
        _plist(
            "haus.sanctum.endocrine-gland",
            [resolved_cli, "endocrine", "tick"],
            log_name="endocrine-gland.log",
            start_interval=300,
        )
    )
    specs.append(
        _plist(
            "haus.sanctum.r2d2",
            [resolved_cli, "haus", "heartbeat"],
            log_name="r2d2-heartbeat.log",
            start_interval=300,
        )
    )
    return specs


def write_and_bootstrap_launchagents(
    specs: list[dict[str, Any]],
    *,
    agents_dir: Path,
    boot: bool = True,
) -> list[Path]:
    agents_dir.mkdir(parents=True, exist_ok=True)
    (sanctum_root() / "logs").mkdir(parents=True, exist_ok=True)
    (Path.home() / ".openclaw" / "logs").mkdir(parents=True, exist_ok=True)
    (Path.home() / ".openclaw" / "state").mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    refused: list[str] = []
    for spec in specs:
        label = str(spec["Label"])
        bin_path = Path(str(spec["ProgramArguments"][0]))
        if not bin_path.is_file():
            continue
        wd = spec.get("WorkingDirectory")
        if isinstance(wd, str) and wd:
            Path(wd).mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{label}.plist"
        with plist_path.open("wb") as fh:
            plistlib.dump(spec, fh)
        written.append(plist_path)
        if boot and not load_job(plist_path, label):
            refused.append(label)
    if refused:
        console.print(
            f"  [yellow]macOS did not take {len(refused)} service(s):[/] {', '.join(refused)}. "
            "Run [cyan]sanctum haus start[/]"
        )
    return written


def _launchctl(*args: str) -> int:
    """The exit code of launchctl, or :data:`NO_REPLY`."""
    wait_s = 10 if args[0] == "print" else 120
    try:
        done = subprocess.run(
            ["launchctl", *args], capture_output=True, timeout=wait_s, check=False
        )
    except subprocess.TimeoutExpired:
        return NO_REPLY
    return done.returncode


def start_job(plist_path: Path, label: str) -> bool:
    """Start a job again in its place, or load it when launchd does not have it (any more)."""
    return _launchctl("kickstart", "-k", f"gui/{os.getuid()}/{label}") == 0 or load_job(plist_path, label)


def has_ended(label: str) -> bool:
    """Wait until launchd has forgotten a job that it is ending. False when that takes too long."""
    deadline = time.monotonic() + JOB_END_WAIT_S
    while _launchctl("print", f"gui/{os.getuid()}/{label}") != 113:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def load_job(plist_path: Path, label: str) -> bool:
    """Give launchd this job in place of the old one with its label. False when it refuses.

    launchd keeps a label until the old process has ended, and refuses the new job until then
    (error 5). A refused job stays away. The brain needs seconds to give its memory back, so
    without this wait an update could leave the Mac without one.
    """
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{label}")
    deadline = time.monotonic() + JOB_END_WAIT_S
    while _launchctl("bootstrap", domain, str(plist_path)) != 0:
        if _launchctl("print", f"{domain}/{label}") != 0:  # it is gone, so this try decides
            return _launchctl("bootstrap", domain, str(plist_path)) == 0
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def _force_flow_ha_env() -> dict[str, str]:
    """What Force Flow needs to send its alerts through the Home Assistant that was paired."""
    from sanctum_cli.devices import ha_green

    paired = ha_green.pairing()
    if paired is None:
        return {}
    env = {"FORCE_FLOW_HA_URL": paired.url}
    if paired.phone:
        env["FORCE_FLOW_HA_NOTIFY_SERVICE"] = paired.phone
    return env


def refresh_force_flow_agent(*, only_if_new: bool = False) -> bool:
    """Give the job of Force Flow the pairing of now. True when it runs again with it.

    False where this CLI does not own the job (no suite, an operator hub, a satellite with its
    own lane), and where the job does not run: then only its file changes. With ``only_if_new``
    a job that has this pairing already goes on without a restart.
    """
    label = "haus.sanctum.force-flow"
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if not is_rust_suite_installed() or is_operator_haus() or is_fleet_satellite_or_pinned():
        return False
    try:
        spec = plistlib.loads((agents_dir / f"{label}.plist").read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return False
    old = spec.get("EnvironmentVariables") or {}
    kept = {name: value for name, value in old.items() if not name.startswith("FORCE_FLOW_HA_")}
    spec["EnvironmentVariables"] = {**kept, **_force_flow_ha_env()}
    if only_if_new and spec["EnvironmentVariables"] == old:
        return False
    runs = _launchctl("print", f"gui/{os.getuid()}/{label}") == 0
    return bool(write_and_bootstrap_launchagents([spec], agents_dir=agents_dir, boot=runs)) and runs


def force_flow_reaches_phone(*, wait_s: float = 15.0) -> bool:
    """Does Force Flow itself say that it reaches the paired Home Assistant?

    It asks Home Assistant right after its start, so a fresh one gets a few seconds.
    """
    deadline = time.monotonic() + wait_s
    while True:
        with contextlib.suppress(httpx.HTTPError, ValueError, TypeError, KeyError):
            health = httpx.get("http://127.0.0.1:4077/health", timeout=2.0).json()
            if health["channels"]["iphone"]["reachable"] is True:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def first_breath_greeting(
    *,
    certs_dir: Path,
    chip: str,
    ram_gb: int,
    model: str = "council-mlx",
    wait_timeout_s: float = 45.0,
    poll_interval_s: float = 1.5,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Wait briefly for local Rust proxyd + sanctum-mlx, then elicit a 100% offline first breath."""
    ca_cert = certs_dir / "ca.crt"
    cli_cert = _resolve_client_cert(certs_dir)
    if transport is None and not ca_cert.is_file():
        return {"ok": False, "reason": "missing_ca_cert"}

    verify_proxyd: ssl.SSLContext | bool = (
        ssl.create_default_context(cafile=str(ca_cert)) if ca_cert.is_file() else True
    )
    verify_mlx: ssl.SSLContext | bool = True
    if ca_cert.is_file():
        mlx_ctx = ssl.create_default_context(cafile=str(ca_cert))
        if cli_cert is not None:
            mlx_ctx.load_cert_chain(certfile=str(cli_cert[0]), keyfile=str(cli_cert[1]))
        verify_mlx = mlx_ctx

    deadline = time.monotonic() + max(0.0, wait_timeout_s)
    ready = False
    while True:
        proxyd_up = False
        mlx_up = False
        try:
            with httpx.Client(timeout=2.0, verify=verify_proxyd, transport=transport) as c:
                c.get("https://127.0.0.1:4040/health")  # any answer counts, see proxyd_health()
                proxyd_up = True
        except Exception:
            proxyd_up = False
        if proxyd_up:
            try:
                with httpx.Client(timeout=2.0, verify=verify_mlx, transport=transport) as c:
                    mlx_up = c.get("https://127.0.0.1:1337/health").status_code < 400
            except Exception:
                mlx_up = False
        if proxyd_up and mlx_up:
            ready = True
            break
        if time.monotonic() >= deadline or transport is not None:
            break
        time.sleep(min(poll_interval_s, max(0.1, deadline - time.monotonic())))

    if not ready:
        return {"ok": False, "reason": "warming_up"}

    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=60.0, verify=verify_proxyd, transport=transport) as client:
            r = client.post(
                "https://127.0.0.1:4040/v1/chat/completions",
                headers={"Authorization": "Bearer sanctum-local"},
                json={
                    "model": model,
                    "max_tokens": 96,
                    "temperature": 0.5,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "You are Yoda, the local sovereign AI consigliere running offline on Apple Silicon "
                                "inside Sanctum. Reply in 1-2 short, warm, witty sentences — concise, memorable, zero fluff."
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"I just installed Sanctum on my {chip} ({ram_gb} GB unified RAM) — "
                                "this is your very first local breath. Greet me!"
                            ),
                        },
                    ],
                },
            )
            r.raise_for_status()
            body = r.json()
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:160]}

    elapsed = max(0.01, time.monotonic() - t0)
    choices = body.get("choices") or []
    reply = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict):
            reply = str(msg.get("content") or "").strip()
    if not reply:
        return {"ok": False, "reason": "empty_reply"}

    usage = body.get("usage") or {}
    comp_tokens = int(usage.get("completion_tokens") or 0) if isinstance(usage, dict) else 0
    if comp_tokens <= 0:
        comp_tokens = max(1, (len(reply.split()) * 4) // 3)
    tok_per_s = round(comp_tokens / elapsed, 1)
    return {
        "ok": True,
        "reply": reply,
        "elapsed_s": round(elapsed, 2),
        "tokens": comp_tokens,
        "tok_per_s": tok_per_s,
        "model": model,
    }


def _probe_http(
    url: str,
    *,
    ca_cert: Path | None = None,
    client_cert: tuple[Path, Path] | None = None,
    any_answer: bool = False,
) -> bool:
    try:
        verify: ssl.SSLContext | bool = True
        if ca_cert and ca_cert.is_file():
            ctx = ssl.create_default_context(cafile=str(ca_cert))
            if client_cert and client_cert[0].is_file() and client_cert[1].is_file():
                ctx.load_cert_chain(certfile=str(client_cert[0]), keyfile=str(client_cert[1]))
            verify = ctx
        with httpx.Client(timeout=2.0, verify=verify) as client:
            r = client.get(url)
            return any_answer or r.status_code < 500
    except Exception:
        return False


def _resolve_client_cert(certs_dir: Path) -> tuple[Path, Path] | None:
    """Locate an mTLS client cert+key pair (supports both fresh hub and per-service operator layouts)."""
    direct_crt = certs_dir / "client.crt"
    direct_key = certs_dir / "client.key"
    if direct_crt.is_file() and direct_key.is_file():
        return (direct_crt, direct_key)
    clients_dir = certs_dir / "clients"
    if clients_dir.is_dir():
        for crt in sorted(clients_dir.glob("*.crt")):
            key = crt.with_suffix(".key")
            if key.is_file():
                return (crt, key)
    return None


def proxyd_health(*, certs_dir: Path | None = None) -> bool:
    """The proxy answers. After a question that came while the brain was loading, its ``/health``
    says 503 for some time. That is about the model behind it, and no fault of the proxy."""
    cdir = certs_dir or (sanctum_root() / "certs")
    return _probe_http("https://127.0.0.1:4040/health", ca_cert=cdir / "ca.crt", any_answer=True)


def mlx_health(*, certs_dir: Path | None = None, port: int = 1337) -> bool:
    cdir = certs_dir or (sanctum_root() / "certs")
    cli_cert = _resolve_client_cert(cdir)
    return _probe_http(
        f"https://127.0.0.1:{port}/health",
        ca_cert=cdir / "ca.crt",
        client_cert=cli_cert,
    )


def probe_core_services(*, certs_dir: Path | None = None) -> dict[str, bool]:
    """Probe all 12 core Sanctum Rust daemons on loopback."""
    cdir = certs_dir or (sanctum_root() / "certs")
    ca = cdir / "ca.crt"
    cli_cert = _resolve_client_cert(cdir)
    return {
        "sanctum-mlx (:1337 mTLS)": _probe_http("https://127.0.0.1:1337/health", ca_cert=ca, client_cert=cli_cert),
        "mlx-coder (:3301 mTLS)": _probe_http("https://127.0.0.1:3301/health", ca_cert=ca, client_cert=cli_cert),
        "proxyd (:4040 TLS)": proxyd_health(certs_dir=cdir),
        "sanctum-presidio (:5002)": _probe_http("http://127.0.0.1:5002/health"),
        "sanctum-memory (:18097)": _probe_http("http://127.0.0.1:18097/health"),
        "sanctum-force-flow (:4077)": _probe_http("http://127.0.0.1:4077/health"),
        "sanctum-msg-bus (:4076)": _probe_http("http://127.0.0.1:4076/health"),
        "sanctum-chitti (:2188)": _probe_http("http://127.0.0.1:2188/health"),
        "sanctum-thalamus (:1988)": _probe_http("http://127.0.0.1:1988/health"),
        "sanctum-watchdog (:2187)": _probe_http("http://127.0.0.1:2187/health"),
        "castellan (:2189)": _probe_http("http://127.0.0.1:2189/status"),
        "sanctum-chi (:7777)": _probe_http("http://127.0.0.1:7777/health"),
    }


#: What to say when an enabled seat cannot answer. The download has a program for Grok and for
#: Gemini, and they need the login of the user. It has none for Claude.
SILENT_SEATS = {
    "grok": (
        "No program with a login answers on port 4200, so this seat stays silent. "
        "The login comes from the Grok program: `grok login --device-auth`"
    ),
    "gemini": (
        "No program with a login answers on port 6543, so this seat stays silent. "
        "Use your own API key: `sanctum onboard`"
    ),
    "claude": (
        "No program answers on port 3456, so this seat stays silent. The download has no program "
        "for a Claude subscription. Use your own API key: `sanctum onboard`"
    ),
}


def probe_subscription_seats() -> dict[str, dict[str, Any]]:
    """Probe the three $0 flat-rate subscription proxies (Claude Max, Grok OAuth, Gemini AGY)."""
    return {
        "claude-max": {
            "port": 3456,
            "seat": "council-max-thinking",
            "up": _probe_http("http://127.0.0.1:3456/health") or _probe_http("http://127.0.0.1:3456/v1/models"),
        },
        "grok-oauth": {
            "port": 4200,
            "seat": "council-finance",
            "up": _probe_http("http://127.0.0.1:4200/health"),
        },
        "gemini-agy": {
            "port": 6543,
            "seat": "gemini-31-pro",
            # Its list of models also answers without a login.
            "up": _probe_http("http://127.0.0.1:6543/health"),
        },
    }


def answers_on_this_mac(seat: str) -> bool:
    """A seat is another name of the local brain, until `sanctum haus seats --enable` moves it."""
    if seat in (brain.MODEL, "council-code"):
        return True
    path = sanctum_root() / "sanctum-proxy" / "config.yaml"
    try:
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        return bool(settings["model_aliases"].get(seat) == brain.MODEL)
    except (OSError, ValueError, yaml.YAMLError, LookupError, TypeError, AttributeError):
        return False


def wire_subscription_seat_in_proxyd(
    *,
    config_path: Path,
    seat: str,
) -> bool:
    """Wire a $0 local subscription proxy seat (grok|gemini|claude) into portable proxyd config.yaml."""
    if not config_path.is_file():
        return False
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        return False
    models = cfg.setdefault("models", [])
    aliases = cfg.setdefault("model_aliases", {})
    fallbacks = cfg.setdefault("fallbacks", {})
    if not isinstance(models, list) or not isinstance(aliases, dict) or not isinstance(fallbacks, dict):
        return False

    seat_defs: dict[str, dict[str, Any]] = {
        "grok": {
            "name": "council-finance",
            "provider": "local",
            "api_model": "grok-best",
            "api_base": "http://127.0.0.1:4200",
            "max_tokens": 8192,
            "context_window": 500000,
            "ttfb_timeout_secs": 600,
            "read_timeout_secs": 900,
        },
        "gemini": {
            "name": "gemini-31-pro",
            "provider": "local",
            "api_model": "gemini-4-carbon",
            "api_base": "http://127.0.0.1:6543",
            "max_tokens": 16384,
            "ttfb_timeout_secs": 300,
            "read_timeout_secs": 600,
        },
        "claude": {
            "name": "council-max-thinking",
            "provider": "local",
            "api_model": "opus",
            "api_base": "http://127.0.0.1:3456",
            "max_tokens": 16384,
            "ttfb_timeout_secs": 600,
            "read_timeout_secs": 900,
        },
    }
    entry = seat_defs.get(seat)
    if entry is None:
        return False

    name = str(entry["name"])
    aliases.pop(name, None)
    models[:] = [m for m in models if not (isinstance(m, dict) and m.get("name") == name)]
    models.append(entry)
    fallbacks[name] = ["council-mlx"]
    config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return True


def post_r2d2_heartbeat(
    *,
    port: int = 2188,
    transport: httpx.BaseTransport | None = None,
) -> bool:
    """Post a clean supervisor cycle heartbeat to chitti (:2188) with control-plane IPC token."""
    tok_path = sanctum_root() / "secrets" / "control-plane-ipc.token"
    headers: dict[str, str] = {}
    if tok_path.is_file():
        tok = tok_path.read_text(encoding="utf-8").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
    try:
        with httpx.Client(timeout=2.0, transport=transport) as client:
            r = client.post(
                f"http://127.0.0.1:{port}/action",
                headers=headers,
                json={
                    "service": "r2d2",
                    "pattern": "cycle",
                    "action": "haus-heartbeat",
                    "success": True,
                },
            )
            return r.status_code < 400
    except Exception:
        return False


def update_rust_suite_if_needed(
    *,
    dry_run: bool = False,
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, str]:
    """Update installed Rust suite binaries + mlx.metallib to latest release if newer.

    On an operator hub each engine is deployed by its own lane, with a manifest that a
    sentinel compares to the installed file. The public suite would replace all of them
    at once and restart the core agents, so it is skipped there unless ``force`` is set.
    The decision comes before any network call.

    When the new suite does not work on this Mac, the programs from before come back. An update
    that stopped before it knew that gets its end here.
    """
    st = load_rust_state()
    if not st.get("release_tag"):
        return True, "not installed"
    if not force:
        if is_operator_haus():
            return True, OPERATOR_HUB_SUITE_SKIP
        if is_fleet_satellite_or_pinned():
            return True, SATELLITE_SUITE_SKIP
    if not dry_run and (unfinished := _finish_the_last_update(st)):
        return False, unfinished

    cur_tag = str(st.get("release_tag") or "")
    cur_sha = str(st.get("tar_sha256") or "")
    try:
        latest = fetch_latest_rust_release(transport=transport)
    except release_feed.FeedError as exc:
        return False, f"not updated, because {exc}. You still have {cur_tag}."
    new_tag = latest["rust_tag"]
    if release_feed.is_newer(cur_tag, new_tag):
        said = f"already up-to-date ({cur_tag}; the update feed still names {new_tag})"
        return _nothing_new(st, said, dry_run=dry_run)
    if not release_feed.is_newer(new_tag, cur_tag) and cur_sha.lower() == latest["rust_sha256"].lower():
        return _nothing_new(st, f"already up-to-date ({cur_tag})", dry_run=dry_run)
    if not force and _is_refused(st, latest["rust_sha256"]):
        return _nothing_new(st, f"still {cur_tag}. {_refusal(new_tag)}", dry_run=dry_run)
    problem = preflight.problem(
        ram_gb=detect_ram_gb() if has_local_model(st) else 0,  # only the brain needs the memory
        download_bytes=preflight.SUITE_BYTES,
        folder=sanctum_root() / "bin",
        suite=new_tag,
        min_macos=latest["min_macos"],
    )
    if problem:
        return False, f"not updated. {problem} You still have {cur_tag}."
    if dry_run:
        return True, f"would upgrade {cur_tag} -> {new_tag}"

    # Without a model the proxy decides. It counts only when it works now.
    proxy_counts = not has_local_model(st) and proxyd_health()
    before = suite_files(st)
    try:
        actual_sha, binaries = download_and_install_rust_suite(
            latest["rust_url"],
            latest["rust_sha256"],
            sanctum_root() / "bin",
            transport=transport,
            before_install=lambda: _keep_suite(latest["rust_sha256"]),
        )
        _stage_ablation_banks(sanctum_root())
        st.pop("went_back_from", None)
        st.update(
            {
                "release_tag": new_tag,
                "tar_sha256": actual_sha,
                "binaries": binaries,
                "updated_at": dt.datetime.now(dt.UTC).isoformat(),
                NO_ANSWER_YET: has_local_model(st) or proxy_counts,
            }
        )
        save_rust_state(st)
        _remove_programs_that_left(before, binaries)
    except Exception as exc:
        return False, f"failed: {exc}{_undo_half_an_update()}"

    done = f"upgraded {cur_tag} -> {new_tag} ({len(binaries)} binaries)"
    kept_tag = kept_suite().get("release_tag")
    way_back = f". `sanctum haus rollback` puts {kept_tag} back" if kept_tag else ""
    if not _restart_suite(st):
        problem = services_problem()
        return not problem, f"{done}{way_back}. {problem or nobody_to_ask(_needed(st))}"
    works, said = _ask_suite(st, proxy_counts=proxy_counts)
    if works:
        done = f"{done}{', and ' if said else ''}{said}{way_back}"
        problem = services_problem()
        return not problem, f"{done}. {problem}" if problem else done
    return False, _go_back(st, done, said, proxy_counts=proxy_counts)


def has_local_model(state: dict[str, Any], which: str = "model_dir") -> bool:
    """False after ``--skip-model``: then there is no brain that could answer."""
    folder = str(state.get(which) or "")
    return bool(folder) and any(Path(folder).glob("*.safetensors"))


def next_step_of_a_seat(seat: str, exc: Exception) -> str:
    """What the user can do when ``seat`` of our proxy did not answer because of ``exc``."""
    if not answers_on_this_mac(seat):
        return "`sanctum haus seats` shows if the program behind this seat runs"
    kind = "BrainError" if brain.is_starting(exc) else type(exc).__name__
    return next_step_of_the_brain(f"{kind}: {brain.reason(exc)}")


def next_step_of_the_brain(problem: str) -> str:
    """What the user can do when the brain behind our proxy did not answer because of ``problem``."""
    if is_rust_suite_installed() and not has_local_model(load_rust_state()):
        return "there is no model on this Mac yet, and `sanctum haus install` downloads it"
    if "HTTP 413" in problem:
        return (
            "this text is too long for the model on this Mac, which takes about 24,000 words. "
            "Give it a shorter one, or ask Claude or Gemini with your own key"
        )
    if "BrainError" in problem:  # launchd runs it, and a start would begin the load again
        return (
            "the model may still be loading. Ask again in some minutes. No answer then? "
            "`sanctum haus start` starts it again"
        )
    if "CERTIFICATE_VERIFY_FAILED" not in problem:
        return (
            "start the local brain with `sanctum haus start`, "
            "then check it with `sanctum self-test --only yoda`"
        )
    if is_operator_haus() or is_fleet_satellite_or_pinned():
        return "check the certificates in ~/.sanctum/certs"  # Sanctum did not make these
    return (
        "the certificates in ~/.sanctum/certs are too old or do not belong together. Move that "
        "folder to another place, then run `sanctum haus install`, which makes new ones"
    )


@app.command(
    "install",
    help="Install ALL sanctum-rs Rust services, local mTLS PKI, Dragon + Coder models, Memory Vault, and LaunchAgents.",
)
def haus_install(
    tier: Annotated[str, typer.Option("--tier", help="Model tier: auto | 27b | 9b.")] = "auto",
    skip_model: Annotated[
        bool, typer.Option("--skip-model", help="Install Rust services & PKI without downloading HF model weights.")
    ] = False,
    skip_coder: Annotated[
        bool, typer.Option("--skip-coder", help="Skip secondary 9B Coder cathedral (:3301) on 64 GB+ Macs.")
    ] = False,
    skip_boot: Annotated[
        bool, typer.Option("--skip-boot", help="Stage LaunchAgent plists without bootstrapping them now.")
    ] = False,
    no_greeting: Annotated[
        bool, typer.Option("--no-greeting", help="Skip the live local Dragon first-breath greeting.")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show plan without modifying this Mac.")] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Allow running even on an existing operator hub.")
    ] = False,
) -> None:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        console.print("[red]Sanctum Rust Engine requires an Apple Silicon Mac (M1/M2/M3/M4).[/]")
        raise typer.Exit(code=1)

    if is_operator_haus() and not force:
        console.print(
            Panel.fit(
                "[yellow]This Mac already runs the full production operator hub.[/]\n"
                "Skipping fresh hub provisioning so live certs/configs stay untouched.\n"
                "[dim]Pass `--force` only if you intentionally want to re-provision.[/]",
                title="Operator Haus Guard",
                border_style="yellow",
            )
        )
        raise typer.Exit(code=0)

    ram_gb = detect_ram_gb()
    chosen_tier, hf_repo = dragon_cmd.resolve_tier(tier, ram_gb=ram_gb)
    model_basename = hf_repo.split("/")[-1]
    want_coder = (ram_gb >= 60) and (not skip_coder)
    coder_basename = dragon_cmd.MODEL_9B.split("/")[-1] if want_coder else None
    rust_rel, rust_note = rust_release_to_install()
    dragon_rel, dragon_note = dragon_cmd.dragon_release_to_install()
    for note in (rust_note, dragon_note):
        if note:
            console.print(f"[yellow]{note}[/]")
    suite = load_rust_state()
    keep_because = ""
    if is_rust_suite_installed():
        if release_feed.is_newer(str(suite["release_tag"]), rust_rel["rust_tag"]):
            # The feed did not answer, or it is behind: never go back to an older suite.
            keep_because = "it is the newest one known"
        elif _is_refused(suite, rust_rel["rust_sha256"]):
            keep_because = f"this Mac went back to it from {rust_rel['rust_tag']}"
    if keep_because:
        rust_rel = {**rust_rel, "rust_tag": str(suite["release_tag"])}

    home = Path.home()
    root = sanctum_root()
    bin_dir = root / "bin"
    certs_dir = root / "certs"
    secrets_dir = root / "secrets"
    model_dir = home / "models" / "mlx" / model_basename
    coder_model_dir = (home / "models" / "mlx" / coder_basename) if coder_basename else None
    adapter_dir = (
        home / "models" / "adapters" / dragon_rel["dragon_adapter"]
        if chosen_tier == "27b"
        else None
    )

    suite_bytes = 0 if keep_because else preflight.SUITE_BYTES
    model_bytes = 0
    if not skip_model:
        model_bytes = preflight.still_to_download(dragon_cmd.MODEL_BYTES[hf_repo], model_dir)
        if coder_model_dir is not None:
            model_bytes += preflight.still_to_download(
                dragon_cmd.MODEL_BYTES[dragon_cmd.MODEL_9B], coder_model_dir
            )
    problem = preflight.problem(
        ram_gb=0 if skip_model else ram_gb,  # only the brain needs the memory
        download_bytes=suite_bytes + model_bytes,
        margin_bytes=preflight.MODEL_MARGIN_BYTES if model_bytes else 0,
        folder=model_dir,
        suite=rust_rel["rust_tag"],
        min_macos="" if keep_because else rust_rel["min_macos"],
    )

    coder_line = (
        f"Coder:       [bold]9b[/] → {dragon_cmd.MODEL_9B} (:3301 mTLS — 64 GB+ dual-cathedral hub)\n"
        if want_coder
        else ""
    )
    console.print(
        Panel.fit(
            f"[bold]Sanctum Full Rust Engine Installer (Full Hub)[/]\n"
            f"Rust Suite:  [cyan]{rust_rel['rust_tag']}[/] (the signed sanctum-rs programs + metallib + ablation)\n"
            f"Cathedral:   [bold]{chosen_tier}[/] → {hf_repo} (:1337 mTLS + :6669 ablation)\n"
            f"{coder_line}"
            f"Champion:    {dragon_rel['dragon_tag']} ({dragon_rel['dragon_adapter']})\n"
            f"Install dir: {bin_dir}\n"
            f"Hardware:    Apple Silicon · {ram_gb} GB RAM",
            border_style="cyan",
        )
    )

    if problem:
        console.print(f"[red]{problem}[/]")
        raise typer.Exit(code=1)

    if dry_run:
        console.print("[dim](dry-run — no files downloaded or services modified)[/]")
        return

    # Step 1: Rust Suite binaries + mlx.metallib + ablation vectors
    if keep_because:
        if _is_kept(suite):  # an update or a rollback stopped in the middle
            try:
                _put_suite_back()
            except (OSError, RuntimeError) as exc:
                console.print(f"[red]The install stopped{escape(_not_put_back(suite, exc))}.[/]")
                raise typer.Exit(code=1) from exc
        tar_sha, binaries = str(suite.get("tar_sha256") or ""), list(suite.get("binaries") or [])
        console.print(
            f"\n[bold]Step 1.[/] Keeping the installed Rust suite {rust_rel['rust_tag']}, "
            f"because {keep_because}"
        )
    else:
        console.print("\n[bold]Step 1.[/] Downloading & verifying signed sanctum-rs Rust suite…")
        try:
            tar_sha, binaries = download_and_install_rust_suite(
                rust_rel["rust_url"],
                rust_rel["rust_sha256"],
                bin_dir,
                before_install=lambda: _keep_suite(rust_rel["rust_sha256"]),
            )
        except Exception as exc:
            console.print(f"[red]Rust suite install failed:[/] {exc}{_undo_half_an_update()}")
            if next_step := _after_a_failed_download(exc):
                console.print(next_step)
            raise typer.Exit(code=1) from exc
        console.print(f"  [green]✓[/] Installed {len(binaries)} signed Rust artifacts into {bin_dir}")

    # Step 2: Per-machine mTLS PKI, IPC tokens, Keychain & hub support files
    console.print("[bold]Step 2.[/] Provisioning unique per-machine mTLS PKI, Keychain & Memory Vault…")
    ca = certs_dir / "ca.crt"
    old_ca = ca.read_bytes() if ca.is_file() else b""
    mint_local_pki(certs_dir, force=False)
    if has_daily_upkeep():
        fine, said = upkeep.renew_at_install(certs_dir)
        if said:
            console.print(f"  {'[green]✓[/]' if fine else '[yellow]![/]'} {escape(said)}")
        upkeep.check_again(root)
    ensure_local_tokens(secrets_dir, sync_keychain=True)
    prewarm_path, ablation_path = ensure_hub_support_files(root)
    console.print("  [green]✓[/] mTLS certs, IPC tokens, Memory Vault & cathedral prewarm ready")

    # Step 3: Base HF model(s) + Champion Dragon LoRA
    if not skip_model:
        console.print(f"[bold]Step 3.[/] Ensuring local model {hf_repo} → {model_dir}…")
        try:
            download_hf_snapshot(hf_repo, model_dir)
        except Exception as exc:
            console.print(f"[red]Model download failed:[/] {exc}")
            if next_step := _after_a_failed_download(exc):
                console.print(f"{next_step} It keeps each file that is complete.")
            raise typer.Exit(code=1) from exc
        if adapter_dir is not None:
            console.print(f"  Installing Dragon champion LoRA ({dragon_rel['dragon_tag']})…")
            staging = dragon_cmd.dragon_dir()
            try:
                zip_sha = dragon_cmd._download_and_verify_bundle(
                    dragon_rel["dragon_url"], dragon_rel["dragon_sha256"], staging
                )
                src_ad = staging / "adapter"
                if src_ad.is_dir():
                    adapter_dir.parent.mkdir(parents=True, exist_ok=True)
                    if adapter_dir.exists():
                        shutil.rmtree(adapter_dir)
                    shutil.copytree(src_ad, adapter_dir)
                dragon_cmd.save_manifest(
                    {
                        "release_tag": dragon_rel["dragon_tag"],
                        "champion_id": dragon_rel["dragon_adapter"],
                        "zip_sha256": zip_sha,
                        "mlx_lm_version": dragon_rel["mlx_lm_version"],
                        "runtime": "sanctum-mlx-rust",
                        "tier": chosen_tier,
                        "model_id": hf_repo,
                        "model_dir": str(model_dir),
                        "adapter_dir": str(adapter_dir),
                        "installed_at": dt.datetime.now(dt.UTC).isoformat(),
                        "updated_at": dt.datetime.now(dt.UTC).isoformat(),
                    }
                )
            except Exception as exc:
                console.print(f"[red]Champion LoRA install failed:[/] {exc}")
                raise typer.Exit(code=1) from exc
        if coder_model_dir is not None:
            console.print(f"  Ensuring Coder cathedral {dragon_cmd.MODEL_9B} → {coder_model_dir}…")
            try:
                download_hf_snapshot(dragon_cmd.MODEL_9B, coder_model_dir)
            except ModelFileError as exc:
                console.print(f"[red]Model download failed:[/] {exc}")
                raise typer.Exit(code=1) from exc
            except Exception as exc:
                console.print(f"[yellow]Coder cathedral download failed (continuing with primary):[/] {exc}")
                coder_model_dir = None
                coder_basename = None
        console.print("  [green]✓[/] Models & Dragon champion ready")
    else:
        console.print("[bold]Step 3.[/] [dim]--skip-model: skipped HF model download[/]")

    # Step 4: Portable configs
    console.print("[bold]Step 4.[/] Generating portable proxyd, Castellan, Msg-Bus & hub configs…")
    ensure_hub_instance_yaml(root / "instance.yaml")
    write_portable_proxyd_config(
        config_path=root / "sanctum-proxy" / "config.yaml",
        certs_dir=certs_dir,
        api_model_name=model_basename,
        coder_model_name=coder_basename,
        force=False,
    )
    write_portable_castellan_capacity(
        root / "castellan" / "capacity.yaml",
        ram_gb=ram_gb,
        force=False,
    )
    write_portable_msg_bus_config(
        root / "msg-bus" / "config.yaml",
        force=False,
    )
    console.print(
        "  [green]✓[/] Configs ready (role=hub, mTLS :1337, TLS proxyd :4040, "
        "Presidio :5001/:5002, Memory :18097, Castellan :2189, Msg-Bus :4076)"
    )

    # Step 5: LaunchAgent fleet
    console.print("[bold]Step 5.[/] Installing macOS LaunchAgent fleet (auto-starts on boot)…")
    _remove_retired_services()
    specs = build_launchagent_specs(
        home=home,
        model_dir=model_dir,
        adapter_dir=adapter_dir,
        ram_gb=ram_gb,
        coder_model_dir=coder_model_dir,
        ablation_path=ablation_path,
        prewarm_path=prewarm_path,
    )
    folders = {upkeep.BRAIN: model_dir, "haus.sanctum.mlx-coder": coder_model_dir}
    empty = [label for label in folders if skip_model and not has_local_model(folders, label)]
    # A brain without a model ends at once, and macOS would start it again every 15 seconds.
    specs = [spec for spec in specs if spec["Label"] not in empty]
    for label in empty if has_daily_upkeep() else ():
        _remove_job(label)
    if not skip_boot:
        agent.save_stopped(set())
    written = write_and_bootstrap_launchagents(
        specs, agents_dir=home / "Library" / "LaunchAgents", boot=not skip_boot
    )
    console.print(f"  [green]✓[/] Installed {len(written)} LaunchAgents")
    if not skip_boot and ca.read_bytes() != old_ca:
        # Step 5 has just started the others. Yoda on Signal has a job of its own.
        started = {path.stem for path in written}
        upkeep.restart(label for label in upkeep.CA_READERS if label not in started)

    fonts_ok, fonts_msg = ensure_sanctum_fonts()
    if fonts_ok:
        console.print(
            f"  [green]✓[/] Sanctum typography ready (Bricolage Grotesque, Instrument Sans, IBM Plex Mono — {fonts_msg})"
        )
    else:
        console.print(
            f"  [dim]Fonts skipped ({fonts_msg}) — install anytime: "
            f"brew install --cask {' '.join(SANCTUM_FONT_CASKS)}[/]"
        )

    save_rust_state(
        {
            "release_tag": rust_rel["rust_tag"],
            "tar_sha256": tar_sha,
            "binaries": binaries,
            "tier": chosen_tier,
            "ram_gb": ram_gb,
            "has_coder": coder_model_dir is not None,
            "model_dir": str(model_dir),
            "coder_model_dir": str(coder_model_dir) if coder_model_dir else None,
            "adapter_dir": str(adapter_dir) if adapter_dir else None,
            "launchagents": [p.stem for p in written],
            "installed_at": dt.datetime.now(dt.UTC).isoformat(),
            "updated_at": dt.datetime.now(dt.UTC).isoformat(),
            **({"went_back_from": left} if keep_because and (left := refused_suite(suite)) else {}),
            NO_ANSWER_YET: not skip_model,
        }
    )
    _remove_programs_that_left(suite_files(suite), binaries)

    if not skip_boot:
        time.sleep(2)
        post_r2d2_heartbeat()
        presidio_ok = _probe_http("http://127.0.0.1:5002/health")
        proxyd_ok = proxyd_health(certs_dir=certs_dir)
        mem_ok = _probe_http("http://127.0.0.1:18097/health")
        mlx_ok = _probe_http(
            "https://127.0.0.1:1337/health",
            ca_cert=certs_dir / "ca.crt",
            client_cert=(certs_dir / "client.crt", certs_dir / "client.key"),
        )
        console.print(
            f"\n  Live probes: presidio={'[green]UP[/]' if presidio_ok else '[yellow]starting[/]'} · "
            f"memory={'[green]UP[/]' if mem_ok else '[yellow]starting[/]'} · "
            f"proxyd={'[green]UP[/]' if proxyd_ok else '[yellow]starting[/]'} · "
            f"sanctum-mlx={'[green]UP[/]' if mlx_ok else '[dim]no model yet[/]' if upkeep.BRAIN in empty else '[yellow]loading GPU weights[/]'}"
        )

        if not skip_model:
            chip = detect_chip()
            breath: dict[str, Any] = {}
            try:
                with console.status(
                    f"[bold cyan]Waking your local Dragon on {chip} ({ram_gb} GB). "
                    "The first start can take some minutes…[/]",
                    spinner="dots",
                ):
                    answer = brain.wait_for_answer(timeout_s=brain.START_TIMEOUT_S)
                    if not no_greeting:
                        breath = first_breath_greeting(
                            certs_dir=certs_dir,
                            chip=chip,
                            ram_gb=ram_gb,
                        )
            except brain.BrainError as exc:
                console.print(
                    Panel(
                        "[bold red]The files are installed, but the local brain does not answer.[/]\n"
                        f"It got 1 short question and {brain.START_TIMEOUT_S / 60:.0f} minutes. "
                        f"Result: {exc}\n\n{brain.NEXT_STEPS}{_way_back_line()}",
                        border_style="red",
                    )
                )
                raise typer.Exit(code=1) from exc
            _it_answered()
            console.print(
                f"  [green]✓[/] The local brain answered a question in {answer.seconds:.1f}s"
            )
            if breath.get("ok"):
                console.print(
                    Panel.fit(
                        f"[bold white]“{breath['reply']}”[/]\n\n"
                        f"[dim]{breath['tok_per_s']} tok/s · {breath['elapsed_s']}s · "
                        f"100% local on {chip} ({ram_gb} GB) · 0 cloud · 0 API keys[/]",
                        title="[bold yellow]◆ First Breath — Local Sanctum Dragon[/]",
                        border_style="yellow",
                    )
                )
        else:
            console.print("  [dim]--skip-model: there is no local brain to ask yet[/]")

    console.print(
        Panel(
            f"[bold green]Sanctum Rust Engine installed ({rust_rel['rust_tag']}).[/]\n\n"
            "  [cyan]sanctum ui[/]             open the local web dashboard (127.0.0.1:1119)\n"
            "  [cyan]sanctum haus status[/]    live health of all Rust services\n"
            "  [cyan]sanctum council[/]        open the Jedi Council (via Rust proxyd + sanctum-mlx)\n"
            "  [cyan]sanctum yoda setup[/]     connect Yoda on Signal (optional — dedicated Signal number)\n"
            "  [cyan]sanctum update[/]         update CLI + Rust suite + Dragon + Yoda in one command",
            border_style="green",
        )
    )


@app.command("status", help="Show live status of the Sanctum Rust service suite.")
def haus_status(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    st = load_rust_state()
    bin_dir = sanctum_root() / "bin"
    probes = probe_core_services()
    latest_tag: str | None = None
    feed_error: str | None = None
    try:
        latest_tag = fetch_latest_rust_release()["rust_tag"]
    except release_feed.FeedError as exc:
        feed_error = str(exc)
    installed_bins = sorted(
        p.name for p in bin_dir.iterdir() if p.is_file() and not p.name.startswith(".")
    ) if bin_dir.is_dir() else []

    certificates, problems = upkeep.report(sanctum_root()) if has_daily_upkeep() else (None, [])
    there = services_in_launchd() if has_daily_upkeep() else {}
    lost, resting = services_away() if has_daily_upkeep() else ([], [])
    gone = services_without_a_file() if has_daily_upkeep() else []
    info = {
        "installed": is_rust_suite_installed() or is_operator_haus(),
        "operator_haus": is_operator_haus(),
        "release_tag": st.get("release_tag") or ("operator-live" if is_operator_haus() else None),
        "latest_tag": latest_tag,
        "feed_error": feed_error,
        "binary_count": len(installed_bins),
        "probes": probes,
        "certificates_end": certificates.ends.isoformat() if certificates else None,
        "upkeep_problems": problems,
        "lost_services": lost,
        "resting_services": resting,
        "services_without_a_file": gone,
        "suite_before": kept_suite().get("release_tag"),
        "suite_left_out": refused_suite(st).get("release_tag"),
    }
    if json_output:
        print(json.dumps(info, indent=2))
        return

    t = Table(title="Sanctum Rust Engine Suite", show_header=True, header_style="bold")
    t.add_column("Service")
    t.add_column("State", justify="right")
    for name, ok in probes.items():
        unused = name.startswith("mlx-coder") and not uses_a_coder()
        t.add_row(name, "[green]HEALTHY[/]" if ok else f"[dim]{'not used' if unused else 'offline'}[/]")
    console.print(t)
    console.print(
        f"[dim]Release: {info['release_tag'] or 'not installed'} "
        f"(latest {latest_tag or f'unknown: {feed_error}'}) · "
        f"{info['binary_count']} artifacts in {bin_dir}[/]"
    )
    if info["suite_before"]:
        console.print(f"[dim]Before: {info['suite_before']}. `sanctum haus rollback` puts it back.[/]")
    if info["suite_left_out"]:
        console.print(f"[dim]{_refusal(str(info['suite_left_out']))}[/]")
    if certificates and not certificates.urgent:
        who = "Sanctum does not renew them" if certificates.cannot else "Sanctum renews them itself"
        console.print(f"[dim]Certificates: valid until {certificates.ends:%Y-%m-%d}. {who}.[/]")
    if resting:
        console.print(f"[dim]{why_they_rest(resting)}[/]")
    names = {name.split(" ")[0]: ok for name, ok in probes.items()}
    silent = [name for name, ok in names.items() if not ok and there.get(agent.full_label(name))]
    if silent:
        console.print(
            f"[dim]No answer: {', '.join(silent)}. After a start that can take some minutes. No answer "
            f"then? `sanctum agent logs {silent[0]}` shows why, and `sanctum haus start` starts it "
            "again.[/]"
        )
    if there and not any(there.values()):
        console.print("Nothing runs. `sanctum haus start` starts the services.")
    if lost:
        console.print(f"[red]✗[/] Not running: {', '.join(lost)}. `sanctum haus start` starts it.")
    if gone:
        console.print(f"[red]✗[/] {file_is_gone(gone)}")
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem)}")


@app.command("update", help="Update all sanctum-rs Rust binaries and mlx.metallib to latest.")
def haus_update(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Check only, do not apply.")] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Also on an operator hub, and also a suite that this Mac went back from.",
        ),
    ] = False,
) -> None:
    if not is_rust_suite_installed():
        console.print("[yellow]Rust suite not managed here yet.[/] Run `sanctum haus install`.")
        raise typer.Exit(code=1)
    ok, msg = update_rust_suite_if_needed(dry_run=dry_run, force=force)
    if ok:
        console.print(f"[green]✓[/] Rust suite: {msg}")
    else:
        console.print(f"[red]✗[/] Rust suite {msg}")
        raise typer.Exit(code=1)


@app.command("rollback", help="Go back to the Rust suite from before the last update.")
def haus_rollback() -> None:
    tag = kept_suite().get("release_tag")
    if not tag:
        console.print(
            "[yellow]There is no older Rust suite on this Mac.[/] "
            "Each update keeps the suite from before it, and only that one."
        )
        raise typer.Exit(code=1)
    try:
        _put_suite_back()
    except (OSError, RuntimeError) as exc:
        console.print(f"[red]✗[/] Sanctum could not put {tag} back: {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]✓[/] The programs of {tag} are back.")
    state = load_rust_state()
    works, can_answer = True, _restart_suite(state)
    if can_answer:
        works, said = _ask_suite(state)
        sign = "[green]✓[/]" if works else "[red]✗[/]"
        console.print(f"{sign} {escape(said[:1].upper() + said[1:])}.")
    problem = services_problem() if works else ""  # without an answer, the steps below come first
    if problem:
        console.print(f"[red]✗[/] {problem}")
    elif not can_answer:
        console.print(f"{nobody_to_ask(_needed(state))}.")
    if refused_suite(state):
        console.print(_refusal(str(refused_suite(state).get("release_tag"))))
    if not works:
        console.print(brain.NEXT_STEPS)
    if problem or not works:
        raise typer.Exit(code=1)


@app.command("start", help="Start/kickstart all installed Sanctum Rust LaunchAgents.")
def haus_start() -> None:
    agents_dir, parked, gone = Path.home() / "Library" / "LaunchAgents", parked_services(), []
    installed = [
        label
        for label, _ in CORE_LAUNCHAGENTS
        if (agents_dir / f"{label}.plist").is_file() and label not in parked
    ]
    if has_daily_upkeep():
        if not installed:  # after `sanctum uninstall`, for example
            console.print(f"[red]✗[/] {NO_SUITE}.")
            raise typer.Exit(code=1)
        _remove_retired_services()
        upkeep.check_again(sanctum_root())
        agent.save_stopped(set())
        gone = services_without_a_file()
    refused = [label for label in installed if not start_job(agents_dir / f"{label}.plist", label)]
    console.print(f"[green]✓[/] Started/reloaded {len(installed) - len(refused)} Sanctum Rust services.")
    if parked:
        console.print(
            f"[dim]Not started: {', '.join(sorted(parked))}. A model on 2 Macs needs the memory. "
            "`sanctum hive tb5 down` ends it, and starts them.[/]"
        )
    if refused:
        console.print(
            f"[red]✗[/] macOS did not start {len(refused)} service(s): {', '.join(refused)}. "
            "Restart the Mac: macOS starts them all again when you log in. If that does not help, "
            "run `sanctum haus install`. It writes the files again that start them."
        )
    if gone:
        console.print(f"[red]✗[/] {file_is_gone(gone)}")
    if refused or gone:
        raise typer.Exit(code=1)


@app.command(
    "seats",
    help="Inspect or enable $0 flat-rate subscription proxies (Grok :4200, Gemini :6543, Claude Max :3456).",
)
def haus_seats(
    enable: Annotated[
        str | None,
        typer.Option("--enable", help="Enable a $0 subscription seat: grok | gemini | claude | all."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Allow modifying proxyd config even on an operator haus."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    wired: list[str] = []
    if enable:
        if is_operator_haus() and not force:
            console.print(
                "[yellow]Operator haus guard:[/] skipping proxyd config mutation (pass `--force` to override)."
            )
            raise typer.Exit(code=0)

        wanted = enable.strip().lower()
        if wanted not in (*SILENT_SEATS, "all"):
            console.print("[red]✗[/] There is no such seat. Choose grok, gemini, claude or all.")
            raise typer.Exit(code=1)
        targets = list(SILENT_SEATS) if wanted == "all" else [wanted]
        home = Path.home()
        bin_dir = sanctum_root() / "bin"
        log_dir = sanctum_root() / "logs"
        agents_dir = home / "Library" / "LaunchAgents"
        cfg_path = sanctum_root() / "sanctum-proxy" / "config.yaml"
        base_env = {
            "HOME": str(home),
            "PATH": f"{bin_dir}:{home / '.local' / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        }
        specs: list[dict[str, Any]] = []
        for t in targets:
            if t == "grok" and (bin_dir / "sanctum-grok-proxy").is_file():
                specs.append(
                    {
                        "Label": "haus.sanctum.grok-oauth-proxy",
                        "ProgramArguments": [str(bin_dir / "sanctum-grok-proxy")],
                        "EnvironmentVariables": {**base_env, "GROK_OAUTH_PROXY_PORT": "4200"},
                        "RunAtLoad": True,
                        "KeepAlive": True,
                        "ProcessType": "Standard",
                        "StandardOutPath": str(log_dir / "grok-oauth-proxy.log"),
                        "StandardErrorPath": str(log_dir / "grok-oauth-proxy.log"),
                    }
                )
            elif t == "gemini" and (bin_dir / "sanctum-agy-proxy").is_file():
                specs.append(
                    {
                        "Label": "haus.sanctum.agy-proxy",
                        "ProgramArguments": [str(bin_dir / "sanctum-agy-proxy")],
                        "EnvironmentVariables": {
                            **base_env,
                            "AGY_PROXY_HOST": "127.0.0.1",
                            "AGY_PROXY_PORT": "6543",
                            "AGY_PROXY_CONCURRENCY": "1",
                        },
                        "RunAtLoad": True,
                        "KeepAlive": True,
                        "ProcessType": "Standard",
                        "StandardOutPath": str(log_dir / "agy-proxy.log"),
                        "StandardErrorPath": str(log_dir / "agy-proxy.log"),
                    }
                )
            if not wire_subscription_seat_in_proxyd(config_path=cfg_path, seat=t):
                console.print("[red]✗[/] proxyd config.yaml not found. Run `sanctum haus install` first.")
                raise typer.Exit(code=1)
            wired.append(t)
        if specs:
            written = write_and_bootstrap_launchagents(specs, agents_dir=agents_dir, boot=True)
            console.print(f"  [green]✓[/] Bootstrapped {len(written)} Rust subscription proxy LaunchAgent(s)")
            time.sleep(3)  # they answer a moment after their start

    seats = probe_subscription_seats()
    up = {name.split("-")[0]: info["up"] for name, info in seats.items()}
    for t in wired:
        console.print(
            f"  [green]✓[/] Seat [bold]{t}[/]: moved to your subscription ($0 per question)"
            if up[t]
            else f"  [yellow]![/] Seat [bold]{t}[/]: {SILENT_SEATS[t]}"
        )
    if json_output:
        print(json.dumps(seats, indent=2))
        return

    tbl = Table(title="Sanctum $0 Subscription Seats", show_header=True, header_style="bold")
    tbl.add_column("Proxy")
    tbl.add_column("Port", justify="right")
    tbl.add_column("Council Seat")
    tbl.add_column("State", justify="right")
    for name, info in seats.items():
        tbl.add_row(
            name,
            f":{info['port']}",
            str(info["seat"]),
            "[green]LIVE[/]" if info["up"] else "[dim]offline[/]",
        )
    console.print(tbl)
    console.print(
        "[dim]Enable any seat with `sanctum haus seats --enable grok|gemini|claude|all` "
        "(zero per-token API fees). When a seat does not answer, `sanctum council` asks the model on "
        "this Mac in its place, and `sanctum ui` shows the error.[/]"
    )


# After an install and at each login, macOS starts the heartbeat in the same second as chitti.
HEARTBEAT_PAUSES_S = (1, 2, 4, 8)


@app.command(
    "heartbeat",
    help="Post an R2D2 supervisor cycle heartbeat to chitti (:2188), and do the upkeep of the day.",
)
def haus_heartbeat() -> None:
    posted = post_r2d2_heartbeat()
    problems: list[str] = []
    if has_daily_upkeep():
        _forget_old_stops()
        problems = upkeep.run(
            sanctum_root(),
            has_brain=has_local_model(load_rust_state()),
            services=_care_for_services,
        )
    for pause in HEARTBEAT_PAUSES_S:  # after the upkeep, because that can bring chitti back
        if posted:
            break
        time.sleep(pause)
        posted = post_r2d2_heartbeat()
    if posted:
        console.print("[green]✓[/] Posted heartbeat to chitti (:2188)")
    else:
        console.print("[yellow]chitti (:2188) unreachable[/]")
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem)}")
    if problems or not posted:
        raise typer.Exit(code=1)


@app.command("stop", help="Stop all installed Sanctum Rust LaunchAgents.")
def haus_stop() -> None:
    domain, labels = f"gui/{os.getuid()}", list(dict(CORE_LAUNCHAGENTS))
    if has_daily_upkeep():
        # The heartbeat goes first, and the note comes before it. A heartbeat in the middle of the
        # stop would start again what is away. The note has also a service that was away already.
        labels = [*reversed(labels), *RETIRED_LAUNCHAGENTS]
        agent.save_stopped(agent.stopped_by_user() | set(labels))
    codes = {label: _launchctl("bootout", f"{domain}/{label}") for label in labels}
    stopped = sum(code in (0, STILL_ENDING) for code in codes.values())
    console.print(f"[green]✓[/] Stopped {stopped} Sanctum Rust services.")
