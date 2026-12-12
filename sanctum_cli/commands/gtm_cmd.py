"""`sanctum gtm` - Saatchi x Sid Lee x Surprise & Delight Go-To-Market Atelier."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console

from sanctum_cli.errors import LocalError, UserError

gtm_app = typer.Typer(
    help="Saatchi x Sid Lee x Surprise & Delight GTM Atelier (lint, pulse, campaign, stunt, welcome, brief, audit, publish)."
)
console = Console()

EM_DASH = "\u2014"
EN_DASH = "\u2013"
HORIZONTAL_BAR = "\u2015"

SLOP_PHRASES: tuple[str, ...] = (
    "delve",
    "delving",
    "tapestry",
    "testament to",
    "game-changer",
    "game changer",
    "revolutionary",
    "revolutionize",
    "unleash",
    "unlock the power",
    "supercharge",
    "seamless",
    "seamlessly",
    "cutting-edge",
    "cutting edge",
    "next-gen",
    "next generation",
    "thrilled to announce",
    "excited to share",
    "proud to announce",
    "pleased to announce",
    "buckle up",
    "let's dive in",
    "lets dive in",
    "dive deep",
    "in today's fast-paced",
    "ever-evolving",
    "paradigm shift",
    "synergy",
    "empower",
    "empowering",
    "a thread",
    "1/",
)

TOS_LEAK_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bproxyd\b", "internal proxyd daemon name"),
    (r":(?:3456|6543|4200)\b", "internal subscription-bridge port"),
    (r"\bclaude\s+max\s+(?:proxy|bridge|oauth)\b", "consumer subscription proxy pitch"),
    (r"\boauth\s+(?:bridge|scraper|proxy)\b", "OAuth proxy automation pitch"),
)

SUBSYSTEM_TOKENS: tuple[tuple[str, str], ...] = (
    ("lean_4", r"\blean\s*4\b"),
    ("rust_daemons", r"\brust\b"),
    ("tcc_doors", r"\btcc\b|\bfull\s+disk\s+access\b|\bacces\s+complet\s+au\s+disque\b"),
    ("post_quantum", r"\bpost-quantum\b|\bpost-quantique\b|\bml-kem\b|\bmlkem\b"),
    ("mlx_silicon", r"\bmlx\b|\bapple\s+silicon\b|\bram\s+unifiee\b|\bunified\s+ram\b"),
    ("tailscale_wireguard", r"\btailscale\b|\bwireguard\b"),
    ("homebrew", r"\bhomebrew\b|\bbrew\s+upgrade\b"),
    ("sqlite_bridge", r"\bsqlite\b|\bimessages?\b"),
    ("firewalla", r"\bfirewalla\b"),
    ("openclaw_lima", r"\bopenclaw\b|\blima\b"),
)

URL_RE = re.compile(
    r"(?:https?://\S+|\b(?:sanctum\.run|hive\.sanctum\.run|github\.com)/\S*|\bsanctum\.run\b)",
    re.IGNORECASE,
)
HASHTAG_RE = re.compile(r"(?:^|\s)#([A-Za-z][A-Za-z0-9_]*)\b")
EMOJI_RE = re.compile("[\U0001f300-\U0001f9ff\U0001fa00-\U0001faff\U00002600-\U000027bf]")


X_TCO_URL_LEN = 23


def effective_x_char_count(text: str) -> int:
    """Compute X's t.co-weighted character count (every URL counts as 23 chars)."""
    total = len(text)
    for match in URL_RE.finditer(text):
        cleaned = match.group(0).rstrip(".,;:!?)")
        if cleaned:
            total += X_TCO_URL_LEN - len(cleaned)
    return total


