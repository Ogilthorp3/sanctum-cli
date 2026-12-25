"""``sanctum dragon`` — install, run, chat with, and update the local Sanctum Dragon.

Downloads the signed, Jedi-Trials-verified Dragon champion release (default:
``dragon-3`` — ``arete-dragon3-e01c1e96e728`` on ``Duckets/Arete-27B-MLX-4bit`` for
32 GB+ Macs, or ``Qwen3.5-9B-4bit`` for 16 GB Macs), verifies SHA-256 before
extracting, creates an isolated ``uv`` venv with exactly the packages of :data:`PACKAGES`,
and exposes an OpenAI-compatible loopback API (``127.0.0.1:8787/v1``) for
``sanctum yoda`` and local tools.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import httpx
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from sanctum_cli import (
    brain,
    hive_pulse,
    model_pins,
    preflight,
    release_feed,
    release_trust,
    upkeep,
)
from sanctum_cli.errors import not_plain_text, plain_text
from sanctum_cli.mesh.metrics import detect_ram_gb

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sanctum_cli.providers.base import Message
    from sanctum_cli.providers.mlx_local import MlxLocalProvider

console = Console()
app = typer.Typer(
    name="dragon",
    help="Install, chat with, serve, and update the local Apple Silicon Dragon.",
    no_args_is_help=True,
)

ENV_DRAGON_DIR = "SANCTUM_DRAGON_DIR"
DEFAULT_DRAGON_TAG = "dragon-3"
DEFAULT_DRAGON_ADAPTER = "arete-dragon3-e01c1e96e728"
DEFAULT_DRAGON_URL = (
    "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/"
    "dragon-3/sanctum-dragon-guest.zip"
)
DEFAULT_DRAGON_SHA256 = "6830c387450f4c49d2a85fb6dac85334b81742cb18c92d9e980d7cf0c98ea109"
# mlx-lm and every package behind it, each with 1 version and its checksums.
# `make dragon-packages` renews the file.
PACKAGES = Path(__file__).resolve().parents[1] / "data" / "dragon-packages.txt"
DEFAULT_MLX_LM_VERSION = "0.32.2"
DEFAULT_DRAGON_PORT = 8787
MODEL_27B = "Duckets/Arete-27B-MLX-4bit"
MODEL_9B = "mlx-community/Qwen3.5-9B-4bit"
MODEL_BYTES = {repo: model.size for repo, model in model_pins.MODELS.items()}
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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


def dragon_dir() -> Path:
    override = os.environ.get(ENV_DRAGON_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".sanctum" / "dragon"


def manifest_path() -> Path:
    return dragon_dir() / "manifest.json"


def load_manifest() -> dict[str, Any]:
    path = manifest_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_manifest(data: dict[str, Any]) -> None:
    path = manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def is_dragon_installed() -> bool:
    return manifest_path().is_file()


def resolve_tier(requested: str = "auto", *, ram_gb: int | None = None) -> tuple[str, str]:
    """Return ``(tier, hf_model_id)`` based on requested tier and host RAM."""
    tier = requested.strip().lower()
    if tier == "27b":
        return "27b", MODEL_27B
    if tier == "9b":
        return "9b", MODEL_9B
    mem = detect_ram_gb() if ram_gb is None else ram_gb
    if mem >= 30:
        return "27b", MODEL_27B
    return "9b", MODEL_9B


def fetch_latest_dragon_release(
    *, transport: httpx.BaseTransport | None = None
) -> dict[str, str]:
    """The newest Dragon of the update feed (``hive.sanctum.run/latest.json``).

    Raises :class:`release_feed.FeedError` when the feed does not name one that we can use.
    """
    endpoint = hive_pulse._endpoint()
    extra_hosts: frozenset[str] = frozenset()
    if transport is not None:
        ep_parsed = urllib.parse.urlparse(endpoint)
        if ep_parsed.scheme == "https" and ep_parsed.hostname:
            extra_hosts = frozenset({ep_parsed.hostname.lower()})
    data = release_feed.read(transport=transport)
    tag = str(data.get("dragon_tag") or "").strip()
    url = str(data.get("dragon_url") or "").strip()
    sha = str(data.get("dragon_sha256") or "").strip()
    if not (
        tag.startswith("dragon-")
        and release_feed.number(tag)
        and _is_valid_sha256(sha)
        and _is_allowed_release_url(url, extra_hosts=extra_hosts)
    ):
        msg = f"the update feed {endpoint}/latest.json names no Dragon that this program accepts"
        raise release_feed.FeedError(msg)
    return {
        "dragon_tag": tag,
        "dragon_adapter": str(data.get("dragon_adapter") or DEFAULT_DRAGON_ADAPTER).strip(),
        "dragon_url": url,
        "dragon_sha256": sha,
        # Not from the feed: only the version in PACKAGES comes with checksums.
        "mlx_lm_version": DEFAULT_MLX_LM_VERSION,
    }


def dragon_release_to_install(
    *, transport: httpx.BaseTransport | None = None
) -> tuple[dict[str, str], str | None]:
    """The Dragon for a new install, and 1 sentence when it is not the one of the feed.

    A new install may use the version that is built into this program. An update may not.
    """
    built_in = {
        "dragon_tag": DEFAULT_DRAGON_TAG,
        "dragon_adapter": DEFAULT_DRAGON_ADAPTER,
        "dragon_url": DEFAULT_DRAGON_URL,
        "dragon_sha256": DEFAULT_DRAGON_SHA256,
        "mlx_lm_version": DEFAULT_MLX_LM_VERSION,
    }
    try:
        latest = fetch_latest_dragon_release(transport=transport)
    except release_feed.FeedError as exc:
        return built_in, f"Using the built-in Dragon {DEFAULT_DRAGON_TAG}, because {exc}."
    if release_feed.is_newer(DEFAULT_DRAGON_TAG, latest["dragon_tag"]):
        return built_in, None
    return latest, None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_extract_zip(zip_path: Path, dest: Path) -> Path:
    """Safely extract zip into ``dest`` (rejecting path traversal / symlinks)."""
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest_resolved / member.filename).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                msg = f"unsafe zip entry rejected: {member.filename}"
                raise ValueError(msg)
        zf.extractall(dest_resolved)
    sub = dest_resolved / "sanctum-dragon-guest"
    return sub if sub.is_dir() else dest_resolved


def _download_and_verify_bundle(
    url: str,
    expected_sha256: str,
    target_dir: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Download Dragon zip, verify SHA-256, and stage code + adapter into ``target_dir``."""
    clean_sha = (expected_sha256 or "").strip()
    if not _is_valid_sha256(clean_sha):
        msg = "expected_sha256 must be a valid 64-character hex SHA-256 digest"
        raise ValueError(msg)
    if not _is_allowed_release_url(url, allow_custom_transport=transport is not None):
        msg = f"refusing untrusted or non-HTTPS Dragon release URL: {url}"
        raise ValueError(msg)
    with tempfile.TemporaryDirectory(prefix="sanctum-dragon-") as td:
        tmp_dir = Path(td)
        zip_path = tmp_dir / "sanctum-dragon-guest.zip"
        with (
            httpx.Client(timeout=300.0, follow_redirects=True, transport=transport) as client,
            client.stream("GET", url) as resp,
        ):
            if transport is None and not _is_allowed_release_url(
                str(resp.url), redirected=True
            ):
                msg = f"refusing redirect to untrusted Dragon release host: {resp.url}"
                raise ValueError(msg)
            resp.raise_for_status()
            with zip_path.open("wb") as out:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    out.write(chunk)

        actual_sha = _sha256_file(zip_path)
        if actual_sha.lower() != clean_sha.lower():
            msg = (
                f"SHA-256 mismatch for {url}: "
                f"expected {clean_sha[:16]}…, got {actual_sha[:16]}…"
            )
            raise ValueError(msg)

        extract_root = tmp_dir / "extract"
        extract_root.mkdir(parents=True, exist_ok=True)
        src_root = _safe_extract_zip(zip_path, extract_root)

        target_dir.mkdir(parents=True, exist_ok=True)
        for name in ("chat.py", "serve.py", "chat.sh", "serve.sh", "README.md"):
            src = src_root / name
            if src.is_file():
                dst = target_dir / name
                shutil.copy2(src, dst)
                if name.endswith(".sh"):
                    dst.chmod(0o755)

        src_adapter = src_root / "adapter"
        if src_adapter.is_dir():
            dst_adapter = target_dir / "adapter"
            if dst_adapter.exists():
                shutil.rmtree(dst_adapter)
            shutil.copytree(src_adapter, dst_adapter)

        return actual_sha


