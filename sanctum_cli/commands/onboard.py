"""``sanctum onboard --recipe family`` — one-shot productization flow.

The 30-second-to-working-backup demo. Composes existing primitives:

  1. Show the recipe + Photos-scope warning (family path) so the operator
     understands what is and isn't covered.
  2. Pre-flight estimate — does the recipe fit the chosen backend's free
     tier?
  3. Cloud setup wizard (R2 by default) if not already configured.
  4. First real backup with the recipe.
  5. Restore canary against ``~/.zshrc`` to prove the round-trip.
  6. Recipe gates, in listed order — family: the family interview (names,
     roles, smartphone numbers → the screen-time registry), then the
     Firewalla compatibility check.
  7. Done — print next-step status.

A family needs only this command. Experienced users can use the underlying primitives
(``cloud setup``, ``backup run --recipe``, etc.) directly.
"""

from __future__ import annotations

import contextlib
import enum
import os
import platform
import re
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlsplit

import typer
import yaml
from rich.align import Align
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.text import Text

from sanctum_cli import config, keychain, preflight, recipes, release_feed
from sanctum_cli.backends import b2, gdrive, r2
from sanctum_cli.commands import backup as backup_cmd
from sanctum_cli.commands import backup_schedule, chat, haus_cmd, keys_backup
from sanctum_cli.commands import net as net_cmd
from sanctum_cli.commands.bug_report import redact_keys
from sanctum_cli.devices.base import NetContext as _NetContext
from sanctum_cli.errors import ConfigError, LocalError, SanctumError, UserError
from sanctum_cli.gear.scan import build_default_scan, discover_haus
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.mesh.metrics import detect_ram_gb
from sanctum_cli.net import heal, link, system
from sanctum_cli.onboard_experience import chapter_banner, green_check, recap_card
from sanctum_cli.providers.base import HealthSnapshot, is_key_problem
from sanctum_cli.restic import address_for, cloud_of, restic_env_for_repo

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sanctum_cli.devices.base import DeviceProvider, NetContext
    from sanctum_cli.gear.types import HausInventory

console = Console()


# ── Restore-canary outcome (honest verify) ────────────────────────────
# The "Your Data" chapter proves the backup round-trips by restoring a known file
# and sha-diffing it against live. The orchestrator must report what ACTUALLY
# happened — never a blanket "verified" — so the canary returns a tri-state the
# recap + green-check thread, exactly as the AI/Network/You gates thread their
# CONFIGURED bool (design spec §2: "guided + verify, never 'probably worked'"). The
# canary is NON-BLOCKING: every path returns an outcome, none raises, onboarding
# continues regardless.
class CanaryOutcome(enum.Enum):
    """The honest result of the restore canary.

    * ``VERIFIED`` — the round-trip succeeded (restored sha == live sha).
    * ``SKIPPED`` — the canary could not run (no configured repo, no ``~/.zshrc``,
      restored file absent): not a failure, just nothing to prove.
    * ``FAILED`` — the canary RAN and the restore did NOT round-trip (restic restore
      errored, or the restored bytes differ from live): a real backup-integrity
      problem the operator must see, never papered over with a green check.
    * ``NO_BACKUP`` — the setup went on without a backup: no cloud account yet, or no keys.
    """

    VERIFIED = "verified"
    SKIPPED = "skipped"
    FAILED = "failed"
    NO_BACKUP = "no backup"


def _canary_recap_status(outcome: CanaryOutcome) -> str:
    """Map a canary outcome to its recap-card row status string.

    VERIFIED → a configured/verified status; SKIPPED → a gentle "skipped"; FAILED →
    an honest "FAILED — needs attention". Shared by the orchestrator and the recap
    test so the test's expectation is DERIVED from the outcome (not hard-coded) — a
    test cannot catch a bug it shares.
    """
    return {
        CanaryOutcome.VERIFIED: "backup + canary ✓",
        CanaryOutcome.SKIPPED: "backup ✓ · canary skipped",
        CanaryOutcome.FAILED: "FAILED — needs attention",
        CanaryOutcome.NO_BACKUP: "no backup yet",
    }[outcome]


# ── Optional-module gates ─────────────────────────────────────────────
# Post-backup steps, keyed by recipe name and run in listed order. A gate
# SKIPS (never blocks) when its module isn't installed/paired or when the
# run is non-interactive (--yes) — onboarding must not hard-fail on an
# optional module being absent, nor hang a scripted run on stdin — but
# runs STRICT when the module answers, so a brand-new operator sees a
# misconfiguration (fix included) before relying on it. Listed as data so
# tests can assert membership and ordering.
RECIPE_GATES: dict[str, tuple[str, ...]] = {
    "family": (
        "identity-setup",
        "family-setup",
        "ai-providers",
        "firewalla-pairing",
        "firewalla-compat",
        "haus-scan",
        "network-gear",
        "wifi-identity",
        "ha-green",
        "network-resilience",
        "mesh-join",
    ),
    # The Apple arc is UNIVERSAL — the recipe only chooses the backup scope, so the
    # "You" (identity) and "Your AI" chapters run on every recipe. operator/code are
    # non-family contexts (no kids → no screen-time/Firewalla gates, no family
    # interview), so their tuples are the minimal universal pair: operator identity,
    # then the AI providers. ai-providers is placed AFTER identity-setup and (per the
    # tools-before-data ordering decision) ahead of any network gates — matching the
    # family ordering and the _CHAPTER_GATES partition, so the arc reads identically.
    "operator": (
        "identity-setup",
        "ai-providers",
        "wifi-identity",
        "network-resilience",
        "mesh-join",
        "service-user-install",
    ),
    "code": (
        "identity-setup",
        "ai-providers",
        "wifi-identity",
        "network-resilience",
        "mesh-join",
    ),
}

# ── The Apple-grade arc (experience framing) ──────────────────────────
# The onboarding flow is narrated as five named chapters, each with a one-line
# *why* and a persistent "Step N of M" counter, capped by a recap card + the
# celebratory "alive" panel ("You're Alive"). The recipe gates are partitioned
# into the gate-driven chapters (You / Your AI / Your Network) by name; a chapter
# whose gates aren't in this recipe still renders (the arc is universal) — its
# recap row just reads "skipped". "Welcome" (splash + recipe panel) and "Your Data"
# (the cloud/backup/canary block) are not gate-driven and are handled inline.
#
# ORDERING DECISION (design spec §5 wanted "tools before data"): we FIRST wrote a
# characterization test pinning the current step order, then TRIED moving the recipe
# gates ahead of the cloud/backup block. That reorder BROKE 18 existing interactive
# onboard tests — their stdin sequences assume the proceed/backup confirms are
# consumed BEFORE the gate prompts (the data block ran first historically). Per the
# plan's explicit fallback ("if the reorder breaks anything, DO NOT force it — keep
# the existing order and frame the arc + recap over it"), we KEPT the existing
# execution order (Welcome → Your Data → You → Your AI → Your Network) and let the
# recap card tie the journey together. The data block's internal estimate → backup →
# canary order is preserved (pinned by test_onboard_data_block_internal_order_is_invariant).

#: The arc's named chapters, in EXECUTION order, with their calm one-line *why*.
#: The "Step N of M" counter is 1-indexed over this tuple; M is its length.
_ARC_CHAPTERS: tuple[tuple[str, str], ...] = (
    ("Welcome", "Let's wake up your Sanctum — here's what this recipe covers."),
    ("Your Data", "Back up what matters and prove the restore round-trips."),
    ("You", "Who you are, and who's in the haus — so Sanctum knows who to protect."),
    ("Your AI", "Sanctum routes your prompts to the best model — let's connect yours."),
    ("Your Network", "Pair the gear that guards your haus — your hub, mesh, and firewall."),
)

#: Which recipe gates belong to which gate-driven chapter title. The orchestrator
#: runs only the gates present in the active recipe, in RECIPE_GATES order; a
#: chapter with no matching gate in this recipe still shows its banner + a recap row.
_CHAPTER_GATES: dict[str, tuple[str, ...]] = {
    "You": ("identity-setup", "family-setup"),
    "Your AI": ("ai-providers",),
    "Your Network": (
        "firewalla-pairing",
        "firewalla-compat",
        "haus-scan",
        "network-gear",
        "wifi-identity",
        "ha-green",
        "network-resilience",
        "mesh-join",
        "service-user-install",
    ),
}

#: Human label shown per gate inside the per-step header (calm, lowercase-free).
_GATE_LABELS: dict[str, str] = {
    "identity-setup": "Operator identity",
    "family-setup": "Family setup",
    "ai-providers": "AI providers",
    "firewalla-pairing": "Firewalla pairing",
    "firewalla-compat": "Firewalla compatibility",
    "haus-scan": "Haus hardware scan",
    "network-gear": "Network gear",
    "wifi-identity": "Wi-Fi identity (stable MAC)",
    "ha-green": "HA Green (Home Assistant)",
    "network-resilience": "Network resilience (self-heal)",
    "mesh-join": "Sanctum mesh (join the swarm)",
    "service-user-install": "Hive service principal (sanctum user)",
}


def _run_gate(gate: str, *, yes: bool) -> bool:
    """Dispatch a single recipe gate to its handler (presentation lives in the arc).

    Returns the handler's CONFIGURED signal: ``True`` iff the gate actually
    persisted something real (a provider verified, a device paired, an identity
    saved), ``False`` when it skipped / configured nothing. This is the truth the
    chapter loop threads into the recap + green-check — never "did we run it", which
    is the false-"connected" defect this dispatcher's return value closes. A gate
    name with no handler is a silent no-op that configured nothing (``False``) —
    defensive; the arc tuples are the source of truth.
    """
    if gate == "identity-setup":
        return _run_identity_setup(yes=yes)
    if gate == "family-setup":
        return _run_family_setup(yes=yes)
    if gate == "ai-providers":
        return _run_ai_providers(yes=yes)
    if gate == "firewalla-pairing":
        return _run_firewalla_pairing(yes=yes)
    if gate == "firewalla-compat":
        return _run_firewalla_compat()
    if gate == "haus-scan":
        return _run_haus_scan(yes=yes)
    if gate == "network-gear":
        return _run_network_gear(yes=yes)
    if gate == "wifi-identity":
        return _run_wifi_identity(yes=yes)
    if gate == "ha-green":
        return _run_ha_green(yes=yes)
    if gate == "network-resilience":
        return _run_network_resilience(yes=yes)
    if gate == "mesh-join":
        return _run_mesh_join(yes=yes)
    if gate == "service-user-install":
        return _run_service_user_install(yes=yes)
    return False


def _run_service_user_install(*, yes: bool) -> bool:
    """Ensure that the background services run as the user sanctum.

    Greenfield-safe: packaged plists live in the CLI wheel. Hub only: on a
    satellite or a CLI-only install the report is not applicable, so the
    gate prints ``n/a`` with the reason and returns before it writes or asks
    anything (False: nothing was configured, so the recap reads "skipped").
    Under --yes, materialize assets and print the one-liner for a later sudo
    install (no password prompt in scripted runs).
    """
    from sanctum_cli import service_user as su

    # This gate is operator-recipe only — always greenfield-capable (packaged assets).
    report = su.check_wave1()
    if not report.applicable:
        reason = report.reason or "service principal not expected here"
        console.print(Text.assemble("  ", ("n/a", "dim"), f"  {reason}"))
        if config.instance_role() is None and not su.missing_programs():
            console.print(
                "  [dim]a new hub? declare it first: sanctum init --role hub, "
                "then sanctum service-user install[/]"
            )
        return False
    if report.ok:
        console.print("  [green]ok[/] the background services already run as the user sanctum")
        return True
    if su.missing_programs():
        reason = "a normal install does not need it"
        console.print(Text.assemble("  ", ("n/a", "dim"), f"  {reason}"))
        return False
    if yes:
        su.materialize_assets()
        console.print(
            "  [yellow]skip[/] service principal needs an admin password — run once:\n"
            "         sanctum service-user install"
        )
        return False
    console.print(
        "  The background services (proxyd, force-flow, memory-vault) should run as\n"
        "  the dedicated [bold]sanctum[/] user, not your login session.\n"
        "  Their settings come with this program; their 3 programs are on this Mac already."
    )
    if not typer.confirm("  Install hive service principal now?", default=True):
        console.print("  [dim]skipped by operator[/]")
        return False
    rc = su.run_install(dry_run=False)
    if rc != 0:
        console.print(f"  [red]install exited {rc}[/]")
        return False
    report2 = su.check_wave1()
    if report2.applicable and report2.ok:
        console.print("  [green]ok[/] service principal installed")
        return True
    console.print(
        "  [yellow]install finished; some health checks still fail "
        "(ok if binaries not on disk yet)[/]"
    )
    return True


def _chapter_active_gates(chapter_title: str, recipe: str) -> tuple[str, ...]:
    """The gates for ``chapter_title`` that the active ``recipe`` actually lists.

    Preserves RECIPE_GATES order (so per-recipe ordering tests stay authoritative),
    filtered to the chapter's gate set. A chapter with nothing in this recipe yields
    an empty tuple — the orchestrator still shows its banner (the arc is universal),
    its recap row just reads "skipped".
    """
    recipe_gates = RECIPE_GATES.get(recipe, ())
    chapter_gates = _CHAPTER_GATES.get(chapter_title, ())
    return tuple(g for g in recipe_gates if g in chapter_gates)


def _run_chapter_gates(chapter_title: str, *, recipe: str, yes: bool) -> bool:
    """Run every active gate for a chapter, each under its own per-step header.

    Returns True iff at least one gate in the chapter actually CONFIGURED something
    (persisted a verified provider / paired a device / saved an identity) — the
    truth the recap + green-check use to show "set up / connected / paired" vs a
    gentle "skipped". This is the honest signal, NOT "did we run interactively":
    an interactive run where the user enters no key / detects no gear configures
    nothing and must read "skipped", never a false "connected" (design spec §2/§11,
    "guided + verify — never 'probably worked'"). Under ``--yes`` every gate skips
    (each prints its own note) and returns False, so the chapter reports "skipped"
    honestly. The per-gate booleans are OR-ed, so a chapter with one configured gate
    and one skipped gate still reads as configured.
    """
    gates = _chapter_active_gates(chapter_title, recipe)
    configured = False
    for gate in gates:
        label = _GATE_LABELS.get(gate, gate)
        console.print(f"\n  [bold]{label}[/]")
        configured = _run_gate(gate, yes=yes) or configured
    return configured


def _run_data_chapter(
    *,
    recipe: str,
    backend: str,
    no_open: bool,
    cfg: config.Config,
    rcp: config.Recipe,
    yes: bool,
    key_copy: list[bool],
) -> CanaryOutcome:
    """The "Your Data" chapter: estimate → cloud setup → key copy → dry-run → backup → canary.

    The cloud setup makes the backup key. Only then does the user get the offer to save a
    copy outside this Mac, and ``key_copy`` gets the answer.

    Returns the restore canary's :class:`CanaryOutcome` so the orchestrator can gate
    the green-check + recap row on the REAL round-trip result (never a blanket
    "verified"). The internal order is invariant (pinned by
    ``test_onboard_data_block_internal_order_is_invariant``): the pre-flight estimate
    precedes the backup runs, which precede the restore canary (the canary
    round-trips exactly what the live backup just wrote). The two interactive
    confirms (``proceed?`` / ``run the real backup now?``) still ``Exit(0)`` on a
    decline — the tool chapters above have already completed, so a user who stops
    here keeps their configured AI/network gear (forgiving, tools-before-data).
    ``--yes`` skips both confirms. Without a cloud account, or without the keys of the store,
    there is no backup, and the other chapters still come.
    """
    # Pre-flight estimate. Its first look into Documents waits for the answer of the user.
    console.print("\n  [bold]Pre-flight estimate[/]")
    console.print("  Does macOS ask if this app may read your files? Click Allow: the backup needs it.")
    backup_cmd.backup_estimate(recipe=recipe, json_output=False)

    if not yes and not Confirm.ask("\nproceed?", default=True):
        console.print("[dim]aborted by user[/]")
        raise typer.Exit(code=0)

    # Cloud setup if needed. A store without its key gets a new one, in the same cloud.
    store = _store(cfg, rcp)
    lost = "" if yes else b2.lost_stores(cfg).get(rcp.target, "")
    backend = cloud_of(lost) or backend
    try:
        if store is None or lost:
            console.print(f"\n  [bold]Cloud setup ({backend})[/]")
            _dispatch_cloud_setup(backend, no_open=no_open)
            key_copy.append(keys_backup.offer_a_copy(yes=yes))
        else:
            console.print(
                f"\n  [bold]Cloud target already configured ({rcp.target})[/] — skipping setup."
            )
            gone = lost_keys(store)
            if gone and not _new_keys(store, gone, no_open=no_open, yes=yes):
                return CanaryOutcome.NO_BACKUP
    except b2.NoAccountYetError:
        console.print("\n  [yellow]No backup yet.[/] The setup goes on without it.")
        return CanaryOutcome.NO_BACKUP
    except b2.OldResticError as exc:
        console.print(f"\n  [yellow]No backup yet.[/] The setup goes on without it: {exc.words}")
        return CanaryOutcome.NO_BACKUP
    except UserError as exc:
        # Backups need `restic`; a fresh Mac often lacks it. Skip the whole chapter
        # gracefully instead of hard-crashing mid-onboard — the beta user reaches the
        # finish line, then adds backups later via `sanctum cloud setup`. (Only the
        # missing-restic case is swallowed; every other setup error still surfaces.)
        if exc.message == "restic not installed":
            console.print(
                "\n  [yellow]restic not installed — skipping the backup chapter.[/]"
                "\n  [dim]Install it later (brew install restic), then run "
                "`sanctum cloud setup` to enable backups.[/]"
            )
            return CanaryOutcome.NO_BACKUP
        raise

    # Dry-run for transparency.
    console.print("\n  [bold]Dry-run (no bytes written)[/]")
    backup_cmd.backup_run(recipe=recipe, script=None, dry_run=True)

    if not yes and not Confirm.ask("\nrun the real backup now?", default=True):
        console.print("[dim]stopped before live run; rerun with --yes when ready[/]")
        raise typer.Exit(code=0)

    # First real backup.
    console.print("\n  [bold]First backup[/]")
    try:
        backup_cmd.backup_run(recipe=recipe, script=None, dry_run=False)
    except backup_cmd.IncompleteBackupError as exc:  # the rest is saved, so the setup goes on
        console.print(f"  {exc.message}. {exc.fix}", style="yellow", markup=False)

    # Restore canary.
    console.print("\n  [bold]Restore canary[/]")
    outcome = _run_canary()
    if outcome is not CanaryOutcome.FAILED:
        _offer_daily_backup(recipe=recipe, yes=yes)
    return outcome


