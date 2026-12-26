"""``paths.armor_kit_dir`` in the settings can begin with ``~``, as every other path there."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sanctum_cli.devices import intents

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("~/kit", "/Users/alice/kit"),
        ("/Volumes/Tools/kit", "/Volumes/Tools/kit"),
        ("~nobody-has-this-name/kit", "~nobody-has-this-name/kit"),
    ],
)
def test_the_folder_of_the_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str, read: str
) -> None:
    settings = tmp_path / "instance.yaml"
    settings.write_text(f"paths:\n  armor_kit_dir: {written}\n", encoding="utf-8")
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(settings))
    monkeypatch.setenv("HOME", "/Users/alice")
    assert intents._armor_kit_dir() == read
