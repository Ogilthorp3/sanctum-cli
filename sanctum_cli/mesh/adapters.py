"""Real adapters behind the mesh's injected Protocol seams.

The mesh core (identity / artifact / discovery / seed / verify) is pure
orchestration over :class:`typing.Protocol` seams so it can be unit-tested with
fakes. This module is the other side of those seams — the production
implementations that touch real crypto, the content store, the eval harness,
and the air-gapped sandbox VM:

* :class:`Ed25519Signer` — legacy Ed25519 signatures;
* :class:`DispatchingMeshSigner` — new keys are the SLH-DSA composite, old Ed25519 keys still verify;
* :class:`LocalArtifactStore` — resolves an :class:`~sanctum_cli.mesh.types.ArtifactRef`
  to the local bytes to hash / eval / sandbox / promote;
* :class:`BoundManifestVerifier` — the hash + signature
  :class:`~sanctum_cli.mesh.verify.ManifestVerifier`;
* :class:`AutoresearchEvalGate` — the :class:`~sanctum_cli.mesh.verify.EvalGate`
  over the autoresearch eval harness;
* :class:`VmAirgapSandbox` — the :class:`~sanctum_cli.mesh.verify.Sandbox` that
  probes the adapter under network isolation;
* :func:`make_promote` — builds the ``promote`` seam ``adopt`` calls on success.

**Post-quantum note.** New mesh keys are :class:`CompositeSlhDsaEd25519Signer`
(Ed25519 + NIST FIPS 205 ``SLH-DSA-SHA2-128s``) via :class:`DispatchingMeshSigner`.
Keys already minted as raw Ed25519 still sign and verify. TLS and SSH
authentication are outside this module and stay on their lattice hybrids.

**Never log key material.** Private keys and signatures are handled as opaque
hex strings and are never written to logs, reprs, or error messages.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from sanctum_cli.errors import LocalError
from sanctum_cli.mesh import artifact
from sanctum_cli.mesh.verify import SandboxResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sanctum_cli.mesh.artifact import VerifyFn
    from sanctum_cli.mesh.identity import Signer
    from sanctum_cli.mesh.types import ArtifactRef
    from sanctum_cli.mesh.verify import EvalGate, ManifestVerifier, Sandbox

__all__ = [
    "AutoresearchEvalGate",
    "BoundManifestVerifier",
    "CompositeSlhDsaEd25519Signer",
    "DispatchingMeshSigner",
    "Ed25519Signer",
    "EvalRunner",
    "LocalArtifactStore",
    "SandboxProbe",
    "VmAirgapSandbox",
    "VmRunner",
    "default_mesh_signer",
    "make_promote",
    "mlx_eval_runner",
    "slh_dsa_available",
    "vm_airgap_runner",
]

_HASH_PREFIX = "sha256:"
# A real sha256 id after the prefix is stripped: exactly 64 lowercase hex chars.
# path_for enforces this so an untrusted peer manifest cannot smuggle path
# separators or `..` segments through content_hash (path-traversal defense).
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_EVAL_STDERR_TAIL = 500  # chars of harness stderr surfaced on a non-zero exit


# ─── crypto seam ─────────────────────────────────────────────────────────


class Ed25519Signer:
    """Interim real-crypto :class:`~sanctum_cli.mesh.identity.Signer` (Ed25519).

    Production Ed25519 via :mod:`cryptography`. Keys and signatures cross the
    seam as **hex strings**: raw 32-byte public/private keys
    (``Encoding.Raw`` / ``PrivateFormat.Raw`` / ``NoEncryption``) and the raw
    signature, all hex-encoded. :meth:`verify` returns ``False`` on an invalid
    signature or malformed input (bad hex, wrong-length key) — it never raises.

    New mesh identities use :class:`DispatchingMeshSigner`, which mints the
    SLH-DSA composite when OpenSSL has FIPS 205. This class remains the
    verifier and signer for keys that were minted as raw Ed25519 hex.

    The signer is stateless and holds no key material — private keys live only
    for the duration of a :meth:`sign` call and are never logged.
    """

    def generate(self) -> tuple[str, str]:
        """Return a fresh ``(public_hex, private_hex)`` Ed25519 keypair."""
        private = ed25519.Ed25519PrivateKey.generate()
        private_hex = private.private_bytes(
            encoding=Encoding.Raw,
            format=PrivateFormat.Raw,
            encryption_algorithm=NoEncryption(),
        ).hex()
        public_hex = (
            private.public_key()
            .public_bytes(
                encoding=Encoding.Raw,
                format=PublicFormat.Raw,
            )
            .hex()
        )
        return (public_hex, private_hex)

    def sign(self, private_key: str, message: bytes) -> str:
        """Return the hex detached signature over ``message`` using ``private_key``."""
        private = ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key))
        return private.sign(message).hex()

    def verify(self, public_key: str, message: bytes, signature: str) -> bool:
        """Return whether ``signature`` verifies for ``message`` under ``public_key``.

        Returns ``False`` (never raises) on an invalid signature or malformed
        input — non-hex strings or a wrong-length key surface as a failed gate.
        """
        try:
            public = ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
            public.verify(bytes.fromhex(signature), message)
        except (InvalidSignature, ValueError):
            return False
        return True


_SLH_COMPOSITE_PREFIX = "ed25519+slh-dsa-sha2-128s"
_SLH_DSA_ALG = "SLH-DSA-SHA2-128s"
_COMPOSITE_SIGNING_DOMAIN = b"SANCTUM-COMPOSITE-ED25519-SLHDSA-SHA2-128S-V1\x00"
_BASE_MODEL_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _composite_payload(ed_pub_bytes: bytes, slh_pub_bytes: bytes, message: bytes) -> bytes:
    """Domain-separated, public-key-bound payload signed by BOTH composite halves."""
    return _COMPOSITE_SIGNING_DOMAIN + ed_pub_bytes + slh_pub_bytes + message


def _approved_model_roots() -> list[Path]:
    home = Path.home()
    roots = [
        home / ".sanctum" / "models",
        home / ".omlx" / "models",
        home / "models" / "mlx",
    ]
    extra = os.environ.get("SANCTUM_APPROVED_MODEL_ROOTS", "")
    for raw in extra.split(os.pathsep):
        cleaned = raw.strip()
        if cleaned:
            roots.append(Path(cleaned).expanduser())
    resolved: list[Path] = []
    for root in roots:
        try:
            resolved.append(root.resolve())
        except OSError:
            continue
    return resolved


def _validate_base_model(base_model: str) -> str:
    """Validate ``base_model`` from an untrusted manifest against flag/path injection."""
    if (
        not isinstance(base_model, str)
        or not base_model
        or base_model != base_model.strip()
        or base_model.startswith(("-", "."))
        or base_model.endswith("/")
        or ".." in base_model
        or "\\" in base_model
        or any(ch in base_model for ch in ("\x00", "\r", "\n"))
    ):
        raise LocalError(
            f"invalid base_model {base_model!r}",
            fix="use a safe model name or HuggingFace 'org/model' repo id without '..' or leading '-'",
        )
    if base_model.startswith(("/", "~/")):
        expanded = Path(base_model).expanduser()
        if any(not _SAFE_PATH_SEG_RE.fullmatch(part) for part in expanded.parts if part != "/"):
            raise LocalError(
                f"invalid base_model path {base_model!r}",
                fix="local model path segments must match [A-Za-z0-9._-]+",
            )
        try:
            resolved_path = expanded.resolve()
        except OSError as exc:
            raise LocalError(
                f"invalid base_model path {base_model!r}: {exc}",
                fix="ensure local model directory exists under an approved model root",
            ) from exc
        if not any(resolved_path.is_relative_to(root) and resolved_path != root for root in _approved_model_roots()):
            raise LocalError(
                f"base_model path {base_model!r} is outside approved model roots",
                fix="place local models under ~/.sanctum/models or ~/.omlx/models",
            )
        return str(resolved_path)

    segments = base_model.split("/")
    if len(segments) > 2 or not all(_BASE_MODEL_SEG_RE.fullmatch(seg) for seg in segments):
        raise LocalError(
            f"invalid base_model {base_model!r}",
            fix="use a safe model name or HuggingFace 'org/model' repo id matching [A-Za-z0-9._/-]+",
        )
    return base_model


def _find_pq_openssl() -> str | None:
    """Return an ``openssl`` executable path supporting NIST FIPS 205 ``SLH-DSA-SHA2-128s``."""
    candidates = [
        "/opt/homebrew/opt/openssl@4/bin/openssl",
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/opt/homebrew/bin/openssl",
        shutil.which("openssl") or "",
    ]
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen or not Path(cand).is_file():
            continue
        seen.add(cand)
        try:
            proc = subprocess.run(
                [cand, "list", "-signature-algorithms"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and _SLH_DSA_ALG in proc.stdout:
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def slh_dsa_available() -> bool:
    """Return True when the host OpenSSL supports NIST FIPS 205 ``SLH-DSA-SHA2-128s``."""
    return _find_pq_openssl() is not None


class CompositeSlhDsaEd25519Signer:
    """Hash-based post-quantum composite :class:`~sanctum_cli.mesh.identity.Signer`.

    Combines **Ed25519** (ECC) + **NIST FIPS 205 ``SLH-DSA-SHA2-128s``** (stateless
    hash-based signatures backed solely by SHA-256). Both signatures are produced
    over :func:`_composite_payload` (binding both public keys + message) on
    :meth:`sign`, and BOTH must verify strictly on :meth:`verify` — surviving
    S1 (RSA), S2 (ECC), S3 (Lattices), AND S4 (simultaneous collapse of RSA, ECC,
    and Lattices) while defeating key-substitution / half-stripping attacks.

    Private key DER bytes never touch the filesystem during :meth:`generate` or
    :meth:`sign` (piped strictly in-memory via stdout / ``os.pipe()``).

    Encoding (opaque strings across the ``Signer`` seam, zero key logging):
    ``"ed25519+slh-dsa-sha2-128s:<ed25519_hex>:<slh_dsa_hex>"``.
    """

    def __init__(self, openssl_bin: str | None = None) -> None:
        self._ed = Ed25519Signer()
        self._openssl = openssl_bin

    def _resolve_openssl(self) -> str:
        if self._openssl:
            return self._openssl
        found = _find_pq_openssl()
        if not found:
            msg = f"OpenSSL with {_SLH_DSA_ALG} (FIPS 205) support is required"
            raise LocalError(
                msg, fix="install OpenSSL 3.5+ / 4.x via Homebrew (`brew install openssl`)"
            )
        self._openssl = found
        return found

    def generate(self) -> tuple[str, str]:
        """Generate a composite ``(public_key, private_key)`` pair in memory (zero disk writes)."""
        openssl = self._resolve_openssl()
        ed_pub, ed_priv = self._ed.generate()
        try:
            priv_proc = subprocess.run(
                [
                    openssl,
                    "genpkey",
                    "-algorithm",
                    _SLH_DSA_ALG,
                    "-outform",
                    "DER",
                ],
                capture_output=True,
                check=True,
                timeout=30,
            )
            priv_bytes = priv_proc.stdout
            pub_proc = subprocess.run(
                [
                    openssl,
                    "pkey",
                    "-inform",
                    "DER",
                    "-pubout",
                    "-outform",
                    "DER",
                ],
                input=priv_bytes,
                capture_output=True,
                check=True,
                timeout=30,
            )
            slh_priv_hex = priv_bytes.hex()
            slh_pub_hex = pub_proc.stdout.hex()
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"FIPS 205 {_SLH_DSA_ALG} key generation failed"
            raise LocalError(
                msg, fix="verify `openssl genpkey -algorithm SLH-DSA-SHA2-128s`"
            ) from exc
        return (
            f"{_SLH_COMPOSITE_PREFIX}:{ed_pub}:{slh_pub_hex}",
            f"{_SLH_COMPOSITE_PREFIX}:{ed_priv}:{slh_priv_hex}",
        )

    def sign(self, private_key: str, message: bytes) -> str:
        """Sign key-bound ``message`` with BOTH Ed25519 and FIPS 205 ``SLH-DSA-SHA2-128s``."""
        parts = private_key.split(":")
        if len(parts) != 3 or parts[0] != _SLH_COMPOSITE_PREFIX:
            raise ValueError("invalid composite SLH-DSA private key encoding")
        _, ed_priv, slh_priv_hex = parts
        ed_priv_bytes = bytes.fromhex(ed_priv)
        if len(ed_priv_bytes) != 32:
            raise ValueError("invalid Ed25519 private key length in composite key")
        slh_priv_bytes = bytes.fromhex(slh_priv_hex)
        if not slh_priv_bytes:
            raise ValueError("empty SLH-DSA private key in composite key")

        ed_key = ed25519.Ed25519PrivateKey.from_private_bytes(ed_priv_bytes)
        ed_pub_bytes = ed_key.public_key().public_bytes(
            encoding=Encoding.Raw,
            format=PublicFormat.Raw,
        )
        openssl = self._resolve_openssl()
        try:
            pub_proc = subprocess.run(
                [
                    openssl,
                    "pkey",
                    "-inform",
                    "DER",
                    "-pubout",
                    "-outform",
                    "DER",
                ],
                input=slh_priv_bytes,
                capture_output=True,
                check=True,
                timeout=30,
            )
            slh_pub_bytes = pub_proc.stdout
            if not slh_pub_bytes:
                raise LocalError(f"FIPS 205 {_SLH_DSA_ALG} public key derivation returned empty output")
            bound = _composite_payload(ed_pub_bytes, slh_pub_bytes, message)
            ed_sig = ed_key.sign(bound).hex()

            with tempfile.TemporaryFile() as msg_fh:
                msg_fh.write(bound)
                msg_fh.flush()
                msg_fh.seek(0)
                msg_fd = msg_fh.fileno()
                rfd, wfd = os.pipe()
                try:
                    os.write(wfd, slh_priv_bytes)
                finally:
                    os.close(wfd)
                try:
                    sign_proc = subprocess.run(
                        [
                            openssl,
                            "pkeyutl",
                            "-sign",
                            "-keyform",
                            "DER",
                            "-inkey",
                            f"/dev/fd/{rfd}",
                            "-rawin",
                            "-in",
                            f"/dev/fd/{msg_fd}",
                        ],
                        capture_output=True,
                        check=True,
                        timeout=30,
                        pass_fds=(rfd, msg_fd),
                    )
                finally:
                    os.close(rfd)
            slh_sig_hex = sign_proc.stdout.hex()
        except LocalError:
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"FIPS 205 {_SLH_DSA_ALG} signing failed"
            raise LocalError(msg, fix="verify OpenSSL FIPS 205 provider health") from exc
        return f"{_SLH_COMPOSITE_PREFIX}:{ed_sig}:{slh_sig_hex}"

    def verify(self, public_key: str, message: bytes, signature: str) -> bool:
        """Strictly verify BOTH Ed25519 and FIPS 205 ``SLH-DSA-SHA2-128s`` over key-bound payload."""
        pub_parts = public_key.split(":")
        sig_parts = signature.split(":")
        if (
            len(pub_parts) != 3
            or len(sig_parts) != 3
            or pub_parts[0] != _SLH_COMPOSITE_PREFIX
            or sig_parts[0] != _SLH_COMPOSITE_PREFIX
        ):
            return False
        _, ed_pub, slh_pub_hex = pub_parts
        _, ed_sig, slh_sig_hex = sig_parts

        try:
            ed_pub_bytes = bytes.fromhex(ed_pub)
            slh_pub_bytes = bytes.fromhex(slh_pub_hex)
            slh_sig_bytes = bytes.fromhex(slh_sig_hex)
            if len(ed_pub_bytes) != 32 or not slh_pub_bytes or not slh_sig_bytes:
                return False
            openssl = self._resolve_openssl()
        except (LocalError, ValueError):
            return False

        bound = _composite_payload(ed_pub_bytes, slh_pub_bytes, message)

        # 1. Classical Ed25519 half must verify strictly over the bound payload.
        if not self._ed.verify(ed_pub, bound, ed_sig):
            return False

        # 2. Hash-based FIPS 205 SLH-DSA-SHA2-128s half must verify strictly over the bound payload.
        try:
            with (
                tempfile.TemporaryFile() as pub_fh,
                tempfile.TemporaryFile() as msg_fh,
                tempfile.TemporaryFile() as sig_fh,
            ):
                pub_fh.write(slh_pub_bytes)
                pub_fh.flush()
                pub_fh.seek(0)
                msg_fh.write(bound)
                msg_fh.flush()
                msg_fh.seek(0)
                sig_fh.write(slh_sig_bytes)
                sig_fh.flush()
                sig_fh.seek(0)
                pub_fd, msg_fd, sig_fd = pub_fh.fileno(), msg_fh.fileno(), sig_fh.fileno()
                proc = subprocess.run(
                    [
                        openssl,
                        "pkeyutl",
                        "-verify",
                        "-pubin",
                        "-keyform",
                        "DER",
                        "-inkey",
                        f"/dev/fd/{pub_fd}",
                        "-rawin",
                        "-in",
                        f"/dev/fd/{msg_fd}",
                        "-sigfile",
                        f"/dev/fd/{sig_fd}",
                    ],
                    capture_output=True,
                    timeout=30,
                    check=False,
                    pass_fds=(pub_fd, msg_fd, sig_fd),
                )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0


def _is_composite_material(value: str) -> bool:
    """True when ``value`` is a composite public key, private key, or signature."""
    return value.startswith(_SLH_COMPOSITE_PREFIX + ":")


class DispatchingMeshSigner:
    """Mesh signer: composite for new keys, Ed25519 for keys already minted.

    :meth:`generate` returns an Ed25519 + ``SLH-DSA-SHA2-128s`` pair. It raises
    when this host's OpenSSL cannot mint FIPS 205 keys. It does not fall back
    to a raw Ed25519 identity.
    :meth:`sign` and :meth:`verify` follow the key's own encoding. A composite
    signature verifies only when both halves verify. A legacy Ed25519 signature
    verifies under :class:`Ed25519Signer`. Mixing the two encodings fails closed.
    """

    def generate(self) -> tuple[str, str]:
        """Mint a composite keypair. Fail closed when SLH-DSA is absent."""
        if not slh_dsa_available():
            msg = "OpenSSL with SLH-DSA-SHA2-128s (FIPS 205) is required to mint a mesh identity"
            raise LocalError(
                msg,
                fix="install OpenSSL 3.5+ or 4.x with FIPS 205 SLH-DSA-SHA2-128s",
            )
        return CompositeSlhDsaEd25519Signer().generate()

    def sign(self, private_key: str, message: bytes) -> str:
        """Sign with the algorithm encoded in ``private_key``."""
        if _is_composite_material(private_key):
            return CompositeSlhDsaEd25519Signer().sign(private_key, message)
        return Ed25519Signer().sign(private_key, message)

    def verify(self, public_key: str, message: bytes, signature: str) -> bool:
        """Verify a composite signature strictly, or a legacy Ed25519 signature."""
        composite_pub = _is_composite_material(public_key)
        composite_sig = _is_composite_material(signature)
        if composite_pub or composite_sig:
            if not (composite_pub and composite_sig):
                return False
            return CompositeSlhDsaEd25519Signer().verify(public_key, message, signature)
        return Ed25519Signer().verify(public_key, message, signature)


def default_mesh_signer() -> DispatchingMeshSigner:
    """The signer new mesh identities and manifest checks use."""
    return DispatchingMeshSigner()


# ─── content store ───────────────────────────────────────────────────────


class LocalArtifactStore:
    """Resolve an :class:`~sanctum_cli.mesh.types.ArtifactRef` to local bytes.

    This is the single-box content store: the seeder and the puller are the same
    box, so the artifact bytes are already on disk. :meth:`path_for` maps a ref
    to ``base / <content hash>`` — the ``sha256:`` prefix is stripped and the
    remainder is **validated to be a real sha256 hex id** (``^[0-9a-f]{64}$``)
    before it is joined onto ``base``, so an untrusted peer's ``content_hash``
    cannot escape the store dir via path separators or ``..`` segments. It does
    **not** require the file to exist; callers (the hash gate, promote) check.

    The cross-box P2P byte-fetch over the tailnet is out of scope for Layer-1
    single-box. An ``HttpArtifactFetcher`` drops in behind the same
    :meth:`path_for` shape for the 2-box case: fetch-then-return-local-path.
    """

    __slots__ = ("_base",)

    def __init__(self, base: Path) -> None:
        self._base = base

    def path_for(self, ref: ArtifactRef) -> Path:
        """Return the local path for ``ref`` (existence not required).

        ``ref.content_hash`` comes from an untrusted peer manifest. After the
        ``sha256:`` prefix is stripped, the remainder must match a real sha256
        hex id (``^[0-9a-f]{64}$``); anything else — a wrong length, non-hex
        chars, or a ``../…`` traversal payload — raises
        :class:`~sanctum_cli.errors.LocalError` rather than resolving a path
        outside the store dir.
        """
        hex_id = ref.content_hash.removeprefix(_HASH_PREFIX)
        if not _SHA256_HEX.match(hex_id):
            msg = f"malformed content hash {ref.content_hash!r}: not a sha256 id"
            raise LocalError(
                msg,
                fix="a content hash must be 'sha256:' + 64 lowercase hex chars",
            )
        return self._base / hex_id


# ─── manifest verifier seam (hash + signature) ───────────────────────────


class BoundManifestVerifier:
    """The :class:`~sanctum_cli.mesh.verify.ManifestVerifier`, bound to a store.

    Splits content-integrity into its two attributable gates so the adopt
    pipeline can name which one rejected:

    * :meth:`verify_hash` — the local bytes reproduce ``ref.content_hash``
      (a missing artifact *or* a malformed/hostile content hash is a failed
      hash gate, not an error);
    * :meth:`verify_signature` — hash-independent, via
      :func:`sanctum_cli.mesh.artifact.verify_signature`.

    ``verify_fn`` is the crypto verify seam — pass :meth:`Ed25519Signer.verify`
    in real use, a fake in tests.
    """

    __slots__ = ("_store", "_verify_fn")

    def __init__(self, store: LocalArtifactStore, verify_fn: VerifyFn) -> None:
        self._store = store
        self._verify_fn = verify_fn

    def verify_hash(self, ref: ArtifactRef) -> bool:
        """Return whether the local bytes reproduce ``ref.content_hash`` and ``size_bytes``."""
        try:
            path = self._store.path_for(ref)
            if artifact.content_hash(path) != ref.content_hash:
                return False
            return artifact._artifact_size(path) == ref.manifest.size_bytes
        except (FileNotFoundError, LocalError, ValueError):
            # Missing artifact, malformed content hash, or forbidden symlink ->
            # clean FAILED hash gate, never an exception out of adopt().
            return False

    def verify_signature(self, ref: ArtifactRef) -> bool:
        """Return whether the manifest signature verifies under its producer key."""
        return artifact.verify_signature(ref.manifest, self._verify_fn)


# ─── eval gate seam ──────────────────────────────────────────────────────

EvalRunner = Callable[[Path, str], Mapping[str, float]]
"""``(adapter_path, base_model) -> per-metric scores`` — the eval seam's runner."""


