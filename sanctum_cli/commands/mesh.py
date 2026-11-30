"""``sanctum mesh`` — join the open Sanctum mesh, then pull + seed champions.

Four subcommands, mirroring the ``sanctum net`` guided/reversible shape:

* ``join``   — ensure Tailscale-on-box is up, mint the mesh identity (if absent),
               register with the discovery tracker, and print an HONEST recap:
               ``joined ✓`` derives from a real ``tailscale status`` read AND a
               real tracker ack — never assumed.
* ``status`` — this node's identity fingerprint + N discovered peers + M
               champions available to pull.
* ``pull``   — find a champion by content hash and run the ``adopt`` pipeline
               (hash → signature → eval → sandbox → promote); a rejected champion
               leaves the local one authoritative.
* ``seed``   — sign + announce a local champion to the mesh, iff it beats the
               local baseline (the mirror of ``adopt``'s eval gate).
* ``send``   — sign a file and serve it until the peer fetches the ticket.
* ``receive``— fetch a ticket, check the signature and the hash, save the file.
               A file parcel never enters the champion eval or the sandbox.

Every external dependency is an injected seam behind a module-level builder
(:func:`_build_command_runner` / :func:`_build_identity_store` /
:func:`_build_directory` / :func:`_build_adopt_seams`), so the whole CLI is
unit-tested with fakes and touches no live tailnet / tracker / VM. The real
composite SLH-DSA signer (legacy Ed25519 still verifies), HTTP tracker,
autoresearch eval-gate, and
VM-air-gap sandbox adapters are wired into those builders here (Task 8); the
pure orchestration and honest-verify proven with fakes stay unchanged behind
them.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Protocol

import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.text import Text

from sanctum_cli import config
from sanctum_cli.errors import ConfigError, ExitCode, LocalError, SanctumError, UserError
from sanctum_cli.mesh.adapters import (
    AutoresearchEvalGate,
    BoundManifestVerifier,
    LocalArtifactStore,
    VmAirgapSandbox,
    default_mesh_signer,
    make_promote,
    mlx_eval_runner,
    vm_airgap_runner,
)
from sanctum_cli.mesh.files import (
    ParcelServer,
    build_file_parcel,
    encode_ticket,
    receive_parcel,
    serve_until_stopped,
    tailscale_ipv4,
)
from sanctum_cli.mesh.identity import MeshIdentityStore
from sanctum_cli.mesh.seed import seed as seed_local
from sanctum_cli.mesh.tracker import CommunityOutcome, HttpTrackerTransport
from sanctum_cli.mesh.types import (
    ArtifactKind,
    MeshAnalyticsSummary,
    NodeMacroMetrics,
    Verdict,
)
from sanctum_cli.mesh.verify import adopt

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sanctum_cli.mesh.adapters import SandboxProbe, VmRunner
    from sanctum_cli.mesh.identity import LoadedIdentity
    from sanctum_cli.mesh.types import ArtifactRef, ChampionManifest, MeshIdentity
    from sanctum_cli.mesh.verify import EvalGate, ManifestVerifier, Sandbox

__all__ = [
    "AdoptSeams",
    "JoinReport",
    "MeshDirectory",
    "StatusReport",
    "TailnetStatus",
    "fingerprint",
    "join_mesh",
    "mesh_analytics_summary",
    "mesh_app",
    "mesh_status",
    "pull_champion",
    "read_tailnet",
    "seed_champion",
]

CommandRunner = Callable[[list[str]], str]
"""A thin subprocess seam (argv → stdout) so the tailscale reads are testable."""

_TS_BINARY = "tailscale"
_DEFAULT_BASELINE = 0.881
_DEFAULT_BASELINE_METRIC = "tiered"
_DEFAULT_TRACKER_URL = "http://127.0.0.1:8765"

console = Console()
err_console = Console(stderr=True)
mesh_app = typer.Typer(help="Join the open Sanctum mesh; pull and seed council champions.")


# ─── injected seams ──────────────────────────────────────────────────────


class MeshDirectory(Protocol):
    """The discovery/tracker surface the ``sanctum mesh`` CLI consumes.

    A superset of the Task-4 :class:`~sanctum_cli.mesh.discovery.Discovery` shape
    (``announce`` / ``find`` / ``peers``) plus the two node-level operations the
    bootstrap needs: ``register`` (join advertises this node + its addr and returns
    the tracker's ack — the real outcome behind the "registered ✓") and ``catalog``
    (status enumerates the champions currently advertised). Task 8's HTTP-tracker
    adapter implements this; unit tests inject a recording fake.
    """

    def register(self, identity: MeshIdentity, addr: str) -> bool:
        """Advertise ``identity`` at ``addr``; return the tracker's ack."""
        ...

    def peers(self) -> list[str]:
        """Return the addresses of currently-known mesh peers."""
        ...

    def catalog(self) -> list[ChampionManifest]:
        """Return the champion manifests currently advertised on the mesh."""
        ...

    def announce(self, manifest: ChampionManifest, addr: str) -> None:
        """Advertise that ``addr`` seeds the artifact described by ``manifest``."""
        ...

    def find(self, content_hash: str) -> ArtifactRef | None:
        """Return the seeders + manifest for ``content_hash``, or ``None``."""
        ...

    def community(self, pubkey: str, ts: str, signature: str) -> CommunityOutcome:
        """Vend the Signal community invite iff ``pubkey`` proves it seeded ≥ 1 champion.

        The caller signs a fresh ``community-request:<pubkey>:<ts>`` challenge; the
        tracker verifies ownership + freshness + contribution and returns a typed
        :class:`~sanctum_cli.mesh.tracker.CommunityOutcome` (the invite on ``ok``,
        else an honest refusal). Task 8's HTTP-tracker adapter implements this.
        """
        ...

    def pulse(self, metrics: NodeMacroMetrics) -> bool:
        """Post anonymized node macro metrics pulse to the tracker."""
        ...

    def analytics(self) -> MeshAnalyticsSummary:
        """Fetch collective swarm macro analytics from the tracker."""
        ...


@dataclass(frozen=True)
class AdoptSeams:
    """The four seams :func:`pull_champion` threads into the ``adopt`` pipeline.

    Bundled so the ``pull`` command has a single builder/monkeypatch point. The
    real adapters (a hash+signature verifier bound to the downloaded artifact, the
    autoresearch eval gate, the VM air-gap sandbox, and the local-champion promote)
    are assembled in Task 8; unit tests inject fakes.
    """

    verifier: ManifestVerifier
    eval_gate: EvalGate
    sandbox: Sandbox
    promote: Callable[[ArtifactRef], None]


# ─── pure helpers (honest-verify primitives) ─────────────────────────────


@dataclass(frozen=True)
class TailnetStatus:
    """The slice of ``tailscale status`` the mesh needs: is it up + our addr."""

    up: bool
    self_addr: str | None


def read_tailnet(run: CommandRunner) -> TailnetStatus:
    """Read the live tailnet state behind an injected runner (a single shell-out).

    Parses ``tailscale status --json``: ``up`` is True only when the backend
    reports ``Running`` (logged-in AND connected), and ``self_addr`` is this
    node's first Tailscale IP. Any exec/parse failure degrades to
    ``TailnetStatus(up=False, self_addr=None)`` — the mesh never claims a tailnet
    it could not actually observe.
    """
    raw = run([_TS_BINARY, "status", "--json"])
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return TailnetStatus(up=False, self_addr=None)
    if not isinstance(data, dict):
        return TailnetStatus(up=False, self_addr=None)
    up = data.get("BackendState") == "Running"
    self_addr: str | None = None
    self_node = data.get("Self")
    if isinstance(self_node, dict):
        ips = self_node.get("TailscaleIPs")
        if isinstance(ips, list) and ips and isinstance(ips[0], str):
            self_addr = ips[0]
    return TailnetStatus(up=up, self_addr=self_addr)


_HAUS_TAGS = frozenset({"tag:sanctum-admin", "tag:sanctum-host", "tag:sanctum-mobile"})
_TRIBE_TAG = "tag:sanctum-tribe"


def read_self_tags(run: CommandRunner) -> list[str]:
    """Tags on this node, from the same ``tailscale status --json`` read.

    An unreadable status is an empty list. The haus guard uses that empty list
    as "not a haus node", so a friend's first join is allowed.
    """
    raw = run([_TS_BINARY, "status", "--json"])
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    self_node = data.get("Self")
    if not isinstance(self_node, dict):
        return []
    tags = self_node.get("Tags")
    if not isinstance(tags, list):
        return []
    return [tag for tag in tags if isinstance(tag, str)]


def validate_tribe_key(auth_key: str) -> str:
    """Validate a Tailscale tribe auth key (``tskey-auth-`` prefix, no control chars)."""
    key = auth_key.strip()
    if (
        not key
        or any(ch in key for ch in ("\r", "\n", "\0"))
        or not key.startswith("tskey-auth-")
    ):
        raise UserError(
            "that is not a tribe auth key",
            fix="use the one-time key the operator sent, it starts with tskey-auth-",
        )
    return key


def _normalize_tribe_hostname(hostname: str) -> str:
    host = hostname.strip().lower().replace("'", "").replace(" ", "-")
    if not host or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in host):
        raise UserError(
            f"bad tribe hostname {hostname!r}",
            fix="letters, numbers, and dashes only",
        )
    return host


