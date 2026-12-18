"""``sanctum bench`` CLI: canonical Real-IQ & Daily-Ops benchmark norm for Sanctum."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

bench_app = typer.Typer(
    help=(
        "Canonical Sanctum Real-IQ & Daily-Ops model benchmark (sanctum-iq-bench): "
        "Tier-1 Fast Ops, Tier-2 Deep IQ, Vision, and blind Opus judging."
    )
)

console = Console()
err_console = Console(stderr=True)

SEAT_PRESETS: dict[str, dict[str, Any]] = {
    "sovereign": {
        "label": "sovereign-31337",
        "endpoint": "http://127.0.0.1:31337/v1",
        "flavor": "ds4",
        "mtls": False,
        "vision": True,
        "deep_effort": "low",
        "description": "DeepSeek-V4.1-Flash-1214 Q2 + Vision (TB5 ds4-server :31337)",
    },
    "sovereign-direct": {
        "label": "sovereign-31337-direct",
        "endpoint": "http://127.0.0.1:31337/v1",
        "flavor": "ds4",
        "mtls": False,
        "vision": True,
        "deep_effort": "none",
        "description": "DeepSeek-V4.1-Flash-1214 Q2 direct mode (reasoning_effort=none :31337)",
    },
    "cathedral": {
        "label": "cathedral-1337",
        "endpoint": "https://127.0.0.1:1337/v1",
        "flavor": "sanctum_mlx",
        "mtls": True,
        "vision": False,
        "deep_effort": None,
        "description": "Qwen4-35B-A3B-4bit + Dragon-4 + DFlash2 (mTLS :1337)",
    },
    "quigon": {
        "label": "quigon-3301",
        "endpoint": "http://127.0.0.1:3301/v1",
        "flavor": "sanctum_mlx",
        "mtls": False,
        "vision": False,
        "deep_effort": "low",
        "description": "Inkling-2-Mini-oQ3e-mtp + Pi-oMLX (:3301)",
    },
}


def sanctum_home() -> Path:
    return Path(os.environ.get("SANCTUM_HOME") or (Path.home() / ".sanctum"))


def resolve_iq_bench_bin() -> Path:
    candidates = [
        sanctum_home() / "bin" / "sanctum-iq-bench",
    ]
    which = shutil.which("sanctum-iq-bench")
    if which:
        candidates.append(Path(which))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    err_console.print(
        "[red]error:[/red] sanctum-iq-bench not found at "
        f"{sanctum_home() / 'bin' / 'sanctum-iq-bench'} or in PATH."
    )
    err_console.print(
        "[yellow]fix:[/yellow] Sync sanctum-config (`git -C ~/.sanctum pull`) so "
        "~/.sanctum/bin/sanctum-iq-bench is present."
    )
    raise typer.Exit(code=2)


def history_path() -> Path:
    return sanctum_home() / "state" / "benchmarks" / "iq-history.jsonl"


def latest_path() -> Path:
    return sanctum_home() / "state" / "benchmarks" / "iq-latest.json"


def build_run_argv(
    bench_bin: Path,
    *,
    seat: str | None,
    label: str | None,
    endpoint: str | None,
    flavor: str | None,
    model: str,
    mtls: bool,
    vision: bool,
    tiers: str,
    quick: bool,
    deep_effort: str | None,
    out: str | None,
) -> list[str]:
    preset: dict[str, Any] = {}
    if seat is not None:
        key = seat.strip().lower()
        if key not in SEAT_PRESETS:
            valid = ", ".join(sorted(SEAT_PRESETS))
            raise ValueError(f"unknown seat '{seat}' (valid: {valid})")
        preset = SEAT_PRESETS[key]

    eff_label = label or preset.get("label")
    eff_endpoint = endpoint or preset.get("endpoint")
    eff_flavor = flavor or preset.get("flavor")
    eff_mtls = mtls or bool(preset.get("mtls", False))
    eff_vision = vision or bool(preset.get("vision", False))
    eff_deep = deep_effort if deep_effort is not None else preset.get("deep_effort")

    if not eff_label or not eff_endpoint or not eff_flavor:
        raise ValueError(
            "Provide --seat <sovereign|sovereign-direct|cathedral|quigon> "
            "or all three of --label, --endpoint, and --flavor."
        )

    out_file = out
    if not out_file:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in eff_label)
        out_dir = sanctum_home() / "state" / "benchmarks"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = str(out_dir / f"iq-v1-{slug}-{stamp}.json")

    argv = [
        str(bench_bin),
        "run",
        "--label",
        eff_label,
        "--endpoint",
        eff_endpoint,
        "--model",
        model,
        "--flavor",
        eff_flavor,
        "--tiers",
        tiers,
        "--out",
        out_file,
    ]
    if eff_mtls:
        argv.append("--mtls")
    if eff_vision:
        argv.append("--vision")
    if quick:
        argv.append("--quick")
    if eff_deep:
        argv.extend(["--deep-effort", eff_deep])
    return argv


@bench_app.command("seats", help="List built-in Sanctum seat presets for sanctum bench run.")
def seats_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    if json_output:
        typer.echo(json.dumps(SEAT_PRESETS, indent=2))
        return
    table = Table(title="Sanctum Real-IQ Benchmark Seats")
    table.add_column("#", justify="right")
    table.add_column("Seat")
    table.add_column("Endpoint")
    table.add_column("Flavor")
    table.add_column("Model / Role")
    for idx, (name, spec) in enumerate(SEAT_PRESETS.items(), start=1):
        table.add_row(str(idx), name, spec["endpoint"], spec["flavor"], spec["description"])
    console.print(table)


@bench_app.command(
    "run",
    help="Run the canonical Sanctum Real-IQ & Daily-Ops benchmark against a seat or endpoint.",
)
def run_cmd(
    seat: Annotated[
        str | None,
        typer.Option("--seat", help="Preset seat: sovereign, sovereign-direct, cathedral, quigon."),
    ] = None,
    label: Annotated[str | None, typer.Option("--label", help="Run label.")] = None,
    endpoint: Annotated[str | None, typer.Option("--endpoint", help="OpenAI-compat /v1 URL.")] = None,
    flavor: Annotated[
        str | None, typer.Option("--flavor", help="Engine flavor: ds4, sanctum_mlx, omlx_glm.")
    ] = None,
    model: Annotated[str, typer.Option("--model", help="Model ID or 'auto'.")] = "auto",
    mtls: Annotated[bool, typer.Option("--mtls", help="Use Sanctum mTLS client cert.")] = False,
    vision: Annotated[bool, typer.Option("--vision", help="Include V01-V02 vision bonus.")] = False,
    tiers: Annotated[str, typer.Option("--tiers", help="Comma tiers: fast,deep,vision.")] = "fast,deep,vision",
    quick: Annotated[bool, typer.Option("--quick", help="Run 6-task smoke subset (3 fast + 3 deep).")] = False,
    deep_effort: Annotated[
        str | None, typer.Option("--deep-effort", help="Override Tier-2 reasoning_effort (e.g. none, low, high).")
    ] = None,
    out: Annotated[str | None, typer.Option("--out", help="Output JSON path.")] = None,
) -> None:
    bench_bin = resolve_iq_bench_bin()
    try:
        argv = build_run_argv(
            bench_bin,
            seat=seat,
            label=label,
            endpoint=endpoint,
            flavor=flavor,
            model=model,
            mtls=mtls,
            vision=vision,
            tiers=tiers,
            quick=quick,
            deep_effort=deep_effort,
            out=out,
        )
    except ValueError as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    res = subprocess.run(argv, check=False)
    raise typer.Exit(code=res.returncode)


@bench_app.command("self-test", help="Verify all deterministic sandbox graders in sanctum-iq-bench.")
def self_test_cmd() -> None:
    bench_bin = resolve_iq_bench_bin()
    res = subprocess.run([str(bench_bin), "self-test"], check=False)
    raise typer.Exit(code=res.returncode)


@bench_app.command(
    "judge",
    help="Run blind randomized claude-opus-max judging on one or more benchmark JSON files.",
)
def judge_cmd(
    files: Annotated[list[str], typer.Argument(help="Run JSON files to judge.")],
    out: Annotated[str, typer.Option("--out", help="Output judge JSON path.")],
    judge_model: Annotated[str, typer.Option("--judge-model", help="Judge seat on proxyd.")] = "claude-opus-max",
) -> None:
    bench_bin = resolve_iq_bench_bin()
    argv = [str(bench_bin), "judge", "--files", *files, "--judge-model", judge_model, "--out", out]
    res = subprocess.run(argv, check=False)
    raise typer.Exit(code=res.returncode)


@bench_app.command("rescore", help="Re-run deterministic verifiers on saved benchmark JSON files.")
def rescore_cmd(
    files: Annotated[list[str], typer.Argument(help="Saved run JSON files to rescore.")],
) -> None:
    bench_bin = resolve_iq_bench_bin()
    res = subprocess.run([str(bench_bin), "rescore", "--files", *files], check=False)
    raise typer.Exit(code=res.returncode)


def load_iq_history(limit: int = 10) -> list[dict[str, Any]]:
    path = history_path()
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows[-limit:] if limit > 0 else rows


@bench_app.command("history", help="Show recent Real-IQ & Daily-Ops benchmark runs.")
def history_cmd(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of recent runs.")] = 10,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    rows = load_iq_history(limit=limit)
    if json_output:
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        console.print(f"No Real-IQ benchmark runs recorded yet at {history_path()}.")
        return
    table = Table(title=f"Sanctum Real-IQ Benchmark History (Last {len(rows)})")
    table.add_column("#", justify="right")
    table.add_column("Timestamp")
    table.add_column("Label")
    table.add_column("Core Det")
    table.add_column("Fast / Deep")
    for idx, row in enumerate(rows, start=1):
        ts = str(row.get("timestamp", ""))[:19].replace("T", " ")
        core = f"{float(row.get('core_det_mean', 0.0)) * 100:.1f}% ({row.get('core_perfect', 0)}/{row.get('core_total', 0)})"
        fast = f"{float(row.get('fast_det_mean', 0.0)) * 100:.1f}%"
        deep = f"{float(row.get('deep_det_mean', 0.0)) * 100:.1f}%"
        table.add_row(str(idx), ts, str(row.get("label", "")), core, f"{fast} / {deep}")
    console.print(table)


@bench_app.command("status", help="Show the latest Real-IQ benchmark snapshot and tool readiness.")
def status_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    bin_path = sanctum_home() / "bin" / "sanctum-iq-bench"
    latest = latest_path()
    latest_doc: dict[str, Any] | None = None
    if latest.is_file():
        try:
            latest_doc = json.loads(latest.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            latest_doc = None
    payload = {
        "standard": "sanctum-iq-bench v1 (Real-IQ & Daily-Ops)",
        "binary": str(bin_path),
        "binary_present": bin_path.is_file(),
        "history_path": str(history_path()),
        "latest_path": str(latest),
        "latest": latest_doc,
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
        return
    console.print(f"Benchmark norm: {payload['standard']}")
    console.print(f"Binary: {bin_path} ({'present' if payload['binary_present'] else 'MISSING'})")
    if latest_doc:
        console.print(
            f"Latest run: {latest_doc.get('label')} at {latest_doc.get('timestamp')} | "
            f"core_det={float(latest_doc.get('core_det_mean', 0.0)) * 100:.1f}% "
            f"({latest_doc.get('core_perfect', 0)}/{latest_doc.get('core_total', 0)})"
        )
    else:
        console.print("Latest run: none recorded yet.")