class AutoresearchEvalGate:
    """The :class:`~sanctum_cli.mesh.verify.EvalGate` over the eval harness.

    :meth:`score` runs the injected ``eval_runner`` on the resolved adapter path
    and picks the ``metric`` score (default ``"tiered"``); if the runner does not
    report that metric it falls back to the mean of what it did report, and an
    empty result scores ``0.0`` — a champion we cannot score does not clear any
    positive baseline. The real runner is :func:`mlx_eval_runner`; unit tests
    inject a fake.
    """

    __slots__ = ("_eval_runner", "_metric", "_store")

    def __init__(
        self,
        store: LocalArtifactStore,
        eval_runner: EvalRunner,
        *,
        metric: str = "tiered",
    ) -> None:
        self._store = store
        self._eval_runner = eval_runner
        self._metric = metric

    def score(self, ref: ArtifactRef) -> float:
        """Return the candidate's aggregate eval score."""
        safe_model = _validate_base_model(ref.manifest.base_model)
        scores = self._eval_runner(self._store.path_for(ref), safe_model)
        if not scores:
            return 0.0
        if self._metric in scores:
            return scores[self._metric]
        return sum(scores.values()) / len(scores)


def _parse_aggregate_score(output: str) -> float:
    """Read the ``"aggregate"`` field from the eval harness's JSON summary.

    Raises :class:`~sanctum_cli.errors.LocalError` if the output does not carry a
    numeric aggregate — an eval we cannot read is not a score we can trust.
    """
    try:
        payload = json.loads(output)
        return float(payload["aggregate"])
    except (ValueError, KeyError, TypeError) as exc:
        msg = "could not parse an aggregate score from the eval harness output"
        raise LocalError(
            msg,
            fix="check the JSON summary that the eval program prints",
        ) from exc