def lint_gtm_copy(
    text: str,
    *,
    channel: str = "x",
    part: str = "post1",
    max_subsystems: int = 4,
    max_post1_urls: int = 1,
) -> dict[str, Any]:
    """Run deterministic Saatchi + Sid Lee + Windu quality checks on GTM copy."""
    errors: list[str] = []
    warnings: list[str] = []
    char_count = len(text)
    x_char_count = effective_x_char_count(text)
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    first_line = lines[0] if lines else ""

    if EM_DASH in text:
        errors.append("Contains forbidden em dash (U+2014). Use a colon, period, or comma.")
    if EN_DASH in text or HORIZONTAL_BAR in text:
        errors.append("Contains forbidden en dash / horizontal bar (U+2013/U+2015).")
    if re.search(r"&(?:mdash|ndash|#8212|#8211|#x2014|#x2013);", text, re.IGNORECASE):
        errors.append("Contains HTML em/en dash entity.")
    if re.search(r"\s--\s", text):
        errors.append("Contains spaced double-hyphen (' -- ') em-dash substitute.")

    lowered = text.lower()
    found_slop = [
        phrase
        for phrase in SLOP_PHRASES
        if re.search(
            r"\b" + re.escape(phrase.lower()) + (r"\b" if phrase[-1].isalnum() else ""),
            lowered,
        )
    ]
    if found_slop:
        errors.append(f"Contains banned AI-slop phrasing: {', '.join(sorted(set(found_slop)))}")

    if channel in ("x", "landing", "field-note"):
        for pat, desc in TOS_LEAK_PATTERNS:
            if re.search(pat, text, re.IGNORECASE):
                errors.append(f"Public ToS/opsec exposure ({desc}).")

    subsystems_hit = [name for name, pat in SUBSYSTEM_TOKENS if re.search(pat, text, re.IGNORECASE)]

    if channel == "x" and part == "post1":
        if char_count > 280 or x_char_count > 280:
            errors.append(
                f"Post #1 is {char_count} raw chars / {x_char_count} X-weighted chars (max 280). "
                "Over 280 triggers X 'Show more' fold."
            )
        if char_count == 0:
            errors.append("Post #1 is empty.")
        urls = [m.group(0).rstrip(".,;:!?)") for m in URL_RE.finditer(text)]
        urls = [u for u in urls if u]
        if len(urls) > max_post1_urls:
            if max_post1_urls == 0:
                errors.append(f"Post #1 contains outbound URL ({urls[0]}). Move links to Reply #1.")
            else:
                errors.append(
                    f"Post #1 contains {len(urls)} outbound URLs ({', '.join(urls)}; max {max_post1_urls})."
                )
        hashtags = HASHTAG_RE.findall(text)
        if hashtags:
            errors.append(f"Post #1 contains hashtag(s): #{', #'.join(hashtags)}.")
        if EMOJI_RE.search(text):
            errors.append("Post #1 contains emoji(s).")
        if len(subsystems_hit) > max_subsystems:
            errors.append(
                f"Saatchi Noun-Stack breach: {len(subsystems_hit)} subsystems "
                f"({', '.join(subsystems_hit)}; max {max_subsystems})."
            )
        if len(first_line) > 120:
            warnings.append(f"Opening line is {len(first_line)} chars (>120).")
    elif channel == "x" and part == "reply1" and not URL_RE.search(text):
        warnings.append("Reply #1 has no proof URL.")

    return {
        "ok": len(errors) == 0,
        "channel": channel,
        "part": part,
        "char_count": char_count,
        "x_char_count": x_char_count if channel == "x" else char_count,
        "char_budget": 280 if (channel == "x" and part == "post1") else None,
        "first_line": first_line,
        "subsystems_detected": subsystems_hit,
        "errors": errors,
        "warnings": warnings,
    }


def _resolve_gtm_binary() -> Path | None:
    env_bin = os.environ.get("SANCTUM_GTM_BIN")
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return p
    sanctum_bin = Path.home() / ".sanctum" / "bin" / "sanctum-gtm"
    if sanctum_bin.is_file():
        return sanctum_bin
    which_hit = shutil.which("sanctum-gtm")
    return Path(which_hit) if which_hit else None


def _delegate_or_fail(argv: list[str]) -> int:
    gtm_bin = _resolve_gtm_binary()
    if gtm_bin is None:
        raise LocalError(
            "sanctum-gtm atelier binary is not installed at ~/.sanctum/bin/sanctum-gtm.",
            fix="Link ~/Projects/Claude_Code/tools/sanctum-gtm/sanctum_gtm.py to ~/.sanctum/bin/sanctum-gtm.",
        )
    res = subprocess.run([str(gtm_bin), *argv], check=False)
    return int(res.returncode)


