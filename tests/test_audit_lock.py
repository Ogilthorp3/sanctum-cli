"""The daily check of our packages: a known problem is red, and so is a list that does not answer."""

from __future__ import annotations

import importlib.util
import io
import json
import tomllib
import urllib.error
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from sanctum_cli.commands.dragon import DEFAULT_MLX_LM_VERSION
from sanctum_cli.hive_pulse import _parse_semver

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
CONTROL = {
    "ghsa_id": "GHSA-control",
    "severity": "high",
    "vulnerabilities": [{"package": {"name": "Pygments"}}],
}


@pytest.fixture
def audit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_lock", ROOT / "tools" / "audit_lock.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Answer(io.BytesIO):
    def __init__(self, body: Any, link: str = "") -> None:
        super().__init__(json.dumps(body).encode())
        self.headers = {"Link": link} if link else {}


def _lock(tmp_path: Path, *packages: tuple[str, str]) -> str:
    lines = ["version = 1", '[[package]]\nname = "own"\nversion = "1"\nsource = { editable = "." }']
    lines += [
        f'[[package]]\nname = "{n}"\nversion = "{v}"\n'
        'source = { registry = "https://pypi.org/simple" }'
        for n, v in packages
    ]
    path = tmp_path / "uv.lock"
    path.write_text("\n".join(lines), encoding="utf-8")
    return str(path)


def _serve(monkeypatch: pytest.MonkeyPatch, audit: ModuleType, answers: dict[str, Any]) -> list[str]:
    """Answer per ``name@version``. A package without an entry has no advisory.

    The real list compares letter by letter when there is a version, and ignores the case when
    there is none."""
    asked: list[str] = []

    def urlopen(request: Any, timeout: float) -> _Answer:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        asked.append(request.full_url)
        if query["type"] == ["malware"]:
            return _Answer([])
        hits: list[Any] = []
        for wanted in query["affects"][0].split(","):
            for entry, found in answers.items():
                name = entry.partition("@")[0]
                if wanted == entry or wanted.lower() == name.lower():
                    hits += found
        return _Answer(hits)

    monkeypatch.setattr(audit.urllib.request, "urlopen", urlopen)
    return asked