#: Names the eval program when it stands somewhere else.
EVAL_PROGRAM_ENV = "SANCTUM_EVAL_PROGRAM"


def eval_program() -> Path:
    """The program that scores an adapter. It prints its scores as JSON."""
    return Path(os.environ.get(EVAL_PROGRAM_ENV) or "~/.sanctum/mesh/evaluate.py").expanduser()


def mlx_eval_runner(
    adapter_path: Path,
    base_model: str,
    *,
    cases: Sequence[str] | None = None,
) -> dict[str, float]:
    """Interim real eval runner: shell out to the autoresearch eval harness.

    Builds the argv for the eval program of :func:`eval_program` (the
    tiered suite; ``cases`` restricts it to named cases for a fast smoke), runs
    it under the CLI's interpreter, and parses the aggregate into
    ``{"tiered": <float>}``.

    Live boundary — this reaches the real harness and is exercised only by the
    ``@pytest.mark.integration`` e2e drill, never by ``make check``.
    """
    safe_model = _validate_base_model(base_model)
    raw_adapter = str(adapter_path)
    if (
        not raw_adapter
        or raw_adapter.startswith("-")
        or any(ch in raw_adapter for ch in ("\x00", "\r", "\n"))
    ):
        raise LocalError(
            f"invalid adapter path {raw_adapter!r}",
            fix="adapter path must not start with '-' or contain control characters",
        )
    harness = eval_program()
    argv = [
        sys.executable,
        str(harness),
        "--adapter",
        raw_adapter,
        "--base-model",
        safe_model,
    ]
    if cases is not None:
        argv += ["--cases", ",".join(cases)]
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        # Fail with an attributable LocalError (not a raw CalledProcessError out
        # of the eval gate): surface a trimmed tail of the harness's stderr.
        tail = (proc.stderr or "").strip()[-_EVAL_STDERR_TAIL:]
        msg = f"eval harness exited non-zero ({proc.returncode}): {tail or '<no stderr>'}"
        raise LocalError(
            msg,
            fix=f"this check needs an eval program at {harness} (or set {EVAL_PROGRAM_ENV}). "
            "Run it on the adapter to see the full error.",
        )
    return {"tiered": _parse_aggregate_score(proc.stdout)}


