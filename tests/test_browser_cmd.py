"""Unit and adversarial tests for Door 1 (``sanctum browser``)."""

from __future__ import annotations

import json
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import browser_lane
from sanctum_cli.cli import app
from sanctum_cli.errors import LocalError, UserError

runner = CliRunner()


def test_host_matches_allowlist_blocks_suffix_spoofing() -> None:
    allowed = ["developer.apple.com", "apple.com"]
    assert browser_lane.host_matches_allowlist("developer.apple.com", allowed) is True
    assert browser_lane.host_matches_allowlist("sub.developer.apple.com", allowed) is True
    assert browser_lane.host_matches_allowlist("evil-apple.com", allowed) is False
    assert browser_lane.host_matches_allowlist("apple.com.evil.org", allowed) is False


def test_is_forbidden_ip_blocks_loopback_private_and_cgnat() -> None:
    for blocked in (
        "127.0.0.1",
        "::1",
        "10.0.0.5",
        "192.168.1.1",
        "172.16.0.10",
        "169.254.169.254",
        "100.64.0.5",
        "100.64.0.99",
        "0.0.0.0",
        "::ffff:127.0.0.1",
        "::ffff:100.64.0.5",
    ):
        assert browser_lane.is_forbidden_ip(blocked) is True
    assert browser_lane.is_forbidden_ip("::ffff:17.253.144.10") is False
    assert browser_lane.is_forbidden_ip("17.253.144.10") is False
    assert browser_lane.is_forbidden_ip("93.184.216.34") is False


def test_validate_url_blocks_schemes_ip_literals_and_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = ["developer.apple.com"]

    with pytest.raises(UserError, match="Only https://"):
        browser_lane.validate_url_for_lane("http://developer.apple.com", allowed, resolve_dns=False)
    with pytest.raises(UserError, match="Only https://"):
        browser_lane.validate_url_for_lane("file:///etc/passwd", allowed, resolve_dns=False)
    with pytest.raises(UserError, match="Direct IP"):
        browser_lane.validate_url_for_lane("https://127.0.0.1:4444", allowed, resolve_dns=False)
    with pytest.raises(UserError, match="Embedded URL credentials"):
        browser_lane.validate_url_for_lane(
            "https://user:pass@developer.apple.com", allowed, resolve_dns=False
        )
    with pytest.raises(UserError, match="outside lane allowlist"):
        browser_lane.validate_url_for_lane("https://evil.example.org", allowed, resolve_dns=False)

    # DNS rebinding into loopback must be blocked
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(UserError, match="DNS rebinding/loopback guard"):
        browser_lane.validate_url_for_lane("https://developer.apple.com/account", allowed)

    # Public IP passes
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("17.253.144.10", 443))],
    )
    assert (
        browser_lane.validate_url_for_lane("https://developer.apple.com/account", allowed)
        == "https://developer.apple.com/account"
    )


def test_resolve_allowed_domains_refuses_wildcards_and_private_domains() -> None:
    with pytest.raises(UserError, match="wildcard"):
        browser_lane.resolve_allowed_domains("custom", ["*.apple.com"])
    with pytest.raises(UserError, match="Private/local"):
        browser_lane.resolve_allowed_domains("custom", ["box.ts.net"])
    with pytest.raises(UserError, match="requires at least one"):
        browser_lane.resolve_allowed_domains("custom")


def test_audit_log_is_fail_closed_and_redacts_fill_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unwritable audit path (a directory where a file is expected) must abort action
    bad_log = tmp_path / "dir_as_log"
    bad_log.mkdir()
    with pytest.raises(LocalError, match="browser_audit_log_unavailable"):
        browser_lane.append_audit_event(
            lane="apple-dev", action="open", decision="allow", audit_log=bad_log
        )

    # Valid audit log writes mode 0600 and never stores filled secrets
    good_log = tmp_path / "browser.jsonl"
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: good_log)
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: tmp_path / "root")
    monkeypatch.setattr(
        browser_lane,
        "_run_agent_browser",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=["agent-browser"], returncode=0, stdout="ok", stderr=""
        ),
    )

    res = runner.invoke(app, ["browser", "fill", "apple-dev", "@e2", "super-secret-value"])
    assert res.exit_code == 0, res.output
    assert stat.S_IMODE(good_log.stat().st_mode) == 0o600
    text = good_log.read_text(encoding="utf-8")
    assert "super-secret-value" not in text
    entry = json.loads(text.strip())
    assert entry["action"] == "fill"
    assert entry["detail"]["value_len"] == len("super-secret-value")


def test_download_rejects_path_traversal(tmp_path: Path) -> None:
    with pytest.raises(UserError, match="Unsafe download filename"):
        browser_lane.download_in_lane("apple-dev", "@e9", "../escape.p8", root=tmp_path)
    with pytest.raises(UserError, match="Unsafe download filename"):
        browser_lane.download_in_lane("apple-dev", "@e9", "/tmp/escape.p8", root=tmp_path)