def tribe_up_argv(auth_key_file: Path, hostname: str) -> list[str]:
    """The exact ``tailscale up`` a friend runs to enter the trusted tribe.

    Uses ``--auth-key file:<path>`` so the raw auth key never enters process
    ``argv``. A haus node must not run this: that would trade its admin tag
    for the tribe tag.
    """
    host = _normalize_tribe_hostname(hostname)
    return [
        _TS_BINARY,
        "up",
        "--auth-key",
        f"file:{auth_key_file}",
        "--advertise-tags",
        _TRIBE_TAG,
        "--hostname",
        host,
    ]


def guard_tribe_join(tags: list[str]) -> None:
    """Refuse to move a haus node onto the tribe tag."""
    blocked = sorted(_HAUS_TAGS.intersection(tags))
    if blocked:
        raise UserError(
            "this Mac is a haus node (" + ", ".join(blocked) + ")",
            fix="run sanctum mesh join --tribe on the friend's Mac, not this one",
        )


def fingerprint(pubkey: str) -> str:
    """A short, stable, quotable id for a mesh public key.

    Composite SLH-DSA keys are labeled ``slh-dsa:``. Keys minted before that
    default keep the historical ``mldsa:`` label. Both are the first 16 hex
    chars of SHA-256 over the public key string, never the key itself.
    """
    digest = hashlib.sha256(pubkey.encode("utf-8")).hexdigest()[:16]
    if pubkey.startswith("ed25519+slh-dsa-sha2-128s:"):
        return "slh-dsa:" + digest
    return "mldsa:" + digest