def _store(cfg: config.Config, rcp: config.Recipe) -> config.CloudBackupRepo | None:
    """The place for the backups of this recipe. None before the cloud setup."""
    return getattr(cfg.cli.cloud_backup, rcp.target, None)


def _keys_are_gone(store: config.CloudBackupRepo) -> bool:
    """`sanctum uninstall` takes the keys away and leaves the settings."""
    try:
        restic_env_for_repo(store)
    except KeychainEntryMissingError:
        return True
    except LocalError:  # a locked Keychain, for example: the backup says that itself
        return False
    return False


def lost_keys(store: config.CloudBackupRepo) -> str:
    """What a store in the settings needs again, as after an uninstall. "" when it has its keys.

    "r2" or "b2": the user can make a new key there. "own": the key of the store itself, and
    nobody can make that one again. "other": a store whose keys did not come from this setup.
    """
    if not _keys_are_gone(store):
        return ""
    if not keychain.exists(store.keychain.account, store.keychain.service):
        return "own"
    cloud = cloud_of(store.repo)
    return cloud if cloud in ("r2", "b2") else "other"


def _new_keys(store: config.CloudBackupRepo, gone: str, *, no_open: bool, yes: bool) -> bool:
    """Ask for new keys of a store that is in the settings. True when they are in the Keychain."""
    console.print(
        "\n  Your backup store is in the settings, but its keys are not on this Mac any more."
    )
    if yes:
        return False
    b2.stop_for_the_key_file()
    if gone == "b2":
        b2.renew_key(store.repo, auto_open=not no_open)
    elif gone == "r2":
        r2.renew_token(store.repo, auto_open=not no_open)
    else:
        return False
    console.print("  [green]✓[/] the new keys are in your Keychain")
    return True


def _no_backup_yet(store: config.CloudBackupRepo | None) -> str:
    """What the last screen says when the setup went on without a backup."""
    if not shutil.which("restic"):  # without it, the next run stops at the same place
        return "No backup yet. Run `brew install restic`, then `sanctum onboard` again."
    if old := b2.old_restic():
        return f"No backup yet: {old.words}. Then run `sanctum onboard` again."
    if store is None:
        return "No backup yet. When you want one, run `sanctum onboard` again."
    if what := {"r2": "R2 token", "b2": "B2 key"}.get(lost_keys(store)):
        return (
            f"No backup yet, because the {what} of your backup store is not on this Mac. Run "
            "`sanctum onboard` again: it takes a new one. Or bring the old one back with "
            "`sanctum keys restore FILE`."
        )
    return (
        "No backup yet, because the keys of your backup store are not on this Mac. Bring them "
        "back with `sanctum keys restore FILE`, or run `sanctum onboard` again."
    )


def _offer_daily_backup(*, recipe: str, yes: bool) -> None:
    """One backup gets old. Offer the job that repeats it, while the user is there to allow it."""
    if not haus_cmd.has_daily_upkeep() or backup_schedule.load_schedule() is not None:
        return
    console.print("\n  [bold]Daily backup[/]")
    if not yes and not Confirm.ask(
        f"Back up by itself every day at {backup_schedule.DEFAULT_AT}?", default=True
    ):
        console.print(f"  [dim]later: {backup_schedule.on_command(recipe)}[/]")
        return
    try:
        backup_schedule.switch_on(recipe=recipe)
    except SanctumError as exc:
        console.print(f"  [yellow]{exc.message}[/]")
        if exc.fix:
            console.print(f"  [dim]{exc.fix}[/]")


# ── Surface polish ────────────────────────────────────────────────────
# The onboarding flow is the first time a new operator (or a friend of the
# operator) meets Sanctum. Apple-like principles: the splash celebrates,
# the completion thanks, the prompts are friendly. Functional content is
# unchanged; only the framing has personality.

_SANCTUM_SPLASH = """
   ╭─────────────────────────────────────────╮
   │        S   A   N   C   T   U   M        │
   ╰─────────────────────────────────────────╯
        your haus, your hardware, your AI
"""


def _print_splash() -> None:
    """Print the Sanctum welcome splash. Centered, cyan, terse."""
    splash = Text(_SANCTUM_SPLASH, style="bold cyan")
    console.print(Align.center(splash))
    try:
        who = os.getlogin()
    except OSError:
        who = os.environ.get("USER", "friend")
    console.print(
        Align.center(
            Text.assemble(
                ("Welcome, ", "dim"),
                (who, "bold"),
                (". Let's wake up your Sanctum.", "dim"),
            )
        )
    )
    console.print()


PHOTOS_SCOPE_NOTICE = (
    "[bold]Photos scope notice[/]\n\n"
    "[yellow]Sanctum does NOT back up your Photos library.[/]\n\n"
    "Apple manages it via iCloud Photos, and the bundle structure is "
    "hostile to backup tools. The wizard auto-detected the library and "
    "will skip it.\n\n"
    "What this recipe DOES cover: Documents, Desktop, ssh keys, dotfiles. "
    "Typical size after dedup: ~5 GB, fits R2 free tier (10 GB).\n\n"
    "For Photos: enable iCloud Photos in System Settings."
)


def onboard_command(
    recipe: Annotated[
        str,
        typer.Option(
            "--recipe", "-r", help="Recipe to onboard (family | operator | code | <user>)."
        ),
    ] = "family",
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="Cloud backend if not already configured (r2 | b2 | gdrive).",
        ),
    ] = "r2",
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Don't auto-open browser tabs in cloud setup.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompts.")] = False,
) -> None:
    """One-shot first-run: a narrated arc — Welcome → Your Data → You → Your AI → Your Network."""
    if not yes:
        keychain.must_be_open()  # said now, and not after the user has typed keys and passwords
    # ensure() (not load()) so a brand-new Mac with no ~/.sanctum/instance.yaml
    # gets a minimal one scaffolded here instead of hard-failing on first run.
    cfg = config.ensure()
    rcp = recipes.resolve(recipe, cfg.cli)

    total = len(_ARC_CHAPTERS)
    recap_rows: list[tuple[str, str]] = []

    # ── Chapter 1 — Welcome (splash + recipe panel + Photos notice) ──
    title, why = _ARC_CHAPTERS[0]
    console.print(chapter_banner(1, total, title, why))
    _print_splash()
    console.print(
        Panel.fit(
            f"[bold]Sanctum onboarding — recipe: {recipe}[/]\n\n{rcp.description}",
            border_style="cyan",
        )
    )
    if recipe == "family":
        console.print()
        console.print(Panel.fit(PHOTOS_SCOPE_NOTICE, border_style="yellow"))
    console.print(green_check("Welcome to Sanctum"))

    # ── Chapter 2 — Your Data (cloud setup → backup → canary) ──
    # ORDERING: the existing flow runs the cloud/backup block FIRST, then the recipe
    # gates. The characterized reorder (gates → data) broke 18 existing interactive
    # onboard tests whose stdin sequence assumes the proceed/backup confirms come
    # before the gate prompts — so per the plan we DID NOT force it and KEPT the
    # existing order, framing the Apple arc + recap over it instead. The recap card
    # (rendered at the end) is what ties the journey together regardless of the
    # execution order. The data block's internal estimate → backup → canary order is
    # preserved (pinned by test_onboard_data_block_internal_order_is_invariant).
    title, why = _ARC_CHAPTERS[1]
    console.print(chapter_banner(2, total, title, why))
    key_copy: list[bool] = []
    canary = _run_data_chapter(
        recipe=recipe,
        backend=backend,
        no_open=no_open,
        cfg=cfg,
        rcp=rcp,
        yes=yes,
        key_copy=key_copy,
    )
    # HONEST VERIFY: the green-check + recap row reflect the REAL round-trip outcome —
    # never a blanket "verified". Mirrors how the AI/Network/You gates thread their
    # CONFIGURED bool (design spec §2: "guided + verify, never 'probably worked'").
    if canary is CanaryOutcome.VERIFIED:
        console.print(green_check("Backup verified by restore canary"))
    elif canary is CanaryOutcome.FAILED:
        console.print(
            Text.assemble(
                ("  ✗ ", "bold red"),
                ("Backup canary FAILED — your restore did not round-trip", "red"),
            )
        )
    elif canary is CanaryOutcome.SKIPPED:
        console.print("  [dim]Backup canary skipped — nothing to round-trip[/]")
    recap_rows.append((title, _canary_recap_status(canary)))
    has_backup = canary in (CanaryOutcome.VERIFIED, CanaryOutcome.SKIPPED)
    if has_backup and not haus_cmd.is_operator_haus():
        daily = backup_schedule.load_schedule()
        recap_rows.append(
            (
                "Daily backup",
                f"every day at {daily.at}" if daily else f"off: {backup_schedule.on_command(recipe)}",
            )
        )
    for saved in key_copy:
        recap_rows.append(("Backup key", "copy saved" if saved else "only on this Mac"))

    # ── Chapter 3 — You (operator identity + family setup gates) ──
    title, why = _ARC_CHAPTERS[2]
    console.print(chapter_banner(3, total, title, why))
    you_did = _run_chapter_gates("You", recipe=recipe, yes=yes)
    console.print(green_check("Operator + family set up" if you_did else "You step ready"))
    recap_rows.append((title, "set up" if you_did else "skipped"))

    # ── Chapter 4 — Your AI (ai-providers gate) ──
    title, why = _ARC_CHAPTERS[3]
    console.print(chapter_banner(4, total, title, why))
    ai_did = _run_chapter_gates("Your AI", recipe=recipe, yes=yes)
    console.print(green_check("AI connected" if ai_did else "AI step ready"))
    recap_rows.append((title, "connected" if ai_did else "skipped"))

    # ── Chapter 5 — Your Network (firewalla + network-gear gates) ──
    title, why = _ARC_CHAPTERS[4]
    console.print(chapter_banner(5, total, title, why))
    net_did = _run_chapter_gates("Your Network", recipe=recipe, yes=yes)
    console.print(green_check("Network paired" if net_did else "Network step ready"))
    recap_rows.append((title, "paired" if net_did else "skipped"))

    # ── You're Alive — recap card + the celebratory ending ──
    recap_rows.insert(0, ("Welcome", "ready"))
    console.print(recap_card(recap_rows))
    if canary is CanaryOutcome.FAILED:
        # Honest finish: never claim "verified" over a recap that shows a failed
        # backup canary. The Sanctum is alive, but say what's true.
        console.print(
            "[yellow]Your Sanctum is alive — your backup canary needs attention (see above).[/]"
        )
    elif canary is CanaryOutcome.VERIFIED:
        console.print(green_check("Setup verified — your Sanctum is alive"))
    else:
        console.print(green_check("Your Sanctum is alive"))

    console.print()
    try:
        who = os.getlogin()
    except OSError:
        who = os.environ.get("USER", "friend")

    # The "verified the restore" boast is true ONLY on a clean round-trip — never
    # claim it over a failed/skipped canary (the panel must agree with the recap).
    daily = backup_schedule.load_schedule()
    _tail = (
        f"The next backups run by themselves, every day at {daily.at}.\n"
        if daily
        else "Backups do not run by themselves yet. Make the next one with "
        f"[cyan]sanctum backup run --recipe {escape(recipe)}[/], or let your Mac make one every "
        f"day with [cyan]{escape(backup_schedule.on_command(recipe))}[/].\n"
    )
    if canary is CanaryOutcome.VERIFIED:
        _intro = (
            "It just ran its first backup and verified the restore by round-"
            "tripping a known file through your cloud bucket. " + _tail
        )
    elif canary is CanaryOutcome.NO_BACKUP:
        _intro = _no_backup_yet(_store(cfg, rcp)) + "\n"
    else:
        _intro = _tail
    _try = (
        "  [cyan]sanctum status[/]            the whole haus at a glance\n"
        "  [cyan]sanctum doctor[/]            deep health check\n"
    )
    if canary is not CanaryOutcome.NO_BACKUP:
        _try += "  [cyan]sanctum backup snapshots[/]  list your backup history\n"
    no_brain = no_local_brain()
    if no_brain:
        _intro += f"\n{no_brain}\n"
    if not no_brain or config.instance_value("cli.default_provider"):  # somebody answers
        _try += "  [cyan]sanctum chat[/]              ask a question\n"
    body = Group(
        Text.from_markup(f"[bold green]Your Sanctum is alive, {who}.[/]\n"),
        Text.from_markup(_intro),
        Text.from_markup("[dim]A few things to try when you're curious:[/]"),
        Text.from_markup(_try),
        Text.from_markup("[dim italic]Welcome to your haus.[/]"),
    )

    console.print(
        Panel(
            body,
            title="[bold green]onboarding complete[/]",
            border_style="green",
            padding=(1, 2),
        )
    )

    # The First Hello — the closing beat. After "Your Sanctum is alive", the haus
    # speaks for the first time. Interactive runs only (scripted --yes stays silent).
    if not yes:
        _run_first_hello(_preferred_name(who))

    # Opt-in Sovereign Hive Pulse — strictly interactive TTY only (or silent refresh
    # if already opted in); never blocks onboarding or consumes non-TTY test stdin.
    _prompt_hive_pulse(yes=yes)


def _prompt_hive_pulse(*, yes: bool) -> bool:
    """Explicit opt-in prompt for the zero-PII Sanctum Hive counter."""
    import sys

    from sanctum_cli import hive_pulse

    state = hive_pulse.load_state()
    if state.get("enabled"):
        res = hive_pulse.join_hive(event="onboard", onboard_completed=True)
        return bool(res.get("ok"))

    if yes or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False

    console.print()
    if not typer.confirm(
        "Count your Mac in the anonymous Sanctum Hive? "
        "(sends chip, RAM, country & CLI version to hive.sanctum.run — "
        "zero IP, zero hostname; leave anytime with `sanctum hive leave`)",
        default=False,
    ):
        console.print("  [dim]skipped — join anytime with `sanctum hive join`[/]")
        return False

    res = hive_pulse.join_hive(event="onboard", onboard_completed=True)
    if res.get("ok"):
        console.print(
            f"  [green]✓[/] Joined the Sanctum Hive "
            f"({res.get('hive_nodes', 1)} Macs · {res.get('active_7d', 1)} active this week)"
        )
        return True
    console.print(
        f"  [yellow]![/] Opt-in saved locally (offline: {res.get('error', 'unreachable')})"
    )
    return False


def _preferred_name(fallback: str) -> str:
    """The name the user asked to be called by, for SANCTUM_USER_NAME.

    The identity gate writes it to ``notifications.owner_name`` in instance.yaml
    ("Alex", not "Alexander"); prefer that over the macOS login name. Falls back to
    the supplied login name when the gate was skipped (``--yes``, a non-family
    recipe, or already-configured).
    """
    try:
        data = config.load_raw()
    except ConfigError:  # missing or unreadable: the login name will do
        return fallback
    notif = data.get("notifications")
    owner = notif.get("owner_name") if isinstance(notif, dict) else None
    if isinstance(owner, str) and owner.strip():
        return owner.strip()
    return fallback


def _run_first_hello(name: str) -> None:
    """The First Hello — the haus's first words, the closing beat of onboarding.

    Delegates to ~/.sanctum/bin/sanctum-first-hello.py so the Signal/voice logic
    lives in one place. Yoda greets the new operator on Signal (guaranteed) and
    out loud (best-effort), proving he already noticed their network.

    FAIL-SOFT by contract: a missing script, an unreachable Force Flow, or a
    finicky TTS must NEVER turn a completed onboarding into a failure.
    """
    import contextlib
    import subprocess

    script = Path.home() / ".sanctum" / "bin" / "sanctum-first-hello.py"
    if not script.is_file():
        return  # not installed on this haus — silently skip
    console.print("\n[dim]One moment -- the haus wants to say hello...[/]")
    env = dict(os.environ)
    if name:
        env["SANCTUM_USER_NAME"] = name  # Yoda greets THIS name
    # The haus's first words must never break its first run.
    with contextlib.suppress(Exception):
        subprocess.run([str(script), "--voice"], env=env, timeout=180, check=False)


