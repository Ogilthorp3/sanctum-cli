"""sanctum onboard — AI-provider chapter (``_run_ai_providers``).

  * Claude — an Anthropic API key (``via=direct``, Keychain
    ``anthropic-api-key``/``sanctum``). A proxy comes up only when the settings name one.
  * Gemini — Google AI / Gemini API key (Keychain ``google-ai-api-key``/``sanctum``).

A key is tried first. It goes into the Keychain, and its settings into instance.yaml, only
when it works. A key that does not work changes nothing.

Every test mocks the Keychain-write seam and the provider ``health()`` seam: NO live
API call, NO live network, and ``--yes`` never hangs on stdin.
"""

from __future__ import annotations

import getpass
import itertools
import sys
import warnings
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from sanctum_cli import config, recipes
from sanctum_cli.cli import app
from sanctum_cli.commands import chat, onboard, setup, setup_page
from sanctum_cli.errors import LocalError
from sanctum_cli.keychain import KeychainEntryMissingError
from sanctum_cli.providers import make_provider
from sanctum_cli.providers.base import HealthSnapshot

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()
REAL_LISTENS = onboard._listens


def _ok() -> HealthSnapshot:
    return HealthSnapshot(ok=True, latency_ms=12, quota_remaining=None, detail=None)


def _bad(detail: str = "401 unauthorized") -> HealthSnapshot:
    return HealthSnapshot(ok=False, latency_ms=None, quota_remaining=None, detail=detail)


@pytest.fixture(autouse=True)
def _no_live_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Onboard tests must never probe a real Firewalla bridge (firewalla-compat gate)."""
    monkeypatch.setattr("sanctum_cli.commands.screen_time._fetch_bridge_json", lambda path: None)


@pytest.fixture(autouse=True)
def _no_real_keychain_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never shell out to ``security`` to write/delete a real Keychain entry.

    Stub the LOW-LEVEL keychain-write + trifecta-mirror + revoke seams so even a
    test driving the REAL :func:`store_device_secret` never touches the host
    Keychain. A test that wants to observe a seam installs its own recorder over
    these (applied after this fixture, so it wins).
    """
    monkeypatch.setattr("sanctum_cli.commands.onboard._keychain_write", lambda *a, **k: None)
    monkeypatch.setattr("sanctum_cli.commands.onboard._mirror_to_trifecta", lambda **k: None)
    monkeypatch.setattr("sanctum_cli.commands.onboard._revoke_device_secret", lambda **k: None)


# ── Persistence helper (atomic YAML write, mirrors set_device_reference) ──


def test_set_provider_config_writes_blocks_preserving_siblings(tmp_path: Path) -> None:
    """cli.providers.{claude,gemini} + cli.default_provider land; siblings survive; .bak."""
    inst = tmp_path / "instance.yaml"
    inst.write_text(
        "instance:\n  name: X\n  slug: x\n"
        "services:\n  proxyd:\n    port: 4040\n"
        "cli:\n  telemetry:\n    enabled: true\n",
        encoding="utf-8",
    )
    onboard.set_provider_config(
        claude={"via": "proxy", "endpoint": "http://127.0.0.1:2001"},
        gemini={"model": "gemini-2.5-pro"},
        default_provider="claude",
        path=inst,
    )
    data = yaml.safe_load(inst.read_text(encoding="utf-8"))
    assert data["cli"]["providers"]["claude"]["via"] == "proxy"
    assert data["cli"]["providers"]["claude"]["endpoint"] == "http://127.0.0.1:2001"
    assert data["cli"]["providers"]["gemini"]["model"] == "gemini-2.5-pro"
    assert data["cli"]["default_provider"] == "claude"
    # Sibling blocks untouched — both top-level and inside cli:.
    assert data["services"]["proxyd"]["port"] == 4040
    assert data["instance"]["slug"] == "x"
    assert data["cli"]["telemetry"]["enabled"] is True
    assert (tmp_path / "instance.yaml.bak").exists()


def test_set_provider_config_partial_only_touches_given_keys(tmp_path: Path) -> None:
    """Persisting only Gemini leaves an existing claude block and default alone."""
    inst = tmp_path / "instance.yaml"
    inst.write_text(
        "instance:\n  name: X\n  slug: x\n"
        "cli:\n  default_provider: gemini\n"
        "  providers:\n    claude:\n      via: direct\n",
        encoding="utf-8",
    )
    onboard.set_provider_config(gemini={"model": "gemini-2.5-pro"}, path=inst)
    data = yaml.safe_load(inst.read_text(encoding="utf-8"))
    assert data["cli"]["providers"]["gemini"]["model"] == "gemini-2.5-pro"
    # claude block + default_provider preserved (not given → not clobbered).
    assert data["cli"]["providers"]["claude"]["via"] == "direct"
    assert data["cli"]["default_provider"] == "gemini"


def test_set_provider_config_result_loads_under_schema(tmp_path: Path) -> None:
    """The persisted YAML round-trips through the real config loader (contract)."""
    from sanctum_cli import config

    inst = tmp_path / "instance.yaml"
    inst.write_text("instance:\n  name: X\n  slug: x\n", encoding="utf-8")
    onboard.set_provider_config(
        claude={"via": "direct", "endpoint": "https://api.anthropic.com"},
        gemini={"model": "gemini-2.5-pro"},
        default_provider="gemini",
        path=inst,
    )
    cfg = config.load(inst)
    assert cfg.cli.providers.claude.via == "direct"
    assert cfg.cli.default_provider == "gemini"


# ── Gate wiring (the chapter is recipe-listed data) ──────────────────


def test_ai_providers_gate_listed_in_family_recipe() -> None:
    """The AI chapter is recipe-listed data; gates only reference real recipes."""
    assert "ai-providers" in onboard.RECIPE_GATES["family"]
    assert set(onboard.RECIPE_GATES) <= set(recipes.BUILTINS)


# ── Universal arc: ai-providers is wired into EVERY recipe ──
# The Apple-arc is universal — the recipe only chooses the backup scope, so the
# "Your AI" chapter must run on `family`, `operator`, AND `code`. A recipe that
# lists no gates would render the chapter banner but silently never connect a
# provider, so each built-in recipe carries the `ai-providers` gate.


def test_ai_providers_gate_listed_in_every_builtin_recipe() -> None:
    """`ai-providers` is in family, operator, AND code — the arc is universal."""
    for recipe in ("family", "operator", "code"):
        assert "ai-providers" in onboard.RECIPE_GATES[recipe], recipe
    # Gates may only key on recipes that actually exist (no phantom recipes).
    assert set(onboard.RECIPE_GATES) <= set(recipes.BUILTINS)
    # operator and code carry their own gate tuple (not just family).
    assert "operator" in onboard.RECIPE_GATES
    assert "code" in onboard.RECIPE_GATES


