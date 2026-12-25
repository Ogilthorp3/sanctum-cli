"""``sanctum doctor`` — health probes across LaunchAgents, providers, and repos.

Brevity-gated by default: prints a single OK line if everything checks out,
expands to per-row detail only when `--full` is passed *or* something is
DEGRADED/FAILED. Matches the Jedi briefing rule.
"""

from __future__ import annotations

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import brain, config, service_user, upkeep
from sanctum_cli.backends import b2
from sanctum_cli.errors import LocalError
from sanctum_cli.keychain import KeychainLockedError
from sanctum_cli.providers import Provider, make_provider
from sanctum_cli.providers.base import HealthSnapshot
from sanctum_cli.restic import address_for, removable_volume_tcc_receipt, restic_env_for_repo
from sanctum_cli.service_user import haus_tier_present

console = Console()
err = Console(stderr=True)

LAUNCHCTL_TIMEOUT_S = 5
RESTIC_PROBE_TIMEOUT_S = 10
PROVIDER_PROBE_TIMEOUT_S = 8

Status = Literal["OPERATIONAL", "REPORTING", "DEGRADED", "FAILED", "UNKNOWN"]

HTTP_PROBE_TIMEOUT_S = 2

# One-shot agents whose non-zero exit is a *designed signal* (drift detected,
# drill WARN, self-test findings) — not a failure of the agent itself. Rendered
# REPORTING (benign), never counted as degraded/failed: a red row for them would
# hide the real failures.
REPORTING_LABELS: frozenset[str] = frozenset(
    {
        "haus.sanctum.council-drift",
        "haus.sanctum.council-guardian",
        "haus.sanctum.council-integrity",
        "haus.sanctum.git-drift-sentinel",
        "haus.sanctum.secrets-sync-drift-check",
        "haus.sanctum.model-latest-check",
        "haus.sanctum.resilience-test",
        "haus.sanctum.post-boot",
        "haus.sanctum.nightly-compactor",
    }
)


def _daemon_probes() -> dict[str, str]:
    """Long-lived daemons that may run outside launchd (started by another
    supervisor), or whose crash-looping launchd copy shadows a healthy peer.
    A live health probe is more truthful than launchctl label presence."""
    import os

    ff = os.environ.get("FORCE_FLOW_URL", "http://127.0.0.1:4077").rstrip("/")
    return {
        "haus.sanctum.force-flow": f"{ff}/health",
        "haus.sanctum.thalamus": "http://127.0.0.1:1988/status",
    }


def _http_ok(url: str) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=HTTP_PROBE_TIMEOUT_S) as r:
            return 200 <= getattr(r, "status", 200) < 400
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class AgentRow:
    label: str
    pid: str
    last_exit: str
    status: Status


@dataclass(frozen=True, slots=True)
class ProviderRow:
    name: str
    status: Status
    latency_ms: int | None
    detail: str | None


@dataclass(frozen=True, slots=True)
class RepoRow:
    repo: str
    status: Status
    detail: str | None


@dataclass(frozen=True, slots=True)
class Report:
    agents: list[AgentRow]
    providers: list[ProviderRow]
    repos: list[RepoRow]

    @property
    def overall(self) -> Status:
        rows: Iterable[Status] = (
            *(a.status for a in self.agents),
            *(p.status for p in self.providers),
            *(r.status for r in self.repos),
        )
        worst: Status = "OPERATIONAL"
        for s in rows:
            worst = _worse(worst, s)
        return worst


# ─── Probes ─────────────────────────────────────────────────────────


def _resting() -> list[str]:
    """The services that are away on purpose: the user stopped them, or they make room."""
    from sanctum_cli.commands import haus_cmd

    return haus_cmd.services_away()[1] if haus_cmd.has_daily_upkeep() else []


def _expected_services() -> list[str]:
    """What must run in a haus. A service that the user stopped is no fault."""
    if not haus_tier_present():
        return []
    resting = _resting()
    return [label for label in ("haus.sanctum.force-flow",) if label not in resting]