def _dispatch_cloud_setup(backend: str, *, no_open: bool) -> None:
    if backend == "r2":
        r2.run_wizard(auto_open=not no_open, persist=True)
    elif backend == "b2":
        b2.run_wizard(auto_open=not no_open, persist=True)
    elif backend == "gdrive":
        gdrive.run_wizard(auto_open=not no_open, persist=True)
    else:
        msg = f"unknown backend for onboarding: {backend!r}"
        raise UserError(msg)


# ── Family setup (interview) ──────────────────────────────────────────
# "Ask family members and smartphone numbers" — the interview seeds the
# screen-time registry (devices.yaml) so the module has people to protect
# the day it's paired. Pure logic (slug/phone/merge) is module-level so
# tests can hit it without a TTY.

_PHONE_FORMATTING_RE = re.compile(r"[\s\-().]")


def slugify_member(name: str) -> str:
    """Family-map key for a member: lowercased, non-alphanumerics stripped."""
    return "".join(ch for ch in name.lower() if ch.isalnum())


def normalize_phone(raw: str) -> tuple[str, bool] | None:
    """Loosely formatted phone input → E.164-ish ``+<digits>``.

    Spaces/dashes/parens/dots are formatting, never stored. A leading ``+``
    is trusted as-is (8 to 15 digits, per E.164's ceiling); a bare 10-digit
    number is assumed North American (``+1``) and flagged for operator
    confirmation — the second tuple element is True. Anything else returns
    None and the caller re-prompts.
    """
    cleaned = _PHONE_FORMATTING_RE.sub("", raw.strip())
    if cleaned.startswith("+"):
        digits = cleaned[1:]
        if digits.isdigit() and 8 <= len(digits) <= 15:
            return f"+{digits}", False
        return None
    if cleaned.isdigit() and len(cleaned) == 10:
        return f"+1{cleaned}", True
    return None