# ─── air-gap sandbox seam ────────────────────────────────────────────────


@dataclass(frozen=True)
class SandboxProbe:
    """Raw result of a :class:`VmRunner` — the isolated run's observations.

    ``completed`` is whether the adapter loaded and answered the probe prompts;
    ``egress_attempted`` is the security verdict (did the isolated run try to
    reach the network); ``notes`` is free-form audit detail.
    """

    completed: bool
    egress_attempted: bool
    notes: str = ""


VmRunner = Callable[[Path], SandboxProbe]
"""``(adapter_path) -> SandboxProbe`` — the sandbox seam's isolated-run runner."""

_DEFAULT_PROBE_PROMPTS: tuple[str, ...] = (
    "Reply with the single word: ok",
    "Summarize in one sentence: the sky is blue.",
)
_SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SSH_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_IPV6_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_REMOTE_DIR_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


def _validate_ssh_host(host: str) -> tuple[str, str]:
    """Validate an SSH host (optional ``user@`` + hostname/IP) against option/shell injection.

    Returns ``(ssh_host, rsync_host)`` where IPv6 literals are bracketed for ``rsync``.
    """
    if (
        not isinstance(host, str)
        or not host
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in host)
    ):
        raise LocalError(
            f"invalid sandbox host {host!r}",
            fix="set mesh.sandbox_host to a valid hostname or IP address",
        )
    if host.count("@") > 1:
        raise LocalError(
            f"invalid sandbox host {host!r}",
            fix="set mesh.sandbox_host to a valid hostname or IP address",
        )
    if "@" in host:
        user, bare = host.split("@", 1)
        if not user or user.startswith("-") or not _SSH_USER_RE.fullmatch(user):
            raise LocalError(
                f"invalid sandbox host {host!r}",
                fix="set mesh.sandbox_host to a valid hostname or IP address",
            )
    else:
        user, bare = "", host

    if (
        not bare
        or bare.startswith("-")
        or ".." in bare
        or any(ch in bare for ch in (":", "/", "\\"))
    ):
        # Allow pure IPv6 literals via ipaddress below (which contain ':')
        try:
            addr = ipaddress.ip_address(bare)
        except ValueError as exc:
            raise LocalError(
                f"invalid sandbox host {host!r}",
                fix="set mesh.sandbox_host to a valid hostname or IP address",
            ) from exc
        if not isinstance(addr, ipaddress.IPv6Address):
            raise LocalError(
                f"invalid sandbox host {host!r}",
                fix="set mesh.sandbox_host to a valid hostname or IP address",
            )
        if addr.scope_id is not None or "%" in bare:
            scope_id = addr.scope_id
            if (
                not scope_id
                or scope_id.startswith("-")
                or ".." in scope_id
                or not _IPV6_SCOPE_ID_RE.fullmatch(scope_id)
            ):
                raise LocalError(
                    f"invalid sandbox host {host!r}",
                    fix="set mesh.sandbox_host to a valid hostname or IP address",
                )
        ssh_host = f"{user}@{bare}" if user else bare
        rsync_host = f"{user}@[{bare}]" if user else f"[{bare}]"
        return ssh_host, rsync_host

    if not _SSH_HOST_LABEL_RE.fullmatch(bare):
        raise LocalError(
            f"invalid sandbox host {host!r}",
            fix="set mesh.sandbox_host to a valid hostname or IP address",
        )
    normalized = f"{user}@{bare}" if user else bare
    return normalized, normalized


