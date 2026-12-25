"""Sanctum Tailnet — the pure half of the ``sanctum tailnet doctor`` roll-up.

``sanctum tailnet doctor`` collapses "is the tailnet actually usable?" into ONE
read-only pane. This module is the *pure* assembler + classifiers: given the
already-probed subsystem values — never-strand spine, peer reachability, API
credential health, ACL drift, and trifecta custody — it maps them onto per-row
statuses plus a single OVERALL verdict. All impure probing (ifconfig, the
``tailscale`` CLI, TCP connects, the Tailscale API, the keychain) lives in the
thin handler in ``commands.tailnet``, each behind a seam the tests patch.

The reachability classifier names one failure that is easy to misread:
a disco ``tailscale ping`` succeeds but every TCP port is *filtered* — which is an
**ACL gap** (no ``sanctum-host → sanctum-admin`` rule), NOT a dead sshd. Naming
that distinction in a pure, unit-tested function is the whole point.

Verdict doctrine mirrors ``net.status``: DOWN dominates → DEGRADED, else any
ATTENTION → ATTENTION, else GREEN. UNKNOWN rows are fail-open (an unread probe is
never proof of an outage), so a single flaky probe can't false-alarm the pane.
What nobody ever set up is NOT SET UP, which is no fault either: Sanctum works
without Tailscale. What somebody set up and what is away stays DOWN.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sanctum_cli.net.status import RowStatus, StatusReport, StatusRow

if TYPE_CHECKING:
    from collections.abc import Mapping

# ── probe value objects (produced by the impure seams in commands.tailnet) ───


@dataclass(frozen=True)
class SpineState:
    """Is this node on the tailnet, and what is its MagicDNS suffix?

    ``on_tailnet`` comes from a 100.64.0.0/10 inet on any interface (ip-allow: IANA CGNAT range — Tailscale's fixed address space, a docstring fact, not an endpoint)
    (``heal._spine_from_ifconfig``); ``suffix`` is the per-operator MagicDNS
    suffix (``tailXXXX.ts.net``) or ``""`` when unknown — never a hardcoded one.
    ``program`` is False when Tailscale itself is not on this Mac, and ``set_up`` is
    False when nothing else on it counts on a tailnet either.
    """

    on_tailnet: bool
    suffix: str
    program: bool = True
    set_up: bool = True


@dataclass(frozen=True)
class PeerReach:
    """Reachability of a named peer. ``ping_ok`` is a Tailscale disco ping (the
    overlay is up end-to-end); ``tcp22_open`` is a raw TCP connect to :22 (the ACL
    actually permits the port). Either ``None`` means that leg was not probed."""

    peer: str
    ping_ok: bool | None
    tcp22_open: bool | None


@dataclass(frozen=True)
class CredState:
    """Tailscale API credential health. ``http_code`` is the status of a
    ``GET /api/v2/tailnet/-/acl`` probe: 200 valid, 401/403 rejected, 0 could not
    authenticate/reach, ``None`` not probed. ``source`` labels where the token came
    from (keychain oauth / keychain api-key / env / none). ``made`` is False when
    nobody ever made a credential. ``locked`` holds the words for a locked Keychain,
    which says nothing about the credential in it."""

    http_code: int | None
    source: str
    made: bool = True
    locked: str = ""


@dataclass(frozen=True)
class AclDrift:
    """Does the live tailnet ACL match the local ``acl.hujson``? ``in_sync`` is
    ``None`` when the comparison could not be made (no cred / read failure)."""

    in_sync: bool | None
    summary: str


@dataclass(frozen=True)
class TrifectaState:
    """Which custody legs hold the Tailscale OAuth credential. ``keychain`` is the
    guaranteed tier ``apply``/``doctor`` actually read; ``onepassword`` is ``None``
    when not probed (best-effort); ``providers_row`` is whether a live
    ``sync_mirrors`` row points the daily drift-sync at the cred."""

    keychain: bool
    onepassword: bool | None
    providers_row: bool


@dataclass(frozen=True)
class DaemonSkewState:
    """Comparison between on-disk ``tailscale`` CLI version and the running
    ``tailscaled`` daemon version (from ``tailscale status --json`` ``.Version``).

    On macOS, ``brew upgrade tailscale`` swaps ``/opt/homebrew/bin/tailscaled`` on
    disk while ``launchd`` keeps the old daemon running and caches its CDHash in
    the in-memory Launch Constraint (``LWCR``) table — so ``launchctl kickstart -k``
    fails with ``OS_REASON_CODESIGNING``. Realignment requires ``bootout`` +
    ``bootstrap``.
    """

    cli_version: str
    daemon_version: str


LWCR_REALIGN_CMD = (
    "sudo launchctl bootout system/com.tailscale.tailscaled && "
    "sudo launchctl bootstrap system /Library/LaunchDaemons/com.tailscale.tailscaled.plist"
)


def classify_daemon_skew(cli_version: str | None, daemon_version: str | None) -> tuple[RowStatus, str]:
    """Map ``(cli_version, daemon_version)`` into a row status + remediation detail."""
    cli = (cli_version or "").strip().split("-")[0]
    daemon = (daemon_version or "").strip().split("-")[0]
    if not cli or not daemon:
        return RowStatus.UNKNOWN, "version probe unavailable"
    if cli == daemon:
        return RowStatus.OK, f"CLI and running daemon aligned ({cli})"
    return (
        RowStatus.ATTENTION,
        f"CLI {cli} != running daemon {daemon} — realign via: {LWCR_REALIGN_CMD}",
    )


# ── post-quantum handshake per peer ──────────────────────────────────────────

# Tailscale 1.106 added a post-quantum hybrid to the WireGuard handshake. Two nodes
# use it only when BOTH run 1.106 or later, so one stale peer keeps its own tunnels
# classical while the rest of the tailnet has moved on.
PQ_HANDSHAKE_MIN_VERSION = (1, 106)

# ``tailscale status --json`` reports, per peer, the handshake its tunnel last
# negotiated: "wg-v1-ts-pqh-v1" for the hybrid, "wg-v1" for classical WireGuard, and
# nothing until the two nodes have actually exchanged one.
_PQ_PROTOCOL_MARK = "pqh"


@dataclass(frozen=True)
class PeerHandshakes:
    """Tailnet peers sorted by the handshake their tunnel last negotiated.

    ``classical`` entries carry the reported protocol, ``"name (wg-v1)"``, so an
    unknown future protocol is shown as what it is instead of being guessed at.
    ``unmeasured`` peers have no handshake on record: idle, offline, or never
    contacted. ``probeable`` is the online subset of those, worth one tunnel ping.
    """

    backend_state: str
    local_version: str
    hybrid: tuple[str, ...]
    classical: tuple[str, ...]
    unmeasured: tuple[str, ...]
    probeable: tuple[str, ...]

    @property
    def measured(self) -> int:
        return len(self.hybrid) + len(self.classical)

    @property
    def local_predates_hybrid(self) -> bool:
        """True only when this node's own Tailscale is known to be older than 1.106.

        An unreadable version is not evidence of an old one, so it answers False.
        """
        local = version_tuple(self.local_version)
        return bool(local) and local < PQ_HANDSHAKE_MIN_VERSION


def version_tuple(text: str | None) -> tuple[int, ...]:
    """``"1.106.4-t495fc46e0"`` → ``(1, 106, 4)``; anything unparsable → ``()``."""
    head = (text or "").strip().split("-")[0]
    parts: list[int] = []
    for piece in head.split("."):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


def _peer_stem(node: Mapping[str, Any]) -> str:
    dns = str(node.get("DNSName") or "").strip().rstrip(".")
    stem = dns.split(".")[0] if dns else str(node.get("HostName") or "").strip()
    return stem or "unknown-peer"


def classify_peer_handshakes(status: Mapping[str, Any]) -> PeerHandshakes:
    """Sort the peers of a parsed ``tailscale status --json`` by handshake type.

    Pure: it reads what the local daemon already knows and contacts nobody. A peer
    whose ``Protocol`` is empty is *unmeasured*, never assumed safe or unsafe.
    """
    peers = status.get("Peer")
    hybrid: list[str] = []
    classical: list[str] = []
    unmeasured: list[str] = []
    probeable: list[str] = []
    for node in (peers.values() if isinstance(peers, dict) else []):
        if not isinstance(node, dict):
            continue
        name = _peer_stem(node)
        protocol = str(node.get("Protocol") or "").strip()
        if not protocol:
            unmeasured.append(name)
            if node.get("Online"):
                probeable.append(name)
        elif _PQ_PROTOCOL_MARK in protocol:
            hybrid.append(name)
        else:
            classical.append(f"{name} ({protocol})")
    return PeerHandshakes(
        backend_state=str(status.get("BackendState") or ""),
        local_version=str(status.get("Version") or ""),
        hybrid=tuple(sorted(hybrid)),
        classical=tuple(sorted(classical)),
        unmeasured=tuple(sorted(unmeasured)),
        probeable=tuple(sorted(probeable)),
    )


# ── pure classifiers (individually unit-tested) ──────────────────────────────


def classify_reachability(ping_ok: bool | None, tcp22_open: bool | None) -> tuple[RowStatus, str]:
    """Map (disco-ping, TCP:22) into a row status + human detail.

    The load-bearing case: ping OK **and** :22 filtered ⇒ the overlay is healthy
    but the policy blocks the port — an ACL gap, not a dead host. That is the exact
    miss this toolkit exists to name, so it gets its own explicit branch + message.
    """
    if tcp22_open:
        return RowStatus.OK, "SSH :22 reachable"
    if ping_ok and tcp22_open is False:
        return (
            RowStatus.DOWN,
            "disco ping OK but TCP :22 filtered — ACL gap "
            "(no sanctum-host → sanctum-admin:22 rule); run: sanctum tailnet apply",
        )
    if ping_ok is False and tcp22_open is False:
        return RowStatus.DOWN, "peer unreachable (no disco ping, :22 filtered)"
    if tcp22_open is False:
        # :22 closed, disco ping not probed — reachable-but-blocked can't be told
        # apart from down, so report the honest observable: the port is closed.
        return RowStatus.DOWN, "SSH :22 not reachable"
    return RowStatus.UNKNOWN, "probe unavailable"


def classify_cred(http_code: int | None) -> tuple[RowStatus, str]:
    """Map a ``GET /acl`` HTTP status into a credential row status + detail."""
    if http_code is None:
        return RowStatus.UNKNOWN, "probe unavailable"
    if http_code == 200:
        return RowStatus.OK, "valid (GET /acl → 200)"
    if http_code in (401, 403):
        return RowStatus.DOWN, f"rejected ({http_code}) — run: sanctum tailnet creds"
    if http_code == 0:
        return RowStatus.DOWN, "no working credential (could not authenticate)"
    return RowStatus.ATTENTION, f"unexpected API status {http_code}"


_COMMENT_RE = re.compile(r"//[^\n]*")


def _normalize_hujson(text: str) -> str:
    """Strip ``//`` line comments, all whitespace, and hujson trailing commas so two
    hujson texts that differ only in comments/formatting compare equal. A heuristic
    (not a parse) — enough for an advisory drift row, and it never raises.

    Trailing commas matter: the local ``acl.hujson`` is hujson (``[],``) but
    Tailscale's ``GET /acl`` returns strict JSON (``[]``), so without this every
    comparison would falsely report drift. After whitespace removal a ``,}`` / ``,]``
    can only be a trailing comma, so collapsing them is safe.
    """
    compact = "".join(_COMMENT_RE.sub("", text).split())
    return compact.replace(",}", "}").replace(",]", "]")


def diff_acl(local_text: str, live_text: str) -> AclDrift:
    """Advisory drift check: is the live ACL the same policy as local ``acl.hujson``?

    Comment- and whitespace-insensitive (the live copy is re-serialized by
    Tailscale, so byte equality never holds). Equal-after-normalize ⇒ in sync.
    """
    if _normalize_hujson(local_text) == _normalize_hujson(live_text):
        return AclDrift(in_sync=True, summary="live ACL matches local acl.hujson")
    return AclDrift(
        in_sync=False,
        summary="live ACL differs from local acl.hujson — run: sanctum tailnet apply",
    )


# ── row mappers + report assembler (mirror net.status) ───────────────────────


def _spine_row(spine: SpineState | None) -> StatusRow:
    if spine is None:
        return StatusRow("Tailnet", RowStatus.UNKNOWN, "probe unavailable")
    if spine.on_tailnet:
        suffix = f" · {spine.suffix}" if spine.suffix else ""
        return StatusRow("Tailnet", RowStatus.OK, f"joined{suffix}")
    if not spine.set_up:
        return StatusRow(
            "Tailnet",
            RowStatus.NOT_SET_UP,
            "no Tailscale found on this Mac. Sanctum works without it. "
            "To set it up, run: sanctum setup",
        )
    if not spine.program:
        return StatusRow(
            "Tailnet",
            RowStatus.DOWN,
            "not on the tailnet, and no Tailscale found on this Mac. "
            "To install it, run: sanctum setup",
        )
    return StatusRow("Tailnet", RowStatus.DOWN, "not on the tailnet — run: sudo tailscale up")


def _peer_row(peer: PeerReach | None) -> StatusRow:
    if peer is None:
        return StatusRow("Peer reach", RowStatus.UNKNOWN, "probe unavailable")
    status, detail = classify_reachability(peer.ping_ok, peer.tcp22_open)
    return StatusRow(f"Peer {peer.peer}", status, detail)


def _cred_row(cred: CredState | None) -> StatusRow:
    if cred is None:
        return StatusRow("API credential", RowStatus.UNKNOWN, "probe unavailable")
    if not cred.made:
        return StatusRow(
            "API credential",
            RowStatus.NOT_SET_UP,
            "only `sanctum tailnet apply` needs one. To make it, run: sanctum tailnet creds",
        )
    if cred.locked:
        return StatusRow("API credential", RowStatus.UNKNOWN, cred.locked)
    status, detail = classify_cred(cred.http_code)
    return StatusRow("API credential", status, f"{detail} [{cred.source}]")


def _drift_row(drift: AclDrift | None) -> StatusRow:
    if drift is None:
        return StatusRow("ACL drift", RowStatus.UNKNOWN, "probe unavailable")
    if drift.in_sync is None:
        return StatusRow("ACL drift", RowStatus.UNKNOWN, drift.summary)
    return StatusRow(
        "ACL drift", RowStatus.OK if drift.in_sync else RowStatus.ATTENTION, drift.summary
    )


def _trifecta_row(trifecta: TrifectaState | None, cred: CredState | None) -> StatusRow:
    if trifecta is None:
        return StatusRow("Key storage", RowStatus.UNKNOWN, "probe unavailable")
    if cred is not None and not cred.made:
        return StatusRow("Key storage", RowStatus.NOT_SET_UP, "there is no credential to keep")
    legs = ["keychain ✓" if trifecta.keychain else "keychain ✗"]
    if trifecta.onepassword is not None:
        legs.append("1P ✓" if trifecta.onepassword else "1P ✗")
    legs.append("providers.yaml ✓" if trifecta.providers_row else "providers.yaml ✗")
    detail = " · ".join(legs)
    # The keychain leg is the guaranteed tier apply/doctor read; its absence is the
    # actionable one (the 1Password and SOPS copies are optional).
    if not trifecta.keychain:
        return StatusRow("Key storage", RowStatus.ATTENTION, f"{detail}. Run: sanctum tailnet creds")
    return StatusRow("Key storage", RowStatus.OK, detail)


def _needs_tailscale(label: str) -> StatusRow:
    return StatusRow(label, RowStatus.NOT_SET_UP, "needs Tailscale")


def build_tailnet_report(
    *,
    spine: SpineState | None,
    peer: PeerReach | None,
    cred: CredState | None,
    drift: AclDrift | None,
    trifecta: TrifectaState | None,
) -> StatusReport:
    """PURE: assemble the five subsystem inputs into a roll-up + OVERALL verdict.

    Each ``None`` input marks a failed probe → UNKNOWN row (fail-open; the pane
    never crashes). Verdict: any DOWN → DEGRADED, else any ATTENTION → ATTENTION,
    else NOT SET UP on a Mac that never had a tailnet, else GREEN. UNKNOWN never
    moves the verdict.
    """
    no_tailnet = spine is not None and not spine.set_up
    if no_tailnet:
        rows = (
            _spine_row(spine),
            # The user can name a peer, and that is a question about this one.
            _peer_row(peer) if peer else _needs_tailscale("Peer reach"),
            _needs_tailscale("API credential"),
            _needs_tailscale("ACL drift"),
            _needs_tailscale("Key storage"),
        )
    else:
        rows = (
            _spine_row(spine),
            _peer_row(peer),
            _cred_row(cred),
            _drift_row(drift),
            _trifecta_row(trifecta, cred),
        )
    statuses = {row.status for row in rows}
    if RowStatus.DOWN in statuses:
        overall = "DEGRADED"
    elif RowStatus.ATTENTION in statuses:
        overall = "ATTENTION"
    elif no_tailnet:
        overall = "NOT SET UP"
    else:
        overall = "GREEN"
    return StatusReport(rows=rows, overall=overall)