def test_ai_providers_dispatch_branch_exists() -> None:
    """The dispatcher wires the listed name to `_run_ai_providers` — registration
    is not enough; a listed gate with no branch would be dead data."""
    import inspect

    src = inspect.getsource(onboard._run_gate)
    assert 'gate == "ai-providers"' in src
    assert "_run_ai_providers(yes=yes)" in src


def test_ai_providers_dispatch_invokes_handler() -> None:
    """`_run_gate('ai-providers', ...)` behaviorally routes to `_run_ai_providers`."""
    seen: dict[str, Any] = {}
    with patch(
        "sanctum_cli.commands.onboard._run_ai_providers",
        lambda *, yes: seen.update(yes=yes),
    ):
        onboard._run_gate("ai-providers", yes=True)
    assert seen == {"yes": True}


def test_ai_providers_runs_in_operator_and_code_chapters() -> None:
    """The "Your AI" chapter actually activates `ai-providers` for operator + code.

    The orchestrator runs only the gates the active recipe lists, partitioned by
    chapter (`_chapter_active_gates`). For the arc to read identically on every
    recipe, the "Your AI" chapter must resolve to `('ai-providers',)` on operator
    and code, not the empty tuple (which would render the banner but connect nothing).
    """
    for recipe in ("family", "operator", "code"):
        assert onboard._chapter_active_gates("Your AI", recipe) == ("ai-providers",), recipe


def test_ai_providers_precedes_network_gates_in_every_recipe() -> None:
    """Placement (tools-before-data): `ai-providers` is listed ahead of the network
    gates in each recipe tuple, matching the family ordering decision — so the
    RECIPE_GATES order honors AI → Network within the gate-driven chapters."""
    network_gates = {"firewalla-pairing", "firewalla-compat", "network-gear"}
    for recipe in ("family", "operator", "code"):
        gates = onboard.RECIPE_GATES[recipe]
        ai_idx = gates.index("ai-providers")
        for net_gate in network_gates & set(gates):
            assert ai_idx < gates.index(net_gate), (recipe, net_gate)


# ── --yes skips the whole chapter (no prompt, no write) ──────────────


def _invoke_family_onboard_yes() -> tuple[int, str]:
    with (
        patch("sanctum_cli.commands.onboard.backup_cmd.backup_estimate"),
        patch("sanctum_cli.commands.onboard.backup_cmd.backup_run"),
        patch("sanctum_cli.commands.onboard._dispatch_cloud_setup"),
        patch(
            "sanctum_cli.commands.onboard._run_canary",
            return_value=onboard.CanaryOutcome.VERIFIED,
        ),
    ):
        result = runner.invoke(app, ["onboard", "--recipe", "family", "--yes"])
    return result.exit_code, " ".join(result.stdout.split())