@gtm_app.command(
    "lint", help="Enforce zero em-dashes, zero slop, <280-char X fold, and ToS safety."
)
def gtm_lint(
    file: Annotated[
        Path | None,
        typer.Argument(
            help="Optional file to lint (reads stdin if omitted and no --text/--post1)."
        ),
    ] = None,
    text: Annotated[str | None, typer.Option("--text", help="Inline text to lint.")] = None,
    post1: Annotated[
        str | None, typer.Option("--post1", help="Founder Post #1 (<280 chars, zero URLs).")
    ] = None,
    reply1: Annotated[
        str | None, typer.Option("--reply1", help="Reply #1 (holds proof URLs).")
    ] = None,
    channel: Annotated[
        str, typer.Option("--channel", help="Target channel: x | landing | field-note | dm.")
    ] = "x",
    part: Annotated[
        str, typer.Option("--part", help="Part: post1 | reply1 | body | dm.")
    ] = "post1",
    max_post1_urls: Annotated[
        int, typer.Option("--max-post1-urls", help="Max outbound URLs allowed in Post #1.")
    ] = 1,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    if channel not in ("x", "landing", "field-note", "dm"):
        raise UserError(f"Unsupported channel '{channel}'. Expected x, landing, field-note, or dm.")
    results: list[dict[str, Any]] = []
    if post1 is not None or reply1 is not None:
        if post1 is not None:
            results.append(
                lint_gtm_copy(post1, channel=channel, part="post1", max_post1_urls=max_post1_urls)
            )
        if reply1 is not None:
            results.append(
                lint_gtm_copy(reply1, channel=channel, part="reply1", max_post1_urls=max_post1_urls)
            )
    else:
        if text is not None:
            raw = text
        elif file is not None:
            if not file.is_file():
                raise UserError(f"File not found: {file}")
            raw = file.read_text(encoding="utf-8")
        else:
            raw = sys.stdin.read()
        results.append(
            lint_gtm_copy(raw, channel=channel, part=part, max_post1_urls=max_post1_urls)
        )

    overall_ok = all(bool(r["ok"]) for r in results)
    if json_output:
        payload: Any = results[0] if len(results) == 1 else {"ok": overall_ok, "results": results}
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        for r in results:
            badge = "[bold green]PASS[/]" if r["ok"] else "[bold red]FAIL[/]"
            budget = f"/{r['char_budget']}" if r["char_budget"] else ""
            console.print(
                f"[{badge}] channel={r['channel']} part={r['part']} "
                f"chars={r['char_count']}{budget} subsystems={len(r['subsystems_detected'])}"
            )
            for err in r["errors"]:
                console.print(f"  [red]x[/] {err}")
            for warn in r["warnings"]:
                console.print(f"  [yellow]![/] {warn}")
    if not overall_ok:
        raise typer.Exit(code=1)


@gtm_app.command(
    "pulse", help="Verify live Hive counter, Seed #1 invite gate, and Lean 4 ground truth."
)
def gtm_pulse(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["pulse"] + (["--json"] if json_output else [])
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command("campaign", help="Render the 3 verified Saatchi x Sid Lee X concepts (EN & QC).")
def gtm_campaign(
    concept: Annotated[str, typer.Option("--concept", help="1, 2, 3, slug, or all.")] = "all",
    lang: Annotated[str, typer.Option("--lang", help="en or qc.")] = "en",
    copy: Annotated[
        str | None, typer.Option("--copy", help="Copy post1 or reply1 to macOS clipboard.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["campaign", "--concept", concept, "--lang", lang]
    if copy:
        argv.extend(["--copy", copy])
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "stunt", help="Run a camera-ready 22s live terminal stunt (zero live config mutation)."
)
def gtm_stunt(
    name: Annotated[str, typer.Argument(help="Stunt name: law-sabotage | tcc-doors | pq-wall.")],
    pace: Annotated[float, typer.Option("--pace", help="Seconds between beats.")] = 0.8,
    no_clear: Annotated[bool, typer.Option("--no-clear", help="Do not clear terminal.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["stunt", name, "--pace", str(pace)]
    if no_clear:
        argv.append("--no-clear")
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "welcome", help="Mint a bespoke Sovereign Boarding Pass (HTML + DM) for Seed #1..#10."
)
def gtm_welcome(
    builder: Annotated[str, typer.Option("--builder", help="Builder X handle or name.")],
    seat: Annotated[int, typer.Option("--seat", help="Seat number 1..10.")] = 1,
    chip: Annotated[
        str, typer.Option("--chip", help="Builder Apple Silicon chip.")
    ] = "Apple M4 Max",
    ram: Annotated[int, typer.Option("--ram", help="Builder unified RAM in GB.")] = 64,
    city: Annotated[str, typer.Option("--city", help="Builder city.")] = "Montreal",
    lang: Annotated[str, typer.Option("--lang", help="en or qc.")] = "en",
    out: Annotated[Path | None, typer.Option("--out", help="Output HTML path (0600).")] = None,
    with_secret: Annotated[
        bool, typer.Option("--with-secret", help="Embed local founder invite token into 0600 file.")
    ] = False,
    open_browser: Annotated[bool, typer.Option("--open", help="Open pass in Safari.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = [
        "welcome",
        "--seat",
        str(seat),
        "--builder",
        builder,
        "--chip",
        chip,
        "--ram",
        str(ram),
        "--city",
        city,
        "--lang",
        lang,
    ]
    if out is not None:
        argv.extend(["--out", str(out)])
    if with_secret:
        argv.append("--with-secret")
    if open_browser:
        argv.append("--open")
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "brief", help="Compile a live-fact Saatchi x Sid Lee brief (or draft via --studio)."
)
def gtm_brief(
    topic: Annotated[str, typer.Argument(help="Campaign angle or feature to pitch.")],
    channel: Annotated[str, typer.Option("--channel", help="x | landing | field-note | dm.")] = "x",
    lang: Annotated[str, typer.Option("--lang", help="en or qc.")] = "en",
    studio: Annotated[
        bool, typer.Option("--studio", help="Draft and auto-lint via local $0 proxyd.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["brief", topic, "--channel", channel, "--lang", lang]
    if studio:
        argv.append("--studio")
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "audit",
    help="Audit sanctum-docs across Saatchi funnel, Sid Lee craft, ToS safety, and fact drift.",
)
def gtm_audit(
    docs_dir: Annotated[
        Path | None,
        typer.Argument(help="Path to sanctum-docs repo (defaults to ~/Projects/sanctum-docs)."),
    ] = None,
    scope: Annotated[str, typer.Option("--scope", help="funnel or all.")] = "all",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    target = docs_dir if docs_dir is not None else (Path.home() / "Projects" / "sanctum-docs")
    argv = ["audit", str(target), "--scope", scope]
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "x-auth",
    help="Authorise X API v2 OAuth 2.0 PKCE (tweet.write + media.write) in macOS Keychain.",
)
def gtm_x_auth(
    client_id: Annotated[
        str | None,
        typer.Option(
            "--client-id",
            help="X OAuth 2.0 Client ID (reuses stored keychain ID if omitted).",
        ),
    ] = None,
    timeout: Annotated[int, typer.Option("--timeout", help="Seconds to wait for callback.")] = 300,
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Print auth URL without opening browser.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["x-auth", "--timeout", str(timeout)]
    if client_id:
        argv.extend(["--client-id", client_id])
    if no_browser:
        argv.append("--no-browser")
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "x-check",
    help="Verify macOS Keychain X OAuth 2.0 credentials and write scopes.",
)
def gtm_x_check(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = ["x-check"] + (["--json"] if json_output else [])
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)


@gtm_app.command(
    "publish",
    help="Lint, upload MP4/image via X API v2, publish Post #1, and chain Reply #1.",
)
def gtm_publish(
    concept: Annotated[
        str, typer.Option("--concept", help="Built-in concept (1, 2, 3, or slug).")
    ] = "1",
    lang: Annotated[str, typer.Option("--lang", help="en or qc.")] = "en",
    post1: Annotated[
        str | None, typer.Option("--post1", help="Explicit Post #1 text override.")
    ] = None,
    post1_file: Annotated[
        Path | None, typer.Option("--post1-file", help="Read Post #1 text from file.")
    ] = None,
    reply1: Annotated[
        str | None, typer.Option("--reply1", help="Explicit Reply #1 text override.")
    ] = None,
    reply1_file: Annotated[
        Path | None, typer.Option("--reply1-file", help="Read Reply #1 text from file.")
    ] = None,
    no_reply: Annotated[
        bool, typer.Option("--no-reply", help="Publish Post #1 only without chaining Reply #1.")
    ] = False,
    video: Annotated[
        Path | None, typer.Option("--video", help="Path to MP4/MOV video to attach to Post #1.")
    ] = None,
    media: Annotated[
        Path | None, typer.Option("--media", help="Path to video/image/GIF to attach to Post #1.")
    ] = None,
    max_post1_urls: Annotated[
        int, typer.Option("--max-post1-urls", help="Max outbound URLs allowed in Post #1.")
    ] = 1,
    execute: Annotated[
        bool,
        typer.Option("--execute", help="Execute live X API v2 upload + post (omit for dry-run)."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    argv = [
        "publish",
        "--concept",
        concept,
        "--lang",
        lang,
        "--max-post1-urls",
        str(max_post1_urls),
    ]
    if post1 is not None:
        argv.extend(["--post1", post1])
    if post1_file is not None:
        argv.extend(["--post1-file", str(post1_file)])
    if reply1 is not None:
        argv.extend(["--reply1", reply1])
    if reply1_file is not None:
        argv.extend(["--reply1-file", str(reply1_file)])
    if no_reply:
        argv.append("--no-reply")
    if video is not None:
        argv.extend(["--video", str(video)])
    if media is not None:
        argv.extend(["--media", str(media)])
    if execute:
        argv.append("--execute")
    if json_output:
        argv.append("--json")
    rc = _delegate_or_fail(argv)
    if rc != 0:
        raise typer.Exit(code=rc)
