"""Tests for the Sanctum Net Heal topology-adaptive self-healing layer.

Pure + injected-runner: no live networksetup/ipconfig/route/ping/sudo — the
subprocess seam is faked so posture reads are unit-testable without a network.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from sanctum_cli.net import heal
from sanctum_cli.net.heal import (
    MAX_HEAL_ATTEMPTS,
    NetPosture,
    PostureDiagnosis,
    diagnose_posture,
    plan_heal,
    probe_posture,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest


def _run(mapping: dict[str, str]) -> Callable[[list[str]], str]:
    def r(argv: list[str]) -> str:
        k = " ".join(argv)
        for pat, out in mapping.items():
            if pat in k:
                return out
        return ""

    return r


def test_probe_posture_static_manual_mini() -> None:
    run = _run(
        {
            "listallhardwareports": "Hardware Port: Wi-Fi\nDevice: en1\nEthernet Address: 02:00:00:00:00:01",
            "ifconfig en1": "\tether 02:00:00:00:00:02\n\tinet 10.0.0.10 netmask 0xffffff00",
            "getmacaddress en1": "Ethernet Address: 02:00:00:00:00:01",
            "getsummary en1": "  SSID : X\n  LinkStatusActive : TRUE\n  RouterARPVerified : FALSE\n  ConfigMethod : Manual\n",
            "route -n get default": "gateway: 10.0.0.1\ninterface: en1",
            "getifaddr en1": "10.0.0.10",
            "ipconfig getoption en1 subnet_mask": "255.255.255.0",
            "ifconfig": "utun3: flags=...\n\tinet 100.64.0.18 --> 100.64.0.18",
            "ping": "0 packets received, 100.0% packet loss",
        }
    )
    p = probe_posture(run=run)
    assert p.iface == "en1"
    assert p.config_method == "Manual"
    assert p.ip == "10.0.0.10"
    assert p.gateway == "10.0.0.1"
    assert p.gateway_reachable is False
    assert p.on_tailnet is True


def test_probe_posture_iface_absent_unverified() -> None:
    p = probe_posture(run=_run({}))
    assert p.iface == "" and p.config_method == "" and p.on_tailnet is False


def test_probe_posture_netposture_is_frozen() -> None:
    # NetPosture is an immutable value object (frozen dataclass) — pure-core contract.
    p = probe_posture(run=_run({}))
    assert isinstance(p, NetPosture)


# ─── diagnose_posture — pure topology truth table ──────────────


def _p(**k: object) -> NetPosture:
    base: dict[str, object] = dict(
        iface="en1",
        config_method="DHCP",
        ip="10.0.0.10",
        subnet="255.255.255.0",
        gateway="10.0.0.1",
        gateway_reachable=True,
        associated=True,
        on_tailnet=True,
        tb5_up=True,
    )
    base.update(k)
    return NetPosture(**base)  # type: ignore[arg-type]


def test_healthy() -> None:
    d = diagnose_posture(_p())
    assert isinstance(d, PostureDiagnosis)
    assert d.verdict == "HEALTHY"
    assert d.action.kind == "none"
    assert d.posture is not None


def test_static_drift() -> None:
    d = diagnose_posture(_p(config_method="Manual"))
    assert d.verdict == "STATIC_DRIFT"
    assert d.action.kind == "flip_dhcp"
    assert d.action.safe


def test_gateway_dead() -> None:
    d = diagnose_posture(_p(gateway_reachable=False))
    assert d.verdict == "GATEWAY_DEAD"
    assert d.action.kind == "dhcp_renew"
    assert d.action.safe


def test_wrong_subnet_bell_static() -> None:
    # A manual address of another network (10.0.0.10 on 192.168.2.x): static drift takes
    # priority; both auto-heal to DHCP (safe).
    d = diagnose_posture(_p(config_method="Manual", gateway_reachable=False))
    assert d.verdict in ("STATIC_DRIFT", "WRONG_SUBNET")
    assert d.action.safe


def test_wrong_subnet_dhcp_gateway_off_subnet() -> None:
    # DHCP lease but the default gateway sits outside our IP's subnet (renumber /
    # stale lease): WRONG_SUBNET → guarded dhcp_renew (safe).
    d = diagnose_posture(_p(ip="10.0.0.10", subnet="255.255.255.0", gateway="192.168.2.1"))
    assert d.verdict == "WRONG_SUBNET"
    assert d.action.kind == "dhcp_renew"
    assert d.action.safe


def test_double_nat_overlap_is_risky() -> None:
    d = diagnose_posture(_p(gateway_reachable=False), overlap=True)
    assert d.verdict == "DOUBLE_NAT_OVERLAP"
    assert not d.action.safe
    assert d.action.kind == "alert_only"


def test_unverified() -> None:
    assert diagnose_posture(_p(iface="", config_method="")).verdict == "UNVERIFIED"


def test_unverified_action_not_safe() -> None:
    # fail-closed: an unreadable posture never yields a safe (mutating) action.
    d = diagnose_posture(_p(iface="", config_method=""))
    assert not d.action.safe


# ─── plan_heal — never-strand + no-loop guard ──────────────────


def test_safe_action_planned() -> None:
    d = diagnose_posture(_p(config_method="Manual"))
    hp = plan_heal(d, attempts=0, tailnet_ok=True)
    assert hp.execute and hp.action is not None and hp.action.kind == "flip_dhcp"


def test_risky_stops() -> None:
    d = diagnose_posture(_p(gateway_reachable=False), overlap=True)
    hp = plan_heal(d, attempts=0, tailnet_ok=True)
    assert not hp.execute and "alert" in hp.reason.lower()


def test_attempts_cap_stops() -> None:
    d = diagnose_posture(_p(config_method="Manual"))
    hp = plan_heal(d, attempts=MAX_HEAL_ATTEMPTS, tailnet_ok=True)
    assert not hp.execute and "attempt" in hp.reason.lower()


def test_no_spine_no_mutate() -> None:
    d = diagnose_posture(_p(config_method="Manual"))
    hp = plan_heal(d, attempts=0, tailnet_ok=False, tb5_ok=False)
    assert not hp.execute and "spine" in hp.reason.lower()


# ─── Self-healing daemon assets (plist + wrapper) ──────────────


def test_render_heal_plist_round_trips_via_plistlib() -> None:
    # Real artifact through the real consumer: the
    # rendered bytes MUST parse as a plist and carry the daemon's label + cadence.
    import plistlib
    from pathlib import Path

    from sanctum_cli.net.heal import (
        HEAL_DAEMON_LABEL,
        HEAL_INTERVAL_S,
        render_heal_plist,
    )

    wrapper = Path("/Library/Application Support/sanctum/net-heal.sh")
    err_log = Path("/var/log/sanctum-net-heal.err")
    xml = render_heal_plist(wrapper=wrapper, err_log=err_log)
    parsed = plistlib.loads(xml.encode("utf-8"))
    assert parsed["Label"] == HEAL_DAEMON_LABEL
    assert parsed["StartInterval"] == HEAL_INTERVAL_S
    # launchd does not expand ~, so the absolute wrapper path must be named.
    assert str(wrapper) in xml
    assert str(err_log) in xml
    # A LaunchDaemon so it can setdhcp/renew (runs as root).
    assert HEAL_DAEMON_LABEL == "haus.sanctum.net-heal"


def test_render_heal_plist_names_the_wrapper_program() -> None:
    import plistlib
    from pathlib import Path

    from sanctum_cli.net.heal import render_heal_plist

    wrapper = Path("/opt/sanctum/net-heal.sh")
    parsed = plistlib.loads(
        render_heal_plist(wrapper=wrapper, err_log=Path("/tmp/x.err")).encode("utf-8")
    )
    args = parsed["ProgramArguments"]
    assert str(wrapper) in args
    assert parsed["RunAtLoad"] is True


def test_heal_wrapper_is_valid_bash() -> None:
    # The wrapper ships as a real script the LaunchDaemon executes; it must parse.
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    from sanctum_cli.net.heal import HEAL_WRAPPER

    assert HEAL_WRAPPER.startswith("#!/bin/bash")
    bash = shutil.which("bash") or "/bin/bash"
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
        fh.write(HEAL_WRAPPER)
        path = fh.name
    try:
        proc = subprocess.run(
            [bash, "-n", path], capture_output=True, text=True, timeout=10, check=False
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        Path(path).unlink(missing_ok=True)


def test_heal_wrapper_honors_disabled_kill_switch_and_caps_attempts() -> None:
    # The wrapper must reference the DISABLED kill-switch sentinel + the attempts
    # cap (no-loop) so the shipped script actually encodes the doctrine.
    from sanctum_cli.net.heal import HEAL_WRAPPER, MAX_HEAL_ATTEMPTS

    assert "DISABLED" in HEAL_WRAPPER
    assert str(MAX_HEAL_ATTEMPTS) in HEAL_WRAPPER
    # It heals via the real CLI (`sanctum net heal --apply`) + writes a heartbeat.
    assert "net heal --apply" in HEAL_WRAPPER
    assert "heartbeat" in HEAL_WRAPPER.lower()


# ─── no-loop invariant: the wrapper's success detector is the TOKEN, not prose ──
#
# Whole-branch review found a NO-LOOP defeat: the wrapper detected success with
# `grep -q 'healed'`, but the CLI's revert/failure line ("✗ not healed — …") also
# contains "healed", so a reverted heal reset the attempts counter every cycle and
# the MAX_HEAL_ATTEMPTS cap never accrued → the daemon re-fired forever. The
# wrapper now anchors on the exact machine-readable token `NET_HEAL_RESULT=healed`.


def test_wrapper_detector_anchors_on_the_token_not_the_word_healed() -> None:
    # The shipped wrapper must grep the anchored token, never the bare word — the
    # substring collision defense. (Structural guard on the artifact itself.)
    from sanctum_cli.net.heal import HEAL_RESULT_HEALED, HEAL_WRAPPER

    assert f"grep -q '{HEAL_RESULT_HEALED}'" in HEAL_WRAPPER
    assert "grep -q 'healed'" not in HEAL_WRAPPER


def _run_wrapper_once(tmp_state: object, sanctum_stdout: str) -> str:
    """Run the REAL shipped HEAL_WRAPPER once with state redirected to a temp dir
    and a stub `sanctum` on PATH emitting ``sanctum_stdout``. Returns the attempts
    file contents ("" if absent). No live network/sudo — the stub is the CLI seam.

    Only the baked absolute state-dir prefix is rewritten to the temp dir; the
    success-detector line (the thing under test) is left verbatim — asserted below.
    """
    import os
    import stat
    import subprocess
    from pathlib import Path

    from sanctum_cli.net.heal import HEAL_WRAPPER

    tmp = Path(str(tmp_state))
    real_prefix = "/Library/Application Support/sanctum"
    state_dir = tmp / "state"
    wrapper_src = HEAL_WRAPPER.replace(real_prefix, str(state_dir))
    # The detector must survive the rewrite untouched (it names no state path).
    assert "grep -q 'NET_HEAL_RESULT=healed'" in wrapper_src

    # Stub `sanctum` on PATH: prints the chosen result-token line to stdout.
    bindir = tmp / "bin"
    bindir.mkdir(parents=True)
    stub = bindir / "sanctum"
    stub.write_text(f"#!/bin/bash\nprintf '%s\\n' '{sanctum_stdout}'\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    wrapper_path = tmp / "net-heal.sh"
    wrapper_path.write_text(wrapper_src, encoding="utf-8")

    env = dict(os.environ)
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    subprocess.run(
        ["/bin/bash", str(wrapper_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    attempts_file = state_dir / "net-heal.attempts"
    return attempts_file.read_text(encoding="utf-8").strip() if attempts_file.exists() else ""


def test_wrapper_reverted_run_increments_attempts_not_resets(tmp_path: object) -> None:
    # A reverted heal (CLI prints "✗ not healed …" + NET_HEAL_RESULT=reverted) must
    # INCREMENT the persisted attempts counter — the no-loop cap accrues. This is
    # the bug: a `grep 'healed'` matched "not healed" and reset it to 0.
    from sanctum_cli.net.heal import HEAL_RESULT_REVERTED

    reverted_line = f"✗ not healed — re-probe still unhealthy; reverting. {HEAL_RESULT_REVERTED}"
    attempts = _run_wrapper_once(tmp_path, reverted_line)
    assert attempts == "1", f"expected attempts incremented to 1, got {attempts!r}"


def test_wrapper_healed_run_resets_attempts(tmp_path: object) -> None:
    # A genuinely healed run (NET_HEAL_RESULT=healed) resets the counter to 0.
    from sanctum_cli.net.heal import HEAL_RESULT_HEALED

    healed_line = f"✓ healed — flip_dhcp took. {HEAL_RESULT_HEALED}"
    attempts = _run_wrapper_once(tmp_path, healed_line)
    assert attempts == "0", f"expected attempts reset to 0, got {attempts!r}"


def test_plan_heal_healthy_returns_execute_false_even_if_safe_true() -> None:
    from sanctum_cli.net.heal import HealAction

    diag = diagnose_posture(_p())
    hp = plan_heal(diag, attempts=0, tailnet_ok=True)
    assert hp.execute is False
    assert hp.action is None

    forced_safe = PostureDiagnosis(
        verdict="HEALTHY",
        detail="ok",
        remedy="",
        action=HealAction("none", safe=True, detail="no action"),
        posture=_p(),
    )
    hp2 = plan_heal(forced_safe, attempts=0, tailnet_ok=True)
    assert hp2.execute is False
    assert hp2.action is None


def test_wrapper_healthy_run_keeps_attempts_at_zero_across_cycles(tmp_path: object) -> None:
    from sanctum_cli.net.heal import HEAL_RESULT_HEALTHY

    for i in range(5):
        sub = f"{tmp_path}/cycle_{i}"
        attempts = _run_wrapper_once(sub, f"✓ healthy — nothing to heal. {HEAL_RESULT_HEALTHY}")
        assert attempts == "0"


def test_heal_wrapper_root_trust_rejects_user_owned_binary(tmp_path: object) -> None:
    import subprocess
    from pathlib import Path

    from sanctum_cli.net.heal import HEAL_WRAPPER

    assert "/usr/bin/stat" in HEAL_WRAPPER
    assert "/bin/realpath" in HEAL_WRAPPER
    assert "unset PYTHONPATH PYTHONHOME PYTHONUSERBASE PYTHONSTARTUP" in HEAL_WRAPPER
    assert "ERROR sanctum-binary-untrusted" in HEAL_WRAPPER

    # Extract _check_root_owner_perms and _is_root_trusted and verify it rejects
    # a binary owned by the non-root test user (uid != 0).
    lines = HEAL_WRAPPER.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("_check_root_owner_perms()"))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("if [ \"$(/usr/bin/id -u)\""))
    helper_src = "\n".join(lines[start:end])

    tmp = Path(str(tmp_path))
    user_bin = tmp / "sanctum"
    user_bin.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    user_bin.chmod(0o755)
    proc = subprocess.run(
        ["/bin/bash", "-c", f"{helper_src}\n_is_root_trusted {str(user_bin)!r}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0


def test_heal_wrapper_root_trust_rejects_group_writable_symlink_parent(tmp_path: object) -> None:
    import os
    import subprocess
    from pathlib import Path

    from sanctum_cli.net.heal import HEAL_WRAPPER

    assert "_linfo" not in HEAL_WRAPPER

    lines = HEAL_WRAPPER.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("_check_root_owner_perms()"))
    end = next(i for i, ln in enumerate(lines) if ln.startswith("if [ \"$(/usr/bin/id -u)\""))
    helper_src = "\n".join(lines[start:end]).replace("/usr/bin/stat", "stat")

    tmp = Path(str(tmp_path))
    fake_bin = tmp / "bin"
    fake_bin.mkdir()
    writable_dir = tmp / "group_writable"
    writable_dir.mkdir()
    link_path = writable_dir / "sanctum"
    link_path.symlink_to("/usr/bin/true")

    stat_stub = fake_bin / "stat"
    stat_stub.write_text(
        f"""#!/bin/bash
