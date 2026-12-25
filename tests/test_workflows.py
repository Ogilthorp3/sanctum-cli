"""The GitHub workflows keep their promises: tests before a release, on the locked packages."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
GATE = ("ruff check sanctum_cli tests", "mypy sanctum_cli", "pytest")


def _jobs(name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    jobs = data["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _commands(job: dict[str, Any]) -> list[str]:
    return [str(step["run"]).strip() for step in job["steps"] if "run" in step]


def _actions(job: dict[str, Any]) -> list[str]:
    return [step["uses"] for step in job["steps"] if "uses" in step]


def _installs_the_lock_file(job: dict[str, Any]) -> bool:
    commands = "\n".join(_commands(job))
    return "uv sync --locked --extra dev" in commands and "pip install -e" not in commands


def test_a_release_waits_for_the_tests() -> None:
    jobs = _jobs("release.yml")
    needs = jobs["release"].get("needs", [])
    assert "test" in ([needs] if isinstance(needs, str) else needs)
    # "if: always()" would let the release run after red tests.
    assert "if" not in jobs["release"]
    assert "continue-on-error" not in jobs["test"]


def test_every_change_and_the_release_are_tested_on_both_supported_systems_of_github() -> None:
    for test in (_jobs("ci.yml")["check"], _jobs("release.yml")["test"]):
        assert test["strategy"]["matrix"]["os"] == ["macos-15", "macos-26"]
        assert test["runs-on"] == "${{ matrix.os }}"


def test_the_release_runs_the_same_gate_as_every_push() -> None:
    release, push = _jobs("release.yml")["test"], _jobs("ci.yml")["check"]
    for command in GATE:
        assert command in _commands(release)
        assert command in _commands(push)


def test_the_tests_run_on_the_locked_packages() -> None:
    assert _installs_the_lock_file(_jobs("release.yml")["test"])
    assert _installs_the_lock_file(_jobs("ci.yml")["check"])


def test_every_python_version_that_we_name_is_tested() -> None:
    """Users get 3.12, so every change runs on it. The others run 1 time a week."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    named = {c.rsplit(" ", 1)[1] for c in project["classifiers"] if ":: Python ::" in c}
    others = _jobs("python-versions.yml")["test"]["strategy"]["matrix"]["python"]
    assert named == {"3.12", *others}
    assert project["requires-python"] == f">={min(named)}"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"All versions from {min(named)} to {max(named)} work" in readme


def test_the_weekly_job_leaves_the_macs_to_the_pull_requests() -> None:
    flow = yaml.safe_load((WORKFLOWS / "python-versions.yml").read_text(encoding="utf-8"))
    assert set(flow[True]) == {"schedule", "workflow_dispatch"}, "PyYAML reads `on` as True"
    assert flow["permissions"] == {"contents": "read"}
    job, push = flow["jobs"]["test"], _jobs("ci.yml")["check"]
    assert job["strategy"]["max-parallel"] == 1
    assert job["runs-on"] in push["strategy"]["matrix"]["os"]
    assert job["timeout-minutes"] == push["timeout-minutes"]
    assert "continue-on-error" not in job
    assert _actions(job) == _actions(push)
    commands = [c.replace("${{ matrix.python }}", "3.12") for c in _commands(job)]
    assert commands == [c for c in _commands(push) if not c.startswith(("ruff", "mypy"))]


def test_the_lock_file_knows_the_version() -> None:
    """``uv sync --locked`` stops when somebody raised the version and forgot ``uv lock``."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    own = next(p for p in lock["package"] if p["name"] == project["name"])
    assert own["version"] == project["version"], "run `uv lock` after raising the version"
