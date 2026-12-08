"""Tests for `sanctum brainstorm` — neurodiversity enforcement + voice preservation.

The family expectations here are transcribed INDEPENDENTLY from the doctrine (not
imported from the production `_FAMILY_BY_MODEL`), so a regression in the production
map is caught by divergence rather than silently agreed with.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import brainstorm as bs
from sanctum_cli.commands.brainstorm import SeatResult, Status

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_real_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    """`full_instance_yaml` enables telemetry with no path, which resolves to the REAL
    ~/.sanctum/telemetry/cli.jsonl — every CLI test would append a line there."""
    monkeypatch.setattr(bs, "_load_telemetry", lambda: None)


# Independent oracle (NOT bs._FAMILY_BY_MODEL).
_DOCTRINE_FAMILY = {
    "Yoda": "claude",
    "Windu": "gemini",
    "Qui-Gon": "codestral",
    "Mundi": "grok",
    "Cilghal": "heretic",
    "Jocasta": "qwen",
    "Mothma": "claude",
}


def _ok(seat: str, family: str | None = None, content: str = "idea") -> SeatResult:
    fam = family or _DOCTRINE_FAMILY[seat]
    model = bs.SEATS[seat]["model"]
    return SeatResult(seat, model, model, content, None, fam, Status.OK, False, None)


def _degraded(seat: str) -> SeatResult:
    return SeatResult(seat, bs.SEATS[seat]["model"], "council-mlx", "fallback answer", None,
                      "qwen", Status.DEGRADED, True, _DOCTRINE_FAMILY[seat])


def _absent(seat: str, error: str = "boom") -> SeatResult:
    return SeatResult(seat, bs.SEATS[seat]["model"], None, None, error,
                      "absent", Status.ABSENT, True, _DOCTRINE_FAMILY[seat])


def _ask_returning(table: dict[str, SeatResult]):
    def _fake(_client, seat, _model, _lens, _topic, _max_tokens, _deadline, **_kw):
        return table[seat]
    return _fake


# ───────────────────────── unit: family resolution ─────────────────────────
def test_family_of_known_aliases() -> None:
    assert bs._family_of("council-max-thinking") == "claude"
    assert bs._family_of("council-brain") == "claude"
    assert bs._family_of("council-code") == "codestral"
    assert bs._family_of("council-finance") == "grok"
    assert bs._family_of("council-spacial") == "gemini"
    assert bs._family_of("council-secure") == "gemini"
    assert bs._family_of("council-heretic") == "heretic"
    assert bs._family_of("cilghal-health") == "heretic"
    assert bs._family_of("council-crm") == "qwen"
    assert bs._family_of("council-mlx") == "qwen"
    assert bs._family_of("Inkling-2-Mini-oQ3e-mtp") == "codestral"
    for g in ("gemini-31-pro", "gemini-3-pro", "gemini-25-pro"):
        assert bs._family_of(g) == "gemini"


def test_family_of_unknown_and_none() -> None:
    assert bs._family_of("experimental-xyz") == "unknown:experimental-xyz"
    assert bs._family_of(None) == "absent"
    assert bs._real_family("claude") is True
    assert bs._real_family("unknown:experimental-xyz") is False
    assert bs._real_family("absent") is False


def test_fallback_family_is_qwen_and_seats_tagged() -> None:
    assert bs.FALLBACK_FAMILY == "qwen"
    # Aligned roster: Mundi=grok, Jocasta=qwen (council-crm), Yoda+Mothma=claude.
    assert bs.SEATS["Yoda"]["family"] == "claude"
    assert bs.SEATS["Mundi"]["family"] == "grok"
    assert bs.SEATS["Cilghal"]["family"] == "heretic"
    assert bs.SEATS["Jocasta"]["family"] == "qwen"
    assert bs.SEATS["Mothma"]["family"] == "claude"
    assert set(bs.SEATS) == {
        "Yoda", "Windu", "Qui-Gon", "Mundi", "Cilghal", "Jocasta", "Mothma",
    }


# ───────────────────────── unit: diversity accounting ─────────────────────────
def test_assess_diversity_healthy_dedups_claude() -> None:
    chosen = list(bs.SEATS)
    results = [_ok(s) for s in chosen]
    div = bs._assess_diversity(results, chosen)
    # 7 seats; claude on Yoda+Mothma counts once -> 6 families
    assert div.designed == frozenset({"claude", "codestral", "gemini", "grok", "heretic", "qwen"})
    assert div.achieved == frozenset({"claude", "codestral", "gemini", "grok", "heretic", "qwen"})
    assert div.answered_seats == 7
    assert div.redundant == {"claude": ["Yoda", "Mothma"]}


def test_assess_diversity_gemini_absent_marks_lost() -> None:
    chosen = list(bs.SEATS)
    results = [_ok(s) for s in chosen if s != "Windu"] + [_absent("Windu")]
    div = bs._assess_diversity(results, chosen)
    assert "gemini" not in div.achieved          # the voice is gone
    assert "Windu" in div.absent_seats
    assert div.achieved == frozenset({"claude", "codestral", "grok", "heretic", "qwen"})


def test_assess_diversity_unknown_models_do_not_inflate() -> None:
    # must-fix 1: two seats answering on unrecognized models must NOT count as 2 families
    chosen = ["Yoda", "Windu"]
    results = [
        SeatResult("Yoda", "exp-a", "exp-a", "x", None, "unknown:exp-a", Status.OK, False, None),
        SeatResult("Windu", "exp-b", "exp-b", "x", None, "unknown:exp-b", Status.OK, False, None),
    ]
    div = bs._assess_diversity(results, chosen)
    assert div.achieved == frozenset()           # neither unknown counts


def test_assess_diversity_degraded_qwen_not_fresh_voice() -> None:
    chosen = list(bs.SEATS)
    results = [_ok(s) for s in chosen if s != "Windu"] + [_degraded("Windu")]
    div = bs._assess_diversity(results, chosen)
    assert "gemini" not in div.achieved
    assert div.degraded_families == frozenset({"qwen"})  # fallback adds only qwen, already present


# ───────────────────────── unit: _ask voice preservation ─────────────────────────
class _FakeResp:
    def __init__(self, status: int = 200, payload: dict | None = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("e", request=req, response=httpx.Response(self.status_code, headers=self.headers))

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, handler) -> None:
        self._h = handler

    def post(self, _path, json=None, timeout=None, headers=None):
        return self._h(json)


def _deadline() -> float:
    import time
    return time.monotonic() + 100


def test_ask_gemini_starvation_escalates_same_model_no_fallback() -> None:
    calls: list[int] = []

    def handler(body: dict) -> _FakeResp:
        calls.append(body["max_tokens"])
        if body["model"] != "gemini-31-pro":
            raise AssertionError("must NOT touch the fallback before escalation")
        if body["max_tokens"] < bs.THINKING_BUDGET_ESCALATED:
            # starved: empty content but reasoning tokens spent
            return _FakeResp(payload={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
                                      "usage": {"completion_tokens_details": {"reasoning_tokens": 60}}})
        return _FakeResp(payload={"choices": [{"message": {"content": "PONG"}, "finish_reason": "stop"}]})

    with patch.object(bs, "_sleep"):
        r = bs._ask(_FakeClient(handler), "Windu", "gemini-31-pro", "lens", "topic", 900, _deadline())
    assert r.status is Status.OK
    assert r.family == "gemini"
    assert r.model_used == "gemini-31-pro"
    assert max(calls) >= bs.THINKING_BUDGET_ESCALATED


def test_empty_at_the_cap_is_starvation_even_when_no_reasoning_tokens_are_reported() -> None:
    # Live 2026-09-20: council-code (Glimmer) returned content "" with finish=length and
    # NO reasoning-token count, twice at 900 tokens; the client called it a plain empty
    # answer, never escalated, and a stand-in spoke for Qui-Gon.
    calls: list[tuple[str, int]] = []

    def handler(body: dict) -> _FakeResp:
        calls.append((body["model"], body["max_tokens"]))
        if body["model"] != "council-code":
            raise AssertionError("must escalate on the seat's OWN model before any stand-in")
        if body["max_tokens"] < bs.THINKING_BUDGET_ESCALATED:
            return _FakeResp(payload={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})
        return _FakeResp(payload={"choices": [{"message": {"content": "PONG"}, "finish_reason": "stop"}]})

    with patch.object(bs, "_sleep"):
        r = bs._ask(_FakeClient(handler), "Qui-Gon", "council-code", "lens", "topic", 900, _deadline())
    assert r.status is Status.OK and r.model_used == "council-code"
    assert [m for m, _ in calls] == ["council-code", "council-code"]
    # Qui-Gon is a thinking seat: its FIRST request already carries the thinking floor.
    assert calls[0][1] >= bs.THINKING_BUDGET_FLOOR > 900
    assert calls[1][1] >= bs.THINKING_BUDGET_ESCALATED


def test_an_empty_answer_that_did_not_hit_the_cap_is_not_called_starvation() -> None:
    # Control: empty + finish=stop + no reasoning count is a plain empty answer, as before.
    sizes: list[int] = []

    def handler(body: dict) -> _FakeResp:
        if body["model"] == "gemini-31-pro":
            sizes.append(body["max_tokens"])
            return _FakeResp(payload={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]})
        return _FakeResp(payload={"choices": [{"message": {"content": "stand-in"}, "finish_reason": "stop"}]})

    with patch.object(bs, "_sleep"):
        bs._ask(_FakeClient(handler), "Windu", "gemini-31-pro", "lens", "topic", 900, _deadline())
    assert sizes and max(sizes) < bs.THINKING_BUDGET_ESCALATED, "no escalation without a starvation signal"


def test_ask_429_one_bounded_retry_then_recovers() -> None:
    state = {"n": 0}

    def handler(body: dict) -> _FakeResp:
        state["n"] += 1
        if state["n"] == 1:
            return _FakeResp(status=429, headers={"Retry-After": "99"})
        return _FakeResp(payload={"choices": [{"message": {"content": "ok"}}]})

    with patch.object(bs, "_sleep") as slept:
        r = bs._ask(_FakeClient(handler), "Windu", "gemini-31-pro", "lens", "topic", 900, _deadline())
    assert r.status is Status.OK
    slept.assert_called()
    assert slept.call_args.args[0] <= bs.RETRY_BACKOFF_CAP_S  # never the full 45s window


def test_ask_never_raises_on_internal_error() -> None:
    # must-fix 3: a crashing client must yield ABSENT, never propagate
    def handler(_body: dict):
        raise RuntimeError("usage payload exploded")

    r = bs._ask(_FakeClient(handler), "Cilghal", "council-mlx", "lens", "topic", 900, _deadline())
    assert r.status is Status.ABSENT
    assert "usage payload exploded" in (r.error or "")


# ───────────────────────── CLI: end-to-end via patched _ask ─────────────────────────
def test_cli_healthy_all_families(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: _ok(s) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 0, result.stdout
    combined = " ".join((result.stdout + (result.stderr or "")).split())
    assert "homogenized" not in combined.lower()
    assert "7/7 seats answered" in combined


def test_cli_redundant_claude_badge(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: _ok(s) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 0
    assert "redundant" in result.stdout.lower()  # Yoda+Jocasta+Mothma all claude


def test_cli_gemini_degraded_badge(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: (_degraded(s) if s == "Windu" else _ok(s)) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "--json", "topic"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    windu = next(r for r in payload["seats"] if r["seat"] == "Windu")
    assert windu["status"] == "degraded"
    assert windu["family"] == "qwen"
    assert windu["fallback_from"] == "gemini"
    assert "gemini" not in payload["diversity"]["achieved_families"]


def test_cli_lost_family_warns_even_when_floor_met(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # must-fix 2: gemini ABSENT, others OK -> achieved {claude,codestral,qwen}=3 == floor 3,
    # diversity_ok True, but the lost gemini voice MUST still surface a notice.
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: (_absent(s) if s == "Windu" else _ok(s)) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 0  # 4 others answered, floor met
    combined = result.stdout + (result.stderr or "")
    assert "lost" in combined.lower() and "gemini" in combined.lower()


def test_cli_lenient_collapse_warns_exit_zero(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    # everyone collapses to qwen (Cilghal native, others degrade)
    table = {s: (_ok("Cilghal") if s == "Cilghal" else _degraded(s)) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 0
    combined = result.stdout + (result.stderr or "")
    assert "homogenized" in combined.lower()


def test_cli_strict_collapse_exit_two(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: (_ok("Cilghal") if s == "Cilghal" else _degraded(s)) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "--strict", "topic"])
    assert result.exit_code == 2  # PROVIDER_ERROR


def test_cli_strict_json_emits_block_then_exits_two(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: (_ok("Cilghal") if s == "Cilghal" else _degraded(s)) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "--json", "--strict", "topic"])
    assert result.exit_code == 2
    payload = json.loads(result.stdout)  # stdout is still pure JSON
    assert payload["diversity"]["ok"] is False


def test_cli_subset_floor_does_not_false_trip(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {"Yoda": _ok("Yoda"), "Windu": _ok("Windu")}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "-s", "Yoda,Windu", "--strict", "topic"])
    assert result.exit_code == 0  # designed 2 -> floor min(3,2)=2, met


def test_cli_unknown_seat_user_error(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    result = runner.invoke(app, ["brainstorm", "-s", "Vader", "topic"])
    assert result.exit_code == 1
    assert "unknown seat" in (result.stdout + (result.stderr or "")).lower()


def test_cli_empty_topic_user_error(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    result = runner.invoke(app, ["brainstorm"], input="")
    assert result.exit_code == 1
    assert "topic" in (result.stdout + (result.stderr or "")).lower()


def test_cli_all_absent_provider_error(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: _absent(s, "empty response") for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 2  # no seat responded -> PROVIDER_ERROR


def test_cli_all_unreachable_network_error(full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: _absent(s, "ConnectError: [Errno 61] Connection refused") for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "topic"])
    assert result.exit_code == 3  # NETWORK_ERROR


def test_cli_json_schema_pins_diversity_block(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    table = {s: _ok(s) for s in bs.SEATS}
    with patch.object(bs, "_ask", _ask_returning(table)):
        result = runner.invoke(app, ["brainstorm", "--json", "topic"])
    payload = json.loads(result.stdout)
    for k in ("designed_families", "achieved_families", "degraded_families", "effective_families",
              "floor", "ok", "strict", "answered_seats", "total_seats",
              "absent_seats", "degraded_seats", "redundant_families", "lost_designed_families"):
        assert k in payload["diversity"], k
    for row in payload["seats"]:
        for k in ("seat", "model_attempted", "model_used", "family", "status", "degraded",
                  "fallback_from", "response", "error"):
            assert k in row, k
        assert row["status"] in ("ok", "degraded", "absent")


def test_e2e_real_boundary_gemini_starve_then_escalate(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Headline real-boundary test: NO _ask patch. Drives the actual _summon + _ask +
    # JSON parse + starvation->escalation + diversity through an httpx.MockTransport,
    # exercising the integration the unit tests cannot (the max_tokens/timeout swap
    # bug lived exactly here and was invisible to the _ask-patched CLI tests).
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    calls: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model, toks = body["model"], body["max_tokens"]
        calls.append((model, toks))
        # Windu rides council-secure (gemini family); starve first budget then escalate.
        if model == "council-secure" and toks < bs.THINKING_BUDGET_ESCALATED:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
                "usage": {"completion_tokens_details": {"reasoning_tokens": 60}},
            })
        return httpx.Response(200, json={"choices": [{"message": {"content": f"{model} answer"}}]})

    real_client = bs.httpx.Client

    def factory(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    with patch.object(bs.httpx, "Client", factory), patch.object(bs, "_sleep"):
        result = runner.invoke(app, ["brainstorm", "--json", "--url", "http://127.0.0.1:4040", "topic"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    windu = next(r for r in payload["seats"] if r["seat"] == "Windu")
    # recovered on its OWN gemini model via escalation — never fell back to qwen
    assert windu["status"] == "ok"
    assert windu["family"] == "gemini"
    assert any(m == "council-secure" and t >= bs.THINKING_BUDGET_ESCALATED for m, t in calls)
    assert "gemini" in payload["diversity"]["achieved_families"]
    assert payload["diversity"]["achieved_families"] == [
        "claude", "codestral", "gemini", "grok", "heretic", "qwen",
    ]


# ───────────────────────── M-CLI-2: TLS fail-closed ─────────────────────────
def _mint_brainstorm_ca_and_leaf(tmp_path: Path, cn: str = "sanctum-mlx") -> tuple[Path, Path, Path]:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sanctum-test-ca")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = tmp_path / "ca.crt"
    leaf_pem = tmp_path / "server.crt"
    key_pem = tmp_path / "server.key"
    ca_pem.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    leaf_pem.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_pem, leaf_pem, key_pem


def test_ssl_verify_missing_ca_fails_closed(tmp_path: Path) -> None:
    from sanctum_cli.errors import LocalError

    missing = tmp_path / "no-such-ca.crt"
    with pytest.raises(LocalError, match="CA certificate not found"):
        bs._ssl_verify(missing)


def test_ssl_verify_directory_or_corrupt_pem_fails_closed(tmp_path: Path) -> None:
    from sanctum_cli.errors import LocalError

    with pytest.raises(LocalError, match="CA certificate not found"):
        bs._ssl_verify(tmp_path)

    bad_pem = tmp_path / "corrupt.crt"
    bad_pem.write_text("NOT A PEM FILE\n", encoding="utf-8")
    with pytest.raises(LocalError, match="invalid or unreadable CA certificate"):
        bs._ssl_verify(bad_pem)


def test_cli_missing_cacert_exits_local_error_without_network(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    missing = tmp_path / "missing-ca.crt"
    with patch.object(bs, "_summon", side_effect=AssertionError("must not attempt network")):
        result = runner.invoke(
            app,
            ["brainstorm", "--cacert", str(missing), "--url", "https://127.0.0.1:4040", "topic"],
        )
    assert result.exit_code == 4
    combined = (result.stdout + (result.stderr or "")).lower()
    assert "ca certificate not found" in combined


def test_tls_handshake_accepts_trusted_ca_and_rejects_untrusted_ca(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import gc
    import http.server
    import socketserver
    import ssl
    import threading
    import warnings

    ca_pem, leaf_pem, key_pem = _mint_brainstorm_ca_and_leaf(tmp_path, cn="sanctum-mlx")
    wrong_ca_dir = tmp_path / "other"
    wrong_ca_dir.mkdir()
    wrong_ca, _, _ = _mint_brainstorm_ca_and_leaf(wrong_ca_dir, cn="other-leaf")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"seats": {}}).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "model": "claude-sonnet",
                "choices": [{"message": {"content": "trusted TLS reply"}, "finish_reason": "stop"}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    class _TLSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        block_on_close = False

        def get_request(self) -> tuple[object, object]:
            sock, addr = super().get_request()
            try:
                if isinstance(sock, ssl.SSLSocket):
                    sock.do_handshake()
            except OSError:
                try:
                    sock.close()
                finally:
                    raise
            return sock, addr

        def handle_error(self, request: object, client_address: object) -> None:
            return

    httpd = _TLSServer(("127.0.0.1", 0), _Handler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(leaf_pem), keyfile=str(key_pem))
    httpd.socket = srv_ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"https://127.0.0.1:{port}"
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    try:
        # Trusted CA succeeds even though leaf CN=sanctum-mlx != 127.0.0.1.
        ctx = bs._ssl_verify(ca_pem)
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is False
        res = runner.invoke(
            app,
            ["brainstorm", "--json", "-s", "Yoda", "--cacert", str(ca_pem), "--url", url, "topic"],
        )
        assert res.exit_code == 0, res.stdout + (res.stderr or "")
        payload = json.loads(res.stdout)
        assert payload["seats"][0]["response"] == "trusted TLS reply"

        # Unrelated CA is rejected at TLS verification boundary (never verify=False).
        wrong_ctx = bs._ssl_verify(wrong_ca)
        bad_results = bs._summon(url, wrong_ctx, ["Yoda"], "topic", 100, 10.0)
        assert len(bad_results) == 1
        assert bad_results[0].status is Status.ABSENT
        assert bad_results[0].outcome == bs.Outcome.UNREACHABLE.value
        assert "CERTIFICATE_VERIFY_FAILED" in (bad_results[0].error or "")

        res_bad = runner.invoke(
            app,
            ["brainstorm", "-s", "Yoda", "--cacert", str(wrong_ca), "--url", url, "topic"],
        )
        assert res_bad.exit_code == 3
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()
