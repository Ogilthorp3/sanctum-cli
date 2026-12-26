"""What the settings say and nobody does: ``sanctum config validate`` names it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()

STORE = "{repo: /Volumes/Disk/repo, keychain: {service: s, account: a}"
UI = "`cli.ui` changes nothing: no command reads it."
MODULES = "`cli.modules` switches nothing off: no command reads it."
KIND = "`cli.cloud_backup.{}.kind` is {}, but every backup command runs restic."
ADDRESS = (
    "`cli.providers.gemini.endpoint` changes nothing without `via`. Add `via: direct` if your key may "
    "go to this address, or `via: proxy` for a program of yours."
)


@pytest.fixture
def validate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def run(cli: str) -> tuple[list[str], str]:
        settings = tmp_path / "instance.yaml"
        settings.write_text(f"instance: {{name: X, slug: x}}\ncli: {cli}\n", encoding="utf-8")
        monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(settings))
        plain = runner.invoke(app, ["config", "validate"])
        answer = runner.invoke(app, ["config", "validate", "--json"])
        assert (plain.exit_code, answer.exit_code) == (0, 0), plain.output
        return json.loads(answer.stdout)["notes"], " ".join(plain.stdout.split())

    return run


@pytest.mark.parametrize(
    ("cli", "notes"),
    [
        ("{}", []),
        ("{ui: {color: never}}", [UI]),
        ("{ui: {json_default: true}, modules: {backup: {enabled: false}}}", [UI, MODULES]),
        ('{providers: {gemini: {endpoint: "http://127.0.0.1:6543"}}}', [ADDRESS]),
        ('{providers: {gemini: {endpoint: "http://127.0.0.1:6543", via: proxy}}}', []),
        ('{providers: {gemini: {endpoint: "http://127.0.0.1:6543", via: direct}}}', []),
        ('{providers: {gemini: {endpoint: "https://generativelanguage.googleapis.com"}}}', []),
        (f"{{cloud_backup: {{primary: {STORE}}}}}}}", []),
        (f"{{cloud_backup: {{primary: {STORE}, kind: restic}}}}}}", []),
        (f"{{cloud_backup: {{secondary: {STORE}, kind: borg}}}}}}", [KIND.format("secondary", "borg")]),
        (f"{{cloud_backup: {{primary: {STORE}, kind: kopia}}}}}}", [KIND.format("primary", "kopia")]),
    ],
)
def test_a_setting_that_does_nothing_is_named(validate, cli: str, notes: list[str]) -> None:
    said, plain = validate(cli)
    assert said == notes
    assert all(note in plain for note in notes)
    assert ("nothing" in plain or "restic" in plain) is bool(notes)


def test_2_providers_reach_a_script_too(validate) -> None:
    [said], plain = validate("{default_provider: claude, routing: {fallback: gemini}}")
    assert said.startswith("Your settings name 2 providers. `cli.routing.fallback` (gemini) wins")
    assert "Your settings name 2 providers." in plain
    status = json.loads(runner.invoke(app, ["status", "--json"]).stdout)
    assert status["notes"] == [said]


def test_status_gives_a_script_the_same_notes(validate) -> None:
    said, _plain = validate("{ui: {color: never}, modules: {backup: {enabled: false}}}")
    assert json.loads(runner.invoke(app, ["status", "--json"]).stdout)["notes"] == said == [UI, MODULES]


def test_status_without_a_note(validate) -> None:
    validate("{}")
    assert json.loads(runner.invoke(app, ["status", "--json"]).stdout)["notes"] == []