def test_cli_open_and_doctor_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: tmp_path / "root")
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: tmp_path / "audit.jsonl")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("17.253.144.10", 443))],
    )
    captured_env: dict[str, str] = {}

    def fake_run(argv: list[str], *, env: dict[str, str], timeout: int = 45) -> Any:
        captured_env.update(env)
        assert argv == ["open", "https://developer.apple.com/account/resources/authkeys/add"]
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="loaded", stderr="")

    monkeypatch.setattr(browser_lane, "_run_agent_browser", fake_run)

    res = runner.invoke(
        app,
        [
            "browser",
            "open",
            "apple-dev",
            "https://developer.apple.com/account/resources/authkeys/add",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["lane"] == "apple-dev"
    assert payload["ephemeral"] is True
    assert captured_env["AGENT_BROWSER_CONTENT_BOUNDARIES"] == "1"
    assert captured_env["AGENT_BROWSER_NO_AUTO_DIALOG"] == "1"
    assert captured_env["AGENT_BROWSER_IDLE_TIMEOUT_MS"] == "180000"
    assert "developer.apple.com" in captured_env["AGENT_BROWSER_ALLOWED_DOMAINS"]
    assert "*.ts.net ~NOTFOUND" in captured_env["AGENT_BROWSER_ARGS"]
    assert "AGENT_BROWSER_PROFILE" not in captured_env

    doc = runner.invoke(app, ["browser", "lanes", "--json"])
    assert doc.exit_code == 0, doc.output
    assert "apple-dev" in json.loads(doc.stdout)


def test_browser_status_audit_and_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "browser"
    audit_path = tmp_path / "browser-audit.jsonl"
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: root)
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: audit_path)

    dl = browser_lane.lane_download_dir("apple-dev", root=root)
    (dl / "AuthKey_TEST123456.p8").write_text("dummy", encoding="utf-8")
    browser_lane._save_lane_meta(
        "apple-dev",
        allowed_domains=["developer.apple.com"],
        ephemeral=True,
        download_dir=dl,
        idle_seconds=600,
        root=root,
    )
    browser_lane.append_audit_event(
        lane="apple-dev", action="open", decision="allow", audit_log=audit_path
    )
    browser_lane.append_audit_event(
        lane="apple-dev", action="open", decision="refused", detail={"reason": "bad"}, audit_log=audit_path
    )

    st = runner.invoke(app, ["browser", "status", "--json"])
    assert st.exit_code == 0, st.output
    sdata = json.loads(st.stdout)
    assert sdata["audit_total"] == 2
    assert sdata["audit_refusals"] == 1
    assert sdata["lanes"][0]["downloads"] == 1

    aud = runner.invoke(app, ["browser", "audit", "--refusals", "--json"])
    assert aud.exit_code == 0, aud.output
    adata = json.loads(aud.stdout)
    assert len(adata) == 1
    assert adata[0]["decision"] == "refused"

    cl = runner.invoke(app, ["browser", "clean", "apple-dev", "--json"])
    assert cl.exit_code == 0, cl.output
    cdata = json.loads(cl.stdout)
    assert cdata["cleaned_lanes"] == ["apple-dev"]
    assert cdata["removed_files"] >= 2
    assert not (dl / "AuthKey_TEST123456.p8").exists()


