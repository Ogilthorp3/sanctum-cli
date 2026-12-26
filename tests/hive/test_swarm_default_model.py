"""A project of the grid names a model that Sanctum installs, and not one that nobody has."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sanctum_cli import model_pins
from sanctum_cli.hive.swarm_crypto import build_signed_project, ensure_swarm_identity
from sanctum_cli.hive.swarm_types import SwarmProject, TaskKind

if TYPE_CHECKING:
    from pathlib import Path


def test_a_new_project_names_a_model_of_the_download(tmp_path: Path) -> None:
    creator = ensure_swarm_identity("creator", identity_dir=tmp_path)
    project = build_signed_project(creator, title="Tide tables", kind=TaskKind.INFERENCE_MAP)
    assert project.base_model in model_pins.MODELS


def test_a_project_without_a_model_reads_the_same_way(tmp_path: Path) -> None:
    creator = ensure_swarm_identity("creator", identity_dir=tmp_path)
    project = build_signed_project(creator, title="Tide tables", kind=TaskKind.INFERENCE_MAP)
    said = project.to_dict()
    del said["base_model"]
    assert SwarmProject.from_dict(said) == project