def _validate_remote_dir(remote_dir: str) -> str:
    """Validate ``remote_dir`` is a safe absolute POSIX path with no traversal or metacharacters."""
    if (
        not isinstance(remote_dir, str)
        or not _REMOTE_DIR_RE.fullmatch(remote_dir)
        or "//" in remote_dir
        or ".." in PurePosixPath(remote_dir).parts
    ):
        raise LocalError(
            f"invalid sandbox remote_dir {remote_dir!r}",
            fix="use a safe absolute POSIX path without '..' or whitespace",
        )
    return remote_dir.rstrip("/") or "/"


class VmAirgapSandbox:
    """The :class:`~sanctum_cli.mesh.verify.Sandbox` over an air-gapped VM.

    :meth:`probe` runs the injected ``vm_runner`` on the resolved adapter path
    and maps its :class:`SandboxProbe` onto the pipeline's
    :class:`~sanctum_cli.mesh.verify.SandboxResult` (``ok=completed``). The real
    runner is :func:`vm_airgap_runner`; unit tests inject a fake.
    """

    __slots__ = ("_store", "_vm_runner")

    def __init__(self, store: LocalArtifactStore, vm_runner: VmRunner) -> None:
        self._store = store
        self._vm_runner = vm_runner

    def probe(self, ref: ArtifactRef) -> SandboxResult:
        """Load + exercise the adapter in isolation and report what happened."""
        probe = self._vm_runner(self._store.path_for(ref))
        return SandboxResult(
            ok=probe.completed,
            egress_attempted=probe.egress_attempted,
            notes=probe.notes,
        )