def merge_family_members(
    devices_config: dict[str, Any], members: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Merge interviewed members into a devices config — never clobbering.

    Returns ``(new_config, added, skipped)``. An existing member with the
    same slug is left exactly as found (skipped); only genuinely new slugs
    are added. The input config is not mutated.
    """
    import copy

    new = copy.deepcopy(devices_config)
    family = new.get("family")
    if not isinstance(family, dict):  # absent or a degenerate scalar `family:`
        family = {}
        new["family"] = family
    added: list[str] = []
    skipped: list[str] = []
    for slug, member in members.items():
        if slug in family:
            skipped.append(slug)
        else:
            family[slug] = member
            added.append(slug)
    return new, added, skipped


# ── Per-setup identity (beta portability) ─────────────────────────────
# Curfews key entirely on a child's device MACs (`c_<mac>_set`), and every
# alert/briefing needs an operator name + a number to reach. None of that is
# derivable — onboarding must collect it, or a beta haus finishes setup with
# nothing to enforce and no one to notify. These helpers are pure (no TTY) so
# the parsing/merge logic is unit-tested without a terminal.

_MAC_SEP_RE = re.compile(r"[\s:.\-]")


def normalize_mac(raw: str) -> str | None:
    """Any common MAC spelling → canonical ``AA:BB:CC:DD:EE:FF``; junk → None.

    Accepts colon/dash/dot/cisco/bare forms, strips whitespace, uppercases.
    Returns None for anything that isn't exactly 12 hex digits.
    """
    hexs = _MAC_SEP_RE.sub("", raw.strip()).upper()
    if len(hexs) != 12 or any(c not in "0123456789ABCDEF" for c in hexs):
        return None
    return ":".join(hexs[i : i + 2] for i in range(0, 12, 2))


def parse_device_selection(raw: str, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve a picker selection ('1,3' / '2 1' / 'all' / '') to chosen devices.

    1-indexed, order-preserving, deduped. Out-of-range and non-numeric tokens
    are ignored. Empty input → no selection (caller falls back to manual entry).
    """
    raw = raw.strip().lower()
    if not raw:
        return []
    if raw in ("all", "*"):
        return list(devices)
    picks: list[dict[str, Any]] = []
    for tok in re.split(r"[,\s]+", raw):
        if tok.isdigit():
            i = int(tok) - 1
            if 0 <= i < len(devices) and devices[i] not in picks:
                picks.append(devices[i])
    return picks


def set_instance_identity(
    owner_name: str | None, signal_target: str | None, path: Path | None = None
) -> None:
    """Write owner name + Signal alert number into ``notifications`` in instance.yaml.

    Raw read-modify-write (matching ``r2._persist``): every other block is
    preserved. Backs up to ``<file>.bak`` first. Empty args are no-ops, so a
    user who skips one field doesn't clobber an existing value.
    """
    target = Path(path) if path else config.instance_path()
    data = config.load_raw_if_present(target)
    notif = data.get("notifications")
    if not isinstance(notif, dict):
        notif = data["notifications"] = {}
    if owner_name:
        notif["owner_name"] = owner_name
    if signal_target:
        sig = notif.get("signal")
        if not isinstance(sig, dict):
            sig = notif["signal"] = {}
        sig.setdefault("enabled", True)
        sig["target"] = signal_target
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _prompt_phone(name: str) -> str | None:
    """Optional smartphone number for a child — loops until valid or skipped."""
    while True:
        raw = Prompt.ask(
            f"  {name}'s smartphone number — for bedtime courtesy notices via "
            "iMessage (enter to skip)",
            default="",
            show_default=False,
        ).strip()
        if not raw:
            return None
        normalized = normalize_phone(raw)
        if normalized is None:
            console.print(
                "  [red]couldn't parse that[/] — try +<country><number> or a "
                "10-digit North American number"
            )
            continue
        phone, assumed_na = normalized
        if assumed_na and not Confirm.ask(
            f"  assuming North America → {phone} — correct?", default=True
        ):
            continue
        return phone


def _fetch_firewalla_devices() -> list[dict[str, Any]] | None:
    """Live device inventory from the paired Firewalla, normalized to ``{name, mac}``.

    None when the bridge isn't reachable/paired — onboarding then falls back to
    manual MAC entry. Best-effort: any shape surprise yields None, never raises.
    """
    from sanctum_cli.commands import screen_time

    hosts = screen_time._fetch_bridge_json("/hosts")
    if not isinstance(hosts, list):
        return None
    out: list[dict[str, Any]] = []
    for h in hosts:
        if not isinstance(h, dict):
            continue
        mac = normalize_mac(str(h.get("mac") or h.get("macAddress") or ""))
        if not mac:
            continue
        label = str(h.get("name") or h.get("hostname") or h.get("localDomain") or mac)
        out.append({"name": label, "mac": mac})
    return out or None


def _collect_child_devices(name: str) -> list[dict[str, Any]]:
    """Collect a child's device MACs for curfew enforcement → ``[{name, mac}]``.

    Prefers a live picker against the paired Firewalla (re-runs on a configured
    haus); falls back to manual MAC entry when the bridge isn't reachable (the
    common first-run case).
    """
    fleet = _fetch_firewalla_devices()
    if fleet:
        console.print(
            f"  [dim]Devices on your network — pick {name}'s (e.g. 1,3 or 'all', enter to skip):[/]"
        )
        for i, dev in enumerate(fleet, 1):
            console.print(f"    {i}. {dev['name']}  [dim]{dev['mac']}[/]")
        picked = parse_device_selection(
            Prompt.ask(f"  which are {name}'s?", default="", show_default=False), fleet
        )
        if picked:
            return [{"name": d["name"], "mac": d["mac"]} for d in picked]
        # nothing picked → fall through to manual entry

    devices: list[dict[str, Any]] = []
    console.print(
        f"  Add {name}'s device MAC addresses so curfews can enforce on them "
        "(enter an empty MAC when done)."
    )
    while True:
        raw_mac = Prompt.ask(
            f"  {name}'s device MAC (enter when done)", default="", show_default=False
        ).strip()
        if not raw_mac:
            return devices
        mac = normalize_mac(raw_mac)
        if not mac:
            console.print("  [red]not a MAC[/] — use AA:BB:CC:DD:EE:FF")
            continue
        label = Prompt.ask("  device label", default=f"{name}'s device").strip()
        devices.append({"name": label or f"{name}'s device", "mac": mac})


def _interview_family() -> dict[str, dict[str, Any]]:
    """Ask for family members + smartphone numbers until the operator is done."""
    console.print(
        "  Who lives in the haus? Names and roles seed the screen-time "
        "registry; a child's smartphone number lets Sanctum send bedtime "
        "courtesy notices via iMessage. Press enter on an empty name when "
        "you're done."
    )
    members: dict[str, dict[str, Any]] = {}
    while True:
        name = Prompt.ask(
            "\n  family member name (enter when done)", default="", show_default=False
        ).strip()
        if not name:
            return members
        slug = slugify_member(name)
        if not slug:
            console.print("  [red]a name needs at least one letter or digit[/]")
            continue
        if slug in members:
            console.print(f"  [yellow]already added[/] {slug} this session — skipping")
            continue
        role = Prompt.ask("  role", choices=["child", "parent"], default="child")
        member: dict[str, Any] = {"role": role, "personal_devices": []}
        if role == "child":
            phone = _prompt_phone(name)
            if phone:
                member["notify_imessage"] = phone
            # The curfew engine enforces on these MACs — without them the whole
            # screen-time feature is inert. Collect them at interview time.
            member["personal_devices"] = _collect_child_devices(name)
        members[slug] = member


def _devices_write_path() -> Path:
    """Where the family registry lives — env override, else existing file, else default.

    Mirrors ``screen_time._resolve_devices_path`` but returns the canonical
    default instead of raising when nothing exists yet: onboarding is
    exactly the moment the file gets created.
    """
    from sanctum_cli.commands import screen_time

    override = os.environ.get(screen_time.ENV_DEVICES_FILE)
    if override:
        return Path(override).expanduser()
    candidates = screen_time.devices_candidates()
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _run_family_setup(*, yes: bool) -> bool:
    """Family interview gate — names, roles, smartphone numbers → devices.yaml.

    Returns True iff at least one NEW member was actually written to the registry;
    returns False when ``--yes`` skips, no member was entered, nothing new was
    added, or the file could not be loaded — so the recap reads "skipped" rather
    than a false "set up" (design spec §2/§11). Interactive by design, so ``--yes``
    SKIPS it (prompting a scripted run against a closed stdin would hang). Merge
    never clobbers: re-running onboarding on a configured haus only adds new people;
    an existing slug is skipped with a note. A fresh file gets the full
    engine-loadable skeleton (family + empty shared_devices/screens maps).
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` "
            "without --yes to set up the family"
        )
        return False

    members = _interview_family()
    if not members:
        console.print("  [dim]no family members added — registry untouched[/]")
        return False

    from sanctum_cli.commands import screen_time

    path = _devices_write_path()
    if path.is_file():
        try:
            devices_config = screen_time._load_devices(path)
        except LocalError as exc:
            console.print(f"  [red]✗[/] {exc.message}")
            if exc.fix:
                console.print(f"  [dim]fix: {exc.fix}[/]")
            console.print("  [dim]registry not written — fix the file and re-run[/]")
            return False
        merged, added, skipped = merge_family_members(devices_config, members)
        for slug in skipped:
            console.print(f"  [yellow]skipped[/] {slug} — already in {path.name}; not clobbering")
        if not added:
            console.print("  [dim]nothing new to write[/]")
            return False
        backup = path.parent / (path.name + ".bak")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.write_text(
            yaml.safe_dump(merged, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
        console.print(
            f"  [green]✓[/] added {len(added)} member(s) to {path} (backup: {backup.name})"
        )
        return True
    skeleton: dict[str, Any] = {"family": members, "shared_devices": {}, "screens": {}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(skeleton, sort_keys=False, allow_unicode=True), encoding="utf-8")
    console.print(f"  [green]✓[/] wrote {len(members)} member(s) to new {path}")
    return True


# ── AI-provider chapter ("Your AI") ──────────────────────────────────
# The first chapter that connects the user's models. It reuses the cred-capture
# pattern (masked prompt → health-probe → Keychain → best-effort trifecta mirror),
# generalized from device admin secrets to AI-provider API keys. Claude takes an Anthropic
# API key. The setup offers no Claude proxy: Anthropic does not let a product for other people
# offer a claude.ai login (https://code.claude.com/docs/en/legal-and-compliance). A proxy that
# the user has in the settings (``via=proxy``) stays theirs. A key is tried BEFORE it goes into
# the Keychain, so a wrong one never replaces a good one, and only a key that works gets its
# settings. Interactive by design, so ``--yes``
# SKIPS the whole chapter (a scripted run against a closed stdin would hang). Every
# external call goes through ``_provider_health``, a module-level seam the tests monkeypatch,
# so no live API call and no live network occurs in the suite.

#: What Google says about a key without billing: https://aistudio.google.com/docs/terms
GEMINI_FREE_KEY = (
    "With a free key, Google can use your words to improve its products, and people can read "
    "them. With a key that has billing, it does not."
)


@dataclass(frozen=True)
class Cloud:
    """A company whose model answers with the user's own API key."""

    name: str
    company: str
    about: str
    #: Service and account in the Keychain: the pair that ``cli.providers`` has as its default.
    keychain: tuple[str, str]
    #: What ``cli.providers`` gets. It names no model, so an update can bring a new one.
    settings: dict[str, Any]
    #: What settings without ``via`` mean.
    default_via: str
    #: Where the company listens.
    address: str


CLOUDS = {
    "claude": Cloud(
        "Claude",
        "Anthropic",
        "Claude takes your own Anthropic API key. Anthropic bills what you use.\n"
        "  [dim]Make one at https://platform.claude.com/settings/keys[/]",
        ("anthropic-api-key", "sanctum"),
        {"via": "direct", "endpoint": "https://api.anthropic.com"},
        config.ClaudeProvider.model_fields["via"].default,
        "https://api.anthropic.com",
    ),
    "gemini": Cloud(
        "Gemini",
        "Google",
        "Gemini takes your own Google AI key.\n"
        f"  [dim]Make one at https://aistudio.google.com/apikey[/]\n  {GEMINI_FREE_KEY}",
        ("google-ai-api-key", "sanctum"),
        {"via": "direct"},
        config.GeminiProvider.model_fields["via"].default,
        config.GeminiProvider.model_fields["endpoint"].default,
    ),
}

#: The setup wrote this name into the settings until 1.0.22. It was never a choice of the user.
_OUR_OLD_MODEL = "gemini-2.5-pro"


@dataclass(frozen=True)
class Connection:
    """How the try with 1 company went."""

    problem: str = ""
    #: What to write into the settings. ``None``: they are right as they are.
    settings: dict[str, Any] | None = None
    #: The user gave this key just now.
    is_new: bool = False


def _listens(url: str) -> bool:
    """Read-only: does a program accept a connection at this address? A module-level seam."""
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        socket.create_connection((parts.hostname or "127.0.0.1", port), timeout=1.0).close()
    except (OSError, ValueError):
        return False
    return True


def _provider_health(kind: str, cfg: config.Config, key: str | None = None) -> HealthSnapshot:
    """Build provider ``kind`` from ``cfg`` and return its ``health()`` — a seam.

    Mirrors ``doctor._provider``: a provider that cannot even be constructed (a
    Keychain miss surfaces as ``LocalError`` at build time) OR whose ``health()``
    raises is reported as a non-ok snapshot rather than crashing onboarding. The
    tests monkeypatch THIS function so no provider is built and no live API/network
    call fires. With ``key`` the provider takes that one, which is not in the Keychain yet.
    """
    from sanctum_cli.providers import make_provider

    try:
        provider = make_provider(kind, cfg.cli.providers, key)
        return provider.health()
    except Exception as exc:  # build or health failure → fail-closed snapshot
        return HealthSnapshot(
            ok=False, latency_ms=None, quota_remaining=None, detail=str(exc)[:160]
        )


def set_provider_config(
    *,
    claude: dict[str, Any] | None = None,
    gemini: dict[str, Any] | None = None,
    default_provider: str | None = None,
    path: Path | None = None,
) -> None:
    """Persist VERIFIED provider config to ``cli.providers.*`` in instance.yaml.

    Mirrors :func:`set_device_reference`'s atomic read-modify-write: every sibling
    block (top-level AND inside ``cli:``) is preserved, a ``<file>.bak`` is written
    first, and the parent dir is created for a fresh file. Only the arguments that
    are given are written — a ``None`` ``claude``/``gemini``/``default_provider``
    leaves any existing value untouched (so persisting only the provider that
    passed its health-probe never clobbers the other). The captured SECRET never
    lands here — it is in the Keychain (via :func:`store_device_secret`); only the
    routing config (``via``/``endpoint``/``model``) and the default selection are
    written. Callers must only invoke this AFTER a green health-probe.
    """
    target = Path(path) if path else config.instance_path()
    data = config.load_raw_if_present(target)
    cli = data.get("cli")
    if not isinstance(cli, dict):
        cli = data["cli"] = {}
    if claude is not None or gemini is not None:
        providers = cli.get("providers")
        if not isinstance(providers, dict):
            providers = cli["providers"] = {}
        if claude is not None:
            providers["claude"] = claude
        if gemini is not None:
            providers["gemini"] = gemini
    if default_provider is not None:
        cli["default_provider"] = default_provider
        routing = cli.get("routing")
        if isinstance(routing, dict) and "fallback" in routing:  # it wins over default_provider
            routing["fallback"] = default_provider
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _own_proxy(kind: str, cfg: config.Config) -> str:
    """The address of the proxy that the settings name for ``kind``, or "" when they name none."""
    providers = cfg.cli.providers
    if kind not in providers.model_fields_set:
        return ""
    if kind == "claude":
        return providers.claude.endpoint if providers.claude.via == "proxy" else ""
    return providers.gemini.proxy_url if providers.gemini.via == "proxy" else ""


def _run_own_proxy(kind: str, cfg: config.Config) -> Connection | None:
    """Ask the proxy that the settings name for ``kind``. ``None`` when it does not answer.

    It stays in the settings then too: the user chose it.
    """
    name, health = CLOUDS[kind].name, _provider_health(kind, cfg)
    if health.ok:
        console.print(f"  [green]✓[/] {name} connected (as before)")
        return Connection()
    why = f"{_own_proxy(kind, cfg)}: {health.detail or 'no response'}"
    console.print(
        f"  [yellow]Your proxy does not answer for {name}[/]: {escape(why)}. It stays in your "
        "settings. A key that you give now takes its place."
    )
    return None


def _run_company(kind: str, cfg: config.Config) -> Connection | None:
    """Connect ``kind`` with a key. A proxy of the user goes first, when the settings name one."""
    proxy, cloud = _own_proxy(kind, cfg), CLOUDS[kind]
    if not proxy:
        return _run_api_key(kind)
    console.print(
        f"\n  How do you want to connect {cloud.name}?\n"
        f"    [bold]1[/] your own proxy at {escape(proxy)}, as before\n"
        f"    [bold]2[/] {cloud.company} API key"
    )
    if Prompt.ask("  choose", choices=["1", "2"], default="1") == "2":
        return _run_api_key(kind, only_the_key=True)
    return _run_own_proxy(kind, cfg) or _run_api_key(kind, only_a_new_key=True)


def key_on_this_mac(kind: str) -> str:
    """The API key that the Keychain has already, or ""."""
    service, account = CLOUDS[kind].keychain
    try:
        return keychain.read(account=account, service=service)
    except LocalError:
        return ""


def what_empty_means(kind: str) -> str:
    """What `sanctum setup` does with an empty field for the key. "" when it needs a key."""
    with contextlib.suppress(ConfigError):  # no settings yet, or none that load
        if proxy := _own_proxy(kind, config.load()):
            return f"Empty keeps your own proxy at {proxy}."
    return "A key is on this Mac. Empty means that one." if key_on_this_mac(kind) else ""


def _settings_for_a_key(kind: str) -> dict[str, Any]:
    """The settings for a key: ours, and what the user chose, such as another model."""
    chosen = config.instance_value(f"cli.providers.{kind}")
    if not isinstance(chosen, dict) or chosen.get("via", CLOUDS[kind].default_via) != "direct":
        return dict(CLOUDS[kind].settings)
    not_ours = {name: value for name, value in chosen.items() if name != "keychain"}
    if not_ours.get("model") == _OUR_OLD_MODEL:
        del not_ours["model"]
    if "via" not in chosen:  # their address did nothing until now: it must not get a new key
        not_ours.pop("endpoint", None)
    return CLOUDS[kind].settings | not_ours


#: What a company says about a model that it does not have.
_NO_SUCH_MODEL = ("has no model", "retired the model", "NOT_FOUND", "NotFoundError")


def _why_not(kind: str, problem: str, settings: dict[str, Any], key: str) -> str:
    """Why the try failed. It names a model or an address of the user when that can be the reason.

    A company, or a gateway of the user, can quote the ``key`` in its answer. Nobody sees that part.
    """
    company, address = CLOUDS[kind].company, str(settings.get("endpoint") or "").rstrip("/")
    theirs = "" if address in ("", CLOUDS[kind].address) else address
    who = theirs or company
    if is_key_problem(problem):
        wait = " (a new one can need 1 minute)" if who == "Google" else ""
        why = f"{who} does not accept this key{wait}"
    else:
        shown = redact_keys(problem.replace(key, "<your key>") if key else problem)
        why = f"no good answer from {who} ({shown or 'nothing came back'})"
    there = f"that stands under `cli.providers.{kind}` in ~/.sanctum/instance.yaml"
    if theirs:
        return f"{why}. That address comes from your settings. To ask {company}, remove the `endpoint` {there}"
    if "model" in settings and any(sign in problem for sign in _NO_SUCH_MODEL):
        named = f"Your settings name the model {settings['model']}"
        return f"{why}. {named}. To use the normal one, remove the `model` {there}"
    return why


def connect(kind: str, key: str, *, only_the_key: bool = False) -> Connection:
    """Try ``key``, and store it when it works. "" means what is on this Mac already.

    The try comes first. A key with a typo, or a Mac without a network, must not cost the user the
    key that works: Anthropic shows a key only once.

    Without a new key, settings that work stay as they are, and so does a proxy of the user, also
    when it is silent now: with a key in its place, the company bills each question. Only
    ``only_the_key`` changes that. Other settings that do not work, or that are not there after
    `sanctum keys restore`, come back for the key that is on this Mac.
    """
    cloud, cfg = CLOUDS[kind], config.ensure()
    if not key and not only_the_key and kind in cfg.cli.providers.model_fields_set:
        now = _provider_health(kind, cfg)
        if now.ok:
            return Connection()
        if proxy := _own_proxy(kind, cfg):
            silent = f"your own proxy at {proxy} does not answer ({now.detail or 'no response'})"
            how = "A key that you give takes its place"
            if key_on_this_mac(kind):
                how += ". For the key that is on this Mac, run `sanctum onboard` and choose 2"
            return Connection(problem=f"{silent}. {how}")
    settings = _settings_for_a_key(kind)
    cfg = _config_with_provider_overrides(**{kind: settings})
    tried = key or key_on_this_mac(kind)
    health = _provider_health(kind, cfg, tried)
    if not health.ok:
        return Connection(problem=_why_not(kind, health.detail or "", settings, tried))
    if key:
        service, account = cloud.keychain
        store_device_secret(service=service, account=account, secret=key)
    return Connection(settings=settings, is_new=bool(key))


def _keeps_the_questions(
    kind: chat.ProviderName, found: dict[str, Connection], cfg: config.Config
) -> bool:
    """The one who gets the questions today keeps them, as long as it works.

    The words may be private, and nobody asked for another company. Only a new key takes them from
    the brain on this Mac. Without a new key, an outage of a company moves nothing: it is over
    tomorrow. A key that the company refuses does.
    """
    new = any(connection.is_new for connection in found.values())
    if kind == "mlx_local":
        return not new and chat.is_ready(kind, cfg.cli)
    if kind in found:
        return True
    set_up = kind in cfg.cli.providers.model_fields_set
    named = cfg.cli.model_fields_set | cfg.cli.routing.model_fields_set
    chosen = set_up or not named.isdisjoint({"default_provider", "fallback"})
    if not chosen or not chat.is_ready(kind, cfg.cli):
        return False  # the built-in default, or a name in the settings and nothing behind it
    health = _provider_health(kind, cfg)
    why = health.detail or ""
    refused = is_key_problem(why) or "Keychain entry missing" in why
    return health.ok or (set_up and not refused and not new)


def save_connections(found: dict[str, Connection]) -> str:
    """Write what changed. Returns who gets the questions of ``sanctum chat`` now, in words.

    The settings get another ``default_provider`` only when the one that they have loses the
    questions. A choice for 1 shell, or a routing rule, is no choice for the settings. An old
    ``routing.fallback`` that names somebody else would win over the choice, so it changes too.
    """
    cfg = config.ensure()
    before, usual = chat.who_answers(cfg.cli), chat.usual_provider(cfg.cli)
    new = [kind for kind, connection in found.items() if connection.is_new]
    keeps = _keeps_the_questions(usual, found, cfg)
    choice = usual if keeps else (new or list(found))[0]
    default = choice if new or not keeps or not chat.is_ready(usual, cfg.cli) else None
    named = "default_provider" in cfg.cli.model_fields_set
    if named and default == cfg.cli.default_provider == usual:
        default = None
    settings = {kind: connection.settings for kind, connection in found.items()}
    if default or any(settings.values()):
        set_provider_config(
            claude=settings.get("claude"), gemini=settings.get("gemini"), default_provider=default
        )
    answers = chat.who_answers(config.ensure().cli) or choice
    where = where_chat_goes(answers, found, moved=answers != before or answers in new)
    if default and default != usual and "fallback" in cfg.cli.routing.model_fields_set:
        where += (
            f"\nThe setup also changed `cli.routing.fallback` from {usual} to {default}, "
            "because it wins over `cli.default_provider`."
        )
    return where


def _run_api_key(
    kind: str, *, only_the_key: bool = False, only_a_new_key: bool = False
) -> Connection | None:
    """Ask for the API key. ``None`` when there is none, or when it does not work.

    Enter keeps what is on this Mac. With ``only_a_new_key`` it changes nothing.
    """
    cloud = CLOUDS[kind]
    kept = "" if only_a_new_key else key_on_this_mac(kind)
    console.print(f"\n  {cloud.about}")
    enter = "enter keeps the one on this Mac" if kept else "enter to skip"
    key = Prompt.ask(
        f"  {cloud.name} API key ({enter})", password=True, default="", show_default=False
    ).strip()
    if not key and not kept:
        console.print(f"  [dim]no key, so {cloud.name} is skipped[/]")
        return None
    found = connect(kind, key, only_the_key=only_the_key)
    if found.problem:
        stays = "The key on this Mac stays as it is" if kept else "Nothing was stored"
        console.print(
            f"  [red]✗[/] {cloud.name} is not connected: {escape(found.problem)}. {stays}. "
            "`sanctum onboard` asks again."
        )
        return None
    how = "API key" if found.settings else "as before"
    console.print(f"  [green]✓[/] {cloud.name} connected ({how})")
    return found


def _config_with_provider_overrides(
    *, claude: dict[str, Any] | None = None, gemini: dict[str, Any] | None = None
) -> config.Config:
    """Build an in-memory Config whose claude/gemini sub-config reflects the choice.

    The health-probe builds the provider from a Config; before persisting we don't
    yet have the new ``via``/``model`` on disk, so ``make_provider`` gets a config with
    exactly the block that :func:`set_provider_config` will write: the probe then asks
    for the model that ``sanctum chat`` will use.
    Never written — purely the probe's input.
    """
    cfg = config.ensure()
    providers = cfg.cli.providers
    new_claude = (
        config.ClaudeProvider.model_validate(claude) if claude is not None else providers.claude
    )
    new_gemini = (
        config.GeminiProvider.model_validate(gemini) if gemini is not None else providers.gemini
    )
    new_providers = providers.model_copy(update={"claude": new_claude, "gemini": new_gemini})
    new_cli = cfg.cli.model_copy(update={"providers": new_providers})
    return cfg.model_copy(update={"cli": new_cli})


def _brain_needs() -> str:
    """Why this Mac cannot run the local brain, or "". `sanctum haus install` asks the same."""
    ram_gb, macos = detect_ram_gb(), preflight.macos_version()
    if platform.machine() != "arm64":
        return "It needs a Mac with Apple Silicon (M1 or newer)."
    if 0 < ram_gb < preflight.MIN_RAM_GB:
        return f"It needs {preflight.MIN_RAM_GB} GB of memory, and this Mac has {ram_gb} GB."
    if macos and release_feed.is_newer(haus_cmd.DEFAULT_RUST_MIN_MACOS, macos):
        return (
            f"It needs macOS {haus_cmd.DEFAULT_RUST_MIN_MACOS} or newer, "
            f"and this Mac has macOS {macos}."
        )
    return ""


def no_local_brain() -> str:
    """What to say when there is no local brain on this Mac, else ""."""
    if not haus_cmd.has_daily_upkeep():  # an operator hub or a satellite: it came another way
        return ""
    if haus_cmd.is_rust_suite_installed() and haus_cmd.has_local_model(haus_cmd.load_rust_state()):
        return ""
    if needs := _brain_needs():
        return f"Local brain: not on this Mac. {needs}"
    return "Local brain: not on this Mac yet. Run `sanctum haus install`."


def where_chat_goes(answers: str, connected: Iterable[str], *, moved: bool) -> str:
    """With a key, the questions leave this Mac. Say who gets them, and how to ask the others."""
    how, here = "now" if moved else "still", answers == "mlx_local"
    does = "asks your local model" if here else f"sends your questions to {answers.title()}"
    lines = [f"`sanctum chat` {how} {does}."]
    lines += [
        f"`sanctum chat --provider {name}` asks {name.title()}."
        for name in connected
        if name != answers
    ]
    if not here and not _brain_needs():
        first = "After `sanctum haus install`, " if no_local_brain() else ""
        lines.append(f"{first}`sanctum chat --provider mlx_local` asks this Mac.")
    return "\n".join(lines)


def _run_ai_providers(*, yes: bool) -> bool:
    """AI-provider chapter — connect Claude + Gemini, fail-closed.

    Returns True iff a provider was actually VERIFIED and persisted (so the chapter
    honestly reports "connected" vs "skipped"); an interactive run where the user
    enters no key / a rejected key configures nothing and returns False — never a
    false "connected" (design spec §2/§11). Interactive by design, so ``--yes``
    SKIPS (a scripted run against a closed stdin would hang) and returns False.
    Both take an API key; a proxy comes up only when the settings name one. A key
    is tried first, and goes into the Keychain and the settings only when it works. Each
    provider is independent: a
    failed/declined one never blocks the other. On success the verified
    ``cli.providers.{claude,gemini}`` blocks + ``cli.default_provider`` are written
    atomically (siblings preserved). The chapter is fully skippable. Non-blocking: the
    backup already succeeded, so a provider miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` "
            "without --yes to connect your AI providers"
        )
        return False

    cfg = config.ensure()
    claude, gemini = _run_company("claude", cfg), _run_company("gemini", cfg)

    # ── Persist what was verified (each independent) ──
    found = {name: how for name, how in (("claude", claude), ("gemini", gemini)) if how}
    if not found:
        console.print("  [dim]no AI provider was added[/]")
        return False
    where = save_connections(found)
    names = " · ".join(f"{name.title()} ✓" for name in found)
    console.print(f"  [green]✓[/] AI configured: {names}")
    for line in where.splitlines():
        console.print(f"  {line}")
    return True


def _prompt_signal_target() -> str | None:
    """Operator's own Signal/iMessage number for alerts — loops until valid or skipped."""
    while True:
        raw = Prompt.ask(
            "  your phone number for Sanctum alerts (Signal/iMessage; enter to skip)",
            default="",
            show_default=False,
        ).strip()
        if not raw:
            return None
        normalized = normalize_phone(raw)
        if normalized is None:
            console.print("  [red]couldn't parse that[/] — try +<country><number> or 10 digits")
            continue
        phone, assumed_na = normalized
        if assumed_na and not Confirm.ask(
            f"  assuming North America → {phone} — correct?", default=True
        ):
            continue
        return phone


def _identity_configured(path: Path | None = None) -> bool:
    """True when notifications.owner_name AND signal.target are both already set."""
    target = path or config.instance_path()
    try:
        data = config.load_raw(target)
    except ConfigError:
        return False
    notif = data.get("notifications")
    if not isinstance(notif, dict):
        return False
    sig = notif.get("signal")
    number = sig.get("target") if isinstance(sig, dict) else None
    return bool(notif.get("owner_name")) and bool(number)


def _run_identity_setup(*, yes: bool) -> bool:
    """Collect operator name + Signal alert number → instance.yaml notifications.

    Returns True iff an identity is configured after this step — either it was
    ALREADY configured (a re-run; honestly "set up") or this run saved at least a
    name or an alert number. Returns False when ``--yes`` skips or the user entered
    nothing, so the recap reads "skipped" rather than a false "set up" (design spec
    §2/§11). Interactive (``--yes`` skips). Skips silently when already configured so
    re-runs don't re-prompt. Without it a fresh haus has no one to address in
    briefings and nowhere to send alerts.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` "
            "without --yes to set your name + alert number"
        )
        return False
    if _identity_configured():
        console.print("  [dim]operator identity already configured — skipping[/]")
        return True
    try:
        who = os.getlogin()
    except OSError:
        who = os.environ.get("USER", "")
    owner = Prompt.ask("  your name (how Sanctum addresses you)", default=who or "Operator").strip()
    number = _prompt_signal_target()
    set_instance_identity(owner or None, number)
    summary = ", ".join(
        bit
        for bit in (f"name={owner}" if owner else "", f"alerts→{number}" if number else "")
        if bit
    )
    console.print(f"  [green]✓[/] saved operator identity ({summary or 'nothing entered'})")
    return bool(owner) or bool(number)


def set_firewalla_bridge(
    *,
    token: str,
    device_ip: str,
    device_mac: str,
    port: int,
    path: Path | None = None,
    token_file: Path | None = None,
) -> None:
    """Persist a VALIDATED Firewalla bridge pairing.

    Writes ``services.firewalla_bridge`` (enabled + port + device_ip/mac) into
    instance.yaml via raw read-modify-write (sibling blocks preserved), and the
    token into the mode-600 secrets file — NEVER into instance.yaml (which is
    world-readable config, not a secret store). Callers must only invoke this
    after :func:`screen_time.validate_firewalla_pairing` returns ``ok``.
    """
    target = Path(path) if path else config.instance_path()
    data = config.load_raw_if_present(target)
    services = data.get("services")
    if not isinstance(services, dict):
        services = data["services"] = {}
    services["firewalla_bridge"] = {
        "enabled": True,
        "port": port,
        "device_ip": device_ip,
        "device_mac": device_mac,
    }
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")

    # Token → secrets file, fail-closed perms (600). Created before write so the
    # token never lands on disk world-readable even briefly.
    tf = (
        Path(token_file)
        if token_file
        else (Path.home() / ".sanctum/secrets/firewalla-bridge-token")
    )
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.touch(mode=0o600, exist_ok=True)
    tf.chmod(0o600)
    tf.write_text(token.strip() + "\n", encoding="utf-8")


def _run_firewalla_pairing(*, yes: bool) -> bool:
    """Interactive Firewalla bridge pairing — fail-closed.

    Returns True ONLY on a genuine authenticated 200 that persisted the pairing;
    returns False when ``--yes`` skips, no bridge answers, the operator declines, or every
    attempt is rejected — so the recap reads "skipped" rather than a false "paired" (design
    spec §2/§11). Collects the bridge URL/token + device IP/MAC, runs an
    AUTHENTICATED probe (:func:`screen_time.validate_firewalla_pairing`), and
    persists the pairing ONLY on a genuine authenticated 200. A wrong token, an
    unreachable bridge, or a malformed response is surfaced with the precise reason
    and the pairing is NOT written — because a curfew engine pointed at an unpaired
    bridge enforces nothing, and a false "paired" hides that until the first missed
    bedtime. ``--yes`` skips (interactive); re-run later via the same gate.
    """
    from sanctum_cli.commands import screen_time
    from sanctum_cli.devices import firewalla

    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` without "
            "--yes to pair the Firewalla bridge"
        )
        return False
    url = firewalla._bridge_url()
    if not _listens(url):
        console.print(
            f"  [dim]skipped — no Firewalla bridge answers at {url}. The download does not "
            "contain that bridge yet, so there is nothing to pair[/]"
        )
        return False
    if not Confirm.ask("  pair the Firewalla screen-time bridge now?", default=True):
        console.print("  [dim]skipped — curfews stay inert until the bridge is paired[/]")
        return False

    url = Prompt.ask("  bridge URL", default=url).strip()
    for attempt in range(3):
        token = Prompt.ask("  bridge token", password=True).strip()
        result = screen_time.validate_firewalla_pairing(url, token)
        if result.ok:
            device_ip = Prompt.ask("  Firewalla device IP (LAN gateway)", default="").strip()
            device_mac = Prompt.ask("  Firewalla device MAC", default="").strip()
            set_firewalla_bridge(
                token=token,
                device_ip=device_ip,
                device_mac=device_mac,
                port=_port_from_url(url),
            )
            console.print(f"  [green]✓[/] bridge paired — {result.detail}")
            return True
        console.print(f"  [red]✗[/] not paired: {result.detail}")
        if result.state == "auth_rejected" and attempt < 2:
            console.print("  [dim]check the token and try again[/]")
            continue
        break
    console.print(
        "  [yellow]bridge NOT paired[/] — screen-time curfews will not enforce until you "
        "complete pairing. Re-run `sanctum onboard` (or `sanctum screen-time compat`) after "
        "fixing the bridge."
    )
    return False


def _port_from_url(url: str) -> int:
    """Extract the port from a bridge URL; default 1984."""
    import urllib.parse

    parsed = urllib.parse.urlparse(url)
    return parsed.port or 1984


def _run_firewalla_compat() -> bool:
    """Firewalla screen-time gate — skip-if-absent, strict-if-present.

    Always returns False: this is a read-only compatibility ASSESSMENT, not a
    configuration step — it persists nothing, so it never contributes a "configured"
    signal to the chapter recap (the recap reflects what was PAIRED, which the
    pairing gate owns). The /info probe distinguishes "module not paired" (bridge
    unreachable or no token → SKIP, onboarding continues) from "paired but
    incompatible" — ``compat_command`` raises :class:`LocalError` for both cases, so
    we probe first instead of parsing exception messages. When the bridge answers,
    the assessment runs STRICT: a spoof-mode box or a near-capacity policy table is
    surfaced to the brand-new operator *now*, fix text included, instead of via the
    first silently-unenforced curfew. The verdict is loud but non-blocking (same
    stance as the restore canary): the backup already succeeded, and `sanctum
    screen-time compat --strict` is the hard gate.
    """
    from sanctum_cli.commands import screen_time

    if screen_time._fetch_bridge_json("/info") is None:
        console.print(
            "  [yellow]skipped[/] — screen-time module not paired yet — "
            "run `sanctum screen-time compat` after pairing"
        )
        return False
    try:
        # Prints the per-check table (status + fix columns) before raising.
        screen_time.compat_command(strict=True)
    except LocalError as exc:
        console.print(f"  [red]✗[/] {exc.message}")
        if exc.fix:
            console.print(f"  [dim]fix: {exc.fix}[/]")
    return False


# ── HA Green (Home Assistant appliance) gate ─────────────────────────
# A Home Assistant Green at a stable LAN address (default homeassistant.local;
# HA_GREEN_URL to override). It is a Bearer-(owner-)token REST box exactly like the
# Firewalla bridge, so this gate MIRRORS _run_firewalla_pairing: detect on the LAN
# → verify with the owner token (GET /api/ → "API running.") → record the verified
# pairing + the token (0600 secrets file) → report the Tailscale remote-access
# node. HONEST-VERIFY: every ✓ derives from a REAL successful check (a TCP connect,
# the running marker, the tailnet listing), never from "the step ran". A box that
# is unreachable / not verified persists NOTHING (a false "detected" hides a dead
# appliance until the first missed automation). Interactive (--yes skips); the
# token prompt is masked. Every device call is a module-level seam in
# sanctum_cli.devices.ha_green the tests monkeypatch, so no live HA / Tailscale is
# touched in the suite.

#: The Green's LAN MAC, recorded in the persisted services block for the audit trail.
#: Each home has its own, so there is no default. From env
#: HA_GREEN_MAC, else "" (the services block simply omits an unknown MAC).
_HA_GREEN_MAC = os.environ.get("HA_GREEN_MAC", "")


def set_ha_green(
    *,
    token: str | None,
    host: str,
    port: int,
    device_mac: str,
    tailnet_node: str,
    url: str = "",
    phone: str = "",
    path: Path | None = None,
    token_file: Path | None = None,
) -> None:
    """Persist a VERIFIED HA Green pairing — mirrors :func:`set_firewalla_bridge`.

    Writes ``services.ha_green`` (enabled + host + port + device_mac + tailnet_node, and
    the ``url`` and ``phone`` that the local engine gets, see :func:`ha_green.pairing`)
    into instance.yaml via raw read-modify-write (sibling blocks preserved, a
    ``<file>.bak`` written first), and — when a ``token`` is given — the owner token
    into the mode-600 secrets file (``~/.sanctum/secrets/ha-token`` by default, the
    SAME path the provider reads), NEVER into instance.yaml. A ``None`` token means
    "the token already on disk verified" — only the reference block is (re)written.
    Callers must only invoke this AFTER :func:`ha_green.api_running` returns True.
    """
    target = Path(path) if path else config.instance_path()
    data = config.load_raw_if_present(target)
    services = data.get("services")
    if not isinstance(services, dict):
        services = data["services"] = {}
    services["ha_green"] = {
        "enabled": True,
        "host": host,
        "port": port,
        "device_mac": device_mac,
        "tailnet_node": tailnet_node,
        **({"url": url} if url else {}),
        **({"phone": phone} if phone else {}),
    }
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")

    if token is None:
        return
    # Token → secrets file, fail-closed perms (600). Created before write so the
    # token never lands on disk world-readable even briefly (mirrors the Firewalla
    # bridge-token persistence exactly).
    from sanctum_cli.devices import ha_green

    tf = Path(token_file) if token_file else ha_green._HA_TOKEN_FILE
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.touch(mode=0o600, exist_ok=True)
    tf.chmod(0o600)
    tf.write_text(token.strip() + "\n", encoding="utf-8")


def _report_ha_remote_access(node_present: bool) -> None:
    """Print the honest Tailscale remote-access row for the HA Green chapter.

    True ONLY from a real ``tailscale status`` listing of the ``homeassistant``
    node — never from "we tried". A missing node is a calm note (remote access is
    additive; LAN reach is what the chapter actually verified), with the fix.
    """
    from sanctum_cli.devices import ha_green

    if node_present:
        console.print(
            f"  [green]✓[/] remote access ready — Tailscale node "
            f"[bold]{ha_green.tailnet_fqdn()}[/] is joined"
        )
    else:
        console.print(
            f"  [yellow]remote access not joined[/] — the Tailscale node "
            f"[bold]{ha_green._TAILNET_NODE}[/] isn't in the tailnet yet "
            "(enable the Home Assistant Tailscale add-on to reach it off-LAN)"
        )


def _persist_ha_green(*, token: str | None, phone: str) -> None:
    """Record the verified HA Green pairing (services block + optional token)."""
    from sanctum_cli.devices import ha_green

    url = ha_green._ha_url()
    host, port = ha_green._url_host_port(url)
    set_ha_green(
        token=token,
        host=host,
        port=port,
        device_mac=_HA_GREEN_MAC,
        tailnet_node=ha_green._TAILNET_NODE,
        url=url,
        phone=phone,
    )


def phone_without_asking(phones: list[str]) -> str | None:
    """The phone for alerts when nobody has to choose one, else ``None``.

    That is the phone of the last pairing, as long as Home Assistant still knows it or
    gives no list at all.
    """
    from sanctum_cli.devices import ha_green

    paired = ha_green.pairing()
    before = paired.phone if paired else ""
    if not phones or before in phones:
        return before
    return None


def _choose_ha_phone(*, token: str | None) -> str:
    """Which phone gets Sanctum's alerts, through the Home Assistant app. "" means none."""
    from sanctum_cli.devices import ha_green

    phones = ha_green.phone_services(token=token)
    known = phone_without_asking(phones)
    # The way to another phone, and to no phone: Google or Apple can read what an alert says.
    if known and len(phones) > 0 and Confirm.ask(
        f"  Alerts go to {known}. Change that?", default=False
    ):
        known = None
    if known is not None:
        if not known:
            console.print(
                "  [dim]no phone with the Home Assistant app found, so no phone gets alerts "
                "(install the app on it, then run `sanctum onboard` again)[/]"
            )
        return known
    console.print("  Which phone gets Sanctum's alerts?\n    [bold]0[/] none")
    for number, name in enumerate(phones, 1):
        console.print(f"    [bold]{number}[/] {name}")
    choices = [str(number) for number in range(len(phones) + 1)]
    # One phone is the likely answer. With more, a default would pick somebody's phone.
    choice = (
        Prompt.ask("  choose", choices=choices, default="1")
        if len(phones) == 1
        else Prompt.ask("  choose", choices=choices)
    )
    return "" if choice == "0" else phones[int(choice) - 1]


def _give_ha_to_engine(phone: str) -> None:
    """Let the local engine use the pairing, and say what it really reaches."""
    if not haus_cmd.refresh_force_flow_agent():
        if phone and not haus_cmd.is_operator_haus():
            console.print(
                f"  [dim]alerts will go to {phone} once the local engine runs "
                "(`sanctum haus install`)[/]"
            )
        return
    if not phone:
        return
    if haus_cmd.force_flow_reaches_phone():
        console.print(
            f"  [green]✓[/] the local engine reaches Home Assistant — its alerts go to [bold]{phone}[/]"
        )
        return
    console.print(
        "  [yellow]the local engine does not reach Home Assistant yet[/], so no alert gets to "
        f"{phone}. If macOS asked whether sanctum-force-flow may find devices on your local "
        "network, allow it: System Settings > Privacy & Security > Local Network"
    )


def _run_ha_green(*, yes: bool) -> bool:
    """HA Green detection + verification gate — fail-closed, mirrors firewalla-pairing.

    Returns True ONLY when the Green was genuinely VERIFIED (GET /api/ → "API
    running." with the owner token) AND the pairing was recorded; returns False
    when ``--yes`` skips, the Green is not on the LAN, the operator declines, or
    every token attempt is rejected — so the recap reads "skipped" rather than a
    false "paired" (design spec §2/§11; HONEST-VERIFY). Flow:

    1. detect on the LAN (a real TCP connect to the resolved HA_GREEN_URL host);
    2. if the token already on disk verifies (``api_running``) → record + report
       remote access, no prompt (a re-run on a configured haus is idempotent);
    3. else offer to capture the long-lived OWNER token (masked), verify the
       just-entered token against ``GET /api/``, and persist ONLY on the running
       marker — a rejected token writes nothing (3 attempts).

    Interactive by design, so ``--yes`` SKIPS it; a Green that isn't on the LAN is
    silently skipped (haus-aware). Non-blocking: the backup already succeeded, so a
    miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` without "
            "--yes to verify your HA Green"
        )
        return False

    from sanctum_cli.devices import ha_green

    host, port = ha_green._url_host_port()
    if not ha_green.lan_reachable():
        console.print(
            f"  [dim]no HA Green detected at {host}:{port} — nothing to verify "
            "(re-run `sanctum onboard` after powering it on. At another address: "
            "HA_GREEN_URL=http://address:8123 sanctum onboard)[/]"
        )
        return False

    console.print(f"  [bold]HA Green[/] detected on the LAN ({host}:{port})")

    # Already verified by the token on disk → record + report, no prompt.
    if ha_green.api_running():
        version = ha_green.ha_version()
        console.print(
            f"  [green]✓[/] HA Core verified — API running"
            f"{f' (version {version})' if version else ''}"
        )
        phone = _choose_ha_phone(token=None)
        _persist_ha_green(token=None, phone=phone)
        _report_ha_remote_access(ha_green.tailscale_node_present())
        _give_ha_to_engine(phone)
        return True

    # Reachable but not verified → offer to capture the owner token.
    if not Confirm.ask(
        "  HA Green is up but not verified — pair it with the owner token now?", default=True
    ):
        console.print("  [dim]skipped — HA Green stays unverified until you add the owner token[/]")
        return False

    for attempt in range(3):
        token = Prompt.ask("  Home Assistant long-lived OWNER token", password=True).strip()
        if not token:
            console.print("  [dim]no token entered — HA Green skipped[/]")
            return False
        if ha_green.api_running(token=token):
            version = ha_green.ha_version(token=token)
            phone = _choose_ha_phone(token=token)
            _persist_ha_green(token=token, phone=phone)
            console.print(
                f"  [green]✓[/] HA Green verified + recorded — API running"
                f"{f' (version {version})' if version else ''}"
            )
            _report_ha_remote_access(ha_green.tailscale_node_present())
            _give_ha_to_engine(phone)
            return True
        console.print(
            "  [red]✗[/] not verified — GET /api/ did not return the running marker "
            "(wrong token, or use the long-lived OWNER token)"
        )
        if attempt < 2:
            console.print("  [dim]check the token and try again[/]")

    console.print(
        "  [yellow]HA Green NOT verified[/] — nothing written. Re-run `sanctum onboard` "
        "(or `sanctum net ha-green status`) after fixing the token."
    )
    return False


# ── Network-resilience gate (topology-adaptive self-heal) ─────────────
# The onboard-time front door to ``sanctum net heal``. It reads THIS node's live
# L3 posture (``heal.probe_posture`` → ``heal.diagnose_posture``) and, on a
# STATIC_DRIFT verdict (a pinned Manual address that strands the node on any
# foreign LAN), offers the GUIDED DHCP flip — but ONLY after confirming the
# never-strand spine (Tailscale tailnet / TB5) is alive, so a failed flip is
# always reachable out-of-band. It then installs the self-healing LaunchDaemon so
# the node keeps healing after onboarding. Doctrine, encoded here as it is in the
# pure core: never-strand (no flip without a live spine), fail-closed (UNVERIFIED
# posture → no action), stays-out-of-NAT (DOUBLE_NAT_OVERLAP → alert only, never
# touch the router), and HONEST-VERIFY (the green check is from a REAL re-probe
# that reads DHCP-not-static, never from "the step ran"). No live networksetup /
# ipconfig / launchctl call is fired in tests — the reads/mutations are
# module-level seams (``heal.probe_posture`` / ``_flip_to_dhcp`` /
# ``_install_net_heal_daemon``) the tests patch.


def _flip_to_dhcp() -> None:
    """Flip Wi-Fi from a Manual (static) address to DHCP — a module-level seam.

    The one interface-mutation this gate performs, isolated behind a seam so the
    onboarding tests never shell out to ``networksetup``. Uses the same stable
    ``"Wi-Fi"`` macOS service label the pure core's :func:`heal.heal_action_argv`
    emits for the ``flip_dhcp`` action. Best-effort: a failure surfaces on the
    verifying re-probe (which will still read Manual), never as a raise out of
    onboarding.
    """
    import subprocess

    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["networksetup", "-setdhcp", "Wi-Fi"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )


def _install_net_heal_daemon() -> None:
    """Install the ``haus.sanctum.net-heal`` self-healing LaunchDaemon — a seam.

    Delegates to the CLI's installer (``net._install_heal_daemon``) so the daemon
    assets + launchctl wiring live in one place; a non-root onboarding run prints
    the exact ``sudo`` command rather than half-installing (the installer already
    handles the root gate). Best-effort by contract — a missing installer or a
    launchctl miss is surfaced there and never aborts the gate. Tests patch this
    seam so no real LaunchDaemon is written and no ``launchctl`` runs.
    """
    from sanctum_cli.commands import net as net_cmd

    net_cmd._install_heal_daemon()


def _run_network_resilience(*, yes: bool) -> bool:
    """Network-resilience gate — DHCP-not-static + heal daemon + spine check; fail-closed.

    Returns True ONLY on a genuinely verified good/handled state: a node already
    healthy on DHCP (the daemon is installed to keep it that way), or a STATIC_DRIFT
    node we flipped to DHCP AND a REAL re-probe confirmed reads DHCP-not-static
    (then the daemon is installed). Returns False when ``--yes`` skips, the probe is
    UNVERIFIED (fail-closed), the never-strand spine is down (never-strand: refuse
    to flip), the operator declines the flip, the verdict is DOUBLE_NAT_OVERLAP
    (stays out of the NAT domain: alert only), or the post-flip re-probe still reads
    Manual (HONEST-VERIFY: no false "healed") — so the recap reads "skipped" rather
    than a false "configured" (design spec §2/§11).

    Interactive-context step, so ``--yes`` SKIPS it (no probe, no mutation). The
    step is non-blocking: the backup already succeeded, so a miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` without "
            "--yes to check this node's network resilience"
        )
        return False

    posture = heal.probe_posture()
    diag = heal.diagnose_posture(posture, overlap=heal.overlap_for(posture))

    # Fail-closed: we could not read the posture → do nothing, claim nothing.
    if diag.verdict == "UNVERIFIED":
        console.print(
            "  [dim]could not read this node's network posture — nothing to do "
            "(connect it to your network, then re-run `sanctum onboard`)[/]"
        )
        return False

    # Stays-out-of-the-NAT-domain: an overlapping-DMZ LAN with a dead gateway is a
    # router/NAT change a human must make — we alert and NEVER touch the interface.
    if diag.verdict == "DOUBLE_NAT_OVERLAP":
        console.print(
            "  [yellow]![/] your LAN overlaps your ISP's WAN range (double-NAT) and the "
            "gateway is unreachable — Sanctum stays out of the NAT domain."
        )
        if diag.remedy:
            console.print(f"  [dim]→ {escape(diag.remedy)}[/]")
        return False

    # STATIC_DRIFT → offer the guided DHCP flip, but NEVER without a live spine
    # (never-strand: a failed flip must be reachable out-of-band to revert).
    if diag.verdict == "STATIC_DRIFT":
        if not (posture.on_tailnet or posture.tb5_up):
            console.print(
                "  [yellow]![/] this node is on a Manual (static) address, but the "
                "never-strand spine is down (no Tailscale tailnet, no TB5) — refusing "
                "to flip to DHCP (a failed flip could strand it)."
            )
            console.print(
                "  [dim]→ bring the tailnet/TB5 link up, then re-run `sanctum onboard` "
                "(or run `sanctum net heal --apply` on the node itself).[/]"
            )
            return False

        console.print(
            f"  [bold]This node is on a Manual (static) address[/] "
            f"({escape(posture.ip or '?')}) — that strands it on any foreign LAN. "
            "Flipping to DHCP keeps it online as it roams."
        )
        if not Confirm.ask("  flip Wi-Fi to DHCP now?", default=True):
            console.print(
                "  [dim]skipped — this node stays on its static address until you flip it "
                "(run `sanctum net heal --apply` later).[/]"
            )
            return False

        _flip_to_dhcp()

        # HONEST-VERIFY: only claim DHCP-not-static from a REAL re-probe. A re-probe
        # that still reads Manual means the flip did not take — say so, install nothing.
        after = heal.probe_posture()
        if after.config_method == "Manual" or not after.config_method:
            console.print(
                "  [red]✗[/] the flip did not take — the node still reads Manual. "
                "Nothing else changed; re-run `sanctum net heal --apply` (as root) to retry."
            )
            return False
        console.print(
            f"  [green]✓[/] flipped to DHCP — this node now reads "
            f"[bold]{escape(after.config_method)}[/] and will follow the LAN as it roams."
        )
    else:
        # HEALTHY / GATEWAY_DEAD / WRONG_SUBNET on DHCP: nothing static to flip here;
        # the standing daemon handles a dead gateway / renumber on its own cadence.
        console.print(
            f"  [green]✓[/] network posture reads [bold]{escape(diag.verdict)}[/] on DHCP "
            "— no static address to fix."
        )

    # Without a second way into this Mac, the daemon never touches the network (``plan_heal``).
    # And root never starts a program that a normal user can change, such as the one from Homebrew.
    if not (posture.on_tailnet or posture.tb5_up) or heal.why_the_job_refuses():
        return True

    # Install the self-healing daemon so the node keeps healing after onboarding.
    # The installer is root-gated (prints the sudo hint on a non-root run); either
    # way the node is now DHCP-not-static, which is the durable resilience win.
    console.print(
        "  [dim]Installing the self-healing daemon so this node auto-heals a dead "
        "gateway / renumber going forward…[/]"
    )
    _install_net_heal_daemon()
    return True


# ── Mesh-join gate (join the open Sanctum mesh) ───────────────────────
# The onboard-time front door to ``sanctum mesh join``. It brings THIS node onto
# the open Sanctum mesh: ensure the tailnet is up, mint the mesh identity (once),
# and register with the discovery tracker — reusing the exact pure orchestration
# (``mesh.join_mesh``) and the real adapters the ``sanctum mesh join`` command
# uses, so the CLI and the gate can never drift. SKIPPABLE and HONEST-VERIFY, the
# same doctrine as network-resilience: ``--yes`` skips cleanly (no tailnet / identity
# / tracker touch), and a green check is emitted ONLY when the join is REAL
# (``JoinReport.joined`` — the tailnet is up AND the tracker ack'd the registration),
# never from "the step ran". A tracker that is down (the real client RAISES) or a
# tailnet that is not up configures nothing and reads "skipped". Non-blocking: the
# backup already succeeded, so a miss never fails the run.


def _run_mesh_join(*, yes: bool) -> bool:
    """Mesh-join gate — join the open Sanctum mesh (skippable, honest-verify).

    Returns True ONLY on a genuinely verified join: ``JoinReport.joined`` — the
    tailnet reads ``Running`` AND the discovery tracker really ack'd the registration.
    Returns False when ``--yes`` skips (no probe/mint/register), the join flow could
    not run (a down/misbehaving tracker RAISES a :class:`SanctumError` from the real
    HTTP client — caught here as a clean skip, never a crash), the tailnet is not up,
    or the tracker declined the registration (HONEST-VERIFY: no false "joined") — so
    the recap reads "skipped" rather than a false "configured" (design spec §2/§11).

    Interactive-context step, so ``--yes`` SKIPS it. The step is non-blocking: the
    backup already succeeded, so a miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` without "
            "--yes to join the open Sanctum mesh"
        )
        return False

    # Local import (mirrors the net gate's lazy sibling-command import): reuse the
    # exact join orchestration + real adapters the `sanctum mesh join` command uses.
    from sanctum_cli.commands import mesh as mesh_cmd

    label = mesh_cmd._resolve_label()
    try:
        run = mesh_cmd._build_command_runner()
        store = mesh_cmd._build_identity_store()
        directory = mesh_cmd._build_directory()
        report = mesh_cmd.join_mesh(store=store, directory=directory, run=run, label=label)
    except SanctumError as exc:
        # A down/misbehaving tracker (the real client raises) or an unbuildable seam:
        # nothing joined — surface it as a forgiving skip, never a crashed onboarding.
        console.print(f"  [yellow]![/] mesh join could not run — {escape(exc.message)}")
        if exc.fix:
            console.print(f"  [dim]→ {escape(exc.fix)}[/]")
        return False

    # Best-effort config cache so a re-run reuses this node's label (never fails join).
    mesh_cmd._persist_mesh_config(label, report.addr)

    # HONEST-VERIFY: claim "joined" only from the real outcome — tailnet up AND ack'd.
    if report.joined:
        console.print(
            f"  [green]✓[/] joined the Sanctum mesh as "
            f"[bold]{escape(report.identity_fingerprint)}[/] "
            f"({len(report.peers)} peers, {len(report.champions)} champions to pull)."
        )
        return True

    if not report.tailnet_up:
        console.print(
            "  [yellow]![/] tailnet not up (no live `tailscale status` == Running) — "
            "nothing joined. Bring your tailnet up (`tailscale up`), then re-run "
            "`sanctum onboard` (or `sanctum mesh join`)."
        )
    else:
        console.print(
            "  [yellow]![/] mesh discovery did not ack the registration — nothing "
            "joined. Check the tracker, then re-run `sanctum onboard` (or "
            "`sanctum mesh join`)."
        )
    return False