def test_upload_allows_public_csr_and_refuses_private_keys_or_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "browser"
    audit_path = tmp_path / "upload-audit.jsonl"
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: root)
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: audit_path)

    env = browser_lane.build_agent_browser_env(
        "apple-dev",
        ["developer.apple.com", "apple.com"],
        download_dir=tmp_path / "dl",
    )
    allowed_csv = env["AGENT_BROWSER_ALLOWED_DOMAINS"].split(",")
    assert "apple.com" in allowed_csv
    assert "*.apple.com" in allowed_csv

    # 1. Valid public CSR succeeds and logs sha256 (never contents)
    csr = tmp_path / "signing.certSigningRequest"
    csr.write_text(
        "-----BEGIN CERTIFICATE REQUEST-----\nMIIBMTCB2wIBADASMRAwDgYDVQQDDAdTYW5jdHVt\n-----END CERTIFICATE REQUEST-----\n",
        encoding="utf-8",
    )
    called: list[list[str]] = []

    def fake_ab(argv: list[str], *, env: dict[str, str], timeout: int = 45) -> Any:
        _ = (env, timeout)
        called.append(argv)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="uploaded", stderr="")

    monkeypatch.setattr(browser_lane, "_run_agent_browser", fake_ab)
    res_ok = runner.invoke(
        app, ["browser", "upload", "apple-dev", 'input[type="file"]', str(csr), "--json"]
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert called[-1][0] == "upload"

    # 2. Disguised private key inside a .certSigningRequest file MUST fail closed and log decision=refused
    poison = tmp_path / "sneaky.certSigningRequest"
    header = "-----BEGIN RSA " + "PRIVATE KEY-----"
    footer = "-----END RSA " + "PRIVATE KEY-----"
    poison.write_text(
        f"{header}\nFAKE-TEST-MARKER\n{footer}\n",
        encoding="utf-8",
    )
    res_key = runner.invoke(
        app, ["browser", "upload", "apple-dev", 'input[type="file"]', str(poison)]
    )
    assert res_key.exit_code != 0
    assert "private key" in res_key.output.lower()

    # 3. Forbidden .pem/.key/.p8 extensions and symlinks MUST fail closed
    pem = tmp_path / "secret.key.pem"
    pem.write_text("harmless", encoding="utf-8")
    with pytest.raises(UserError, match="extension"):
        browser_lane.upload_in_lane("apple-dev", "@e1", pem, root=root, audit_log=audit_path)

    sym = tmp_path / "link.certSigningRequest"
    sym.symlink_to(csr)
    with pytest.raises(UserError, match="regular non-symlink"):
        browser_lane.upload_in_lane("apple-dev", "@e1", sym, root=root, audit_log=audit_path)

    refusals = browser_lane.read_browser_audit(refusals_only=True, audit_log=audit_path)
    assert len(refusals) == 3
    assert all(r["action"] == "upload" and r["decision"] == "refused" for r in refusals)


def test_headless_mode_persists_across_follow_up_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "browser"
    audit_path = tmp_path / "headless-audit.jsonl"
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: root)
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: audit_path)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    seen_envs: list[dict[str, str]] = []

    def fake_ab(argv: list[str], *, env: dict[str, str], timeout: int = 45) -> Any:
        _ = timeout
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(browser_lane, "_run_agent_browser", fake_ab)

    res_open = runner.invoke(
        app,
        [
            "browser",
            "open",
            "my-forms",
            "https://forms.example.com/#/new",
            "--headless",
            "--allow-domain",
            "example.com",
        ],
    )
    assert res_open.exit_code == 0, res_open.output
    assert "AGENT_BROWSER_HEADED" not in seen_envs[-1]

    res_snap = runner.invoke(app, ["browser", "snapshot", "my-forms"])
    assert res_snap.exit_code == 0, res_snap.output
    assert "AGENT_BROWSER_HEADED" not in seen_envs[-1]


def test_own_lane_and_form_actions_redact_and_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "browser"
    audit_path = tmp_path / "actions-audit.jsonl"
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: root)
    monkeypatch.setattr(browser_lane, "default_browser_audit_log", lambda: audit_path)

    root.mkdir()
    (root / "my-lanes.yaml").write_text("my-forms: [Forms.example.com, sign.example.net]\n", encoding="utf-8")
    allowed = browser_lane.resolve_allowed_domains("my-forms")
    assert allowed == ["forms.example.com", "sign.example.net"]
    assert browser_lane.host_matches_allowlist("app.sign.example.net", allowed) is True
    assert browser_lane.host_matches_allowlist("evil.example.org", allowed) is False

    seen_argvs: list[list[str]] = []

    def fake_ab(argv: list[str], *, env: dict[str, str], timeout: int = 45) -> Any:
        _ = (env, timeout)
        seen_argvs.append(argv)
        if argv[0] in ("screenshot", "pdf"):
            Path(argv[-1]).write_bytes(b"DATA")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="https://forms.example.com/", stderr="")

    monkeypatch.setattr(browser_lane, "_run_agent_browser", fake_ab)

    # type redacts value in audit log
    res_type = runner.invoke(app, ["browser", "type", "my-forms", "@e5", "--stdin"], input="999-888-777\n")
    assert res_type.exit_code == 0, res_type.output
    assert seen_argvs[-1] == ["type", "@e5", "999-888-777"]
    assert "999-888-777" not in audit_path.read_text(encoding="utf-8")

    # press, wait, get
    assert runner.invoke(app, ["browser", "press", "my-forms", "Enter"]).exit_code == 0
    assert seen_argvs[-1] == ["press", "Enter"]
    assert runner.invoke(app, ["browser", "wait", "my-forms", "--text", "Thank You"]).exit_code == 0
    assert seen_argvs[-1] == ["wait", "--text", "Thank You"]
    assert runner.invoke(app, ["browser", "get", "my-forms", "url"]).exit_code == 0
    assert seen_argvs[-1] == ["get", "url"]
    assert runner.invoke(app, ["browser", "get", "my-forms", "cookies"]).exit_code != 0

    # screenshot & pdf quarantine enforcement
    res_ss = runner.invoke(app, ["browser", "screenshot", "my-forms", "confirm.png", "--full"])
    assert res_ss.exit_code == 0, res_ss.output
    ss_file = root / "downloads" / "my-forms" / "confirm.png"
    assert ss_file.is_file() and stat.S_IMODE(ss_file.stat().st_mode) == 0o600

    res_pdf = runner.invoke(app, ["browser", "pdf", "my-forms", "confirm.pdf"])
    assert res_pdf.exit_code == 0, res_pdf.output
    pdf_file = root / "downloads" / "my-forms" / "confirm.pdf"
    assert pdf_file.is_file() and stat.S_IMODE(pdf_file.stat().st_mode) == 0o600

    with pytest.raises(UserError, match="Unsupported artifact extension"):
        browser_lane.screenshot_in_lane("my-forms", "bad.sh", root=root, audit_log=audit_path)
    with pytest.raises(UserError, match="Unsafe download filename"):
        browser_lane.pdf_in_lane("my-forms", "../escape.pdf", root=root, audit_log=audit_path)

    # pick & scrollintoview
    res_pick = runner.invoke(app, ["browser", "pick", "my-forms", "@e9", "Option B"])
    assert res_pick.exit_code == 0, res_pick.output
    assert seen_argvs[-4] == ["scrollintoview", "@e9"]
    assert seen_argvs[-3] == ["click", "@e9"]
    assert seen_argvs[-1][0] == "eval"
    assert "Option B" in seen_argvs[-1][1]
    assert "Option B" not in audit_path.read_text(encoding="utf-8")

    res_scroll = runner.invoke(app, ["browser", "scrollintoview", "my-forms", "@e20"])
    assert res_scroll.exit_code == 0, res_scroll.output
    assert seen_argvs[-1] == ["scrollintoview", "@e20"]