# ─── reports (structured, honest outcomes) ───────────────────────────────


@dataclass(frozen=True)
class JoinReport:
    """The structured outcome of ``mesh join`` — every field a real observation."""

    tailnet_up: bool
    identity_fingerprint: str
    addr: str | None
    registered: bool
    peers: list[str]
    champions: list[str]

    @property
    def joined(self) -> bool:
        """Honest-verify: joined only when the tailnet is up AND the tracker ack'd."""
        return self.tailnet_up and self.registered


@dataclass(frozen=True)
class StatusReport:
    """The structured outcome of ``mesh status``."""

    identity_fingerprint: str | None
    peers: list[str]
    champions: list[str]
    contributor: bool = False


# ─── core orchestration (seams injected; no live boundary) ───────────────


def join_mesh(
    *,
    store: MeshIdentityStore,
    directory: MeshDirectory,
    run: CommandRunner,
    label: str,
    require_tracker: bool = True,
) -> JoinReport:
    """Bring the node onto the mesh: tailnet check → mint identity → register.

    The identity is minted (once) via ``store.ensure``. Registration is attempted
    ONLY when the tailnet is really up AND we resolved a self address — a node with
    no reachable address has nothing meaningful to advertise, so we never fake a
    ``registered ✓``. Peer + champion counts are the directory's real answers.
    """
    status = read_tailnet(run)
    identity = store.ensure(label)
    addr = status.self_addr
    registered = False
    peers: list[str] = []
    champions: list[str] = []
    if status.up and addr is not None:
        try:
            registered = directory.register(identity.identity, addr)
            # Reach the tracker for peers/champions ONLY once the tailnet is really up —
            # otherwise a "tailnet down" (the actionable problem) would be masked behind
            # a tracker-unreachable error from these two calls.
            peers = directory.peers()
            champions = [m.content_hash for m in directory.catalog()]
        except SanctumError:
            if require_tracker:
                raise
            registered = False
    return JoinReport(
        tailnet_up=status.up,
        identity_fingerprint=fingerprint(identity.pubkey),
        addr=addr,
        registered=registered,
        peers=peers,
        champions=champions,
    )


def mesh_status(*, store: MeshIdentityStore, directory: MeshDirectory, label: str) -> StatusReport:
    """Read-only snapshot: identity fingerprint (if minted) + peers + champions.

    Deliberately does NOT mint: the fingerprint is shown only when an identity
    already exists on disk, so ``status`` never has the side effect of joining.
    """
    fp: str | None = None
    pubkey: str | None = None
    if store.identity_file.exists():
        # ``ensure`` loads (never mints) when the file exists — the label is ignored.
        pubkey = store.ensure(label).pubkey
        fp = fingerprint(pubkey)
    catalog = directory.catalog()
    # A soft "you're a contributor" hint only when this node's own pubkey is a
    # producer in the live catalog — best-effort, derived from a real read, never
    # a self-attested claim (mirrors the tracker's has_seeded gate).
    contributor = pubkey is not None and any(m.producer_pubkey == pubkey for m in catalog)
    return StatusReport(
        identity_fingerprint=fp,
        peers=directory.peers(),
        champions=[m.content_hash for m in catalog],
        contributor=contributor,
    )


def pull_champion(
    content_hash: str,
    *,
    directory: MeshDirectory,
    seams: AdoptSeams,
    baseline: float,
) -> Verdict:
    """Find ``content_hash`` on the mesh and run the ``adopt`` trust pipeline.

    A discovery miss is its own verdict (``stage="discovery"``, not promoted) so a
    typo'd hash is distinguishable from a gate rejection; otherwise the located
    :class:`~sanctum_cli.mesh.types.ArtifactRef` is handed to
    :func:`~sanctum_cli.mesh.verify.adopt`, which keeps the local champion
    authoritative on any failure.
    """
    ref = directory.find(content_hash)
    if ref is None:
        return Verdict(
            promoted=False,
            reason=f"no seeder found for {content_hash}",
            stage="discovery",
        )
    return adopt(
        ref,
        verify_manifest=seams.verifier,
        eval_gate=seams.eval_gate,
        sandbox=seams.sandbox,
        promote=seams.promote,
        baseline=baseline,
    )


def seed_champion(
    champion_dir: Path,
    *,
    identity: LoadedIdentity,
    directory: MeshDirectory,
    addr: str,
    base_model: str,
    eval_scores: Mapping[str, float],
    baseline_scores: Mapping[str, float],
    kind: ArtifactKind = ArtifactKind.LORA_ADAPTER,
) -> ChampionManifest | None:
    """Sign + announce ``champion_dir`` iff it beats the local baseline.

    A thin CLI-side wrapper over :func:`sanctum_cli.mesh.seed.seed`; returns the
    signed manifest that was announced, or ``None`` when the champion did not clear
    the baseline (nothing announced).
    """
    return seed_local(
        champion_dir,
        identity=identity,
        discovery=directory,
        addr=addr,
        base_model=base_model,
        eval_scores=eval_scores,
        baseline_scores=baseline_scores,
        kind=kind,
    )