def vm_airgap_runner(
    adapter_path: Path,
    *,
    host: str,
    remote_dir: str = "/tmp/sanctum-mesh-sandbox",
    probe_prompts: Sequence[str] | None = None,
    timeout: float = 120.0,
) -> SandboxProbe:
    """Interim real air-gap sandbox: ship + probe the adapter on an isolated VM.

    Mechanism: rsync the adapter directory to ``host``, then — under
    ``unshare -n`` (no network namespace) — load it and run a couple of probe
    prompts via a remote ``sanctum-mesh-probe`` helper that watches for any
    egress attempt. The helper reports ``{completed, egress_attempted, notes}``
    as JSON, which maps to a :class:`SandboxProbe`.

    Live boundary — the real path REQUIRES the air-gapped VM to be up. It is
    exercised by the 2-box acceptance test, NOT by ``make check``.
    """
    ssh_host, rsync_host = _validate_ssh_host(host)
    clean_remote_dir = _validate_remote_dir(remote_dir)
    raw_adapter = str(adapter_path)
    if any(ch in raw_adapter for ch in ("\x00", "\r", "\n")):
        raise LocalError(
            f"invalid adapter path {raw_adapter!r}",
            fix="adapter path must not contain control characters",
        )
    local_src = f"{Path(adapter_path).resolve()}/"
    prompts = list(probe_prompts) if probe_prompts is not None else list(_DEFAULT_PROBE_PROMPTS)
    request = json.dumps({"adapter_dir": clean_remote_dir, "prompts": prompts})
    remote_cmd = shlex.join(["unshare", "-n", "sanctum-mesh-probe", "--json", request])
    try:
        subprocess.run(
            ["rsync", "-a", "--delete", "--", local_src, f"{rsync_host}:{clean_remote_dir}/"],
            capture_output=True,
            timeout=timeout,
            check=True,
        )
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", ssh_host, remote_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
        report = json.loads(proc.stdout)
        return SandboxProbe(
            completed=bool(report["completed"]),
            egress_attempted=bool(report["egress_attempted"]),
            notes=str(report.get("notes", "")),
        )
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        # A down/unreachable VM, a timeout, a missing helper, or a garbled probe
        # report must fail CLOSED as a clean LocalError — never a raw traceback,
        # and never a silent "clean, no egress". The sandbox gate then rejects;
        # the local champion stays authoritative. (Mirrors mlx_eval_runner's exit handling.)
        raise LocalError(
            f"air-gapped sandbox probe failed on {host}: {exc}",
            fix="ensure mesh.sandbox_host is a reachable VM with the sanctum-mesh-probe "
            "helper and a working 'unshare -n'; run the probe there by hand to see the error",
        ) from exc