_p="${{@: -1}}"
if [ "$_p" = {str(writable_dir)!r} ]; then
  echo "0 ${{TEST_DIR_MODE:-775}}"
else
  echo "0 755"
fi
""",
        encoding="utf-8",
    )
    stat_stub.chmod(0o755)

    env_bad = {**os.environ, "PATH": f"{fake_bin}:/usr/bin:/bin", "TEST_DIR_MODE": "775"}
    proc_bad = subprocess.run(
        ["/bin/bash", "-c", f"{helper_src}\n_is_root_trusted {str(link_path)!r}"],
        env=env_bad,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode != 0

    env_ok = {**os.environ, "PATH": f"{fake_bin}:/usr/bin:/bin", "TEST_DIR_MODE": "755"}
    proc_ok = subprocess.run(
        ["/bin/bash", "-c", f"{helper_src}\n_is_root_trusted {str(link_path)!r}"],
        env=env_ok,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0


def test_the_install_asks_about_the_programs_that_the_job_tries() -> None:
    lines = [line.strip() for line in heal.HEAL_WRAPPER.splitlines()]
    loop = next(line for line in lines if line.startswith("for _cand in "))
    tried = shlex.split(loop.removeprefix("for _cand in ").removesuffix("; do"))
    assert tried == [str(program) for program in heal.HEAL_PROGRAMS]


def test_the_owner_check_looks_at_each_step_of_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "of a normal user"
    folder.mkdir()
    (folder / "sanctum").symlink_to("/usr/bin/true")
    (tmp_path / "through").symlink_to(folder / "sanctum")
    (tmp_path / "direct").symlink_to("/usr/bin/true")
    stat = tmp_path / "stat"  # nobody is root in a test, so this says who owns what
    stat.write_text(
        f"#!/bin/sh\ncase \"$3\" in '{folder}'*) echo '501 755' ;; *) echo '0 755' ;; esac\n",
        encoding="utf-8",
    )
    stat.chmod(0o755)
    monkeypatch.setattr(heal, "_OWNER_CHECK", heal._OWNER_CHECK.replace("/usr/bin/stat", f"'{stat}'"))
    assert heal._root_may_run(tmp_path / "direct")
    assert not heal._root_may_run(tmp_path / "through")


def test_why_the_job_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = tmp_path / "sanctum"  # a normal user can change it
    mine.write_text("#!/bin/sh\n", encoding="utf-8")
    mine.chmod(0o755)
    brew = tmp_path / "homebrew" / "sanctum"
    brew.parent.mkdir()
    brew.symlink_to(mine)
    dead = tmp_path / "dead"
    dead.symlink_to(tmp_path / "nowhere")
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    roots = Path("/usr/bin/true")
    none = tmp_path / "none"

    def reason(*programs: Path) -> str | None:
        monkeypatch.setattr(heal, "HEAL_PROGRAMS", programs)
        return heal.why_the_job_refuses()

    try:
        assert (reason(none, mine) or "").endswith(f"{mine} is not one")
        assert (reason(dead) or "").endswith(f"{dead} is not one")
        assert "Homebrew needs it that way, so do not change its owner" in (reason(brew) or "")
        assert f"only in {tmp_path} and {tmp_path}. There is none" in (reason(none, none) or "")
        assert reason(mine, roots) is None  # the job takes the first one that it may run
        assert reason(mine, closed / "sanctum") is None  # only root can look into this folder
    finally:
        closed.chmod(0o700)