# ─── config-first resolution + persistence ───────────────────────────────


def _resolve_label() -> str:
    """The node's mesh label: ``mesh.label`` → instance slug → a safe default."""
    label = config.instance_value("mesh.label")
    if isinstance(label, str) and label.strip():
        return label.strip()
    slug = config.instance_value("instance.slug")
    if isinstance(slug, str) and slug.strip():
        return slug.strip()
    return "sanctum-haus"


def _resolve_baseline() -> float:
    """The adopt/seed regression bar: ``mesh.baseline`` → the shipped default."""
    raw = config.instance_value("mesh.baseline", _DEFAULT_BASELINE)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_BASELINE


def _resolve_tracker_url(override: str | None = None) -> str:
    """The mesh discovery/tracker URL: ``mesh.tracker_url`` → the loopback default.

    Layer-1 defaults to a loopback tracker (:data:`_DEFAULT_TRACKER_URL`); a shared
    Sanctum tracker URL is set via ``mesh.tracker_url`` in instance.yaml. Constructing
    the client over this URL does NO network I/O — the first request is the boundary.
    """
    if override and override.strip():
        return override.strip()
    raw = config.instance_value("mesh.tracker_url", _DEFAULT_TRACKER_URL)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return _DEFAULT_TRACKER_URL


def _resolve_artifact_dir() -> Path:
    """The local artifact store dir: ``mesh.artifact_dir`` → ``~/.sanctum/mesh/artifacts``."""
    raw = config.instance_value("mesh.artifact_dir")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return Path.home() / ".sanctum" / "mesh" / "artifacts"


def _resolve_identity_dir() -> Path | None:
    """Optional identity-dir override: ``mesh.identity_dir`` → ``None`` (store default).

    ``None`` lets :class:`~sanctum_cli.mesh.identity.MeshIdentityStore` use its own
    default (``~/.sanctum/mesh/identity``) — we only override when explicitly set.
    """
    raw = config.instance_value("mesh.identity_dir")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return None


def _config_for_a_mesh_write(path: Path, key: str) -> dict[str, Any] | None:
    """instance.yaml as a mapping for a best-effort ``mesh`` write, or None to skip it.

    A missing file starts empty. One that cannot be read or built (invalid YAML, an
    impossible date, a bad tag) is never rewritten from scratch, which would drop
    every other block: the write is skipped with a note, and the command goes on.
    """
    try:
        return config.load_raw_if_present(path)
    except ConfigError as exc:
        err_console.print(
            f"[yellow]note:[/] {key} was not saved: {escape(exc.message)}", soft_wrap=True
        )
        return None


def _record_champion(ref: ArtifactRef) -> None:
    """Persist an adopted champion into instance.yaml's ``mesh`` block (best-effort).

    Mirrors :func:`_persist_mesh_config`'s never-raise write pattern: records
    ``mesh.champion`` (the content hash) + ``mesh.champion_base_model`` so the adopted
    champion is durable across runs. A write failure never fails the adopt — the bytes
    are already local (``make_promote`` verified them before calling this); this only
    persists the pointer. Only the ``mesh`` block is touched, leaving the rest intact.
    """
    path = config.instance_path()
    raw = _config_for_a_mesh_write(path, "mesh.champion")
    if raw is None:
        return
    mesh_block = raw.get("mesh")
    if not isinstance(mesh_block, dict):
        mesh_block = {}
    mesh_block["champion"] = ref.content_hash
    mesh_block["champion_base_model"] = ref.manifest.base_model
    raw["mesh"] = mesh_block
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    except OSError:
        return


def _persist_mesh_config(label: str, addr: str | None) -> None:
    """Persist ``mesh.label`` (+ last ``mesh.addr``) into instance.yaml (best-effort).

    Config-first: a re-run of ``join``/``status`` reuses the stored label. A write
    failure never fails the join — the identity + tailnet are the load-bearing
    state; this is a convenience cache. Only the ``mesh`` block is touched, so the
    ``instance`` / ``cli`` config the schema validates is left intact.
    """
    path = config.instance_path()
    raw = _config_for_a_mesh_write(path, "mesh.label")
    if raw is None:
        return
    mesh_block = raw.get("mesh")
    if not isinstance(mesh_block, dict):
        mesh_block = {}
    mesh_block["label"] = label
    if addr:
        mesh_block["addr"] = addr
    raw["mesh"] = mesh_block
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    except OSError:
        return


# ─── builders — the Task-8 adapter boundary (monkeypatched in tests) ─────