# ─── promote seam ────────────────────────────────────────────────────────


def make_promote(
    store: LocalArtifactStore,
    *,
    record: Callable[[ArtifactRef], None] | None = None,
) -> Callable[[ArtifactRef], None]:
    """Build the ``promote`` seam ``adopt`` calls on success.

    The returned callable marks the adopted artifact as the local champion. It
    first verifies the artifact's bytes are present — raising
    :class:`~sanctum_cli.errors.LocalError` otherwise, because you cannot promote
    bytes you do not have — then invokes the optional ``record`` hook. The CLI
    wiring passes a ``record`` that persists ``mesh.champion`` into
    ``instance.yaml``; unit tests pass a spy.
    """

    def _promote(ref: ArtifactRef) -> None:
        path = store.path_for(ref)
        if not path.exists():
            msg = f"cannot promote {ref.content_hash}: no local bytes at {path}"
            raise LocalError(msg, fix="fetch the artifact before promoting it")
        if record is not None:
            record(ref)

    return _promote


def _static_conformance() -> tuple[Signer, Signer, ManifestVerifier, EvalGate, Sandbox]:
    """Type-only guard (never called): fail ``mypy --strict`` if an adapter's
    signature drifts from the injected seam it must satisfy."""
    store = LocalArtifactStore(Path())
    signer = Ed25519Signer()
    pq_signer = CompositeSlhDsaEd25519Signer()
    return (
        signer,
        pq_signer,
        BoundManifestVerifier(store, pq_signer.verify),
        AutoresearchEvalGate(store, mlx_eval_runner),
        VmAirgapSandbox(store, lambda adapter: vm_airgap_runner(adapter, host="vm")),
    )