# ── Wi-Fi identity gate (SERVER auto-enroll on the home SSID) ─────────
# The onboard-time sibling of ``sanctum link optimize``. On THIS node's home SSID
# it reads the live Wi-Fi identity (``link.probe_identity`` → ``diagnose_identity``)
# and classifies the node (``link.classify_node``). ONLY a fixed-infra SERVER whose
# identity reads QUARANTINED / ROTATING is auto-enrolled: we generate a
# MAC-stability .mobileconfig and narrate the one-click System-Settings approve.
# A ROAMER (laptop/phone) or an UNKNOWN node is NEVER auto-enrolled — it gets a
# one-line informational nudge and configures nothing (privacy-first / per-SSID /
# home-only). HONEST-VERIFY: the green check is derived from the REAL probe verdict,
# never from "the step ran"; an UNVERIFIED probe is fail-closed (no action). No live
# radio/router/profile-install call is fired in tests — every read is a module-level
# seam (``link.probe_identity`` / ``_node_signals`` / ``_write_identity_profile``).


def _node_signals(probe: link.IdentityProbe) -> link.NodeSignals:
    """Best-effort, router-agnostic host signals for ``link.classify_node``.

    A thin impure boundary (tests patch it wholesale): reads THIS node's uptime,
    IP-config method, and portability from the local OS. Fail-open to the most
    CONSERVATIVE (privacy-first) value on any read miss — an unreadable signal must
    never up-classify a node to SERVER (which is the only class that auto-enrolls).
    So a miss yields short-uptime / DHCP / not-reserved / portable, all of which push
    ``classify_node`` toward ROAMER/UNKNOWN, never SERVER.
    """
    import subprocess

    def _run(argv: list[str]) -> str:
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=5, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    # Uptime (days) from `sysctl kern.boottime` → { sec = <epoch>, ... }.
    uptime_days = 0.0
    m = re.search(r"sec\s*=\s*(\d+)", _run(["sysctl", "-n", "kern.boottime"]))
    if m:
        with contextlib.suppress(ValueError, OverflowError):
            uptime_days = max(0.0, (time.time() - float(m.group(1))) / 86400.0)

    # IP-config method + reserved/static from the live interface summary.
    ip_config_method = ""
    ip_reserved_or_static = False
    if probe.iface:
        summary = _run(["ipconfig", "getsummary", probe.iface])
        cm = re.search(r"ConfigMethod\s*:\s*(\w+)", summary)
        if cm:
            ip_config_method = cm.group(1)
            ip_reserved_or_static = ip_config_method.lower() == "manual"

    # Portability: a laptop (model contains "Book") is portable; a desktop/server
    # (Mac mini / Mac Studio / Mac Pro / iMac) is not. Unknown model → portable
    # (conservative: never auto-enroll a node we can't prove is fixed).
    model = _run(["sysctl", "-n", "hw.model"]).strip()
    is_portable = ("book" in model.lower()) or (model == "")

    return link.NodeSignals(
        uptime_days=uptime_days,
        ip_config_method=ip_config_method,
        ip_is_reserved_or_static=ip_reserved_or_static,
        # This onboard gate is scoped to the node's CURRENT home SSID (per-SSID,
        # home-only); it does not track SSID history, so it reports 1 distinct SSID.
        distinct_ssids_seen=1,
        is_portable=is_portable,
    )