def _has_other_packages(mf: dict[str, Any]) -> bool:
    """True for a Python Dragon whose packages are not the ones of :data:`PACKAGES`.

    The Rust brain has none. An mlx-lm that is newer than ours stays: no update goes back."""
    return (
        mf.get("runtime") != "sanctum-mlx-rust"
        and mf.get("packages_sha256") != _sha256_file(PACKAGES)
        and not release_feed.is_newer(str(mf.get("mlx_lm_version") or ""), DEFAULT_MLX_LM_VERSION)
    )


def _ensure_venv(target_dir: Path) -> Path:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        brew_bin = shutil.which("brew")
        if not brew_bin:
            msg = "uv not found and Homebrew missing — install uv first: brew install uv"
            raise RuntimeError(msg)
        subprocess.run([brew_bin, "install", "uv"], check=True)
        uv_bin = shutil.which("uv") or "/opt/homebrew/bin/uv"

    venv_dir = target_dir / ".venv"
    py_bin = venv_dir / "bin" / "python"
    if not py_bin.is_file():
        subprocess.run([uv_bin, "venv", "--python", "3.12", str(venv_dir)], check=True)
    # Only finished packages: to build one, uv would fetch build tools that nobody checked.
    exactly = ["--require-hashes", "--only-binary", ":all:", "-r", str(PACKAGES)]
    subprocess.run([uv_bin, "pip", "install", "--python", str(py_bin), *exactly], check=True)
    return py_bin


