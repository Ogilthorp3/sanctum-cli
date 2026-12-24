"""Hermetic unit tests for ``sanctum haus`` (full sanctum-rs Rust engine suite)."""

from __future__ import annotations

import hashlib
import io
import plistlib
import stat
import subprocess
import tarfile
from pathlib import Path

import httpx
import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from typer.testing import CliRunner

from sanctum_cli.cli import app
from sanctum_cli.commands import haus_cmd
from sanctum_cli.commands import update as update_cmd
from sanctum_cli.commands import yoda as yoda_cmd

runner = CliRunner()


def _make_rust_tar_bytes(files: dict[str, bytes] | None = None) -> tuple[bytes, str]:
    payload = files or {
        "sanctum-mlx": b"#!/bin/sh\necho mlx\n",
        "proxyd": b"#!/bin/sh\necho proxyd\n",
        "sanctum-presidio": b"#!/bin/sh\necho presidio\n",
        "castellan": b"#!/bin/sh\necho castellan\n",
        "mlx.metallib": b"METALLIB_BYTES",
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in payload.items():
            info = tarfile.TarInfo(name=f"./{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def test_mint_local_pki_and_tokens_permissions(tmp_path: Path) -> None:
    certs_dir = tmp_path / "certs"
    secrets_dir = tmp_path / "secrets"

    paths = haus_cmd.mint_local_pki(certs_dir)
    for k in ("ca_cert", "ca_key", "server_cert", "server_key", "client_cert", "client_key"):
        assert paths[k].is_file(), f"missing {k}"

    # Keys must be 0600
    for k in ("ca_key", "server_key", "client_key"):
        mode = stat.S_IMODE(paths[k].stat().st_mode)
        assert mode == 0o600, f"{k} mode={oct(mode)}"

    # Server cert must have SANs for localhost, 127.0.0.1, ::1 and be ECDSA P-384 (zero RSA)
    for cert_name in ("ca_cert", "server_cert", "client_cert"):
        cert_obj = x509.load_pem_x509_certificate(paths[cert_name].read_bytes())
        pub = cert_obj.public_key()
        assert isinstance(pub, ec.EllipticCurvePublicKey), f"{cert_name} must be ECDSA, not RSA"
        assert pub.curve.name == "secp384r1", f"{cert_name} curve={pub.curve.name}"

    srv = x509.load_pem_x509_certificate(paths["server_cert"].read_bytes())
    cli = x509.load_pem_x509_certificate(paths["client_cert"].read_bytes())
    assert (srv.not_valid_after_utc - srv.not_valid_before_utc).days <= 366
    assert (cli.not_valid_after_utc - cli.not_valid_before_utc).days <= 366
    san = srv.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns_names = san.get_values_for_type(x509.DNSName)
    ip_addrs = [str(ip) for ip in san.get_values_for_type(x509.IPAddress)]
    assert "localhost" in dns_names
    assert "127.0.0.1" in ip_addrs
    assert "::1" in ip_addrs

    # Idempotent: second call preserves exact certs
    before = paths["ca_cert"].read_bytes()
    haus_cmd.mint_local_pki(certs_dir, force=False)
    assert paths["ca_cert"].read_bytes() == before

    # Local IPC tokens created 0600
    haus_cmd.ensure_local_tokens(secrets_dir)
    for name in ("control-plane-ipc.token", "force-flow-notify.token", "proxyd-api-key"):
        p = secrets_dir / name
        assert p.is_file()
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert len(p.read_text(encoding="utf-8").strip()) == 64


def test_rust_suite_download_verify_extract_and_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SANCTUM_RUST_STATE", str(tmp_path / ".sanctum/state/rust-suite.json"))
    monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", "https://hive.test")

    tar_bytes, sha = _make_rust_tar_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/latest.json":
            return httpx.Response(
                200,
                json={
                    "latest_version": "1.0.3",
                    "rust_tag": "rust-v1.0.3",
                    "rust_url": "https://hive.test/rust-v1.0.3.tar.gz",
                    "rust_sha256": sha,
                },
            )
        if request.url.path == "/rust-v1.0.3.tar.gz":
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    bin_dir = tmp_path / ".sanctum" / "bin"

    # Fail-closed on SHA-256 mismatch
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        haus_cmd.download_and_install_rust_suite(
            "https://hive.test/rust-v1.0.3.tar.gz",
            "f" * 64,
            bin_dir,
            transport=transport,
        )

    # Valid SHA-256 installs binaries executable and metallib 0644
    got_sha, installed = haus_cmd.download_and_install_rust_suite(
        "https://hive.test/rust-v1.0.3.tar.gz",
        sha,
        bin_dir,
        transport=transport,
    )
    assert got_sha == sha
    assert "sanctum-mlx" in installed
    assert "mlx.metallib" in installed
    assert stat.S_IMODE((bin_dir / "sanctum-mlx").stat().st_mode) == 0o755
    assert stat.S_IMODE((bin_dir / "mlx.metallib").stat().st_mode) == 0o644

    # Simulate older installed tag and verify update_rust_suite_if_needed upgrades
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0", "tar_sha256": "old"})
    monkeypatch.setattr(
        haus_cmd.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    ok_dry, msg_dry = haus_cmd.update_rust_suite_if_needed(dry_run=True, transport=transport)
    assert ok_dry
    assert "rust-v1.0.0 -> rust-v1.0.3" in msg_dry

    ok_up, msg_up = haus_cmd.update_rust_suite_if_needed(dry_run=False, transport=transport)
    assert ok_up, msg_up
    assert "rust-v1.0.3" in msg_up
    assert haus_cmd.load_rust_state()["tar_sha256"] == sha

    ok_again, msg_again = haus_cmd.update_rust_suite_if_needed(dry_run=False, transport=transport)
    assert ok_again
    assert "already up-to-date" in msg_again


@pytest.mark.parametrize(
    ("settings", "localtime", "zone"),
    [
        ("", "/var/db/timezone/zoneinfo/Europe/Paris", "Europe/Paris"),
        ("instance:\n  timezone: UTC\n", "/var/db/timezone/zoneinfo/Europe/Paris", "UTC"),
        ("", None, ""),  # then the engine takes the clock of the Mac
    ],
)
def test_quiet_hours_are_in_the_time_zone_of_this_mac(
    settings: str, localtime: str | None, zone: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (Path.home() / ".sanctum" / "instance.yaml").write_text(settings, encoding="utf-8")

    def readlink(self: Path) -> Path:
        assert str(self) == "/etc/localtime"
        if localtime is None:
            raise OSError(22, "Invalid argument")
        return Path(localtime)

    monkeypatch.setattr(Path, "readlink", readlink)
    file = tmp_path / "msg-bus" / "config.yaml"
    haus_cmd.write_portable_msg_bus_config(file)
    quiet = {"start": "22:00", "end": "08:00", "tz": zone}
    assert yaml.safe_load(file.read_text(encoding="utf-8"))["quiet_hours"] == quiet

    # The next install leaves the zone alone that somebody wrote into the file.
    file.write_text("quiet_hours: {tz: Asia/Tokyo}\n", encoding="utf-8")
    haus_cmd.write_portable_msg_bus_config(file)
    assert file.read_text(encoding="utf-8") == "quiet_hours: {tz: Asia/Tokyo}\n"


def test_portable_configs_and_launchagents_ram_tiers(tmp_path: Path) -> None:
    certs_dir = tmp_path / ".sanctum" / "certs"
    proxy_cfg = tmp_path / ".sanctum" / "sanctum-proxy" / "config.yaml"
    cap_cfg = tmp_path / ".sanctum" / "castellan" / "capacity.yaml"
    inst_cfg = tmp_path / ".sanctum" / "instance.yaml"

    haus_cmd.write_portable_proxyd_config(
        config_path=proxy_cfg,
        certs_dir=certs_dir,
        api_model_name="Qwen3.8-27B-4bit",
    )
    parsed = yaml.safe_load(proxy_cfg.read_text(encoding="utf-8"))
    assert parsed["port"] == 4040
    assert parsed["presidio_scrub"] is True
    assert parsed["models"][0]["api_base"] == "https://127.0.0.1:1337"
    assert parsed["models"][0]["mtls"] is True
    assert parsed["model_aliases"]["council-brain"] == "council-mlx"
    assert parsed["model_aliases"]["sanctum-dragon"] == "council-mlx"

    haus_cmd.write_portable_castellan_capacity(cap_cfg, ram_gb=32)
    assert stat.S_IMODE(cap_cfg.stat().st_mode) == 0o644
    cap_parsed = yaml.safe_load(cap_cfg.read_text(encoding="utf-8"))
    assert cap_parsed["version"] == 1
    assert len(cap_parsed["hosts"]) == 1
    assert "sanctum-mlx" in cap_parsed["services"]

    mb_cfg = tmp_path / ".sanctum" / "msg-bus" / "config.yaml"
    haus_cmd.write_portable_msg_bus_config(mb_cfg)
    assert "quiet_hours" in yaml.safe_load(mb_cfg.read_text(encoding="utf-8"))

    haus_cmd.ensure_hub_instance_yaml(inst_cfg)
    inst_parsed = yaml.safe_load(inst_cfg.read_text(encoding="utf-8"))
    assert inst_parsed["instance"]["role"] == "hub"

    # Build LaunchAgent specs for 64GB M4 Pro (full hub parity: 2 cathedrals + ablation + prewarm + memory + endocrine + r2d2)
    adapter_dir = tmp_path / "models" / "adapters" / "champ"
    adapter_dir.mkdir(parents=True)
    (adapter_dir / "adapters.safetensors").write_bytes(b"TENSORS")
    model_dir = tmp_path / "models" / "mlx" / "Qwen3.8-27B-4bit"
    coder_dir = tmp_path / "models" / "mlx" / "Qwen3.5-9B-4bit"
    (tmp_path / ".sanctum" / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".sanctum" / "bin" / "refusal_dirs_38_v2.safetensors").write_bytes(b"ABL")
    prewarm_path, ablation_path = haus_cmd.ensure_hub_support_files(tmp_path / ".sanctum")
    assert prewarm_path.is_file()
    assert ablation_path is not None and ablation_path.is_file()
    assert (tmp_path / ".sanctum" / "memory" / "inbox" / "agy").is_dir()

    specs_64 = {
        s["Label"]: s
        for s in haus_cmd.build_launchagent_specs(
            home=tmp_path,
            model_dir=model_dir,
            adapter_dir=adapter_dir,
            ram_gb=64,
            coder_model_dir=coder_dir,
            ablation_path=ablation_path,
            prewarm_path=prewarm_path,
            sanctum_bin="/opt/homebrew/bin/sanctum",
        )
    }
    assert len(specs_64) == len(haus_cmd.CORE_LAUNCHAGENTS)
    assert "haus.sanctum.mlx-coder" in specs_64
    assert "haus.sanctum.memory-vault" in specs_64
    assert not set(haus_cmd.RETIRED_LAUNCHAGENTS) & set(specs_64)
    assert "haus.sanctum.endocrine-gland" in specs_64
    assert specs_64["haus.sanctum.endocrine-gland"]["ProgramArguments"] == [
        "/opt/homebrew/bin/sanctum",
        "endocrine",
        "tick",
    ]
    assert "haus.sanctum.r2d2" in specs_64
    assert "--adapter-path" in specs_64["haus.sanctum.mlx"]["ProgramArguments"]
    assert "26000" in specs_64["haus.sanctum.mlx"]["ProgramArguments"]
    assert "SANCTUM_MLX_ABLATION_DIRS" in specs_64["haus.sanctum.mlx"]["EnvironmentVariables"]
    assert "SANCTUM_MLX_PREWARM_FILE" in specs_64["haus.sanctum.mlx"]["EnvironmentVariables"]
    assert specs_64["haus.sanctum.proxyd"]["WorkingDirectory"].endswith(".sanctum/sanctum-proxy")
    assert "SANCTUM_PROXY_CONFIG" in specs_64["haus.sanctum.proxyd"]["EnvironmentVariables"]
    assert "--capacity-file" in specs_64["haus.sanctum.castellan"]["ProgramArguments"]
    assert "CASTELLAN_STATE_DIR" in specs_64["haus.sanctum.castellan"]["EnvironmentVariables"]
    assert (
        specs_64["haus.sanctum.watchdog"]["EnvironmentVariables"]["TEMPLE_MLX_CODER_BASE"]
        == "https://127.0.0.1:3301"
    )

    specs_16 = {
        s["Label"]: s
        for s in haus_cmd.build_launchagent_specs(
            home=tmp_path, model_dir=model_dir, adapter_dir=None, ram_gb=16
        )
    }
    assert "haus.sanctum.mlx-coder" not in specs_16
    assert (
        "TEMPLE_MLX_CODER_BASE" not in specs_16["haus.sanctum.watchdog"]["EnvironmentVariables"]
    )
    assert "--adapter-path" not in specs_16["haus.sanctum.mlx"]["ProgramArguments"]
    assert "10000" in specs_16["haus.sanctum.mlx"]["ProgramArguments"]


def test_haus_install_operator_guard_and_yoda_ca_plist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "is_operator_haus", lambda: True)

    res = runner.invoke(app, ["haus", "install", "--dry-run"])
    assert res.exit_code == 0
    assert "operator haus" in res.output.lower()

    # Yoda LaunchAgent includes NODE_EXTRA_CA_CERTS pointing to ~/.sanctum/certs/ca.crt
    plist_path = yoda_cmd._write_launchagent(openclaw_bin="/opt/homebrew/bin/openclaw")
    pl = plistlib.loads(plist_path.read_bytes())
    assert pl["EnvironmentVariables"]["NODE_EXTRA_CA_CERTS"].endswith("/.sanctum/certs/ca.crt")
    assert "/.sanctum/bin:" in pl["EnvironmentVariables"]["PATH"]


def test_unified_update_includes_rust_suite_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_RUST_STATE", str(tmp_path / "rust-suite.json"))
    monkeypatch.setenv("SANCTUM_DRAGON_DIR", str(tmp_path / "dragon"))
    monkeypatch.setenv("SANCTUM_YODA_STATE", str(tmp_path / "yoda.json"))

    bin_dir = haus_cmd.sanctum_root() / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "sanctum-mlx").write_bytes(b"stub")
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0"})

    called: list[str] = []
    monkeypatch.setattr(update_cmd.shutil, "which", lambda n: f"/opt/homebrew/bin/{n}")
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr(
        haus_cmd,
        "update_rust_suite_if_needed",
        lambda *, dry_run=False: (called.append(f"rust:{dry_run}"), (True, "upgraded"))[1],
    )

    res = runner.invoke(app, ["update", "--after-brew", "--skip-self-test"])
    assert res.exit_code == 0, res.output
    assert called == ["rust:False"]


def _make_operator_hub(root: Path) -> None:
    """Create the two files ``is_operator_haus`` looks for."""
    (root / "secrets").mkdir(parents=True, exist_ok=True)
    (root / "secrets" / "ha-token").write_text("not-a-real-token\n", encoding="utf-8")
    live = root / "launchagents" / "live"
    live.mkdir(parents=True, exist_ok=True)
    (live / "haus.sanctum.signal-cli.plist").write_bytes(
        plistlib.dumps({"Label": "haus.sanctum.signal-cli"})
    )


def test_suite_update_leaves_an_operator_hub_alone_unless_forced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The plain update must not replace lane-deployed engines on an operator hub.

    Found 2026-12-08: the hub still recorded an old ``release_tag``, so
    ``sanctum update --dry-run`` answered ``would upgrade rust-v1.0.5 -> rust-v1.0.6``.
    The real run would have replaced ``proxyd`` and ``sanctum-mlx`` under their manifests
    with an older build and restarted the brain on it.
    """
    monkeypatch.setenv("SANCTUM_RUST_STATE", str(tmp_path / "rust-suite.json"))
    monkeypatch.setenv("SANCTUM_DRAGON_DIR", str(tmp_path / "dragon"))
    monkeypatch.setenv("SANCTUM_YODA_STATE", str(tmp_path / "yoda.json"))
    monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", "https://hive.test")

    root = haus_cmd.sanctum_root()
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "sanctum-mlx").write_bytes(b"lane build of the brain")
    (bin_dir / "proxyd").write_bytes(b"lane build of the proxy")
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0", "tar_sha256": "old"})
    _make_operator_hub(root)
    assert haus_cmd.is_operator_haus()

    tar_bytes, sha = _make_rust_tar_bytes()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/latest.json":
            return httpx.Response(
                200,
                json={
                    "latest_version": "1.0.3",
                    "rust_tag": "rust-v1.0.3",
                    "rust_url": "https://hive.test/rust-v1.0.3.tar.gz",
                    "rust_sha256": sha,
                },
            )
        if request.url.path == "/rust-v1.0.3.tar.gz":
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    started: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        started.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(haus_cmd.subprocess, "run", fake_run)
    monkeypatch.setattr(update_cmd.shutil, "which", lambda n: f"/opt/homebrew/bin/{n}")

    def untouched() -> None:
        assert requests == []  # decided before any network call
        assert not [cmd for cmd in started if cmd[:1] == ["launchctl"]]  # no agent restarted
        assert (bin_dir / "sanctum-mlx").read_bytes() == b"lane build of the brain"
        assert (bin_dir / "proxyd").read_bytes() == b"lane build of the proxy"
        assert haus_cmd.load_rust_state()["release_tag"] == "rust-v1.0.0"

    for dry_run in (True, False):
        ok, msg = haus_cmd.update_rust_suite_if_needed(dry_run=dry_run, transport=transport)
        assert ok
        assert msg == haus_cmd.OPERATOR_HUB_SUITE_SKIP
    untouched()

    # The command a user types says so and replaces nothing.
    res = runner.invoke(app, ["update", "--after-brew", "--skip-self-test"])
    assert res.exit_code == 0, res.output
    assert "operator hub" in res.output
    untouched()

    res = runner.invoke(app, ["haus", "update"])
    assert res.exit_code == 0, res.output
    assert "operator hub" in res.output
    untouched()

    # `--force` is the deliberate way through.
    ok, msg = haus_cmd.update_rust_suite_if_needed(force=True, transport=transport)
    assert ok, msg
    assert "rust-v1.0.3" in msg
    assert requests == ["/latest.json", "/rust-v1.0.3.tar.gz"]
    assert (bin_dir / "proxyd").read_bytes() == b"#!/bin/sh\necho proxyd\n"
    assert haus_cmd.load_rust_state()["release_tag"] == "rust-v1.0.3"


@pytest.mark.parametrize("marker", ["satellite_role", "manifest_pin"])
def test_suite_update_leaves_a_fleet_satellite_alone_unless_forced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
) -> None:
    """S-31: declared satellites and manifest-pinned installs also skip unforced suite overwrites."""
    monkeypatch.setenv("SANCTUM_RUST_STATE", str(tmp_path / "rust-suite.json"))
    monkeypatch.setenv("SANCTUM_DRAGON_DIR", str(tmp_path / "dragon"))
    monkeypatch.setenv("SANCTUM_YODA_STATE", str(tmp_path / "yoda.json"))
    monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", "https://hive.test")

    root = haus_cmd.sanctum_root()
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "sanctum-mlx").write_bytes(b"fleet build of the brain")
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.0", "tar_sha256": "old"})

    if marker == "satellite_role":
        (root / "instance.yaml").write_text("instance:\n  role: satellite\n", encoding="utf-8")
    else:
        (bin_dir / "sanctum-mlx.manifest.json").write_text('{"commit": "pinned"}\n', encoding="utf-8")

    assert not haus_cmd.is_operator_haus()
    assert haus_cmd.is_fleet_satellite_or_pinned()

    tar_bytes, sha = _make_rust_tar_bytes()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/latest.json":
            return httpx.Response(
                200,
                json={
                    "latest_version": "1.0.3",
                    "rust_tag": "rust-v1.0.3",
                    "rust_url": "https://hive.test/rust-v1.0.3.tar.gz",
                    "rust_sha256": sha,
                },
            )
        if request.url.path == "/rust-v1.0.3.tar.gz":
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        haus_cmd.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    for dry_run in (True, False):
        ok, msg = haus_cmd.update_rust_suite_if_needed(dry_run=dry_run, transport=transport)
        assert ok
        assert msg == haus_cmd.SATELLITE_SUITE_SKIP
    assert requests == []
    assert (bin_dir / "sanctum-mlx").read_bytes() == b"fleet build of the brain"

    ok, msg = haus_cmd.update_rust_suite_if_needed(force=True, transport=transport)
    assert ok, msg
    assert requests == ["/latest.json", "/rust-v1.0.3.tar.gz"]


def test_first_breath_greeting_happy_and_warming_up(tmp_path: Path) -> None:
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            # The proxy still counts the errors from the time when the brain was loading.
            return httpx.Response(503 if request.url.port == 4040 else 200)
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "Awake on Apple Silicon I am. Zero cloud, full sovereignty."
                            }
                        }
                    ],
                    "usage": {"completion_tokens": 14},
                },
            )
        return httpx.Response(404)

    breath = haus_cmd.first_breath_greeting(
        certs_dir=certs_dir,
        chip="Apple M4 Pro",
        ram_gb=64,
        transport=httpx.MockTransport(ok_handler),
    )
    assert breath["ok"] is True
    assert "Apple Silicon" in breath["reply"]
    assert breath["tokens"] == 14
    assert breath["tok_per_s"] > 0
    assert breath["model"] == "council-mlx"

    # Warming-up MLX fails soft without raising
    def warming_handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 4040 and request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(503, json={"status": "loading"})

    cold = haus_cmd.first_breath_greeting(
        certs_dir=certs_dir,
        chip="Apple M4",
        ram_gb=24,
        wait_timeout_s=0.0,
        transport=httpx.MockTransport(warming_handler),
    )
    assert cold == {"ok": False, "reason": "warming_up"}

    # Empty completion fails soft
    def empty_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})

    empty = haus_cmd.first_breath_greeting(
        certs_dir=certs_dir,
        chip="Apple M4",
        ram_gb=24,
        transport=httpx.MockTransport(empty_handler),
    )
    assert empty == {"ok": False, "reason": "empty_reply"}


def test_c03_rust_suite_fails_closed_on_bad_sha256_and_untrusted_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SANCTUM_HIVE_PULSE_URL", "https://hive.sanctum.run")
    tar_bytes, valid_sha = _make_rust_tar_bytes()
    bin_dir = tmp_path / "bin"

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=tar_bytes))

    # 1. Empty or malformed SHA-256 MUST fail closed before extracting anything
    for bad_sha in ("", "   ", "abc123", "z" * 64):
        with pytest.raises(ValueError, match="SHA-256"):
            haus_cmd.download_and_install_rust_suite(
                "https://github.com/sanctum-haus/homebrew-sanctum/releases/download/v1/rust.tar.gz",
                bad_sha,
                bin_dir,
                transport=transport,
            )
    assert not bin_dir.exists() or list(bin_dir.iterdir()) == []

    # 2. Non-HTTPS or non-allowlisted release URL MUST fail closed
    with pytest.raises(ValueError, match="HTTPS"):
        haus_cmd.download_and_install_rust_suite(
            "http://github.com/sanctum-haus/homebrew-sanctum/releases/download/v1/rust.tar.gz",
            valid_sha,
            bin_dir,
            transport=transport,
        )
    with pytest.raises(ValueError, match="untrusted"):
        haus_cmd.download_and_install_rust_suite(
            "https://evil.attacker.example/rust.tar.gz",
            valid_sha,
            bin_dir,
        )

    # 3. Compromised latest.json (empty sha or untrusted host): a new install uses the pinned
    #    DEFAULT_*, and an update stops with an error (tests/test_release_feed.py)
    bad_latest = httpx.MockTransport(
        lambda _r: httpx.Response(
            200,
            json={
                "rust_tag": "rust-evil",
                "rust_url": "https://evil.attacker.example/rust.tar.gz",
                "rust_sha256": "",
            },
        )
    )
    rel, note = haus_cmd.rust_release_to_install(transport=bad_latest)
    assert note is not None
    assert rel["rust_url"] == haus_cmd.DEFAULT_RUST_URL
    assert rel["rust_sha256"] == haus_cmd.DEFAULT_RUST_SHA256


def test_c03_ensure_local_tokens_uses_security_stdin_not_argv_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen_calls: list[tuple[list[str], str | None]] = []

    def fake_run(
        cmd: list[str], *, input: str | None = None, **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        seen_calls.append((list(cmd), input))
        rc = 44 if "find-generic-password" in cmd else 0
        return subprocess.CompletedProcess(cmd, rc, "", "")

    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.shutil, "which", lambda _n: "/usr/bin/security")
    monkeypatch.setattr(haus_cmd.subprocess, "run", fake_run)

    secrets_dir = tmp_path / "secrets"
    haus_cmd.ensure_local_tokens(secrets_dir, sync_keychain=True)
    api_token = (secrets_dir / "proxyd-api-key").read_text(encoding="utf-8").strip()
    assert len(api_token) == 64

    assert len(seen_calls) == 2
    find_argv, _ = seen_calls[0]
    assert find_argv[:2] == ["security", "find-generic-password"]
    assert api_token not in " ".join(find_argv)

    argv, stdin_text = seen_calls[1]
    assert argv == ["security", "-i"]
    assert "-w" not in argv
    assert api_token not in " ".join(argv)
    assert stdin_text is not None and f"-X {api_token.encode().hex()}" in stdin_text


def test_h15_endocrine_tick_subcommand_matches_launchagent_spec() -> None:
    res = runner.invoke(app, ["endocrine", "tick", "--help"])
    assert res.exit_code == 0, res.output
    res_bad = runner.invoke(app, ["endocrine", "beat"])
    assert res_bad.exit_code != 0


def test_ensure_hub_support_files_prefers_arete27b_ablation_bank(tmp_path: Path) -> None:
    root = tmp_path / ".sanctum"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "refusal_dirs_38_v2.safetensors").write_bytes(b"QWEN38")
    (bin_dir / "refusal_dirs_arete27b_v1.safetensors").write_bytes(b"ARETE27B")

    prewarm_path, ablation_path = haus_cmd.ensure_hub_support_files(root)
    assert prewarm_path.is_file()
    assert ablation_path == root / "ablation" / "refusal_dirs_arete27b_v1.safetensors"
    assert ablation_path.read_bytes() == b"ARETE27B"
    assert (root / "ablation" / "refusal_dirs_38_v2.safetensors").read_bytes() == b"QWEN38"