def _agents() -> list[AgentRow]:
    expected_labels = _expected_services()
    if not shutil.which("launchctl"):
        return []
    try:
        out = subprocess.run(
            ["launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=LAUNCHCTL_TIMEOUT_S,
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return []

    rows: list[AgentRow] = []
    for raw in out.stdout.splitlines()[1:]:  # header
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        pid, last_exit, label = parts[0], parts[1], parts[2]
        if not label.startswith("haus.sanctum."):
            continue
        rows.append(
            AgentRow(
                label=label,
                pid=pid,
                last_exit=last_exit,
                status=_agent_status(pid, last_exit, label),
            )
        )

    # Truth-over-launchd: force-flow/thalamus can run outside launchd, or a
    # crash-looping launchd duplicate can shadow a healthy peer that already
    # holds the port. A live health probe wins over the launchctl verdict.
    index = {r.label: i for i, r in enumerate(rows)}
    for label, url in _daemon_probes().items():
        if label in index:
            i = index[label]
            # Only ever upgrade: a live probe overrides a crash-looping/absent
            # launchd verdict. Never downgrade what launchctl reports healthy.
            if rows[i].status in ("FAILED", "DEGRADED") and _http_ok(url):
                rows[i] = replace(rows[i], status="OPERATIONAL")
        elif label in expected_labels:
            # An expected daemon missing from launchctl: trust the health probe.
            alive = _http_ok(url)
            rows.append(
                AgentRow(
                    label=label,
                    pid="-",
                    last_exit="-",
                    status="OPERATIONAL" if alive else "FAILED",
                )
            )

    rows.sort(key=lambda r: r.label)
    return rows


def _agent_status(pid: str, last_exit: str, label: str = "") -> Status:
    # launchctl list output: PID="-" if not running. Last exit -9 etc means killed.
    if pid not in ("-", "0"):
        return "OPERATIONAL"
    try:
        rc = int(last_exit)
    except ValueError:
        return "UNKNOWN"
    if rc == 0:
        return "OPERATIONAL"  # successful one-shot
    if rc == -15:
        # SIGTERM: launchd's normal way to stop an agent (schedule/throttle/
        # kickstart). Benign. NOT -9 (SIGKILL) — that can be OOM/watchdog and
        # stays DEGRADED so a force-kill still surfaces.
        return "OPERATIONAL"
    if label in REPORTING_LABELS:
        # Non-zero by design: monitor detected drift / drill reported WARN.
        return "REPORTING"
    return "DEGRADED"


def _provider(name: str, p: Provider) -> ProviderRow:
    from sanctum_cli.commands.bug_report import redact_keys

    snap: HealthSnapshot
    try:
        snap = p.health()
    except Exception as exc:  # provider.health() shouldn't raise but defend anyway
        snap = HealthSnapshot(
            ok=False, latency_ms=None, quota_remaining=None, detail=str(exc)[:160]
        )
    finally:
        # Built solely to probe; release its socket now instead of leaking the
        # pooled connection to GC (surfaces as a ResourceWarning under pytest).
        p.close()
    status: Status = "OPERATIONAL" if snap.ok else "FAILED"
    # The error of a provider can quote the key, and people paste this report into an issue.
    detail = redact_keys(snap.detail) if snap.detail else snap.detail
    return ProviderRow(name=name, status=status, latency_ms=snap.latency_ms, detail=detail)


def _providers(cfg: config.Config) -> list[ProviderRow]:
    """Probe all three providers in parallel, bounded by per-call timeouts.

    A provider that nobody set up is no fault: most people have 1 of the 3.
    """
    from sanctum_cli.commands import chat, haus_cmd

    in_use = {*cfg.cli.providers.model_fields_set, chat.who_answers(cfg.cli)}
    if haus_cmd.is_rust_suite_installed() and haus_cmd.has_local_model(haus_cmd.load_rust_state()):
        in_use.add("mlx_local")
    resting = [label for label in _resting() if label in (brain.SERVICE, upkeep.PROXY)]
    is_ours = chat._goes_through_the_proxy("mlx_local", cfg.cli)

    def no_fault(name: str) -> str:
        """Why it is no fault that this provider does not answer. Else ""."""
        if name == "mlx_local" and is_ours and resting:
            return haus_cmd.why_they_rest(resting)
        return "" if name in in_use else "not set up"

    return [
        replace(row, status="REPORTING", detail=why)
        if row.status != "OPERATIONAL" and (why := no_fault(row.name))
        else row
        for row in _probe_providers(cfg)
    ]


def _probe_providers(cfg: config.Config) -> list[ProviderRow]:
    names = ("claude", "gemini", "mlx_local")
    rows: list[ProviderRow] = []
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        futures = {}
        for n in names:
            try:
                p = make_provider(n, cfg.cli.providers)
            except (LocalError, ImportError) as exc:
                detail = exc.message[:120] if hasattr(exc, "message") else str(exc)[:120]
                rows.append(
                    ProviderRow(
                        name=n,
                        status="UNKNOWN",
                        latency_ms=None,
                        detail=detail,
                    )
                )
                continue
            futures[pool.submit(_provider, n, p)] = n
        for f in as_completed(futures, timeout=PROVIDER_PROBE_TIMEOUT_S * len(names)):
            rows.append(f.result())
    rows.sort(key=lambda r: r.name)
    return rows


def _repos(cfg: config.Config) -> list[RepoRow]:
    """``restic check --no-lock`` against configured repos. Bounded; never blocks."""
    cb = cfg.cli.cloud_backup
    if cb is None or not shutil.which("restic"):
        return []
    repo_cfgs = [r for r in (cb.primary, cb.secondary) if r is not None]
    if not repo_cfgs:
        return []

    rows: list[RepoRow] = []
    cache: dict[tuple[str, str], str] = {}
    for repo_cfg in repo_cfgs:
        try:
            env = restic_env_for_repo(repo_cfg, cache=cache)
        except LocalError as exc:
            detail = f"keychain unavailable: {exc.words[:240]}"
            if isinstance(exc, KeychainLockedError):
                detail = exc.words
            rows.append(RepoRow(repo=repo_cfg.repo, status="UNKNOWN", detail=detail))
            continue
        rows.append(_restic_check(repo_cfg.repo, env["RESTIC_PASSWORD"], env=env))
    if old := b2.old_restic():
        rows = [
            replace(
                row,
                status=_worse(row.status, "DEGRADED"),
                detail=f"{row.detail}. {old.words}" if row.detail else old.words,
            )
            for row in rows
        ]
    return [replace(row, repo=config.redact_password(row.repo)) for row in rows]


def _restic_check(
    repo: str, password: str, *, env: dict[str, str] | None = None
) -> RepoRow:
    import os as _os

    proc_env = dict(env) if env is not None else {**_os.environ, "RESTIC_PASSWORD": password}
    try:
        out = subprocess.run(
            ["restic", *address_for(repo), "snapshots", "--json", "--latest", "1", "--no-lock"],
            capture_output=True,
            text=True,
            timeout=RESTIC_PROBE_TIMEOUT_S,
            check=False,
            env=proc_env,
        )
    except subprocess.TimeoutExpired:
        return RepoRow(repo=repo, status="UNKNOWN", detail="restic probe timed out")

    if out.returncode != 0:
        receipt = removable_volume_tcc_receipt(repo, out.stderr)
        if receipt is not None and receipt.status != "FAILED":
            return RepoRow(repo=repo, status=receipt.status, detail=receipt.detail)
        last = (out.stderr.strip().splitlines() or ["restic failed"])[-1]
        return RepoRow(repo=repo, status="FAILED", detail=config.redact_password(last)[:160])
    return RepoRow(repo=repo, status="OPERATIONAL", detail=None)


# ─── Helpers ────────────────────────────────────────────────────────


# REPORTING ranks with OPERATIONAL (0): a monitor's designed non-zero exit must
# NOT drag `overall` into degraded/failed — red is reserved for real breakage.
_ORDER: dict[Status, int] = {
    "OPERATIONAL": 0,
    "REPORTING": 0,
    "DEGRADED": 1,
    "UNKNOWN": 2,
    "FAILED": 3,
}


def _worse(a: Status, b: Status) -> Status:
    return a if _ORDER[a] >= _ORDER[b] else b


def _color(status: Status) -> str:
    return {
        "OPERATIONAL": "[green]OPERATIONAL[/]",
        "REPORTING": "[cyan]REPORTING[/]",
        "DEGRADED": "[yellow]DEGRADED[/]",
        "FAILED": "[red]FAILED[/]",
        "UNKNOWN": "[dim]UNKNOWN[/]",
    }[status]


# ─── Renderers ──────────────────────────────────────────────────────


def render_brief(report: Report) -> str:
    counts = {
        "OPERATIONAL": 0,
        "REPORTING": 0,
        "DEGRADED": 0,
        "FAILED": 0,
        "UNKNOWN": 0,
    }
    rows: Iterable[Status] = (
        *(a.status for a in report.agents),
        *(p.status for p in report.providers),
        *(r.status for r in report.repos),
    )
    for s in rows:
        counts[s] += 1
    return (
        f"sanctum doctor: {report.overall.lower()} · "
        f"{len(report.agents)} agents · "
        f"{len(report.providers)} providers · "
        f"{len(report.repos)} repos · "
        f"{counts['REPORTING']} reporting · "
        f"{counts['DEGRADED']} degraded · {counts['FAILED']} failed"
    )


def render_full(report: Report) -> None:
    if report.agents:
        t = Table(title="LaunchAgents (haus.sanctum.*)", show_header=True, header_style="bold")
        t.add_column("label")
        t.add_column("pid", justify="right")
        t.add_column("last exit", justify="right")
        t.add_column("status", justify="right")
        for a in report.agents:
            t.add_row(a.label, a.pid, a.last_exit, _color(a.status))
        console.print(t)
        console.print()

    if report.providers:
        t = Table(title="Providers", show_header=True, header_style="bold")
        t.add_column("name")
        t.add_column("latency", justify="right")
        t.add_column("status", justify="right")
        t.add_column("detail")
        for p in report.providers:
            lat = f"{p.latency_ms} ms" if p.latency_ms is not None else "—"
            t.add_row(p.name, lat, _color(p.status), p.detail or "")
        console.print(t)
        console.print()

    if report.repos:
        t = Table(title="Backup repos", show_header=True, header_style="bold")
        t.add_column("repo")
        t.add_column("status", justify="right")
        t.add_column("detail")
        for r in report.repos:
            t.add_row(_abbrev(r.repo, 60), _color(r.status), r.detail or "")
        console.print(t)
        console.print()

    _render_tcc_doors(_collect_tcc_doors())


def _collect_tcc_doors() -> dict[str, dict[str, object]]:
    """Fast, subprocess-free probe of Door 1 (Portal Browser) and Door 2 (Sanctum Hands)."""
    from sanctum_cli import browser_lane, hands_client

    ab_bin = shutil.which("agent-browser")
    b_log = browser_lane.default_browser_audit_log()
    h_doc = hands_client.hands_doctor()
    health = h_doc.get("health") or {}
    hands_state = "OPERATIONAL" if h_doc["daemon_reachable"] else (
        "REPORTING" if not h_doc["installed_app_exists"] else "DEGRADED"
    )
    hands_detail = (
        f"lease={health.get('lease_state', '?')} ax_trusted={health.get('ax_trusted', '?')} "
        f"policy={str(health.get('policy_sha256', ''))[:12]}"
        if h_doc["daemon_reachable"]
        else ("staged (not installed)" if not h_doc["installed_app_exists"] else "socket offline")
    )
    return {
        "browser": {
            "status": "OPERATIONAL" if ab_bin else "REPORTING",
            "tcc_grants": 0,
            "binary": ab_bin or "missing",
            "audit_log_exists": b_log.is_file(),
            "detail": f"0 TCC · agent-browser={'ok' if ab_bin else 'missing'}",
        },
        "hands": {
            "status": hands_state,
            "installed": bool(h_doc["installed_app_exists"]),
            "daemon_reachable": bool(h_doc["daemon_reachable"]),
            "lease_state": str(health.get("lease_state", "offline")),
            "ax_trusted": bool(health.get("ax_trusted", False)),
            "policy_sha256": str(health.get("policy_sha256", "")),
            "detail": hands_detail,
        },
    }


def _render_tcc_doors(doors: dict[str, dict[str, object]]) -> None:
    t = Table(title="Two-Door TCC", show_header=True, header_style="bold")
    t.add_column("#", justify="right")
    t.add_column("door")
    t.add_column("status", justify="right")
    t.add_column("detail")
    for idx, (name, key) in enumerate(
        (("Door 1 · sanctum browser", "browser"), ("Door 2 · Sanctum Hands", "hands")), start=1
    ):
        info = doors.get(key) or {}
        st = str(info.get("status") or "UNKNOWN")
        t.add_row(str(idx), name, _color(st), str(info.get("detail") or ""))  # type: ignore[arg-type]
    console.print(t)
    console.print()


def _abbrev(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ─── Aggregator ─────────────────────────────────────────────────────


def collect(cfg: config.Config) -> Report:
    return Report(agents=_agents(), providers=_providers(cfg), repos=_repos(cfg))


def _print_service_user_wave1() -> None:
    """Haus-tier: show whether the background services run as UserName=sanctum.

    The self-test decides. A normal install runs in the account of the user, and the separate
    user is an extra there: no fault when it is missing.
    """
    from sanctum_cli.commands import self_test

    if not haus_tier_present():
        return
    result = self_test.probe_service_user_wave1()
    if result.not_applicable:
        return
    status: Status = "OPERATIONAL" if result.passed else "FAILED"
    detail = (
        "proxyd/force-flow/memory-vault as sanctum"
        if result.passed
        else service_user.way_back() or "run: sanctum service-user install"
    )
    line = f"[bold]Service principal[/]  {_color(status)}  {detail}"
    console.print(line, soft_wrap=True)  # the way back is a command for copy and paste
    console.print()


def doctor_command(
    full: Annotated[bool, typer.Option("--full", help="Always print full per-row detail.")] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON (full report regardless of --full).")
    ] = False,
    fix: bool = False,
) -> None:
    cfg = config.load()

    if fix:
        import json
        import os
        import shutil
        import time
        import urllib.request
        from pathlib import Path

        report_before = collect(cfg)
        _probes = _daemon_probes()
        for a in report_before.agents:
            if a.status in ("FAILED", "DEGRADED"):
                label = a.label
                # Never resurrect a service that is already answering its health
                # probe: loading a second copy fights the live one for its port
                # (AddrInUse) — the failure mode that crash-loops the duplicate.
                if label in _probes and _http_ok(_probes[label]):
                    continue
                plist_path = Path.home() / f"Library/LaunchAgents/{label}.plist"
                if not plist_path.exists():
                    target_dir = plist_path.parent
                    target_dir.mkdir(parents=True, exist_ok=True)
                    candidates = [
                        Path.home() / f"Library/LaunchAgents/{label}.plist",
                        Path.home() / f"Projects/sanctum-runtime/launchagents/{label}.plist",
                    ]
                    for src in candidates:
                        if src.exists():
                            shutil.copy(src, plist_path)
                            break

                if plist_path.exists():
                    subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
                    time.sleep(0.5)
                    subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True)

                    url = os.environ.get("FORCE_FLOW_URL", "http://127.0.0.1:4077")
                    try:
                        req = urllib.request.Request(
                            f"{url}/notify",
                            data=json.dumps(
                                {
                                    "source": "doctor",
                                    "severity": "info",
                                    "title": f"LaunchAgent Recovery: {label}",
                                    "message": f"Automatically restarted drifted LaunchAgent {label}.",
                                }
                            ).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                        )
                        with urllib.request.urlopen(req, timeout=2):
                            pass
                    except Exception:
                        pass

    report = collect(cfg)

    if json_output:
        import json as _json

        payload = {
            "overall": report.overall,
            "agents": [_dataclass_dict(a) for a in report.agents],
            "providers": [_dataclass_dict(p) for p in report.providers],
            "repos": [_dataclass_dict(r) for r in report.repos],
            "doors": _collect_tcc_doors(),
        }
        print(_json.dumps(payload, indent=2))
        return

    # Human render only — must not pollute --json stdout (moved below the guard).
    _print_service_user_wave1()

    if not full and report.overall == "OPERATIONAL":
        print(render_brief(report))
        return

    render_full(report)
    summary = render_brief(report)
    if report.overall != "OPERATIONAL":
        err.print(f"\n[bold]{summary}[/]")
    else:
        console.print(f"\n[bold]{summary}[/]")


def _dataclass_dict(obj: object) -> dict[str, object]:
    fields = getattr(obj, "__dataclass_fields__", None)
    if fields is None:
        return {}
    return {k: getattr(obj, k) for k in fields}