def test_the_built_in_lanes_are_sites_that_every_user_may_need() -> None:
    """A lane that only you need belongs in your own file, not in the program."""
    assert sorted(browser_lane.LANE_POLICIES) == ["apple-dev", "cloudflare", "github", "google"]


def test_own_lanes_need_no_file_and_the_error_names_it(tmp_path: Path) -> None:
    assert browser_lane.own_lanes(root=tmp_path) == {}
    with pytest.raises(UserError, match="at least one explicit --allow-domain") as err:
        browser_lane.resolve_allowed_domains("my-forms", root=tmp_path)
    assert str(tmp_path / "my-lanes.yaml") in str(err.value.fix)


@pytest.mark.parametrize("bad", ["'*.example.com'", "localhost", "box.ts.net", "https://example.com/x"])
def test_own_lanes_get_the_same_check_as_allow_domain(tmp_path: Path, bad: str) -> None:
    (tmp_path / "my-lanes.yaml").write_text(f"my-forms: [example.com, {bad}]\n", encoding="utf-8")
    with pytest.raises(UserError, match=r"not allowed|refused"):
        browser_lane.resolve_allowed_domains("my-forms", root=tmp_path)


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("my-forms: [example.com\n", "cannot be read"),
        ("- example.com\n", "holds no lanes"),
        ("my-forms:\n", "not written right"),
        ("my-forms: []\n", "not written right"),
        ("my-forms: [1, 2]\n", "not written right"),
        ("My Forms: [example.com]\n", "not written right"),
        ("yes: [example.com]\n", "not written right"),
        ("github: [example.com]\n", "built-in browser lane"),
    ],
)
def test_a_wrong_lanes_file_says_what_is_wrong(tmp_path: Path, text: str, words: str) -> None:
    (tmp_path / "my-lanes.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(UserError, match=words) as err:
        browser_lane.own_lanes(root=tmp_path)
    assert err.value.fix


def test_a_wrong_lanes_file_does_not_stop_a_built_in_lane(tmp_path: Path) -> None:
    (tmp_path / "my-lanes.yaml").write_text("my-forms: [example.com\n", encoding="utf-8")
    built_in = list(browser_lane.LANE_POLICIES["github"])
    assert browser_lane.resolve_allowed_domains("github", root=tmp_path) == built_in


def test_lanes_command_shows_your_own_lanes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_lane, "default_browser_root", lambda: tmp_path)
    before = runner.invoke(app, ["browser", "lanes"])
    assert before.exit_code == 0, before.output
    assert "my-lanes.yaml" in before.output
    (tmp_path / "my-lanes.yaml").write_text("my-forms: forms.example.com\n", encoding="utf-8")
    listed = json.loads(runner.invoke(app, ["browser", "lanes", "--json"]).output)
    assert listed["my-forms"] == ["forms.example.com"]
    assert "github" in listed
    (tmp_path / "my-lanes.yaml").write_text("- wrong\n", encoding="utf-8")
    assert runner.invoke(app, ["browser", "lanes"]).exit_code != 0