def _write_identity_profile(probe: link.IdentityProbe, out: Path) -> None:
    """Render the MAC-stability .mobileconfig for a SERVER, at ``out`` (0644).

    Never touches the radio — GENERATES the payload (deterministic uuid5 over
    ssid+hardware_mac; NO plaintext PSK in the managed payload) and lets the operator
    approve it in System Settings. Mirrors ``link._write_profile`` but takes an
    :class:`link.IdentityProbe` (the identity gate's probe shape). Both fields are
    guaranteed non-empty by the caller's SERVER + at-risk verdict, but we guard
    anyway rather than render a broken profile.
    """
    if not probe.ssid or not probe.hardware_mac:
        return
    enc = link._enc_from_security(probe.security)
    profile_xml = link.render_mac_stability_profile(
        probe.ssid, probe.hardware_mac, encryption_type=enc
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(profile_xml, encoding="utf-8")
    out.chmod(0o644)


def _run_wifi_identity(*, yes: bool) -> bool:
    """Wi-Fi identity gate — SERVER auto-enroll on the home SSID; fail-closed.

    Returns True ONLY when the node's identity is a genuinely verified good/handled
    state: a SERVER already STABLE on its hardware MAC, or a SERVER we just generated
    a stability profile for (QUARANTINED / ROTATING). Returns False when ``--yes``
    skips, the probe is UNVERIFIED (fail-closed), or the node is a ROAMER / UNKNOWN
    (privacy-first: nudge only, never auto-enrolled) — so the recap reads "skipped"
    rather than a false "configured" (design spec §2/§11; HONEST-VERIFY).

    Interactive-context step, so ``--yes`` SKIPS it (no probe, no write). Non-blocking:
    the backup already succeeded, so a miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` without "
            "--yes to check this node's Wi-Fi identity"
        )
        return False

    diag = link.diagnose_identity(link.probe_identity())
    probe = diag.probe

    # Fail-closed: we could not read the identity → do nothing, claim nothing.
    if diag.verdict == "IDENTITY_UNVERIFIED":
        console.print(
            "  [dim]could not read this node's Wi-Fi identity — nothing to do "
            "(connect it to your network, then re-run `sanctum onboard`)[/]"
        )
        return False

    node = link.classify_node(_node_signals(probe))

    # PRIVACY: only a fixed-infra SERVER is ever auto-enrolled. A ROAMER / UNKNOWN
    # (laptop, phone, anything we can't prove is fixed) gets a one-line nudge — its
    # owner opts in explicitly via `sanctum link optimize --apply`, never here.
    if node.klass != "SERVER":
        if diag.verdict in ("IDENTITY_QUARANTINED", "IDENTITY_ROTATING"):
            console.print(
                f"  [dim]this node looks like a {node.klass.lower()} "
                f"({escape(node.reason)}) on a rotating MAC — that's fine for a "
                "roamer. To pin it on this network, run "
                "[bold]sanctum link optimize --apply[/] on the node itself.[/]"
            )
        else:
            console.print(
                f"  [dim]{node.klass.lower()} node — Wi-Fi identity left as-is "
                "(privacy-first; roamers opt in per node).[/]"
            )
        return False

    # SERVER already on its hardware MAC → real, verified good state. No profile.
    if diag.verdict == "IDENTITY_STABLE":
        console.print(
            f"  [green]✓[/] Wi-Fi identity STABLE on [bold]{escape(probe.hardware_mac)}[/] "
            f"— this server is pinned to its hardware MAC on "
            f"[bold]{escape(probe.ssid or '?')}[/]"
        )
        return True

    # SERVER + at-risk identity (QUARANTINED / ROTATING) → auto-generate the profile.
    out = link.default_profile_path()
    try:
        _write_identity_profile(probe, out)
    except OSError as exc:
        console.print(
            f"  [yellow]![/] could not write the stability profile ({escape(str(exc))}) "
            "— run [bold]sanctum link optimize --apply[/] on this node to retry."
        )
        return False

    tag = "QUARANTINED" if diag.verdict == "IDENTITY_QUARANTINED" else "ROTATING"
    console.print(
        f"  [bold]This server reads {tag}[/] on [bold]{escape(probe.ssid or '?')}[/] "
        f"(rotating MAC {escape(probe.current_mac)} ≠ hardware "
        f"{escape(probe.hardware_mac)})."
    )
    console.print(
        f"  [green]✓[/] generated a MAC-stability profile → "
        f"[bold]{escape(str(out))}[/] [dim](0644)[/]"
    )
    console.print(
        f"  [dim]One-click approve:[/] open [bold]{escape(str(out))}[/], then System "
        "Settings ▸ Privacy & Security ▸ Profiles → approve "
        "[bold]Wi-Fi MAC Stability[/]."
    )
    console.print(
        "  [dim]It verifies once approved — re-run [bold]sanctum link status[/] to "
        "confirm IDENTITY reads STABLE. This never toggles the radio.[/]"
    )
    return True


# ── Network-gear detection + pairing gate ────────────────────────────
# The family path runs a backup, then walks the network gear it can find and
# offers GUIDED pairing — exactly the apple-like "your haus, your hardware"
# moment. This mirrors the Firewalla-pairing gate (prompt → READ-ONLY
# auth-probe → persist on a genuine success), generalized over every registered
# DeviceProvider kind via the registry's detect() fingerprints. It is ADDITIVE
# (a new RECIPE_GATES entry) and SKIPPABLE (--yes), and absent/unrecognized gear
# is silently skipped — a fresh haus with no supported gear finishes onboarding
# unbothered. NO live-device call is fired in default tests: detection, connect,
# and the keychain write are module-level seams the tests monkeypatch.

# Kinds we offer guided pairing for, with the human label shown in the prompt.
# Firewalla is deliberately ABSENT: it has its OWN dedicated pairing gate
# (firewalla-pairing, bearer-token + on-disk secret, NOT a Keychain password),
# so re-pairing it here would double-prompt for the same box. This gate covers
# the Keychain-password kinds (hub / orbi) — exactly the kinds in
# net._DEVICE_KEYCHAIN_DEFAULTS.
_NETWORK_GEAR_KINDS: tuple[tuple[str, str], ...] = (
    ("hub", "network hub / gateway"),
    ("orbi", "mesh wifi (Orbi)"),
)


def _net_context() -> NetContext:
    """Build the NetContext the registry fingerprints gear over (read-only).

    Parses the default gateway from the real ``route`` probe — the same seam the
    ``sanctum net`` sub-apps use — and threads the real runner so a provider's
    ``detect()`` can probe without owning its own subprocess plumbing. Tests
    monkeypatch :func:`detect_network_gear` so no shell-out / socket occurs.
    """
    from sanctum_cli.devices.base import NetContext as _NetContext
    from sanctum_cli.net import detect, system

    gw = detect.parse_default_gateway(system.real_runner(("route",)))
    return _NetContext(gateway_ip=gw, runner=system.real_runner)


def _detect_kind(kind: str, net: NetContext) -> DeviceProvider | None:
    """Resolve a provider for ``kind`` via the registry, IFF a real driver claims it.

    Uses the registry's auto-detection (``detect()`` scoring) rather than a brand
    pin: a kind whose registered providers all score 0 falls back to the
    read-only ``GenericReadOnlyProvider``, which we treat as "not present" (it
    drives no real gear). Returns the resolved provider only when a brand-specific
    driver claimed the network, else ``None``. Read-only — no ``connect``, no
    mutation — safe during onboarding's scan. The seam tests monkeypatch.
    """
    from sanctum_cli.devices import registry

    provider = registry.resolve(kind, net)
    # The generic fallback advertises a ``generic-<kind>`` brand and drives no
    # real gear — treat it as "nothing detected" so absent gear is skipped.
    if provider.brand == f"generic-{kind}":
        return None
    return provider


def detect_network_gear(net: NetContext) -> list[tuple[str, DeviceProvider]]:
    """Registry scan: the (kind, provider) pairs whose driver claims this network.

    Walks the pairing-eligible kinds, asking the registry to resolve each over
    ``net``; a kind whose read-only ``detect()`` fingerprint matched a real driver
    is included. Absent / unrecognized gear yields an empty list (haus-aware: the
    gate then silently skips). Pure of side effects — detection is read-only and
    no provider is connected here.
    """
    detected: list[tuple[str, DeviceProvider]] = []
    for kind, _label in _NETWORK_GEAR_KINDS:
        provider = _detect_kind(kind, net)
        if provider is not None:
            detected.append((kind, provider))
    return detected


def set_device_reference(
    *,
    kind: str,
    brand: str,
    host: str,
    keychain_service: str,
    keychain_account: str,
    path: Path | None = None,
) -> None:
    """Persist a VALIDATED ``devices.<kind>`` reference block to instance.yaml.

    Mirrors :func:`set_firewalla_bridge`'s atomic read-modify-write: every sibling
    block is preserved, a ``<file>.bak`` is written first, and the secret itself
    NEVER lands here (it goes to the Keychain via :func:`store_device_secret`).
    The block records the brand (so ``devices.<kind>.brand`` pins the provider on
    later runs — bypassing a stubbed ``detect``), the host, and the Keychain
    ``(service, account)`` the provider re-reads its password under. Callers must
    only invoke this AFTER a genuine read-only ``connect()`` auth-probe succeeds.
    """
    target = Path(path) if path else config.instance_path()
    data = config.load_raw_if_present(target)
    devices = data.get("devices")
    if not isinstance(devices, dict):
        devices = data["devices"] = {}
    devices[kind] = {
        "brand": brand,
        "host": host,
        "keychain": {"service": keychain_service, "account": keychain_account},
    }
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _keychain_write(account: str, service: str, value: str) -> None:
    """Write a generic-password entry to the login Keychain via ``security -i``.

    Delegates to :func:`sanctum_cli.keychain.write` so the secret rides stdin
    (hex-encoded via ``-X``) and never appears on subprocess ``argv``.
    """
    from sanctum_cli import keychain

    keychain.write(account=account, service=service, value=value, update=True)


# ── Trifecta cred-capture seam (1P / SOPS / Keychain) ────────────────
# Optional second copies of a device secret, for a home that uses them: a 1Password
# item and a SOPS file. A daily sync job of the home keeps the copies equal.
# When the network-gear pairing gate captures a device admin secret it ALWAYS
# writes the Keychain (the GUARANTEED tier — see store_device_secret). On a FULL
# haus (op service-account token + SOPS present) it ALSO best-effort mirrors the
# secret into the trifecta: write/update the 1P item AND emit a providers.yaml
# `sync_mirrors` mapping so the DAILY DRIFT-SYNC owns real cross-tier propagation
# thereafter. The heavyweight SOPS/VM push is deferred to that sync by design —
# onboarding only hands it the mapping. On a stock install (no op/SOPS) the
# whole mirror is a clean no-op; it must NEVER block onboarding. Every external
# call (haus-detect, op write) is a module-level seam the tests monkeypatch, so no
# real `op`/`sops` binary or 1Password account is touched in the gate.

#: Default providers.yaml the daily drift-sync reads. The canonical daemon copy
#: lives outside the repository; env override lets
#: a haus point this at its real file. Onboarding only APPENDS the mapping — never
#: the secret value — so even a world-readable providers.yaml leaks nothing.
ENV_PROVIDERS_FILE = "SANCTUM_PROVIDERS_FILE"
_DEFAULT_PROVIDERS_FILE = Path("~/.sanctum/secret-rotator/providers.yaml").expanduser()

#: The op service-account token env the headless drift-sync authenticates with
#: (the token of a 1Password service account). Its presence is the
#: cheapest "this is a haus with 1P wired" signal that never shells out.
_OP_SERVICE_ACCOUNT_ENV = "OP_SERVICE_ACCOUNT_TOKEN"

#: The 1P vault device secrets land in (mirrors the trifecta item naming).
_OP_VAULT = "Sanctum"


@dataclass(frozen=True)
class _TrifectaNames:
    """The (logical_key, op_title, sops_key) a keychain service maps to.

    A pure, deterministic derivation so re-pairing the same device updates the
    same trifecta entry (idempotent) and two different devices never collide.
    """

    logical_key: str
    op_title: str
    sops_key: str


def _trifecta_names_for(kc_service: str) -> _TrifectaNames:
    """Derive stable trifecta names from a keychain service — a pure function.

    ``bell-hub-admin`` → logical/sops ``bell_hub_admin`` (underscored, the
    providers.yaml/SOPS key convention) and 1P title ``Sanctum - Bell Hub Admin``
    (the trifecta item-title convention, ``Sanctum - <Title Case>``). Same service
    → same names (idempotent re-pairing); different service → different names (no
    collision), because the keychain service is itself unique per kind.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", kc_service.lower()).strip("_") or "device"
    title = " ".join(part.capitalize() for part in slug.split("_"))
    return _TrifectaNames(
        logical_key=slug,
        op_title=f"Sanctum - {title}",
        sops_key=slug,
    )


def _haus_trifecta_present() -> bool:
    """True iff this box has the trifecta tooling (op service-account token + SOPS).

    The cheapest, non-blocking haus-fingerprint for the secrets trifecta: a
    1Password service-account token in the environment (how the headless daily
    drift-sync authenticates) AND a ``sops`` binary on PATH
    (the VM-tier encryptor). A stock install has neither, so the mirror
    no-ops there. Reads the env + a PATH lookup only — never runs ``op``/``sops``,
    so it can never hang and never prompts for 1P unlock.
    """
    token = os.environ.get(_OP_SERVICE_ACCOUNT_ENV, "").strip()
    return bool(token) and shutil.which("sops") is not None


def _op_write_item(*, title: str, value: str) -> None:
    """BEST-EFFORT write/update of a 1Password item's credential (real seam).

    Shells out to the headless ``op`` CLI (service-account mode — the token is
    already in the env, asserted by :func:`_haus_trifecta_present`). Edits the
    item's ``credential`` field if it exists, else creates it in the Sanctum vault.
    Module-level so the gate's tests monkeypatch it — NO real ``op`` is run in the
    default suite. Any failure raises (the caller swallows it); the daily
    drift-sync re-pushes from 1P later regardless, so a transient op miss is not
    fatal to custody.

    SECURITY — the credential NEVER rides on argv. A value passed as an
    ``op item ... credential=<value>`` argument is visible to any same-box ``ps``
    for the (sub-second, same-uid) life of the process. Instead we feed ``op`` a
    JSON item template on **stdin**: ``op item create`` reads a piped template via
    the trailing ``-`` sentinel, and ``op item edit`` auto-consumes a piped
    template — so the secret travels only through the child's stdin pipe, never
    the command line. (The ``op read`` existence probe carries only the item REF,
    not the value.) The Keychain write takes its secret from stdin too (see
    :func:`_keychain_write`).
    """
    import json
    import subprocess

    op_bin = shutil.which("op")
    if op_bin is None:  # pragma: no cover - guarded by _haus_trifecta_present upstream
        msg = "op CLI not found on PATH"
        raise LocalError(msg)
    ref = f"op://{_OP_VAULT}/{title}/credential"
    # `op item edit` updates an existing item; if it is absent, create it. We probe
    # existence with `op read` (cheap, service-account mode is sub-second) so we
    # don't depend on edit-vs-create error strings. The ref carries no secret.
    exists = (
        subprocess.run(
            [op_bin, "read", ref],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        ).returncode
        == 0
    )
    # The secret rides ONLY inside this JSON template on stdin — never argv. A
    # single CONCEALED field labelled `credential` keeps `op read
    # op://<vault>/<title>/credential` (the probe above) resolving.
    template = json.dumps(
        {
            "title": title,
            "category": "PASSWORD",
            "fields": [
                {
                    "id": "credential",
                    "type": "CONCEALED",
                    "label": "credential",
                    "value": value,
                }
            ],
        },
        ensure_ascii=False,  # keep non-ASCII secrets literal in the utf-8 stdin stream
    )
    if exists:
        # `op item edit <item>` auto-reads a piped item template from stdin.
        cmd = [op_bin, "item", "edit", title, "--vault", _OP_VAULT]
    else:
        # Trailing `-` tells `op item create` to read the template from stdin.
        cmd = [op_bin, "item", "create", f"--vault={_OP_VAULT}", "-"]
    proc = subprocess.run(
        cmd,
        input=template,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        msg = f"1Password write failed for {title!r}: {proc.stderr.strip() or 'unknown error'}"
        raise LocalError(msg)


def _providers_file() -> Path:
    """Where the daily drift-sync reads its providers.yaml — env override else default."""
    override = os.environ.get(ENV_PROVIDERS_FILE)
    return Path(override).expanduser() if override else _DEFAULT_PROVIDERS_FILE


def _append_sync_mirror(
    *,
    logical_key: str,
    op_title: str,
    sops_key: str,
    kc_service: str,
    path: Path | None = None,
) -> None:
    """Emit/update a ``sync_mirrors`` mapping in providers.yaml — pure read-modify-write.

    Mirrors :func:`set_device_reference`'s atomic YAML write: every sibling section
    is preserved, a ``<file>.bak`` is written first when the file exists, and the
    parent dir is created for a fresh file. The mapping is the exact shape the
    daily drift-sync consumes:
    ``<logical_key>: {op, sops, kc}`` — so once it lands the key is under managed
    cross-tier custody. Re-pairing the same kind UPDATES the existing entry in
    place (keyed by ``logical_key``), never appending a duplicate. NO secret value
    is ever written here — only the names that point the drift-sync at each tier.
    """
    target = path or _providers_file()
    data: dict[str, Any] = {}
    if target.exists():
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    mirrors = data.get("sync_mirrors")
    if not isinstance(mirrors, dict):
        mirrors = data["sync_mirrors"] = {}
    mirrors[logical_key] = {"op": op_title, "sops": sops_key, "kc": kc_service}
    if target.exists():
        backup = target.parent / (target.name + ".bak")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _mirror_to_trifecta(*, service: str, account: str, secret: str) -> None:  # noqa: ARG001
    """BEST-EFFORT mirror of a captured device secret into the 1P/SOPS trifecta.

    A home can keep more copies of a secret (a 1Password item, a SOPS file).
    The Keychain write in
    :func:`store_device_secret` is the GUARANTEED tier, so this whole mirror is
    purely additive. On a stock install (no op service-account token / no
    SOPS — :func:`_haus_trifecta_present` is False) it is a clean NO-OP: keychain
    only, no error, no block. On a full haus it:

    1. writes/updates the 1P item with the captured secret (:func:`_op_write_item`),
    2. emits/updates a ``sync_mirrors`` mapping (:func:`_append_sync_mirror`) so the
       DAILY DRIFT-SYNC owns the heavyweight SOPS/VM propagation thereafter.

    Each sub-step is independently fail-soft: a failing ``op`` write is swallowed
    so the mapping (which hands the key to the drift-sync, which re-pushes from 1P)
    still lands. The whole function never raises out — ``store_device_secret``
    also suppresses, but the internal fail-soft means a transient op error doesn't
    drop the mapping. ``account`` is unused (the trifecta keys off the keychain
    SERVICE, which is unique per device kind).
    """
    if not _haus_trifecta_present():
        return
    names = _trifecta_names_for(service)
    # 1P write is best-effort: the daily drift-sync re-pushes from 1P, so a
    # transient op miss must not abort the mapping emit below.
    with contextlib.suppress(Exception):
        _op_write_item(title=names.op_title, value=secret)
    # The mapping is what hands real cross-tier propagation to the drift-sync; emit
    # it best-effort too (absent providers.yaml dir, read-only fs) so a hiccup here
    # never blocks onboarding.
    with contextlib.suppress(Exception):
        _append_sync_mirror(
            logical_key=names.logical_key,
            op_title=names.op_title,
            sops_key=names.sops_key,
            kc_service=service,
        )


def store_device_secret(*, service: str, account: str, secret: str) -> None:
    """Store a device admin secret: Keychain (guaranteed) + best-effort trifecta.

    Two tiers, in order of guarantee:

    * **Keychain** (:func:`_keychain_write`) — the guaranteed tier on macOS. A
      failure here propagates: a paired device whose password did not land is a
      silent footgun (every later ``connect`` would miss), so it fails loudly.
    * **Trifecta mirror** (:func:`_mirror_to_trifecta`) — BEST-EFFORT. The 1P/SOPS
      tooling is absent on a stock install, so any error here (a missing
      ``op`` binary, an unreachable VM) is SWALLOWED — onboarding must never block
      on the haus tooling being absent. The Keychain copy is enough to drive the
      device.
    """
    _keychain_write(account=account, service=service, value=secret)
    # The mirror is best-effort: the Keychain (guaranteed tier) already holds the
    # secret, so any error here (absent `op`/SOPS, unreachable VM) is SWALLOWED —
    # onboarding must never block on absent 1Password/SOPS haus tooling.
    with contextlib.suppress(Exception):
        _mirror_to_trifecta(service=service, account=account, secret=secret)


# ── Haus hardware auto-detect (haus-scan gate) ────────────────────────
# The haus-scan gate DISCOVERS network gear across the LAN — passive ARP + SSDP
# candidates unioned with the always-known gateway — fingerprints each candidate
# through the device registry, and offers to pair every recognized box INLINE,
# pre-seeded with its DISCOVERED ip (not just the gateway). It reuses the exact
# pairing primitives the network-gear gate uses (store_device_secret →
# _probe_device → set_device_reference), so a device paired here is honest-verified
# (a real read-only auth-probe against its own ip) and persisted identically.
# Fail-open: any discovery failure configures nothing and NEVER blocks onboarding —
# the manual pairing gates remain reachable. Every boundary (discovery, the
# provider resolve, the consent prompt) is a module-level seam the tests replace,
# so no live scan / socket / subprocess runs under pytest.


def _recognize_nothing(ip: str, *, runner: object) -> tuple[str, str, float] | None:
    """A fingerprint that matches nothing — the passive-only (no-consent) scan.

    Consent gates the ACTIVE probes; without it the scan surfaces only the tally of
    unrecognized hosts (via ``discover_haus``), never an authenticated fingerprint of
    a stranger. Matches the ``Fingerprint`` seam shape ``(ip, *, runner)``.
    """
    del ip, runner  # intentionally unused: this fingerprint recognizes nothing
    return None


def _discover_haus_for_onboard(net: _NetContext, *, allow_active: bool) -> HausInventory:
    """Real discovery wiring for the gate (a seam so tests inject an inventory).

    With consent (``allow_active``) it runs the real ARP + SSDP + registry scan;
    without it, a passive-only pass that recognizes nothing but still tallies the
    unrecognized hosts — so a decline probes no stranger yet reports honestly.
    """
    if not allow_active:
        return discover_haus(net, allow_active=False, sources=[], fingerprint=_recognize_nothing)
    # Real ARP/SSDP/httpx scan at the onboard boundary; the pure counting logic is
    # exercised by discover_haus's unit tests.
    return build_default_scan(net)  # pragma: no cover - live network scan


def _consent_active_scan(yes: bool) -> bool:
    """Prompt once for consent to actively fingerprint LAN candidates (skip under --yes)."""
    if yes:
        return False
    return bool(Confirm.ask("  scan the LAN to find your gear (a few gentle probes)?", default=True))


def _provider_for(kind: str, ip: str) -> DeviceProvider:  # pragma: no cover - live registry resolve
    """Resolve the provider for a discovered ``kind`` at ``ip`` (for the auth-probe)."""
    from sanctum_cli.devices import registry

    return registry.resolve(kind, _NetContext(gateway_ip=ip, runner=system.real_runner))


def _run_haus_scan(*, yes: bool) -> bool:
    """Discover haus gear and offer to pair each found device inline.

    Fail-open: a discovery failure configures nothing but never blocks onboarding
    (the manual pairing gates remain reachable). Honest-verify: a device is only
    "paired ✓" after a real auth-probe against its DISCOVERED ip. Interactive by
    design, so ``--yes`` SKIPS it (a scripted run against a closed stdin would hang);
    a passive/declined run probes no stranger. Returns True iff at least one device
    was actually PAIRED, so the recap reads "skipped" rather than a false "paired".
    """
    if yes:
        console.print("  [yellow]skipped[/] — interactive discovery; run 'sanctum onboard' attended.")
        return False

    allow_active = _consent_active_scan(yes)
    net = _net_context()
    try:
        inventory = _discover_haus_for_onboard(net, allow_active=allow_active)
    except Exception:  # discovery is additive; a failed scan must never crash onboarding
        console.print("  [dim]discovery unavailable — continuing to manual pairing.[/]")
        return False

    if not inventory.devices:
        if not allow_active:
            # Declined the LAN scan → we probed nothing (not even the gateway), so
            # don't report the un-probed gateway as an "unrecognized" device.
            console.print("  [dim]scan declined — continuing to manual pairing.[/]")
        else:
            extra = f" ({inventory.unrecognized_count} unrecognized)" if inventory.unrecognized_count else ""
            console.print(f"  [dim]no configurable gear found{extra} — continuing.[/]")
        return False

    console.print(f"  Found {inventory.recognized_count} configurable device(s):")
    for dev in inventory.devices:
        console.print(f"    [bold]{dev.kind}[/] ({dev.brand}) at {dev.ip}")
    if inventory.unrecognized_count:
        console.print(f"    [dim]+ {inventory.unrecognized_count} unrecognized device(s)[/]")

    paired_any = False
    for dev in inventory.devices:
        if not Confirm.ask(f"  pair the {dev.kind} ({dev.brand}) at {dev.ip} now?", default=True):
            console.print(f"  [dim]skipped {dev.kind}[/]")
            continue
        service, account = net_cmd.device_keychain_ref(dev.kind)
        if not service or not account:
            console.print(f"  [yellow]skipped {dev.kind}[/] — no Keychain reference")
            continue
        provider = _provider_for(dev.kind, dev.ip)
        probe_net = _NetContext(gateway_ip=dev.ip, runner=system.real_runner)
        if not _takes_the_password(
            provider, net=probe_net, service=service, account=account, label=dev.kind
        ):
            continue
        set_device_reference(
            kind=dev.kind,
            brand=dev.brand,
            host=dev.ip,  # <-- the DISCOVERED ip, not the gateway
            keychain_service=service,
            keychain_account=account,
        )
        console.print(f"  [green]✓[/] {dev.kind} paired — {dev.brand} at {dev.ip}")
        paired_any = True
    return paired_any


def _run_network_gear(*, yes: bool) -> bool:
    """Network-gear detection + guided pairing gate — additive, fail-closed.

    Returns True iff at least one device was actually PAIRED (a green auth-probe +
    a persisted ``devices.<kind>`` block); returns False when ``--yes`` skips, no
    gear is detected, the operator declines every device, or every probe is
    rejected — so the recap reads "skipped" rather than a false "paired" (design
    spec §2/§11). Runs the registry's read-only detection across the registered
    providers over the current network; for EACH detected kind it offers guided
    pairing that mirrors :func:`_run_firewalla_pairing`: prompt the admin password →
    run a READ-ONLY ``provider.connect()`` auth-probe → on a genuine success write
    the password to the Keychain (the resolved ``(service, account)``) AND persist a
    ``devices.<kind>`` reference block to instance.yaml. A rejected probe (wrong
    password / unreachable box) is surfaced loudly and NOTHING is written —
    because a ``devices`` block pointing at a box you cannot auth to is a false
    "paired" that bites on the first real op. Interactive by design, so ``--yes``
    SKIPS it (prompting a scripted run against a closed stdin would hang), and
    absent gear is silently skipped (haus-aware). The step is non-blocking: the
    backup already succeeded, so a pairing miss never fails the run.
    """
    if yes:
        console.print(
            "  [yellow]skipped[/] — interactive step; run `sanctum onboard` "
            "without --yes to pair your network gear"
        )
        return False

    from sanctum_cli.commands import net as net_cmd

    net = _net_context()
    detected = detect_network_gear(net)
    if not detected:
        console.print(
            "  [dim]no network gear detected — nothing to pair "
            "(re-run `sanctum onboard` after connecting your hub/mesh)[/]"
        )
        return False

    paired_any = False
    label_map = dict(_NETWORK_GEAR_KINDS)
    for kind, provider in detected:
        label = label_map.get(kind, kind)
        console.print(f"  [bold]{label}[/] detected ({provider.brand})")
        if not Confirm.ask(f"  pair the {label} now?", default=True):
            console.print(f"  [dim]skipped {kind} — leave it unpaired for now[/]")
            continue

        service, account = net_cmd.device_keychain_ref(kind)
        if not service or not account:
            console.print(
                f"  [yellow]skipped {kind}[/] — no Keychain (service, account) resolved; "
                f"set devices.{kind}.keychain.* in instance.yaml first"
            )
            continue

        if not _takes_the_password(
            provider, net=net, service=service, account=account, label=label
        ):
            continue

        # Genuine success → persist the devices.<kind> reference block. The secret
        # is already in the Keychain (written above); the block points the provider
        # at that entry on later runs and pins the brand (bypassing a stubbed detect).
        #
        # Pin the CLASS-level brand (``type(provider).brand``), NOT ``provider.brand``.
        # A genuine ``connect()`` in the probe above mutates the INSTANCE brand:
        # SagemcomHubProvider/OrbiProvider._refine_brand rewrite ``self.brand`` to the
        # concrete model (``sagemcom-fast5689``/``orbi-rbr850``). But the registry's
        # ``brand_pin`` path matches against ``cls.brand`` (the constant
        # ``"sagemcom"``/``"orbi"``), so persisting the refined string would make a
        # LATER ``sanctum net hub/orbi`` call's ``registry.resolve(..., brand_pin=...)``
        # raise "no registered provider for pinned brand 'sagemcom-fast5689'". The
        # class attribute is the only value the pin can resolve.
        brand_pin = type(provider).brand
        set_device_reference(
            kind=kind,
            brand=brand_pin,
            host=net.gateway_ip or "",
            keychain_service=service,
            keychain_account=account,
        )
        console.print(f"  [green]✓[/] {label} paired — {brand_pin} ({kind})")
        paired_any = True
    return paired_any


def _takes_the_password(
    provider: DeviceProvider, *, net: NetContext, service: str, account: str, label: str
) -> bool:
    """Ask for the admin password of a device, and keep it only when the device takes it."""
    before = password_on_this_mac(service=service, account=account)
    enter = "enter keeps the one on this Mac" if before else "enter to skip"
    typed = Prompt.ask(
        f"  {label} admin password ({enter})", password=True, default="", show_default=False
    ).strip()
    if not typed and not before:
        console.print(f"  [dim]no password, so {label} is skipped[/]")
        return False
    works = keep_if_it_works(
        provider, net=net, service=service, account=account, before=before, password=typed or before
    )
    if not works:
        stays = "The password on this Mac stays as it is" if before else "Nothing was stored"
        console.print(
            f"  [red]✗[/] {label} not paired — it did not take the password, or it did not answer. "
            f"{stays}. `sanctum onboard` asks again."
        )
    return works


def password_on_this_mac(*, service: str, account: str) -> str:
    """The password of a device in the Keychain. Empty when there is none."""
    try:
        return keychain.read(account=account, service=service)
    except KeychainEntryMissingError:
        return ""


def keep_if_it_works(
    provider: DeviceProvider,
    *,
    net: NetContext,
    service: str,
    account: str,
    before: str,
    password: str,
) -> bool:
    """Try the admin password of a device, and keep it only when the device takes it.

    The providers read the password from the Keychain, so a new one goes in there before the try.
    When the try fails, the password from before comes back: a typo, Enter, or a router that is
    off must not cost the user a password that works. Nothing changes on the device.
    """
    works = False
    try:
        if password != before:
            store_device_secret(service=service, account=account, secret=password)
        works = _probe_device(provider, net=net, account=account, service=service, secret=password)
    finally:  # also when the user stops it with Control-C
        if not works and password != before:
            if before:
                store_device_secret(service=service, account=account, secret=before)
            else:
                _revoke_device_secret(service=service, account=account)
    return works


def _probe_device(
    provider: DeviceProvider,
    *,
    net: NetContext,
    account: str,
    service: str,
    secret: str,
) -> bool:
    """READ-ONLY auth-probe: open an authenticated session, mutate NOTHING.

    Builds Creds under the resolved ``(service, account)`` and calls
    ``provider.connect``. The REAL providers re-read the password from the
    Keychain under that ``(service, account)`` (they ignore ``creds.secret`` by
    design — base.Creds docstring), so the caller MUST have written the password
    to the Keychain before this is called; ``secret`` is still carried on Creds so
    a return-convention / test provider that DOES honor it works too. ``connect``
    opens a session and changes nothing on the box.

    The probe must POSITIVELY verify auth, not merely that connect did not raise.
    "connect did not raise" is a faithful auth oracle ONLY for a fail-closed
    provider (the Sagemcom hub re-raises :class:`DeviceError` on a rejected login).
    It is NOT faithful for a BEST-EFFORT connect: ``OrbiProvider.connect`` tolerates
    a wrong password / unreachable box and returns cleanly (so the build never
    blocks on a live call), so a non-raising Orbi connect would FALSELY read as
    "paired" — persisting a kept Keychain secret + a ``devices.orbi`` block pointing
    at a box you cannot auth to, the exact false "paired" that bites on the first
    real ``sanctum net orbi`` op. So when the provider exposes the optional
    :class:`~sanctum_cli.devices.base.AuthProbeProvider` capability (``auth_ok``),
    we REQUIRE it to confirm the session authenticated; a provider without it falls
    back to the connect-raises convention (its own auth oracle). ``auth_ok`` reads
    the recorded login outcome — no new session, no mutation — so it is safe here.

    Returns True only on a clean connect AND a positive ``auth_ok`` (when offered),
    False on a :class:`~sanctum_cli.errors.LocalError` — the base class of both
    :class:`~sanctum_cli.devices.base.DeviceError` (wrong password / unreachable
    box) AND the Keychain errors a provider's ``keychain.read`` can raise — or on a
    rejected ``auth_ok``, so a rejected probe is reported as a failed pairing rather
    than crashing onboarding. ``disconnect`` is always called so a connected
    provider's transport is released.
    """
    from sanctum_cli.devices.base import AuthProbeProvider, Creds
    from sanctum_cli.errors import LocalError

    creds = Creds(
        host=net.gateway_ip or "",
        username=account,
        secret=secret,
        key_path=None,
        keychain_service=service,
    )
    try:
        provider.connect(creds)
        # Positive auth verification for best-effort-connect brands. A provider
        # whose connect() swallows a rejected login (Orbi) MUST expose auth_ok();
        # require it to confirm the session genuinely authenticated. A fail-closed
        # provider (Sagemcom) omits it — its connect already raised on failure, so
        # reaching here is itself proof of auth.
        if isinstance(provider, AuthProbeProvider) and not provider.auth_ok():
            return False
    except LocalError:
        return False
    finally:
        # Best-effort teardown; a provider that never connected no-ops here. A
        # teardown failure must never mask the probe result.
        with contextlib.suppress(Exception):
            provider.disconnect()
    return True


def _revoke_device_secret(*, service: str, account: str) -> None:
    """Best-effort rollback of a Keychain entry written for a failed pairing.

    Mirrors ``commands.uninstall.revoke_keychain_entry``: deletes the
    generic-password entry so a rejected auth-probe persists NOTHING usable. A
    missing entry or a ``security`` failure is swallowed — this is cleanup on an
    already-failed path and must never itself raise out of onboarding. The seam is
    module-level so tests can stub it without shelling out to ``security``.
    """
    import subprocess

    from sanctum_cli.keychain import SECURITY_BIN

    if not shutil.which(SECURITY_BIN):
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [SECURITY_BIN, "delete-generic-password", "-a", account, "-s", service],
            capture_output=True,
            text=True,
            check=False,
        )


def _run_canary() -> CanaryOutcome:
    """Lightweight canary — restore ~/.zshrc, sha256-diff against live.

    Returns the honest :class:`CanaryOutcome` for EVERY path so the orchestrator can
    thread it into the recap + green-check instead of declaring a blanket "verified":

    * SKIPPED — no configured repo, no ``~/.zshrc``, or the restored file is absent.
    * FAILED — restic restore errored, or the restored bytes don't match live (a real
      backup-integrity problem the operator must see).
    * VERIFIED — the round-trip succeeded.

    NON-BLOCKING: this never raises; onboarding continues regardless of the outcome.
    """
    import hashlib
    import subprocess
    import tempfile
    from pathlib import Path

    cfg = config.load()
    cb = cfg.cli.cloud_backup
    if cb is None or cb.primary is None:
        console.print(
            "  [yellow]skipped[/] — no cloud_backup.primary; canary needs a configured repo"
        )
        return CanaryOutcome.SKIPPED
    probe = Path("~/.zshrc").expanduser()
    if not probe.exists():
        console.print("  [yellow]skipped[/] — no ~/.zshrc on this host; nothing to round-trip")
        return CanaryOutcome.SKIPPED
    live_sha = hashlib.sha256(probe.read_bytes()).hexdigest()
    console.print(f"  live ~/.zshrc sha256={live_sha[:16]}…")

    from sanctum_cli.restic import restic_env_for_repo

    try:
        env = restic_env_for_repo(cb.primary)
    except LocalError as exc:
        console.print(f"  [red]✗[/] keychain unavailable: {exc.message[:160]}")
        return CanaryOutcome.FAILED
    with tempfile.TemporaryDirectory(prefix="sanctum-onboard-canary-") as tmp:
        try:
            proc = subprocess.run(
                [
                    "restic",
                    *address_for(cb.primary.repo),
                    "restore",
                    "latest",
                    "--target",
                    tmp,
                    "--include",
                    str(probe),
                    "--no-lock",
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            console.print("  [red]✗[/] restic restore did not end within 120 seconds")
            return CanaryOutcome.FAILED
        if proc.returncode != 0:
            said = config.redact_password(proc.stderr.strip())[:160]
            console.print(f"  [red]✗[/] restic restore failed: {said}")
            return CanaryOutcome.FAILED
        restored = Path(tmp) / probe.relative_to(probe.anchor)
        if not restored.exists():
            console.print(f"  [yellow]skipped[/] — restored file not found at {restored}")
            return CanaryOutcome.SKIPPED
        restored_sha = hashlib.sha256(restored.read_bytes()).hexdigest()
        if restored_sha == live_sha:
            console.print("  [green]✓[/] canary survived round-trip")
            return CanaryOutcome.VERIFIED
        console.print(
            f"  [red]✗[/] canary diff: live={live_sha[:16]} != restored={restored_sha[:16]}"
        )
        return CanaryOutcome.FAILED
