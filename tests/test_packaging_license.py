"""Contract tests for canonical public license and README metadata."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_and_license_canonical_fsl_apache() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["license"] == {"text": "FSL-1.1-Apache-2.0"}
    assert "LICENSE" in project["license-files"]

    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert license_text.startswith(
        "Functional Source License, Version 1.1, Apache 2.0 Future License"
    )
    assert "FSL-1.1-Apache-2.0" in license_text
    assert "Copyright 2026 Bertrand Nepveu" in license_text
    assert "Apache License, Version 2.0" in license_text
    assert "FSL-1.1-MIT" not in license_text


def test_readme_matches_license_and_release() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    # The badge shows the version. A number in the text would be old after the next release.
    assert re.search(r"\bv?1\.\d+\.\d+\b", readme.replace("Version 2.0", "")) is None
    assert "img.shields.io/github/v/release/sanctum-haus/sanctum-cli" in readme
    assert "FSL-1.1-Apache-2.0" in readme
    assert "Apache License, Version 2.0" in readme
    assert "FSL-1.1-MIT" not in readme
    assert "gh attestation verify" in readme
    release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "sigstore/cosign-installer@" in release_wf
    assert "actions/attest-build-provenance@" in release_wf
    assert "id-token: write" in release_wf


def test_security_policy_does_not_go_out_of_date() -> None:
    """It named 0.15.x as the supported version, long after 1.0, and asked for mail with a key
    that it did not give."""
    policy = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert re.search(r"\d+\.\d+\.(\d+|x)", policy) is None
    assert "public key" not in policy
    assert re.search(r"\d+ (business )?(hours|days|weeks)", policy) is None