def test_ai_providers_yes_skips_without_prompting_or_writing(
    full_instance_yaml: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--yes must SKIP the interactive chapter — no prompt, no health, no write."""
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(full_instance_yaml))
    health_called = {"n": 0}
    monkeypatch.setattr(
        "sanctum_cli.commands.onboard._provider_health",
        lambda *_: health_called.__setitem__("n", health_called["n"] + 1) or _ok(),
    )
    store_called = {"n": 0}
    monkeypatch.setattr(
        "sanctum_cli.commands.onboard.store_device_secret",
        lambda **k: store_called.__setitem__("n", store_called["n"] + 1),
    )
    code, out = _invoke_family_onboard_yes()
    assert code == 0, out
    assert "Your AI" in out
    assert "skipped" in out
    assert health_called["n"] == 0
    assert store_called["n"] == 0
    assert "onboarding complete" in out


# ── Interactive harness ──────────────────────────────────────────────


def _invoke_family_onboard_interactive(input_text: str) -> tuple[int, str]:
    """`onboard --recipe family` (no --yes), feeding stdin; OTHER gates mocked out."""
    with (
        patch("sanctum_cli.commands.onboard.backup_cmd.backup_estimate"),
        patch("sanctum_cli.commands.onboard.backup_cmd.backup_run"),
        patch("sanctum_cli.commands.onboard._dispatch_cloud_setup"),
        patch(
            "sanctum_cli.commands.onboard._run_canary",
            return_value=onboard.CanaryOutcome.VERIFIED,
        ),
        # Every OTHER interactive gate has its own tests; mock them so they don't
        # consume THIS chapter's stdin.
        patch("sanctum_cli.commands.onboard._run_identity_setup"),
        patch("sanctum_cli.commands.onboard._run_family_setup"),
        patch("sanctum_cli.commands.onboard._run_firewalla_pairing"),
        patch("sanctum_cli.commands.onboard._run_firewalla_compat"),
        patch("sanctum_cli.commands.onboard._run_network_gear"),
        patch("sanctum_cli.commands.onboard._run_haus_scan"),
        patch("sanctum_cli.commands.onboard._run_wifi_identity"),
        # HA Green is a later interactive gate (own tests); mock it so a real TCP
        # probe to 10.0.0.3 never runs and it never consumes this chapter's stdin.
        patch("sanctum_cli.commands.onboard._run_ha_green"),
        # Network-resilience is the last interactive gate (own tests); mock it so a
        # real posture probe / DHCP flip / daemon install never runs here.
        patch("sanctum_cli.commands.onboard._run_network_resilience"),
        # Mesh-join is an interactive gate (own tests); mock it so it never runs here.
        patch("sanctum_cli.commands.onboard._run_mesh_join"),
        # getpass routes to /dev/tty by default which breaks under non-TTY / background runners;
        # redirect it to sys.stdin so CliRunner's simulated input stream is read.
        patch("getpass.getpass", lambda prompt="", stream=None: sys.stdin.readline().rstrip("\n")),
        # The masked key prompt (Prompt.ask(password=True)) routes to getpass, which
        # emits GetPassWarning under CliRunner's non-TTY stdin; pyproject turns
        # warnings into errors, so suppress only that benign one here (production has
        # a real TTY; masking is the security-correct default).
        warnings.catch_warnings(),
    ):
        warnings.simplefilter("ignore", getpass.GetPassWarning)
        result = runner.invoke(app, ["onboard", "--recipe", "family"], input=input_text)
    return result.exit_code, " ".join(result.stdout.split())


# ── What the setup does with a key ───────────────────────────────────

PROXY = {"via": "proxy", "endpoint": "http://127.0.0.1:3456"}
CLAUDE = {"via": "direct", "endpoint": "https://api.anthropic.com"}
GEMINI = {"via": "direct"}
CLAUDE_KEY, GEMINI_KEY = "anthropic-api-key", "google-ai-api-key"


class Companies:
    """The Keychain, and what the 2 companies and the local proxy say to a key."""

    def __init__(self, settings: Path) -> None:
        self.settings = settings
        self.kept: dict[str, str] = {}
        self.good = {"sk-ant-good", "sk-ant-new", "AIza-good"}
        self.refusal = "AuthenticationError: Error code: 401 - invalid x-api-key"
        self.proxy_answers = False
        self.tried: list[config.Providers] = []

    def health(self, kind: str, cfg: config.Config, key: str | None = None) -> HealthSnapshot:
        self.tried.append(cfg.cli.providers)
        if getattr(cfg.cli.providers, kind).via == "proxy":
            return _ok() if self.proxy_answers else _bad("ConnectError: refused")
        service = CLAUDE_KEY if kind == "claude" else GEMINI_KEY
        return _ok() if (key or self.kept.get(service)) in self.good else _bad(self.refusal)

    def cli(self) -> dict[str, Any]:
        """The ``cli`` part of the settings file."""
        text = self.settings.read_text(encoding="utf-8") if self.settings.exists() else ""
        return (yaml.safe_load(text) or {}).get("cli", {})


@pytest.fixture
def companies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Companies:
    state = Companies(tmp_path / "instance.yaml")

    def read(account: str, service: str) -> str:
        assert account == "sanctum"
        if service not in state.kept:
            raise KeychainEntryMissingError(f"Keychain entry missing: {service}")
        return state.kept[service]

    def store(*, service: str, account: str, secret: str) -> None:
        assert account == "sanctum"
        state.kept[service] = secret

    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(state.settings))
    monkeypatch.setattr(onboard.keychain, "read", read)
    monkeypatch.setattr(onboard, "store_device_secret", store)
    monkeypatch.setattr(onboard, "_provider_health", state.health)
    monkeypatch.setattr(onboard, "_listens", lambda url: False)
    monkeypatch.setattr(onboard, "_brain_needs", lambda: "")
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: False)  # a normal Mac
    return state


def _in_the_terminal(monkeypatch: pytest.MonkeyPatch, *answers: str) -> str:
    """The user gives 1 answer to each question. Returns all that is on the screen."""
    left = list(answers)

    def ask(question: str, **options: Any) -> str:
        onboard.console.print(question)
        return left.pop(0) or options["default"]

    monkeypatch.setattr(onboard.Prompt, "ask", staticmethod(ask))
    with onboard.console.capture() as said:
        onboard._run_ai_providers(yes=False)
    assert left == [], "nobody asked for these answers"
    return " ".join(said.get().split())


def _in_the_browser(claude: str, gemini: str) -> str:
    """The same 2 keys on the page of ``sanctum setup``, and its 1 button."""
    said = setup.do_action("provider", "save", {"claude": claude, "gemini": gemini})
    return " ".join(str(part["detail"]) for part in (*said.get("each", {}).values(), said))


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize(
    ("keys", "service", "settings"),
    [
        (("sk-ant-good", ""), CLAUDE_KEY, {"claude": CLAUDE}),
        # No name of a model: an update can bring a new one when Google retires the old one.
        (("", "AIza-good"), GEMINI_KEY, {"gemini": GEMINI}),
    ],
)
def test_a_key_that_works_is_stored_with_its_settings(
    monkeypatch: pytest.MonkeyPatch,
    companies: Companies,
    keys: tuple[str, str],
    service: str,
    settings: dict[str, Any],
    browser: bool,
) -> None:
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert companies.kept == {service: "".join(keys)}
    assert companies.cli() == {"providers": settings, "default_provider": next(iter(settings))}
    assert "connected" in said


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("before", ["", "sk-ant-good"])
@pytest.mark.parametrize(
    ("refusal", "words"),
    [
        ("AuthenticationError: Error code: 401 - invalid x-api-key", "does not accept this key"),
        ("APIConnectionError: Connection error.", "no good answer from Anthropic"),
    ],
)
def test_a_key_that_does_not_work_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    companies: Companies,
    before: str,
    refusal: str,
    words: str,
    browser: bool,
) -> None:
    """Anthropic shows a key only once. A typo in a second setup deleted the key that worked."""
    companies.refusal = refusal
    config.ensure()
    if before:
        companies.kept[CLAUDE_KEY] = before
        onboard.set_provider_config(claude=CLAUDE, default_provider="claude")
    kept, settings = dict(companies.kept), companies.cli()
    keys = ("sk-ant-typo", "")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert (companies.kept, companies.cli()) == (kept, settings)
    assert words in said
    if browser:
        assert "Nothing was stored for Claude." in said
    else:
        assert ("The key on this Mac stays as it is" in said) is bool(before)
        assert ("Nothing was stored" in said) is not bool(before)


@pytest.mark.parametrize("browser", [False, True])
def test_the_settings_come_back_for_a_key_that_is_on_this_mac(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool
) -> None:
    """After ``sanctum keys restore`` on a new Mac, the key is there and the settings are not."""
    companies.kept[CLAUDE_KEY] = "sk-ant-good"
    if browser:
        said = _in_the_browser(" ", "")
    else:
        said = _in_the_terminal(monkeypatch, "", "")
        assert "Claude API key (enter keeps the one on this Mac)" in said
        assert "Gemini API key (enter to skip)" in said
    assert "Claude connected" in said
    assert companies.kept == {CLAUDE_KEY: "sk-ant-good"}
    assert companies.cli() == {"providers": {"claude": CLAUDE}, "default_provider": "claude"}


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize(
    ("before", "keys", "answers"),
    [
        ("claude", ("", "AIza-good"), "claude"),
        ("gemini", ("sk-ant-new", ""), "gemini"),
        ("claude does not work", ("", "AIza-good"), "gemini"),
        ("mlx_local", ("sk-ant-new", ""), "claude"),
        ("", ("sk-ant-new", "AIza-good"), "claude"),
    ],
)
def test_a_second_key_moves_nobodys_questions(
    monkeypatch: pytest.MonkeyPatch,
    companies: Companies,
    before: str,
    keys: tuple[str, str],
    answers: str,
    browser: bool,
) -> None:
    """The words may be private. A new key for Google took them away from Anthropic."""
    config.ensure()
    provider = before.split(" ", 1)[0]
    if provider == "claude":
        companies.kept[CLAUDE_KEY] = "sk-ant-good" if before == provider else "sk-ant-gone"
        onboard.set_provider_config(claude=CLAUDE)
    elif provider == "gemini":
        companies.kept[GEMINI_KEY] = "AIza-good"
        onboard.set_provider_config(gemini=GEMINI)
    if provider:
        onboard.set_provider_config(default_provider=provider)
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert companies.cli()["default_provider"] == answers
    how = "still" if before == answers else "now"
    assert f"`sanctum chat` {how} sends your questions to {answers.title()}." in said
    for other in ("claude", "gemini"):
        new = bool(keys[("claude", "gemini").index(other)])
        assert (f"`sanctum chat --provider {other}` asks" in said) is (new and other != answers)


@pytest.mark.parametrize("chosen", ["claude", "gemini"])
def test_2_new_keys_and_a_choice_that_stands_in_the_settings_already(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, chosen: str
) -> None:
    """The first question of the setup decided, and not the user."""
    config.ensure()
    onboard.set_provider_config(default_provider=chosen)
    said = _in_the_terminal(monkeypatch, "sk-ant-new", "AIza-good")
    assert companies.cli()["default_provider"] == chosen
    assert f"`sanctum chat` now sends your questions to {chosen.title()}." in said


@pytest.mark.parametrize("needs", ["", "It needs 16 GB of memory, and this Mac has 8 GB."])
def test_nobody_gets_the_way_to_a_brain_that_this_mac_can_never_have(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, needs: str
) -> None:
    monkeypatch.setattr(onboard, "_brain_needs", lambda: needs)
    said = _in_the_terminal(monkeypatch, "sk-ant-good", "")
    way = "After `sanctum haus install`, `sanctum chat --provider mlx_local` asks this Mac."
    assert (way in said) is (needs == "")
    assert ("mlx_local" in said) is (needs == "")
    monkeypatch.setattr(onboard, "no_local_brain", lambda: "")  # it is installed
    way = "\n`sanctum chat --provider mlx_local` asks this Mac."
    said = onboard.where_chat_goes("claude", ["claude"], moved=True)
    assert (way in said) is (needs == "")
    assert companies.kept


# ── Enter at a key that is on this Mac ───────────────────────────────


OWN = """\
# my own words
instance: {name: X, slug: x}
cli:
  default_provider: ANSWERS
  providers:
    claude: {via: direct, model: claude-opus-5-5, max_tokens: 9000, timeout_s: 600}  # mine
    gemini: {via: direct, model: gemini-9-pro}
    mlx_local: {endpoint: 'http://127.0.0.1:9999', model: x}
"""


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("answers", ["claude", "gemini", "mlx_local"])
def test_enter_at_a_key_that_works_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool, answers: str
) -> None:
    """It moved the questions to Claude, and it threw away the model that the user chose."""
    companies.kept = {CLAUDE_KEY: "sk-ant-good", GEMINI_KEY: "AIza-good"}
    before = OWN.replace("ANSWERS", answers)
    companies.settings.write_text(before, encoding="utf-8")
    said = _in_the_browser(" ", " ") if browser else _in_the_terminal(monkeypatch, "", "")
    assert companies.settings.read_text(encoding="utf-8") == before
    who = "asks your local model" if answers == "mlx_local" else f"to {answers.title()}."
    assert f"`sanctum chat` still {'' if answers == 'mlx_local' else 'sends your questions '}{who}" in said
    assert "now" not in said
    for other in ("claude", "gemini"):
        assert (f"`sanctum chat --provider {other}` asks" in said) is (other != answers)


@pytest.mark.parametrize("browser", [False, True])
def test_enter_keeps_a_proxy_that_works(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool
) -> None:
    companies.kept = {CLAUDE_KEY: "sk-ant-good"}
    companies.proxy_answers = True
    config.ensure()
    onboard.set_provider_config(claude=PROXY, default_provider="claude")
    before = companies.cli()
    assert "Claude connected" in (
        _in_the_browser(" ", "") if browser else _in_the_terminal(monkeypatch, "", "")
    )
    assert companies.cli() == before


GEMINI_PROXY = {"via": "proxy", "proxy_url": "http://127.0.0.1:8888"}


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("answers", ["claude", "mlx_local"])
def test_enter_never_puts_a_key_in_place_of_a_proxy(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool, answers: str
) -> None:
    """The proxy was silent for a moment, and there was a key on this Mac. Enter threw the proxy
    out of the settings, and from then on the company billed each question."""
    companies.kept = {CLAUDE_KEY: "sk-ant-good", GEMINI_KEY: "AIza-good"}
    config.ensure()
    onboard.set_provider_config(claude=PROXY, gemini=GEMINI_PROXY, default_provider=answers)
    before = companies.settings.read_bytes()
    said = _in_the_browser(" ", " ") if browser else _in_the_terminal(monkeypatch, *[""] * 4)
    assert companies.settings.read_bytes() == before
    for port in (3456, 8888):
        assert f"your own proxy at http://127.0.0.1:{port}" in said
    assert said.count("takes its place") == 2
    assert said.count("ConnectError: refused") == 2
    assert "Claude connected" not in said
    assert "Gemini connected" not in said
    if browser:  # it has no question, so it names the place that has one
        assert said.count("run `sanctum onboard` and choose 2") == 2
    for kind, port in (("claude", 3456), ("gemini", 8888)):
        empty = f"Empty keeps your own proxy at http://127.0.0.1:{port}."
        assert onboard.what_empty_means(kind) == empty


@pytest.mark.parametrize("works", [True, False])
def test_an_empty_field_keeps_a_proxy_without_any_key(companies: Companies, works: bool) -> None:
    companies.proxy_answers = works
    config.ensure()
    onboard.set_provider_config(gemini=GEMINI_PROXY)
    result = setup.do_action("provider", "save", {})
    said = result["each"]["gemini"]["detail"]
    assert result["ok"] is works
    assert "Gemini connected" in said if works else "does not answer" in said
    assert "choose 2" not in said, "there is no key on this Mac"
    assert companies.cli()["providers"] == {"gemini": GEMINI_PROXY}


def test_2_takes_the_key_that_is_on_this_mac_also_for_gemini(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    companies.kept = {GEMINI_KEY: "AIza-good"}
    config.ensure()
    onboard.set_provider_config(gemini=GEMINI_PROXY, default_provider="mlx_local")
    said = _in_the_terminal(monkeypatch, "", "2", "")
    assert "2 Google API key" in said
    assert companies.cli()["providers"] == {"gemini": GEMINI}


def test_no_settings_yet_and_no_key_means_that_it_needs_one(companies: Companies) -> None:
    assert onboard.what_empty_means("claude") == ""
    companies.settings.write_text("cli: [", encoding="utf-8")
    assert onboard.what_empty_means("gemini") == ""


@pytest.mark.parametrize("browser", [False, True])
def test_a_key_that_the_user_gives_takes_the_place_of_a_proxy(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool
) -> None:
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: True)  # the local brain
    config.ensure()
    onboard.set_provider_config(claude=PROXY, gemini=GEMINI_PROXY, default_provider="mlx_local")
    keys = ("sk-ant-new", "AIza-good")
    answers = ("1", keys[0], "1", keys[1])
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *answers)
    assert companies.cli()["providers"] == {"claude": CLAUDE, "gemini": GEMINI}
    assert "`sanctum chat --provider gemini` asks Gemini." in said


@pytest.mark.parametrize(("engine", "model"), [(False, False), (True, False), (True, True)])
def test_a_key_that_was_here_answers_only_when_nobody_does(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, engine: bool, model: bool
) -> None:
    """After ``sanctum keys restore``: the keys are there, and the settings are not. An engine
    without a model answers nobody."""
    haus_cmd = "sanctum_cli.commands.haus_cmd"
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: engine)
    monkeypatch.setattr(f"{haus_cmd}.is_rust_suite_installed", lambda: engine)
    monkeypatch.setattr(f"{haus_cmd}.has_local_model", lambda _state: model)
    companies.kept = {GEMINI_KEY: "AIza-good"}
    said = _in_the_terminal(monkeypatch, "", "")
    assert companies.cli()["providers"] == {"gemini": GEMINI}
    assert companies.cli().get("default_provider") == (None if model else "gemini")
    assert ("still asks your local model" in said) is model
    assert ("now sends your questions to Gemini" in said) is not model


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("claude", ["sk-ant-new", " "])
def test_only_a_new_key_takes_the_questions_from_the_brain(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, claude: str, browser: bool
) -> None:
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: True)
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.is_rust_suite_installed", lambda: True)
    monkeypatch.setattr("sanctum_cli.commands.haus_cmd.has_local_model", lambda _state: True)
    companies.kept = {CLAUDE_KEY: "sk-ant-good"}
    config.ensure()
    onboard.set_provider_config(claude=CLAUDE, default_provider="mlx_local")
    if browser:
        said = _in_the_browser(claude, "")
    else:
        said = _in_the_terminal(monkeypatch, claude.strip(), "")
    is_new = claude == "sk-ant-new"
    assert companies.cli()["default_provider"] == ("claude" if is_new else "mlx_local")
    words = "now sends your questions to Claude." if is_new else "still asks your local model."
    assert f"`sanctum chat` {words}" in said


@pytest.mark.parametrize("browser", [False, True])
def test_without_a_word_about_the_default_the_first_company_stays(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool
) -> None:
    """The settings on our site have no ``default_provider``. Then a key for Google took the
    questions away from Anthropic."""
    companies.kept = {CLAUDE_KEY: "sk-ant-good"}
    companies.settings.write_text(
        "instance: {name: X, slug: x}\ncli: {providers: {claude: {via: direct}}}\n", encoding="utf-8"
    )
    keys = ("", "AIza-good")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert companies.cli()["default_provider"] == "claude"
    assert "`sanctum chat` still sends your questions to Claude." in said


def test_after_a_restore_the_old_key_comes_before_the_new_one(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    companies.kept = {CLAUDE_KEY: "sk-ant-good"}
    said = _in_the_terminal(monkeypatch, "", "AIza-good")
    assert companies.cli()["default_provider"] == "claude"
    assert "`sanctum chat` now sends your questions to Claude." in said


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("gemini", ["AIza-good", ""])
@pytest.mark.parametrize(
    ("refusal", "is_over"),
    [
        ("AuthenticationError: Error code: 401 - invalid x-api-key", True),
        ("Keychain entry missing: anthropic-api-key", True),
        ("APIConnectionError: Connection error.", False),
    ],
)
def test_a_company_that_refuses_the_key_loses_the_questions(
    monkeypatch: pytest.MonkeyPatch,
    companies: Companies,
    refusal: str,
    is_over: bool,
    gemini: str,
    browser: bool,
) -> None:
    """The setup said that they still go to Claude, and Claude refused each of them. An outage is
    over tomorrow, so it moves nothing. A new key does: somebody wants an answer today."""
    companies.kept = {CLAUDE_KEY: "sk-ant-gone", GEMINI_KEY: "AIza-good"}
    companies.refusal = refusal
    config.ensure()
    onboard.set_provider_config(claude=CLAUDE, gemini=GEMINI, default_provider="claude")
    if browser:
        said = _in_the_browser(" ", gemini or " ")
    else:
        said = _in_the_terminal(monkeypatch, "", gemini)
    moves = is_over or bool(gemini)
    assert companies.cli()["default_provider"] == ("gemini" if moves else "claude")
    words = "now sends your questions to Gemini." if moves else "still sends your questions to Claude."
    assert f"`sanctum chat` {words}" in said


@pytest.mark.parametrize("brain", ["no engine", "no model", "ready"])
def test_after_the_setup_the_one_that_it_names_can_answer(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, brain: str
) -> None:
    """Every mix of settings, keys and answers. Each repair of this forgot another one."""
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: brain != "no engine")
    haus_cmd = "sanctum_cli.commands.haus_cmd"
    monkeypatch.setattr(f"{haus_cmd}.is_rust_suite_installed", lambda: brain != "no engine")
    monkeypatch.setattr(f"{haus_cmd}.has_local_model", lambda _state: brain == "ready")
    cli: dict[str, Any] = {}

    def ensure() -> config.Config:
        return config.Config.model_validate({"instance": {"name": "X", "slug": "x"}, "cli": cli})

    def write(*, default_provider: str | None, **blocks: dict[str, Any] | None) -> None:
        cli["providers"] |= {name: block for name, block in blocks.items() if block}
        if default_provider:
            cli["default_provider"] = default_provider
            if "routing" in cli:
                cli["routing"] = {"fallback": default_provider}

    monkeypatch.setattr(config, "ensure", ensure)
    monkeypatch.setattr(onboard, "set_provider_config", write)

    def works(who: str | None) -> bool:
        if who == "mlx_local":
            return brain == "ready"
        return who is not None and companies.health(who, ensure()).ok

    mixes = itertools.product(
        ({}, {"claude": CLAUDE}, {"gemini": GEMINI}, {"claude": CLAUDE, "gemini": GEMINI}),
        (None, "claude", "gemini", "mlx_local"),
        (None, "claude", "gemini", "mlx_local"),
        ("", "sk-ant-good", "sk-ant-gone"),
        ("", "AIza-good", "AIza-gone"),
        ("", "sk-ant-new", "a typo"),
        ("", "AIza-good", "a typo"),
    )
    for blocks, default, fallback, *old, claude, gemini in mixes:
        cli.clear()
        cli |= {"providers": dict(blocks)} | ({"default_provider": default} if default else {})
        cli |= {"routing": {"fallback": fallback}} if fallback else {}
        companies.kept = {
            name: key for name, key in zip((CLAUDE_KEY, GEMINI_KEY), old, strict=True) if key
        }
        before = chat.who_answers(ensure().cli)
        worked = works(before)
        tried = {kind: onboard.connect(kind, key) for kind, key in (("claude", claude), ("gemini", gemini))}
        found = {kind: connection for kind, connection in tried.items() if not connection.problem}
        if not found:
            continue
        said = onboard.save_connections(found)
        after = chat.who_answers(ensure().cli)
        mix = (blocks, default, fallback, old, claude, gemini)
        assert works(after), mix
        words = "asks your local" if after == "mlx_local" else f"sends your questions to {str(after).title()}"
        assert f"{words}" in said.splitlines()[0], mix
        new = [kind for kind in found if found[kind].is_new]
        if worked and (before != "mlx_local" or not new):
            assert after == before, mix


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("default", ["", "claude", "mlx_local"])
def test_a_new_choice_wins_over_an_old_fallback(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, default: str, browser: bool
) -> None:
    """``routing.fallback`` wins over ``default_provider``, and the setup wrote only that one. So
    the user gave a key, and the questions went on to the old provider."""
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: True)
    named = f"default_provider: {default}, " if default else ""
    companies.settings.write_text(
        f"instance: {{name: X, slug: x}}\ncli: {{{named}routing: {{fallback: mlx_local}}}}\n",
        encoding="utf-8",
    )
    keys = ("sk-ant-new", "")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert chat.usual_provider(config.load().cli) == "claude"
    assert companies.cli()["default_provider"] == "claude"
    assert companies.cli()["routing"] == {"fallback": "claude"}
    assert "`sanctum chat` now sends your questions to Claude." in said
    assert (
        "The setup also changed `cli.routing.fallback` from mlx_local to claude, "
        "because it wins over `cli.default_provider`."
    ) in said


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("default", ["", "gemini", "mlx_local"])
def test_a_fallback_that_names_the_choice_already_needs_no_word(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, default: str, browser: bool
) -> None:
    """The program behind ``fallback: claude`` works, so a key for Google takes nothing from it."""
    monkeypatch.setattr("sanctum_cli.haus.is_present", lambda _part: True)
    companies.proxy_answers = True
    named = f"default_provider: {default}, " if default else ""
    companies.settings.write_text(
        f"instance: {{name: X, slug: x}}\ncli: {{{named}routing: {{fallback: claude}}}}\n",
        encoding="utf-8",
    )
    keys = ("", "AIza-good")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert companies.cli()["routing"] == {"fallback": "claude"}
    assert companies.cli()["default_provider"] == "claude"
    assert "`sanctum chat` still sends your questions to Claude." in said
    assert "The setup also changed" not in said


def test_a_choice_for_1_shell_does_not_go_into_the_settings(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    companies.kept = {CLAUDE_KEY: "sk-ant-good", GEMINI_KEY: "AIza-good"}
    config.ensure()
    onboard.set_provider_config(claude=CLAUDE, gemini=GEMINI, default_provider="claude")
    monkeypatch.setenv("SANCTUM_PROVIDER", "gemini")
    said = _in_the_terminal(monkeypatch, "sk-ant-new", "")
    assert companies.cli()["default_provider"] == "claude"
    assert "`sanctum chat` still sends your questions to Gemini." in said


@pytest.mark.parametrize("browser", [False, True])
def test_a_new_key_keeps_what_the_user_chose(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool
) -> None:
    chosen = {"model": "claude-opus-5-5", "max_tokens": 9000, "timeout_s": 600}
    config.ensure()
    onboard.set_provider_config(
        claude=CLAUDE | chosen | {"keychain": {"service": "old", "account": "old"}},
        gemini={"model": "gemini-2.5-pro"},  # the setup of 1.0.22 wrote this one
    )
    keys = ("sk-ant-new", "AIza-good")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert companies.cli()["providers"] == {"claude": CLAUDE | chosen, "gemini": GEMINI}
    assert any(tried.claude.model == "claude-opus-5-5" for tried in companies.tried)
    assert "Claude connected" in said


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("model", ["claude-opus-1", ""])
def test_a_model_that_the_company_does_not_know_is_named(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, browser: bool, model: str
) -> None:
    companies.refusal = "NotFoundError: Error code: 404"
    config.ensure()
    onboard.set_provider_config(claude=CLAUDE | ({"model": model} if model else {}))
    keys = ("sk-ant-typo", "")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert "no good answer from Anthropic (NotFoundError: Error code: 404)" in said
    assert ("Your settings name the model claude-opus-1." in said) is bool(model)


OFFLINE = "APIConnectionError: Connection error."
REFUSED = "AuthenticationError: Error code: 401 - invalid x-api-key"
THEIRS = "http://127.0.0.1:4000"


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize(
    ("chosen", "refusal", "words"),
    [
        # A model can only be the reason when the company says that it does not have it.
        ({"model": "claude-opus-5-5"}, OFFLINE, f"no good answer from Anthropic ({OFFLINE})"),
        (
            {"model": "claude-opus-1"},
            "NotFoundError: 404",
            "no good answer from Anthropic (NotFoundError: 404). Your settings name the model "
            "claude-opus-1. To use the normal one, remove the `model` that stands under "
            "`cli.providers.claude` in ~/.sanctum/instance.yaml",
        ),
        ({"endpoint": "https://api.anthropic.com/"}, OFFLINE, f"from Anthropic ({OFFLINE})"),
        (
            {"endpoint": THEIRS, "model": "mine"},
            OFFLINE,
            f"no good answer from {THEIRS} ({OFFLINE}). That address comes from your settings. To ask "
            "Anthropic, remove the `endpoint` that stands under `cli.providers.claude` in "
            "~/.sanctum/instance.yaml",
        ),
        ({"endpoint": THEIRS}, REFUSED, f"{THEIRS} does not accept this key. That address comes"),
    ],
)
def test_the_reason_names_a_setting_only_when_it_can_be_the_reason(
    monkeypatch: pytest.MonkeyPatch,
    companies: Companies,
    chosen: dict[str, str],
    refusal: str,
    words: str,
    browser: bool,
) -> None:
    """Without a network the setup blamed the model, and it blamed Anthropic for another address."""
    companies.refusal = refusal
    config.ensure()
    onboard.set_provider_config(claude=CLAUDE | chosen)
    keys = ("sk-ant-typo", "")
    said = _in_the_browser(*keys) if browser else _in_the_terminal(monkeypatch, *keys)
    assert words in said
    blames = "your settings" in words.lower() or refusal == REFUSED
    assert ("your settings" in said.lower()) is blames


@pytest.mark.parametrize("bad", ["claude", "gemini"])
def test_1_button_keeps_the_good_key_and_names_the_bad_one(companies: Companies, bad: str) -> None:
    """Each key had its own button. A press on 1 of them, and then Continue, lost the other key."""
    keys = {"claude": "sk-ant-good", "gemini": "AIza-good"} | {bad: "a typo"}
    good, company = ("gemini", "Anthropic") if bad == "claude" else ("claude", "Google")
    said = setup.do_action("provider", "save", keys)
    assert said["ok"] is False
    assert said["each"][good] == {"ok": True, "detail": f"{good.title()} connected."}
    assert said["each"][bad]["ok"] is False
    assert said["each"][bad]["detail"].startswith(f"{company} does not accept this key")
    assert said["each"][bad]["detail"].endswith(f". Nothing was stored for {bad.title()}.")
    assert f"`sanctum chat` now sends your questions to {good.title()}." in said["detail"]
    assert list(companies.kept.values()) == [keys[good]]
    assert list(companies.cli()["providers"]) == [good]


def test_a_keychain_that_does_not_take_1_key_costs_nobody_the_other(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    store = onboard.store_device_secret

    def only_for_claude(*, service: str, account: str, secret: str) -> None:
        if service != CLAUDE_KEY:
            raise LocalError("Keychain is locked", fix="unlock it")
        store(service=service, account=account, secret=secret)

    monkeypatch.setattr(onboard, "store_device_secret", only_for_claude)
    said = setup.do_action("provider", "save", {"claude": "sk-ant-good", "gemini": "AIza-good"})
    why = "Keychain is locked. unlock it. Nothing was stored for Gemini."
    assert said["each"]["gemini"] == {"ok": False, "detail": why}
    assert companies.kept == {CLAUDE_KEY: "sk-ant-good"}
    assert companies.cli() == {"providers": {"claude": CLAUDE}, "default_provider": "claude"}


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("key", ["sk-ant-typo", "the key of my own gateway"])
def test_an_error_that_quotes_the_key_is_shown_without_it(
    monkeypatch: pytest.MonkeyPatch, companies: Companies, key: str, browser: bool
) -> None:
    companies.refusal = f"InternalServerError: no luck with {key}, sorry"
    said = _in_the_browser(key, "") if browser else _in_the_terminal(monkeypatch, key, "")
    assert key not in said
    assert "InternalServerError: no luck with <your key>, sorry" in said


@pytest.mark.parametrize("kind", ["claude", "gemini"])
def test_a_long_error_is_cut_without_a_part_of_the_key(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The cut came first, and nobody finds the half of a key."""
    key = "0f9a" * 50
    cfg = onboard._config_with_provider_overrides(**{kind: onboard.CLOUDS[kind].settings})
    provider = make_provider(kind, cfg.cli.providers, key)
    models = provider._sdk.models if kind == "claude" else provider._client.models

    def refuse(*_a: object, **_kw: object) -> None:
        raise RuntimeError(f"no team of this gateway has the key {key}")

    monkeypatch.setattr(models, "retrieve" if kind == "claude" else "get", refuse)
    assert provider.health().detail == "no team of this gateway has the key <your key>"
    provider.close()


def test_a_typed_word_does_not_hide_the_reason(companies: Companies) -> None:
    companies.refusal = "400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key."
    assert "Google does not accept this key" in _in_the_browser("", "key")


def test_the_key_that_is_on_this_mac_is_not_shown_either(companies: Companies) -> None:
    """An empty field tries the key in the Keychain, and a company can quote that one too."""
    companies.kept[CLAUDE_KEY] = "the key of my own gateway"
    companies.refusal = "InternalServerError: no luck with the key of my own gateway, sorry"
    assert "InternalServerError: no luck with <your key>, sorry" in _in_the_browser("", "")


def test_a_part_of_the_key_is_not_shown_either(companies: Companies) -> None:
    part = "sk-ant-api03-" + "A1b2" * 10
    companies.refusal = f"InternalServerError: no luck with {part}"
    said = _in_the_browser(part + "A1b2" * 10, "")
    assert "InternalServerError: no luck with" in said
    assert part not in said


def test_a_new_key_of_google_can_need_a_minute(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    companies.refusal = "401 UNAUTHENTICATED. Request had invalid authentication credentials."
    said = _in_the_terminal(monkeypatch, "", "AQ.new")
    assert "Google does not accept this key (a new one can need 1 minute)" in said


def test_without_a_key_nothing_is_tried_or_stored(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    monkeypatch.setattr(onboard, "_provider_health", lambda *_: pytest.fail("no key, no probe"))
    said = _in_the_terminal(monkeypatch, "", "")
    assert "no key, so Claude is skipped" in said
    assert "no key, so Gemini is skipped" in said
    assert (companies.kept, companies.cli()) == ({}, {})


def test_the_key_is_not_on_the_screen(companies: Companies) -> None:
    """The real question, on the way through the whole onboarding."""
    code, out = _invoke_family_onboard_interactive("\n\nsk-ant-good\nAIza-good\n")
    assert code == 0, out
    assert "sk-ant-good" not in out
    assert "AIza-good" not in out
    assert "https://platform.claude.com/settings/keys" in out
    assert "AI configured: Claude ✓ · Gemini ✓" in out
    assert companies.kept == {CLAUDE_KEY: "sk-ant-good", GEMINI_KEY: "AIza-good"}


@pytest.mark.parametrize("kind", ["claude", "gemini"])
def test_a_new_key_is_tried_before_it_is_in_the_keychain(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr("sanctum_cli.keychain.read", lambda **_: pytest.fail("the old key"))
    cfg = onboard._config_with_provider_overrides(**{kind: onboard.CLOUDS[kind].settings})
    asked: list[str] = []

    def ask(provider: Any) -> HealthSnapshot:
        asked.append(provider._api_key)
        return _ok()

    provider = {"claude": "claude.ClaudeProvider", "gemini": "gemini.GeminiProvider"}[kind]
    monkeypatch.setattr(f"sanctum_cli.providers.{provider}.health", ask)
    assert onboard._provider_health(kind, cfg, "new-key").ok
    assert asked == ["new-key"]


def test_the_key_is_tried_with_the_model_that_chat_will_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old settings name the model of the local proxy, and another place for the key."""
    inst = tmp_path / "instance.yaml"
    inst.write_text(
        "instance:\n  name: X\n  slug: x\ncli:\n  providers:\n    claude:\n"
        "      via: proxy\n      model: claude-opus-4\n"
        "      keychain: {service: old, account: old}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(inst))
    tried = onboard._config_with_provider_overrides(claude=CLAUDE).cli.providers.claude
    assert tried.model == "claude-opus-5-6"
    onboard.set_provider_config(claude=CLAUDE, default_provider="claude")
    assert config.load(inst).cli.providers.claude == tried


def test_old_settings_without_a_word_about_the_way_mean_the_proxy(companies: Companies) -> None:
    """The address of that proxy must not get the key that belongs to Anthropic."""
    old = {"instance": {"name": "X", "slug": "x"}, "cli": {"providers": {"claude": {}}}}
    old["cli"]["providers"]["claude"] = {"endpoint": "http://127.0.0.1:7777"}
    companies.settings.write_text(yaml.safe_dump(old), encoding="utf-8")
    assert onboard._settings_for_a_key("claude") == CLAUDE


@pytest.mark.parametrize("via", [None, "direct"])
def test_a_new_google_key_goes_to_an_own_address_only_when_the_settings_say_so(
    companies: Companies, via: str | None
) -> None:
    """Without `via`, the address in the settings did nothing. The key must not go there now."""
    own = {"endpoint": "http://127.0.0.1:7777", "model": "gemini-3.8-pro"}
    if via:
        own["via"] = via
    settings = {"instance": {"name": "X", "slug": "x"}, "cli": {"providers": {"gemini": own}}}
    companies.settings.write_text(yaml.safe_dump(settings), encoding="utf-8")
    assert "gemini" in _in_the_browser("", "AIza-good").lower()
    google = config.GeminiProvider().endpoint
    assert companies.tried[-1].gemini.endpoint == (own["endpoint"] if via else google)
    kept = companies.cli()["providers"]["gemini"]
    assert kept == (own if via else {"via": "direct", "model": "gemini-3.8-pro"})


def test_the_setup_says_what_google_does_with_the_words_of_a_free_key(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both setups say it before the key is there, because after it the first words are gone."""
    said: list[str] = []

    def ask(*_: object, **__: object) -> str:
        said.append(" ".join(capsys.readouterr().out.split()))
        return ""

    monkeypatch.setattr(onboard.Prompt, "ask", ask)
    assert onboard._run_api_key("gemini") is None
    assert "Google can use your words" in said[0]
    assert "https://aistudio.google.com/apikey" in said[0]
    assert onboard.GEMINI_FREE_KEY in setup_page.PAGE


# ── A Claude proxy of the user ───────────────────────────────────────

MY_PROXY = PROXY | {"endpoint": "http://127.0.0.1:7777", "model": "mine"}


@pytest.fixture
def proxy(companies: Companies) -> Companies:
    """The settings name a proxy. It can be any program, for example LiteLLM."""
    companies.proxy_answers = True
    config.ensure()
    onboard.set_provider_config(claude=MY_PROXY, default_provider="claude")
    return companies


def test_a_proxy_that_nobody_put_into_the_settings_is_not_offered(
    monkeypatch: pytest.MonkeyPatch, companies: Companies
) -> None:
    """Also when a program listens on the port that the old setup looked at."""
    companies.proxy_answers = True
    monkeypatch.setattr(onboard, "_listens", lambda url: True)
    said = _in_the_terminal(monkeypatch, "sk-ant-good", "")
    assert "How do you want to connect Claude?" not in said
    assert companies.cli()["providers"] == {"claude": CLAUDE}


@pytest.mark.parametrize("answer", ["", "1"])
def test_a_proxy_in_the_settings_stays_and_needs_no_key(
    monkeypatch: pytest.MonkeyPatch, proxy: Companies, answer: str
) -> None:
    was = proxy.cli()
    said = _in_the_terminal(monkeypatch, answer, "")
    assert "your own proxy at http://127.0.0.1:7777, as before" in said
    assert "Claude connected (as before)" in said
    assert proxy.cli() == was
    assert proxy.kept == {}


def test_the_key_in_place_of_a_proxy_that_works(
    monkeypatch: pytest.MonkeyPatch, proxy: Companies
) -> None:
    """2, and then Enter at the key: the user wants the key that is on this Mac."""
    proxy.kept = {CLAUDE_KEY: "sk-ant-good"}
    said = _in_the_terminal(monkeypatch, "2", "", "")
    assert proxy.cli() == {"providers": {"claude": CLAUDE}, "default_provider": "claude"}
    assert "Claude connected (API key)" in said


@pytest.mark.parametrize("kept", [{}, {CLAUDE_KEY: "sk-ant-good"}])
@pytest.mark.parametrize("key", ["", "sk-ant-good"])
def test_after_a_proxy_that_does_not_answer_the_key_is_asked(
    monkeypatch: pytest.MonkeyPatch, proxy: Companies, key: str, kept: dict[str, str]
) -> None:
    """Without a key the proxy stays: it can be back tomorrow."""
    proxy.proxy_answers, proxy.kept = False, dict(kept)
    said = _in_the_terminal(monkeypatch, "1", key, "")
    assert (
        "Your proxy does not answer for Claude: http://127.0.0.1:7777: ConnectError: refused."
        in said
    )
    assert proxy.cli()["providers"] == {"claude": CLAUDE if key else MY_PROXY}


def test_listens_tells_an_open_door_from_a_closed_one() -> None:
    import socket

    with socket.socket() as door:
        door.bind(("127.0.0.1", 0))
        door.listen(1)
        url = f"http://127.0.0.1:{door.getsockname()[1]}/v1"
        assert REAL_LISTENS(url) is True
    assert REAL_LISTENS(url) is False
    assert REAL_LISTENS("http://127.0.0.1:port") is False
