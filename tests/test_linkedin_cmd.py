"""Tests for `sanctum linkedin export` (`sanctum_cli.commands.linkedin_cmd`)."""

from __future__ import annotations

import json
import zipfile
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands.linkedin_cmd import (
    LocalCDPClient,
    contacts_from_voyager_items,
    extract_linkedin_slug,
    parse_connections_csv,
    parse_headline,
    write_contacts_xlsx,
)
from sanctum_cli.errors import SanctumError

if TYPE_CHECKING:
    from pathlib import Path


def test_parse_headline_and_slug() -> None:
    assert extract_linkedin_slug("https://www.linkedin.com/in/Example-Person/") == "example-person"
    assert parse_headline("Associé chez Boreal Capital | Seed") == ("Associé", "Boreal Capital")
    assert parse_headline("CEO @ Boreal AI") == ("CEO", "Boreal AI")


def test_csv_zip_and_cli_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sanctum_cli.cli.enforce_install_path", lambda: None)
    csv_body = (
        "Notes:\n"
        '"Export note"\n'
        "\n"
        "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
        "Sam,Example,https://www.linkedin.com/in/sam-example,sam@example.com,Example AI,Founder,28 Nov 2026\n"
    )
    zip_path = tmp_path / "Export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Connections.csv", csv_body)

    parsed = parse_connections_csv(zip_path)
    assert len(parsed) == 1
    assert parsed[0].email == "sam@example.com"

    sym = tmp_path / "sym.zip"
    sym.symlink_to(zip_path)
    with pytest.raises(SanctumError, match="symlink"):
        parse_connections_csv(sym)

    out_xlsx = tmp_path / "contacts.xlsx"
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["linkedin", "export", "--from-csv", str(zip_path), "--out", str(out_xlsx), "--no-open", "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["ok"] is True
    assert data["contacts"] == 1
    assert out_xlsx.is_file()
    with zipfile.ZipFile(out_xlsx, "r") as zf:
        assert "xl/worksheets/_rels/sheet1.xml.rels" in zf.namelist()


def test_voyager_and_cdp_host_guard(tmp_path: Path) -> None:
    contacts = contacts_from_voyager_items(
        [{"pub": "jean-test", "firstName": "Jean", "lastName": "Test", "headline": "CTO at Nord", "createdAt": 1730000000000}]
    )
    assert write_contacts_xlsx(tmp_path / "v.xlsx", contacts) == 1
    with pytest.raises(SanctumError, match="non-loopback"):
        LocalCDPClient("ws://evil.example:9222/devtools/page/1")