def _dragon_health(port: int = DEFAULT_DRAGON_PORT) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=1.5) as client:
            r = client.get(f"http://127.0.0.1:{port}/health")
            if r.status_code == 200:
                data = r.json()
                return data if isinstance(data, dict) else {"status": "ok"}
    except Exception:
        return None
    return None


def _pid_file() -> Path:
    return dragon_dir() / "dragon.pid"


def _stop_server_process() -> bool:
    pf = _pid_file()
    if not pf.is_file():
        return False
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
        pf.unlink(missing_ok=True)
        return True
    except (ValueError, ProcessLookupError, OSError):
        pf.unlink(missing_ok=True)
        return False


def update_dragon_if_needed(
    *,
    dry_run: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, str]:
    """Check and apply latest Dragon release + our Python packages if installed.

    Returns ``(ok, human_summary)``. Never raises.
    """
    mf = load_manifest()
    if not mf:
        return True, "not installed"

    cur_tag = str(mf.get("release_tag") or "")
    cur_sha = str(mf.get("zip_sha256") or "")
    cur_mlx = str(mf.get("mlx_lm_version") or "")
    is_rust_runtime = mf.get("runtime") == "sanctum-mlx-rust"
    try:
        latest = fetch_latest_dragon_release(transport=transport)
    except release_feed.FeedError as exc:
        return False, f"not updated, because {exc}. You still have {cur_tag or 'the old one'}."
    new_tag = latest["dragon_tag"]
    if release_feed.is_newer(cur_tag, new_tag):
        return True, f"already up-to-date ({cur_tag}; the update feed still names {new_tag})"
    needs_bundle = (
        release_feed.is_newer(new_tag, cur_tag) or cur_sha.lower() != latest["dragon_sha256"].lower()
    )
    needs_packages = _has_other_packages(mf)

    if not needs_bundle and not needs_packages:
        return True, f"already up-to-date ({cur_tag} · mlx-lm {cur_mlx})"
    new_mlx = latest["mlx_lm_version"] if needs_packages else cur_mlx

    if dry_run:
        if not needs_bundle:
            return True, f"would renew the Python packages of {cur_tag} (mlx-lm {new_mlx})"
        return (
            True,
            f"would upgrade {cur_tag or '?'} -> {new_tag} "
            f"(mlx-lm {cur_mlx or '?'} -> {new_mlx or '?'})",
        )
    done = f"renewed the Python packages of {cur_tag}"
    if needs_bundle:
        done = f"upgraded {cur_tag} -> {new_tag}"

    was_running = _dragon_health() is not None
    try:
        target = dragon_dir()
        actual_sha = cur_sha
        if needs_bundle:
            actual_sha = _download_and_verify_bundle(
                latest["dragon_url"],
                latest["dragon_sha256"],
                target,
                transport=transport,
            )
            if is_rust_runtime and mf.get("adapter_dir"):
                src_ad = target / "adapter"
                dst_ad = Path(str(mf["adapter_dir"]))
                if src_ad.is_dir():
                    dst_ad.parent.mkdir(parents=True, exist_ok=True)
                    if dst_ad.exists():
                        shutil.rmtree(dst_ad)
                    shutil.copytree(src_ad, dst_ad)
        if needs_packages:
            _ensure_venv(target)
            mf["packages_sha256"] = _sha256_file(PACKAGES)

        mf.update(
            {
                "release_tag": new_tag,
                "champion_id": latest["dragon_adapter"],
                "zip_sha256": actual_sha,
                "mlx_lm_version": new_mlx,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        save_manifest(mf)
        if is_rust_runtime:
            from sanctum_cli.commands import haus_cmd

            needed = (upkeep.PROXY, upkeep.BRAIN)
            refused = upkeep.restart([upkeep.BRAIN])[upkeep.BRAIN]
            if refused not in ("", upkeep.STOPPED):
                return False, f"{done}, but macOS did not restart the brain: {refused}"
            if refused or (haus_cmd.has_daily_upkeep() and not haus_cmd.are_awake(needed)):
                problem = haus_cmd.services_problem()
                return not problem, f"{done}. {problem or haus_cmd.nobody_to_ask(needed)}"
            done = f"{done} (Rust sanctum-mlx restarted)"
            console.print(f"  [dim]{brain.WAITING}[/]")
            try:
                answer = brain.wait_for_answer(timeout_s=brain.START_TIMEOUT_S)
            except brain.BrainError as exc:
                return False, f"{done}, but it does not answer: {exc}.\n{brain.NEXT_STEPS}"
            return True, f"{done}, and it answered in {answer.seconds:.1f}s"
        if was_running:
            _stop_server_process()
            return True, f"{done} (stopped old server; restart with `sanctum dragon start`)"
        return True, f"{done} (mlx-lm {new_mlx})"
    except Exception as exc:
        return False, f"failed: {exc}"


@app.command("install", help="Install the latest local Sanctum Dragon (Rust sanctum-mlx default, or --runtime python).")
def dragon_install(
    tier: Annotated[
        str, typer.Option("--tier", help="Model tier: auto | 27b | 9b.")
    ] = "auto",
    runtime: Annotated[
        str, typer.Option("--runtime", help="Inference runtime: rust (full sanctum-rs suite) | python (mlx-lm venv).")
    ] = "rust",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show plan without downloading or installing.")
    ] = False,
) -> None:
    if runtime.strip().lower() == "rust":
        from sanctum_cli.commands import haus_cmd

        haus_cmd.haus_install(tier=tier, dry_run=dry_run)
        return

    if platform.system() != "Darwin" or platform.machine() != "arm64":
        console.print("[red]The Sanctum Dragon requires an Apple Silicon Mac (M1/M2/M3/M4).[/]")
        raise typer.Exit(code=1)

    ram_gb = detect_ram_gb()
    chosen_tier, model_id = resolve_tier(tier, ram_gb=ram_gb)
    hf_home = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface")
    hf_folder = hf_home / "hub" / f"models--{model_id.replace('/', '--')}"
    problem = preflight.problem(
        ram_gb=ram_gb,
        download_bytes=preflight.still_to_download(MODEL_BYTES[model_id], hf_folder),
        margin_bytes=preflight.MODEL_MARGIN_BYTES,
        folder=hf_folder,
    )
    if problem:
        console.print(f"[red]{problem}[/]")
        raise typer.Exit(code=1)
    if chosen_tier == "27b" and ram_gb and ram_gb < 30:
        console.print(
            f"[yellow]Warning:[/] {ram_gb} GB detected — the 27B Dragon needs 32 GB. "
            "Use `--tier 9b` for 16 GB Macs."
        )

    latest, note = dragon_release_to_install()
    if note:
        console.print(f"[yellow]{note}[/]")
    target = dragon_dir()

    console.print(
        Panel.fit(
            f"[bold]Sanctum Dragon Installer[/]\n"
            f"Release:  [cyan]{latest['dragon_tag']}[/] ({latest['dragon_adapter']})\n"
            f"Tier:     [bold]{chosen_tier}[/] → {model_id}\n"
            f"Runtime:  mlx-lm=={latest['mlx_lm_version']}\n"
            f"Target:   {target}",
            border_style="cyan",
        )
    )

    if dry_run:
        console.print("[dim](dry-run — no files downloaded or modified)[/]")
        return

    console.print("[bold]Step 1.[/] Downloading & verifying Dragon champion bundle…")
    try:
        actual_sha = _download_and_verify_bundle(
            latest["dragon_url"], latest["dragon_sha256"], target
        )
    except Exception as exc:
        console.print(f"[red]Download/verify failed:[/] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"  [green]✓[/] Verified SHA-256 ({actual_sha[:16]}…)")

    console.print(f"[bold]Step 2.[/] Setting up isolated Python venv (mlx-lm=={latest['mlx_lm_version']})…")
    try:
        _ensure_venv(target)
    except Exception as exc:
        console.print(f"[red]Venv setup failed:[/] {exc}")
        raise typer.Exit(code=1) from exc
    console.print("  [green]✓[/] Dragon runtime ready")

    save_manifest(
        {
            "release_tag": latest["dragon_tag"],
            "champion_id": latest["dragon_adapter"],
            "zip_sha256": actual_sha,
            "mlx_lm_version": latest["mlx_lm_version"],
            "packages_sha256": _sha256_file(PACKAGES),
            "tier": chosen_tier,
            "model_id": model_id,
            "installed_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
        }
    )

    console.print(
        Panel(
            f"[bold green]Dragon installed ({latest['dragon_tag']}).[/]\n\n"
            "  [cyan]sanctum dragon chat[/]    talk directly to your local Dragon\n"
            "  [cyan]sanctum dragon start[/]   start local API (127.0.0.1:8787) for Yoda\n"
            "  [cyan]sanctum yoda setup[/]     connect Yoda on Signal\n"
            "  [cyan]sanctum update[/]         keep CLI + Dragon + Yoda on latest",
            border_style="green",
        )
    )


@app.command("update", help="Update the champion adapter of the installed Dragon, and the packages of a Python Dragon.")
def dragon_update(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Check only, do not apply.")] = False,
) -> None:
    if not is_dragon_installed():
        console.print("[yellow]Dragon is not installed yet.[/] Run `sanctum dragon install`.")
        raise typer.Exit(code=1)
    ok, msg = update_dragon_if_needed(dry_run=dry_run)
    if ok:
        console.print(f"[green]✓[/] Dragon: {msg}")
    else:
        console.print(f"[red]✗[/] Dragon {msg}")
        raise typer.Exit(code=1)


def _is_rust_brain() -> bool:
    """The normal install runs the model as a service. ``--runtime python`` has its own folder."""
    from sanctum_cli.commands import haus_cmd

    if load_manifest().get("runtime") == "sanctum-mlx-rust":
        return True
    has_python = (dragon_dir() / ".venv" / "bin" / "python").is_file()
    return not has_python and haus_cmd.is_rust_suite_installed()


def _point_to_the_service() -> None:
    from sanctum_cli.commands import haus_cmd

    console.print(
        "The Rust brain is a service of this Mac: start it with [cyan]sanctum haus start[/] and "
        "use its API at [cyan]https://127.0.0.1:4040/v1[/] with the certificate "
        "[cyan]~/.sanctum/certs/ca.crt[/]."
    )
    raise typer.Exit(code=0 if haus_cmd.mlx_health() else 1)


def local_model(model: str = brain.MODEL) -> tuple[MlxLocalProvider, str] | None:
    """The model behind our proxy, or else the Python Dragon. ``None`` when neither runs."""
    from sanctum_cli.commands import haus_cmd
    from sanctum_cli.config import MlxLocalProvider as LocalConfig
    from sanctum_cli.providers.mlx_local import MlxLocalProvider

    if haus_cmd.proxyd_health() and (haus_cmd.sanctum_root() / "certs" / "ca.crt").is_file():
        who = "on this Mac" if haus_cmd.answers_on_this_mac(model) else "maybe outside this Mac"
        return MlxLocalProvider(LocalConfig(model=model)), f"{who} ({model})"
    if _dragon_health() is not None:
        url = f"http://127.0.0.1:{DEFAULT_DRAGON_PORT}"
        python = LocalConfig(endpoint=url, model="sanctum-dragon")
        return MlxLocalProvider(python), "on this Mac (the Python Dragon)"
    return None


class NoWordsError(RuntimeError):
    """The answer ended before its first word. ``step`` is "" when nobody knows why."""

    def __init__(self, stop_reason: str | None) -> None:
        from sanctum_cli.providers.base import UNFINISHED

        why, self.step = UNFINISHED.get(stop_reason or "", ("the answer was empty", ""))
        super().__init__(why)


def whole_answer(p: MlxLocalProvider, system: str, question: str) -> str:
    """The answer in 1 piece. Its last line says so when it is not complete."""
    from sanctum_cli.providers.base import UNFINISHED, ChatOpts, Message
    from sanctum_cli.providers.mlx_local import MAX_TOKENS

    said = [Message(role="system", content=system), Message(role="user", content=question)]
    opts = ChatOpts(stream=False, max_tokens=MAX_TOKENS)  # the Python Dragon needs it for its most
    answer = "".join(brain.patiently(lambda: p.chat(said, opts))).strip()
    if not answer:
        raise NoWordsError(p.stop_reason)
    unfinished = " ".join(UNFINISHED.get(p.stop_reason or "", ()))
    return f"{answer}\n\n{unfinished}" if unfinished else answer


def why_not(p: MlxLocalProvider, exc: Exception) -> str:
    """For the screen: why ``p`` did not answer, and what to do."""
    from sanctum_cli.commands import haus_cmd

    problem = brain.reason(exc)
    if isinstance(exc, NoWordsError) and exc.step:
        step = exc.step
    elif not p.is_proxy:
        step = (
            "read the end of its log, ~/.sanctum/logs/dragon.log. "
            "`sanctum dragon stop` and `sanctum dragon start` start it again"
        )
    else:
        step = haus_cmd.next_step_of_a_seat(p.model, exc)
    return f"{problem}\nWhat to do next: {step}"


def _answer_of_the_rust_brain(dragon: MlxLocalProvider, said: list[Message]) -> Iterator[str]:
    """The answer to the last question. The model takes about 24,000 words at a time, so the oldest
    question and answer go when the talk gets longer than that."""
    from sanctum_cli.providers.base import ChatOpts

    del said[:-41]  # an odd number, so that the talk always begins with the user
    while True:
        try:
            yield from brain.patiently(lambda: dragon.chat(said, ChatOpts(stream=True)))
            return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 413 or len(said) < 3:
                raise
        del said[:2]


def _chat_with_the_rust_brain() -> None:
    """Questions from the terminal, or from a pipe, 1 per line. The proxy sends the words back."""
    from sanctum_cli.config import MlxLocalProvider as LocalConfig
    from sanctum_cli.providers.base import UNFINISHED, Message
    from sanctum_cli.providers.mlx_local import MlxLocalProvider

    dragon = MlxLocalProvider(LocalConfig())
    said: list[Message] = []
    if sys.stdin.isatty():
        console.print("[dim]This is your local Dragon. An empty line ends the chat.[/]")
    while True:
        try:
            question = plain_text(input("you> " if sys.stdin.isatty() else "").strip())
        except (EOFError, KeyboardInterrupt):
            break
        except UnicodeDecodeError as exc:
            raise not_plain_text("the text from the pipe") from exc
        if not question:
            if sys.stdin.isatty():
                break
            continue
        said.append(Message(role="user", content=question))
        answer = ""
        try:
            for chunk in _answer_of_the_rust_brain(dragon, said):
                answer += chunk
                sys.stdout.write(chunk)
                sys.stdout.flush()
            if not answer:
                raise NoWordsError(dragon.stop_reason)
        except KeyboardInterrupt:  # stops this answer, not the chat
            answer = answer or "(stopped)"
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 413:
                console.print("[yellow]That is too long for the model on this Mac.[/] Ask it shorter.")
                said.clear()
                continue
            console.print(f"[red]The local brain did not answer:[/] {escape(why_not(dragon, exc))}")
            raise typer.Exit(code=1) from exc
        console.print()
        if unfinished := UNFINISHED.get(dragon.stop_reason or ""):
            console.print(f"[dim]{unfinished[0]} Say: go on.[/]")
        said.append(Message(role="assistant", content=answer))


@app.command("chat", help="Start an interactive local chat with your Sanctum Dragon.")
def dragon_chat() -> None:
    if _is_rust_brain():
        _chat_with_the_rust_brain()
        return
    mf = load_manifest()
    py = dragon_dir() / ".venv" / "bin" / "python"
    script = dragon_dir() / "chat.py"
    if not mf or not py.is_file() or not script.is_file():
        console.print("[yellow]Dragon is not installed.[/] Run `sanctum dragon install` first.")
        raise typer.Exit(code=1)
    env = dict(os.environ)
    env.setdefault("SANCTUM_DRAGON_TIER", str(mf.get("tier") or "auto"))
    proc = subprocess.run([str(py), str(script)], env=env, check=False)
    raise typer.Exit(code=proc.returncode)


@app.command("serve", help="Run the Dragon OpenAI-compatible loopback server in the foreground.")
def dragon_serve(
    port: Annotated[int, typer.Option("--port", help="Loopback port.")] = DEFAULT_DRAGON_PORT,
) -> None:
    if _is_rust_brain():
        _point_to_the_service()
    mf = load_manifest()
    py = dragon_dir() / ".venv" / "bin" / "python"
    script = dragon_dir() / "serve.py"
    if not mf or not py.is_file() or not script.is_file():
        console.print("[yellow]Dragon is not installed.[/] Run `sanctum dragon install` first.")
        raise typer.Exit(code=1)
    env = dict(os.environ)
    env["SANCTUM_DRAGON_PORT"] = str(port)
    env.setdefault("SANCTUM_DRAGON_TIER", str(mf.get("tier") or "auto"))
    proc = subprocess.run([str(py), str(script)], env=env, check=False)
    raise typer.Exit(code=proc.returncode)


@app.command("start", help="Start the local Dragon loopback server in the background.")
def dragon_start(
    port: Annotated[int, typer.Option("--port", help="Loopback port.")] = DEFAULT_DRAGON_PORT,
    wait_seconds: Annotated[int, typer.Option("--wait", help="Seconds to wait for /health.")] = 120,
) -> None:
    if _dragon_health(port) is not None:
        console.print(f"[green]✓[/] Dragon server already healthy on http://127.0.0.1:{port}")
        return
    if _is_rust_brain():
        _point_to_the_service()
    mf = load_manifest()
    py = dragon_dir() / ".venv" / "bin" / "python"
    script = dragon_dir() / "serve.py"
    if not mf or not py.is_file() or not script.is_file():
        console.print("[yellow]Dragon is not installed.[/] Run `sanctum dragon install` first.")
        raise typer.Exit(code=1)

    log_path = Path.home() / ".sanctum" / "logs" / "dragon.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["SANCTUM_DRAGON_PORT"] = str(port)
    env.setdefault("SANCTUM_DRAGON_TIER", str(mf.get("tier") or "auto"))

    with log_path.open("a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [str(py), str(script)],
            env=env,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )
    _pid_file().write_text(f"{proc.pid}\n", encoding="utf-8")
    console.print(
        f"Starting Dragon ({mf.get('release_tag')}, pid {proc.pid}) — "
        "first launch downloads weights (~15 GB on 27B / ~5.5 GB on 9B)…"
    )
    deadline = time.monotonic() + max(1, wait_seconds)
    while time.monotonic() < deadline:
        if _dragon_health(port) is not None:
            console.print(f"[green]✓[/] Dragon ready at http://127.0.0.1:{port}/v1")
            return
        if proc.poll() is not None:
            console.print(f"[red]Dragon exited early ({proc.returncode}).[/] Check {log_path}")
            raise typer.Exit(code=1)
        time.sleep(2)
    console.print(
        f"[yellow]Still loading weights in background (pid {proc.pid}).[/] "
        f"Check progress: tail -f {log_path}"
    )


@app.command("stop", help="Stop the background Dragon server and release unified memory.")
def dragon_stop() -> None:
    if _stop_server_process():
        console.print("[green]✓[/] Dragon server stopped (memory released).")
    else:
        console.print("[dim]No background Dragon server pid found.[/]")


@app.command("status", help="Show installed Dragon release, runtime health, and available updates.")
def dragon_status(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    port: Annotated[int, typer.Option("--port", help="Loopback port.")] = DEFAULT_DRAGON_PORT,
) -> None:
    from sanctum_cli.commands import haus_cmd

    mf = load_manifest()
    health = _dragon_health(port)
    rust_mlx_up = haus_cmd.mlx_health()
    latest: dict[str, str] = {}
    feed_error: str | None = None
    try:
        latest = fetch_latest_dragon_release()
    except release_feed.FeedError as exc:
        feed_error = str(exc)
    update_available = bool(mf and latest) and (
        release_feed.is_newer(latest["dragon_tag"], str(mf.get("release_tag") or ""))
        or _has_other_packages(mf)
    )
    info = {
        "installed": bool(mf) or haus_cmd.is_rust_suite_installed(),
        "runtime": mf.get("runtime") or ("sanctum-mlx-rust" if rust_mlx_up else "python-mlx-lm"),
        "dir": str(dragon_dir()),
        "release_tag": mf.get("release_tag"),
        "champion_id": mf.get("champion_id"),
        "tier": mf.get("tier"),
        "model_id": mf.get("model_id"),
        "mlx_lm_version": mf.get("mlx_lm_version"),
        "rust_mlx_running": rust_mlx_up,
        "server_running": (health is not None) or rust_mlx_up,
        "server_url": "https://127.0.0.1:4040/v1" if rust_mlx_up else f"http://127.0.0.1:{port}/v1",
        "latest_tag": latest.get("dragon_tag"),
        "latest_mlx_lm": latest.get("mlx_lm_version"),
        "feed_error": feed_error,
        "update_available": update_available if latest else None,
    }
    if json_output:
        print(json.dumps(info, indent=2))
        return

    t = Table(title="Sanctum Dragon", show_header=False, box=None, pad_edge=False)
    t.add_column(style="bold cyan")
    t.add_column()
    t.add_row("installed", "[green]yes[/]" if info["installed"] else "[dim]no (run `sanctum haus install`)[/]")
    t.add_row("runtime", str(info["runtime"]))
    if mf:
        t.add_row("release", f"{info['release_tag']} ({info['champion_id']})")
        t.add_row("tier / model", f"{info['tier']} · {info['model_id']}")
    t.add_row(
        "sanctum-mlx (:1337)",
        "[green]running (mTLS Rust)[/]" if rust_mlx_up else "[dim]stopped[/]",
    )
    if health is not None:
        t.add_row("python (:8787)", f"[green]running[/] (http://127.0.0.1:{port}/v1)")
    if feed_error:
        t.add_row("latest", f"[yellow]unknown: {feed_error}[/]")
    else:
        t.add_row(
            "latest",
            f"{info['latest_tag']}"
            + (" [yellow](update available: run `sanctum update`)[/]" if update_available else " [green](current)[/]"),
        )
    console.print(t)
    with contextlib.suppress(Exception):
        hive_pulse.maybe_heartbeat("status")