def test_a_known_problem_is_red_and_names_the_cure(
    audit: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    problem = {
        "ghsa_id": "GHSA-1",
        "severity": "critical",
        "vulnerabilities": [{"package": {"name": "bad"}, "first_patched_version": "2.0"}],
    }
    answers = {"Pygments@2.7.3": [CONTROL], "bad@1.0": [problem]}
    _serve(monkeypatch, audit, answers)
    assert audit.main([_lock(tmp_path, ("bad", "1.0"), ("good", "3.1"))]) == 1
    out = capsys.readouterr().out
    assert "GHSA-1" in out
    assert "bad 2.0" in out


@pytest.mark.parametrize(
    ("in_the_lock", "in_the_list"),
    [("pyyaml", "PyYAML"), ("my-package", "my_package"), ("my-package", "My.Package")],
)
def test_a_name_that_the_list_writes_in_another_way_is_found(
    audit: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    in_the_lock: str,
    in_the_list: str,
) -> None:
    problem = {
        "ghsa_id": "GHSA-3",
        "vulnerabilities": [{"package": {"name": in_the_list}, "first_patched_version": "5.4"}],
    }
    answers = {
        "Pygments@2.7.3": [CONTROL],
        "certifi@2022.12.7": [CONTROL],
        f"{in_the_list}@5.3": [problem],
    }
    _serve(monkeypatch, audit, answers)
    assert audit.main([_lock(tmp_path, (in_the_lock, "5.3"))]) == 1
    assert f"{in_the_list} 5.4" in capsys.readouterr().out


def test_clean_packages_are_green_and_every_one_was_asked(
    audit: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _serve(monkeypatch, audit, {"Pygments@2.7.3": [CONTROL]})
    packages = [(f"p{i}", "1.0") for i in range(120)]  # more than 1 batch
    assert audit.main([_lock(tmp_path, *packages)]) == 0
    text = urllib.parse.unquote(" ".join(asked))
    assert all(f"{name}@1.0" in text for name, _ in packages)
    assert "own@1" not in text


def test_the_packages_of_the_python_dragon_are_asked_too(
    audit: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    problem = {
        "ghsa_id": "GHSA-4",
        "vulnerabilities": [{"package": {"name": "mlx-lm"}, "first_patched_version": "9.0"}],
    }
    answers = {"Pygments@2.7.3": [CONTROL], f"mlx-lm@{DEFAULT_MLX_LM_VERSION}": [problem]}
    _serve(monkeypatch, audit, answers)
    assert audit.main([]) == 1
    own, dragon = capsys.readouterr().out.split("\n", 1)
    assert "uv.lock: no known problem" in own
    assert "dragon-packages.txt" in dragon
    assert "mlx-lm 9.0" in dragon
    assert "make dragon-packages" in dragon


def test_a_withdrawn_advisory_does_not_count(
    audit: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    withdrawn = {"ghsa_id": "GHSA-2", "withdrawn_at": "2026-01-01T00:00:00Z"}
    _serve(monkeypatch, audit, {"Pygments@2.7.3": [CONTROL], "p@1": [withdrawn]})
    assert audit.main([_lock(tmp_path, ("p", "1"))]) == 0


def test_a_list_that_knows_nothing_is_a_failure(
    audit: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _serve(monkeypatch, audit, {})
    assert audit.main([_lock(tmp_path, ("p", "1"))]) == 2
    assert "check did not run" in capsys.readouterr().err


@pytest.mark.parametrize(
    "fault",
    [
        urllib.error.URLError("no route"),
        urllib.error.HTTPError("https://api.github.com", 403, "rate limit", None, None),  # type: ignore[arg-type]
        TimeoutError("slow"),
    ],
)
def test_no_answer_is_a_failure(
    audit: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    def urlopen(*_a: Any, **_k: Any) -> None:
        raise fault

    monkeypatch.setattr(audit.urllib.request, "urlopen", urlopen)
    assert audit.main([_lock(tmp_path, ("p", "1"))]) == 2


def test_the_next_page_is_read(audit: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    following = '<https://api.github.com/advisories?after=x>; rel="next"'

    def urlopen(request: Any, timeout: float) -> _Answer:
        if "malware" in request.full_url:
            return _Answer([])
        if "after=x" in request.full_url:
            return _Answer([{"ghsa_id": "B"}])
        return _Answer([{"ghsa_id": "A"}], following)

    monkeypatch.setattr(audit.urllib.request, "urlopen", urlopen)
    assert [a["ghsa_id"] for a in audit.advisories([("p", "1")])] == ["A", "B"]


def test_the_check_runs_every_day_and_can_fail(audit: ModuleType) -> None:
    flow = yaml.safe_load((ROOT / ".github/workflows/audit.yml").read_text(encoding="utf-8"))
    assert flow[True]["schedule"], "PyYAML reads the key `on` as True"
    lists = {str(path.relative_to(ROOT)) for path in (audit.LOCK, audit.DRAGON)}
    assert lists <= set(flow[True]["push"]["paths"])
    job = flow["jobs"]["audit"]
    assert "continue-on-error" not in job
    step = next(s for s in job["steps"] if "run" in s)
    assert step["run"] == "python3 tools/audit_lock.py"
    assert "continue-on-error" not in step


def test_the_locked_versions_have_the_fixes_of_2026() -> None:
    """The first version without a known problem, on 2026-12-23. The daily job finds new ones."""
    fixed = {
        "certifi": "2026.10.18",
        "anyio": "4.14.2",
        "urllib3": "2.8.0",
        "pyasn1": "0.6.5",
        "cryptography": "50.0.0",
        "idna": "3.15",
    }
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    seen = set()
    for package in lock["package"]:
        if package["name"] in fixed:
            seen.add(package["name"])
            found, wanted = package["version"], fixed[package["name"]]
            assert _parse_semver(found) >= _parse_semver(wanted), f"{package['name']} {found}"
    assert seen == set(fixed)