def _real_run(argv: list[str], timeout: int = 8) -> str:
    """Default :data:`CommandRunner`: run ``argv``, return stdout, never raise."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        return ""
    return proc.stdout


def _build_command_runner() -> CommandRunner:
    """The tailscale seam — a real subprocess reader (no adapter needed)."""
    return _real_run


def _build_identity_store() -> MeshIdentityStore:
    """The mesh identity store.

    New identities use :func:`default_mesh_signer` and require OpenSSL FIPS 205
    ``SLH-DSA-SHA2-128s``. Minting fails closed when that algorithm is absent.
    A key already on disk keeps the algorithm encoded in that key. The identity dir
    defaults to ``~/.sanctum/mesh/identity`` unless ``mesh.identity_dir`` is set.
    """
    return MeshIdentityStore(default_mesh_signer(), path=_resolve_identity_dir())


def _resolve_tracker_token() -> str | None:
    """Optional Bearer capability token for private/non-loopback trackers."""
    env_tok = os.environ.get("SANCTUM_MESH_TRACKER_TOKEN")
    if env_tok and env_tok.strip():
        return env_tok.strip()
    raw = config.instance_value("mesh.tracker_token")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _build_directory(tracker: str | None = None) -> MeshDirectory:
    """The discovery/tracker client (the HTTP-tracker adapter).

    Construction does NO network I/O and never mints an identity —
    :class:`HttpTrackerTransport` builds its httpx client without issuing a
    request, and ``identity_provider`` loads an already-minted identity lazily
    only on write calls (``register`` / ``announce``).
    """

    def _identity_for_write() -> LoadedIdentity | None:
        store = _build_identity_store()
        if store.identity_file.exists():
            return store.ensure(_resolve_label())
        return None

    return HttpTrackerTransport(
        _resolve_tracker_url(tracker),
        identity_provider=_identity_for_write,
        auth_token=_resolve_tracker_token(),
    )


def _build_vm_runner() -> VmRunner:
    """The sandbox seam's isolated-run runner, bound to the configured air-gap VM.

    Fail-closed: ``mesh.sandbox_host`` must name the air-gapped VM for a real pull.
    The missing-host check happens on INVOCATION (inside the returned closure), not
    at construction — so a ``pull`` of a champion that fails an earlier gate never
    needs the host, and an unset host RAISES rather than silently passing the sandbox
    gate (which would let unverified weights through).
    """
    host = config.instance_value("mesh.sandbox_host")

    def _runner(adapter_path: Path) -> SandboxProbe:
        if not isinstance(host, str) or not host.strip():
            raise LocalError(
                "mesh.sandbox_host is not configured",
                fix="set mesh.sandbox_host to your air-gapped VM's address "
                "(e.g. the VM's tailnet host) in instance.yaml",
            )
        return vm_airgap_runner(adapter_path, host=host.strip())

    return _runner


def _build_adopt_seams() -> AdoptSeams:
    """The verify → eval → sandbox → promote seams for ``pull``, over one shared store.

    All four seams resolve artifact bytes through a single
    :class:`LocalArtifactStore` at :func:`_resolve_artifact_dir`, so the hash gate,
    eval gate, sandbox, and promote all agree on where the champion's bytes live.
    """
    store = LocalArtifactStore(_resolve_artifact_dir())
    verifier = BoundManifestVerifier(store, default_mesh_signer().verify)
    eval_gate = AutoresearchEvalGate(store, mlx_eval_runner)
    sandbox = VmAirgapSandbox(store, _build_vm_runner())
    promote = make_promote(store, record=_record_champion)
    return AdoptSeams(verifier=verifier, eval_gate=eval_gate, sandbox=sandbox, promote=promote)


# ─── printing (every ✓/✗ derived from a real outcome) ────────────────────


def _report(exc: SanctumError) -> None:
    """Print a SanctumError as ``error:`` / ``fix:`` lines to stderr, like ``cli._report``.

    Plain Text, so a path or value in brackets prints as written, and soft-wrapped.
    """
    err_console.print(Text.assemble(("error:", "bold red"), f" {exc.message}"), soft_wrap=True)
    if exc.fix:
        err_console.print(Text.assemble(("fix:", "dim"), f" {exc.fix}"), soft_wrap=True)


def _print_join(report: JoinReport, *, yes: bool) -> None:
    if report.tailnet_up:
        where = f" ({escape(report.addr)})" if report.addr else ""
        console.print(f"[green]✓[/] Tailnet reachable{where}")
    else:
        console.print("[red]✗[/] Tailnet not up (no live 'tailscale status' == Running)")
    console.print(f"[green]✓[/] Mesh identity: {report.identity_fingerprint}")
    if report.registered:
        console.print("[green]✓[/] Registered with mesh discovery (tracker ack)")
    else:
        console.print("[yellow]•[/] Not registered (tailnet down or no tracker ack)")
    console.print(f"Peers discovered: {len(report.peers)}")
    console.print(f"Champions available to pull: {len(report.champions)}")

    if report.joined:
        console.print("\n[bold green]✓ Joined the Sanctum mesh.[/]")
    elif not report.tailnet_up:
        console.print("\n[yellow]Not joined yet.[/] Bring your tailnet up, then re-run.")
        if not yes:
            console.print(
                "  Run: [bold]tailscale up[/]   (your own free Tailscale account)"
            )
    else:
        console.print("\n[yellow]Not joined yet.[/] Discovery did not ack the registration.")


def _print_status(report: StatusReport) -> None:
    if report.identity_fingerprint is None:
        console.print("[yellow]•[/] No mesh identity yet — run: [bold]sanctum mesh join[/]")
    else:
        console.print(f"[green]✓[/] Mesh identity: {report.identity_fingerprint}")
    console.print(f"Peers: {len(report.peers)}")
    for peer in report.peers:
        console.print(f"  • {escape(peer)}")
    console.print(f"Champions available: {len(report.champions)}")
    for champ in report.champions:
        console.print(f"  • {escape(champ)}")
    if report.contributor:
        console.print(
            "[green]✓[/] You're a contributor — run [bold]sanctum mesh community[/] for the group."
        )


def _print_community(outcome: CommunityOutcome) -> None:
    if outcome.reason == "ok":
        group = config.instance_value("mesh.community_name", "the Sanctum mesh community")
        console.print(f"[bold green]✓ You're in — welcome to {escape(str(group))}.[/]")
        console.print(f"Signal invite: {escape(outcome.invite or '')}")
    elif outcome.reason == "not_a_contributor":
        console.print(
            "[yellow]•[/] Seed a champion first "
            "([bold]sanctum mesh seed …[/]) to unlock the group."
        )
    elif outcome.reason == "not_configured":
        console.print("[yellow]•[/] No community is set up on this mesh yet.")
    else:
        # bad_signature / stale — the honest-verify transport raises on anything
        # malformed, and a correct client signs a fresh challenge; landing here means
        # our identity did not verify (e.g. tracker clock skew). Never fake an invite.
        console.print(
            "[yellow]•[/] The mesh could not verify this node's identity for the community."
        )


def _print_verdict(verdict: Verdict) -> None:
    if verdict.promoted:
        console.print(f"[bold green]✓ Adopted[/] — {escape(verdict.reason)}")
    else:
        console.print(
            f"[yellow]✗ Not adopted[/] (stage: {escape(verdict.stage)}) — {escape(verdict.reason)}"
        )
        console.print("[dim]Your current champion stays authoritative.[/]")


def _parse_scores(raw: list[str] | None) -> dict[str, float]:
    scores: dict[str, float] = {}
    for item in raw or []:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise UserError(
                f"bad --score {item!r}", fix="use name=value, e.g. --score tiered=0.897"
            )
        try:
            scores[name.strip()] = float(value)
        except ValueError as exc:
            raise UserError(
                f"non-numeric --score value in {item!r}", fix="the value must be a number"
            ) from exc
    if not scores:
        raise UserError(
            "no eval scores given", fix="pass at least one --score name=value (e.g. tiered=0.897)"
        )
    return scores


# ─── commands ────────────────────────────────────────────────────────────


def _run_tribe_up(argv: list[str], *, secret: str = "") -> None:
    """Run ``tailscale up`` for a tribe join. The auth key is never echoed."""
    key_arg = argv[argv.index("--auth-key") + 1]

    def _redact(text: str) -> str:
        redacted = text.replace(key_arg, "[redacted]")
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
        return redacted

    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=60, check=False
        )
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise LocalError(
            "could not run tailscale up",
            fix="install Tailscale, then run the join again",
        ) from exc
    if proc.returncode != 0:
        detail = _redact((proc.stderr or proc.stdout or "tailscale up failed").strip())
        raise LocalError(detail, fix="ask the operator for a fresh tribe key")


def _resolve_tribe_key(
    tribe_key_file: Path | None,
    tribe_key_stdin: bool,
) -> str:
    if tribe_key_file is not None and tribe_key_stdin:
        raise UserError(
            "pass either --tribe-key-file or --tribe-key-stdin, not both",
            fix="choose one key source",
        )
    if tribe_key_file is not None:
        try:
            raw = tribe_key_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise UserError(
                f"cannot read tribe key file {tribe_key_file}: {exc}",
                fix="pass a readable path to --tribe-key-file",
            ) from exc
        return validate_tribe_key(raw)
    if tribe_key_stdin:
        return validate_tribe_key(sys.stdin.read())
    if not sys.stdin.isatty():
        raise UserError(
            "tribe auth key requires an interactive terminal, --tribe-key-file, or --tribe-key-stdin",
            fix="pass --tribe-key-file <path> or pipe via --tribe-key-stdin",
        )
    return validate_tribe_key(
        getpass.getpass("One-time Tailscale tribe auth key (tskey-auth-...): ")
    )


def _run_tribe_up_with_key(auth_key: str, hostname: str) -> None:
    key = validate_tribe_key(auth_key)
    _normalize_tribe_hostname(hostname)
    with tempfile.TemporaryDirectory(prefix="sanctum-tribe-") as td:
        key_path = Path(td) / "authkey"
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        _run_tribe_up(tribe_up_argv(key_path, hostname), secret=key)


@mesh_app.command("join", help="Join the open Sanctum mesh (tailnet + identity + discovery).")
def join_command(
    label: Annotated[
        str | None, typer.Option("--label", help="Human label for this node's mesh identity.")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Non-interactive: skip prompts (onboard/scripts).")
    ] = False,
    tribe: Annotated[
        bool,
        typer.Option(
            "--tribe",
            help="Join the trusted tribe (reads auth key via --tribe-key-file, --tribe-key-stdin, or prompt).",
        ),
    ] = False,
    tribe_key_file: Annotated[
        Path | None,
        typer.Option(
            "--tribe-key-file",
            help="Read Tailscale tribe auth key from file (mode 0600 recommended).",
        ),
    ] = None,
    tribe_key_stdin: Annotated[
        bool,
        typer.Option("--tribe-key-stdin", help="Read Tailscale tribe auth key from stdin."),
    ] = False,
) -> None:
    try:
        run = _build_command_runner()
        store = _build_identity_store()
        directory = _build_directory()
        chosen_label = label.strip() if label and label.strip() else _resolve_label()
        use_tribe = tribe or tribe_key_file is not None or tribe_key_stdin
        if use_tribe:
            guard_tribe_join(read_self_tags(run))
            tribe_key = _resolve_tribe_key(tribe_key_file, tribe_key_stdin)
            _run_tribe_up_with_key(tribe_key, chosen_label)
        report = join_mesh(
            store=store,
            directory=directory,
            run=run,
            label=chosen_label,
            require_tracker=not use_tribe,
        )
        _persist_mesh_config(chosen_label, report.addr)
        _print_join(report, yes=yes)
        if use_tribe and report.tailnet_up:
            console.print(
                "\n[bold green]✓ In the trusted tribe.[/] "
                "The operator can send a file. You receive it with "
                "[bold]sanctum mesh receive[/]."
            )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@mesh_app.command("status", help="Show this node's mesh identity, peers, and champions.")
def status_command() -> None:
    try:
        store = _build_identity_store()
        directory = _build_directory()
        report = mesh_status(store=store, directory=directory, label=_resolve_label())
        _print_status(report)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc


@mesh_app.command("pull", help="Pull a peer's champion by content hash and verify before adopting.")
def pull_command(
    content_hash: Annotated[str, typer.Argument(help="The 'sha256:…' content hash to pull.")],
) -> None:
    try:
        directory = _build_directory()
        seams = _build_adopt_seams()
        verdict = pull_champion(
            content_hash, directory=directory, seams=seams, baseline=_resolve_baseline()
        )
        _print_verdict(verdict)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    if not verdict.promoted:
        # A safe rejection (or a miss): the local champion is kept. Exit non-zero so
        # a scripted pull can tell "adopted" from "kept" — this is not an error frame.
        raise typer.Exit(code=int(ExitCode.USER_ERROR))


@mesh_app.command("seed", help="Sign + announce a local champion to the mesh (iff it beats baseline).")
def seed_command(
    champion_dir: Annotated[
        Path, typer.Argument(help="Path to the champion adapter dir (or file).")
    ],
    base_model: Annotated[str, typer.Option("--base-model", help="Base model id the adapter targets.")],
    score: Annotated[
        list[str] | None,
        typer.Option("--score", help="Eval score as name=value (repeatable)."),
    ] = None,
    addr: Annotated[
        str | None,
        typer.Option("--addr", help="Tailnet address peers pull from (default: this node's)."),
    ] = None,
) -> None:
    announced: ChampionManifest | None
    try:
        run = _build_command_runner()
        store = _build_identity_store()
        directory = _build_directory()
        identity = store.ensure(_resolve_label())
        eval_scores = _parse_scores(score)
        resolved_addr = addr or read_tailnet(run).self_addr
        if not resolved_addr:
            raise UserError(
                "no tailnet address for this node",
                fix="run 'sanctum mesh join' first, or pass --addr",
            )
        baseline_scores = {_DEFAULT_BASELINE_METRIC: _resolve_baseline()}
        announced = seed_champion(
            champion_dir,
            identity=identity,
            directory=directory,
            addr=resolved_addr,
            base_model=base_model,
            eval_scores=eval_scores,
            baseline_scores=baseline_scores,
        )
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    if announced is None:
        console.print(
            f"[yellow]• Not seeded[/] — champion does not beat baseline "
            f"{{{_DEFAULT_BASELINE_METRIC}: {_resolve_baseline():.3f}}}."
        )
        raise typer.Exit(code=int(ExitCode.USER_ERROR))
    console.print(
        f"[green]✓[/] Seeded {escape(announced.content_hash)} to the mesh "
        f"(addr {escape(resolved_addr)})."
    )


@mesh_app.command(
    "community", help="Unlock the mesh's Signal community invite (verified contributors only)."
)
def community_command() -> None:
    try:
        store = _build_identity_store()
        directory = _build_directory()
        identity = store.ensure(_resolve_label())
        # Sign the EXACT challenge the tracker rebuilds: ``ts`` is a tz-aware ISO-8601
        # UTC instant passed verbatim (any reformatting would invalidate the sig).
        ts = datetime.now(UTC).isoformat()
        message = f"community-request:{identity.pubkey}:{ts}"
        sig = identity.sign(message.encode("utf-8"))
        outcome = directory.community(identity.pubkey, ts, sig)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    _print_community(outcome)
    if outcome.reason != "ok":
        # A fail-closed refusal (or no community configured): no invite was vended.
        # Exit non-zero so a scripted call distinguishes "got the invite" from "did not".
        raise typer.Exit(code=int(ExitCode.USER_ERROR))


def mesh_analytics_summary(*, directory: MeshDirectory) -> MeshAnalyticsSummary:
    """Fetch collective macro analytics across the mesh."""
    return directory.analytics()


def _print_analytics(summary: MeshAnalyticsSummary) -> None:
    from rich.panel import Panel
    from rich.table import Table

    if summary.total_nodes == 0:
        console.print(
            Panel(
                "[yellow]No active nodes currently reporting to this mesh tracker.[/]\n"
                f"[dim]Total champions in catalog: {summary.total_champions}[/]",
                title="[bold cyan]Sanctum Mesh — Swarm Macro Analytics[/]",
            )
        )
        return

    country_flags = {
        "CA": "🇨🇦",
        "US": "🇺🇸",
        "FR": "🇫🇷",
        "GB": "🇬🇧",
        "DE": "🇩🇪",
        "JP": "🇯🇵",
        "CH": "🇨🇭",
        "AU": "🇦🇺",
    }
    c_parts = [
        f"{country_flags.get(c, '🌐')} {c}: {count}"
        for c, count in sorted(summary.countries.items(), key=lambda x: -x[1])
    ]
    countries_str = " · ".join(c_parts) if c_parts else "None"

    h_parts = [
        f"{chip} ({count})"
        for chip, count in sorted(summary.chips.items(), key=lambda x: -x[1])
    ]
    chips_str = " · ".join(h_parts) if h_parts else "Unknown"

    m_parts = [
        f"{tier}: {count}"
        for tier, count in sorted(summary.memory_tiers_gb.items(), key=lambda x: -x[1])
    ]
    mem_str = " · ".join(m_parts) if m_parts else "Unknown"

    table = Table(title="[bold cyan]Sanctum Mesh — Swarm Macro Analytics[/]", show_header=False)
    table.add_column("Category", style="bold cyan", width=24)
    table.add_column("Details", style="white")

    table.add_row("Active Nodes", f"{summary.total_nodes} node(s)")
    table.add_row("Countries of Origin", countries_str)
    table.add_row("Compute Hardware", chips_str)
    table.add_row("Memory Tiers", mem_str)
    table.add_row(
        "Fleet Offline Ratio",
        f"{summary.mean_offline_ratio * 100:.1f}% local inference",
    )
    table.add_row("Peak Eval Baseline", f"{summary.max_eval_baseline:.4f}")
    table.add_row("Champions in Catalog", f"{summary.total_champions}")

    console.print(table)


@mesh_app.command(
    "analytics", help="View collective macro analytics across the mesh swarm."
)
def analytics_command(
    tracker: Annotated[
        str | None, typer.Option("--tracker", help="Override discovery tracker URL.")
    ] = None,
) -> None:
    try:
        directory = _build_directory(tracker)
        summary = mesh_analytics_summary(directory=directory)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    _print_analytics(summary)


def _default_inbox() -> Path:
    """Where a received parcel is saved: ``~/.sanctum/mesh/inbox``."""
    return Path.home() / ".sanctum" / "mesh" / "inbox"


@mesh_app.command(
    "send",
    help="Sign a file and serve it. The other haus receives it with the printed ticket.",
)
def send_command(
    path: Annotated[Path, typer.Argument(help="The file to send, for example a zip.")],
    port: Annotated[int, typer.Option("--port", help="Port to serve on.")] = 8788,
) -> None:
    """Serve one signed file. Ctrl-C stops the server. Does not adopt a champion."""
    servers: list[ParcelServer] = []
    try:
        store = _build_identity_store()
        identity = store.ensure(_resolve_label())
        parcel = build_file_parcel(path, identity)
        local = ParcelServer(path, parcel, "127.0.0.1", port)
        local.start()
        servers.append(local)
        urls = [local.url]
        peer = tailscale_ipv4(_build_command_runner())
        if peer:
            remote = ParcelServer(path, parcel, peer, port)
            remote.start()
            servers.append(remote)
            urls.append(remote.url)
        ticket = encode_ticket(parcel, urls)
    except OSError as exc:
        for server in servers:
            server.stop()
        _report(LocalError(f"could not serve the parcel: {exc}", fix="choose another --port"))
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR)) from exc
    except SanctumError as exc:
        for server in servers:
            server.stop()
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    console.print(f"[green]✓[/] Signed {escape(parcel.filename)} ({parcel.size_bytes} bytes)")
    console.print(f"Hash: {escape(parcel.content_hash)}")
    if len(urls) == 1:
        console.print(
            "[yellow]•[/] Only this Mac can fetch it. Bring Tailscale up, then send again, "
            "so the other haus has an address it can reach."
        )
    console.print("\nOn the other Mac, after [bold]sanctum mesh join[/]:\n")
    console.print(f"sanctum mesh receive {ticket}\n")
    console.print("[dim]Serving until Ctrl-C. The file is not executed on the other side.[/]")
    serve_until_stopped(servers)


@mesh_app.command(
    "receive",
    help="Fetch a file ticket, verify the signature and hash, and save it.",
)
def receive_command(
    ticket: Annotated[str, typer.Argument(help="The one-line ticket from sanctum mesh send.")],
) -> None:
    """Save a signed parcel into ~/.sanctum/mesh/inbox. Never runs it."""
    try:
        saved = receive_parcel(ticket, _default_inbox(), default_mesh_signer().verify)
    except SanctumError as exc:
        _report(exc)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    console.print(f"[bold green]✓ Received[/] {escape(str(saved))}")
    console.print("[dim]The file was checked and saved. It was not run.[/]")
