"""Endocrine system — the council's hormone panel + homeostatic regulator.

The LOAD-BEARING property under test is HOMEOSTASIS: the panel must be a
damped negative-feedback regulator that can NEVER run away. The endocrine
layer is itself feedback-damped by construction (it must not become an
alert-storm source — the truthful-alerts lesson: 0 false criticals).

The test expectations here are derived from CONTROL THEORY, deliberately a
DIFFERENT source than the production update rule, so the test cannot share a
wrong assumption with the implementation (Contracts-at-the-Boundary §2):

    A first-order discrete regulator   h[t+1] = h[t] + α·(setpoint − h[t]) + drive
    with leak gain 0 < α < 1 and bounded clamped drive is BIBO-stable:
      • drive = 0           → h decays GEOMETRICALLY toward setpoint (ratio 1−α)
      • drive bounded, clamp → h stays in [0,1] for ALL inputs, forever
      • a one-shot spike then silence → a single peak then monotone decay
      • cross-coupling cortisol⊣dopamine never amplifies (antagonism only damps)

The receptor contract is tested against the REAL receptor (no mocks) feeding a
REAL produced panel: a high-dopamine/low-cortisol panel MUST actually raise a
seat's effective temperature + widen diversity vs the neutral baseline, and the
neutral/absent panel MUST leave today's payload byte-identical (fail-soft / opt-out).
"""

from __future__ import annotations

import json
import math

import pytest

# Source of truth lives in the sanctum-cli package so it ships with the CLI and
# rides the existing test harness; the daemon copy is staged to ~/.sanctum.
from sanctum_cli.endocrine import gland, receptor
from sanctum_cli.endocrine.gland import (
    HORMONES,
    Panel,
    Regulator,
    Signals,
)

# ───────────────────────── homeostasis: the anti-runaway core ─────────────


class TestHomeostasisNoRunaway:
    """The structural guarantee: this regulator cannot blow up."""

    def test_leak_gain_is_a_proper_contraction(self) -> None:
        # 0 < α < 1 is the necessary+sufficient condition for the homogeneous
        # part (drive=0) to be a contraction. If α leaves (0,1) the proof breaks.
        for name in HORMONES:
            alpha = Regulator.for_hormone(name).leak
            assert 0.0 < alpha < 1.0, f"{name} leak gain {alpha} not a contraction"

    def test_silent_panel_decays_geometrically_to_setpoint(self) -> None:
        # With NO drive, distance-to-setpoint must shrink by exactly (1−α) each
        # step — the closed-form geometric decay, derived independently here.
        reg = Regulator.for_hormone("cortisol")
        sp = reg.setpoint
        h = 1.0  # start pinned high (a "stuck-high cortisol" worst case)
        d0 = abs(h - sp)
        prev_dist = d0
        # Enough steps for (1−α)^n to drop below 1e-4 of the initial gap, so the
        # geometric tail is provably exhausted, not just trending.
        n = int(math.log(1e-4) / math.log(1.0 - reg.leak)) + 5
        for k in range(1, n + 1):
            h = reg.step(h, drive=0.0)
            dist = abs(h - sp)
            # monotone non-increasing AND contracting by exactly (1−α)
            assert dist <= prev_dist + 1e-12
            if prev_dist > 1e-12:
                assert dist / prev_dist == pytest.approx(1.0 - reg.leak, abs=1e-9)
            # closed-form geometric: dist == d0·(1−α)^k
            assert dist == pytest.approx(d0 * (1.0 - reg.leak) ** k, abs=1e-9)
            prev_dist = dist
        assert h == pytest.approx(sp, abs=1e-3)  # converged

    def test_clamped_to_unit_interval_under_adversarial_drive(self) -> None:
        # Hostile input, not the happy path: hammer EVERY hormone with absurd
        # out-of-range drive (huge +, huge −, NaN-ish extremes) and assert the
        # level NEVER escapes [0,1]. This is the structural storm-proof.
        for name in HORMONES:
            reg = Regulator.for_hormone(name)
            h = reg.setpoint
            for drive in (1e6, -1e6, 99.0, -99.0, 5.0, -5.0) * 200:
                h = reg.step(h, drive=drive)
                assert 0.0 <= h <= 1.0, f"{name} escaped unit interval: {h}"

    def test_one_shot_spike_gives_single_peak_then_monotone_decay(self) -> None:
        # Acute arousal model: noradrenaline spikes on ONE incident then must
        # decay back. Exactly one local maximum, then strictly non-increasing.
        reg = Regulator.for_hormone("noradrenaline")
        h = reg.setpoint
        series = [h]
        h = reg.step(h, drive=0.9)  # the spike
        series.append(h)
        for _ in range(40):  # silence afterward
            h = reg.step(h, drive=0.0)
            series.append(h)
        peak_idx = series.index(max(series))
        # rises into the peak, never rises after it
        for i in range(peak_idx + 1, len(series)):
            assert series[i] <= series[i - 1] + 1e-12
        assert series[-1] == pytest.approx(reg.setpoint, abs=1e-2)

    def test_cross_coupling_cortisol_antagonizes_dopamine_only_damps(self) -> None:
        # Biologically exact: cortisol SUPPRESSES dopamine. The coupling must be
        # antagonistic (raising cortisol can only LOWER the dopamine the panel
        # reports) and must NOT create positive feedback (no amplification).
        sig_calm = Signals(headroom_mb=40000, alert_rate_1h=0, hour=14, creative_mode=True)
        sig_stress = Signals(headroom_mb=-30000, alert_rate_1h=40, hour=14, creative_mode=True)

        g = Regulator  # noqa: F841 — keep import meaningful for readers
        panel_calm = gland.settle(sig_calm, iterations=400)
        panel_stress = gland.settle(sig_stress, iterations=400)

        assert panel_stress.cortisol > panel_calm.cortisol
        # same creative drive, but stress must claw dopamine DOWN, never up
        assert panel_stress.dopamine < panel_calm.dopamine
        # and the antagonism cannot push dopamine out of range
        assert 0.0 <= panel_stress.dopamine <= 1.0

    def test_settling_is_idempotent_at_steady_state(self) -> None:
        # A homeostat at its fixed point must STAY there: settling an already
        # settled panel under unchanged signals moves nothing meaningfully.
        sig = Signals(headroom_mb=20000, alert_rate_1h=2, hour=11, creative_mode=False)
        p1 = gland.settle(sig, iterations=400)
        p2 = gland.settle(sig, iterations=400, start=p1)
        for name in HORMONES:
            assert getattr(p2, name) == pytest.approx(getattr(p1, name), abs=1e-3)


# ───────────────────────── signal → hormone mapping ──────────────────────


class TestSignalMapping:
    def test_memory_pressure_drives_cortisol_up(self) -> None:
        # castellan tiers (headroom 6144 / 2048 / 0) → rising cortisol drive.
        calm = gland.settle(Signals(headroom_mb=40000, alert_rate_1h=0, hour=14), 400)
        warn = gland.settle(Signals(headroom_mb=5000, alert_rate_1h=0, hour=14), 400)
        crit = gland.settle(Signals(headroom_mb=1000, alert_rate_1h=0, hour=14), 400)
        cat = gland.settle(Signals(headroom_mb=-5000, alert_rate_1h=0, hour=14), 400)
        assert calm.cortisol < warn.cortisol < crit.cortisol < cat.cortisol

    def test_alert_rate_drives_noradrenaline(self) -> None:
        quiet = gland.settle(Signals(headroom_mb=40000, alert_rate_1h=0, hour=14), 400)
        storm = gland.settle(Signals(headroom_mb=40000, alert_rate_1h=30, hour=14), 400)
        assert storm.noradrenaline > quiet.noradrenaline

    def test_night_raises_melatonin_lowers_arousal(self) -> None:
        # Force-Flow quiet-hours grammar: hour>=22 or hour<8 = night.
        day = gland.settle(Signals(headroom_mb=40000, alert_rate_1h=0, hour=14), 400)
        night = gland.settle(Signals(headroom_mb=40000, alert_rate_1h=0, hour=2), 400)
        assert night.melatonin > day.melatonin

    def test_creative_mode_elevates_dopamine_lowers_cortisol(self) -> None:
        base = gland.settle(Signals(headroom_mb=20000, alert_rate_1h=1, hour=14), 400)
        creative = gland.settle(
            Signals(headroom_mb=20000, alert_rate_1h=1, hour=14, creative_mode=True), 400
        )
        assert creative.dopamine > base.dopamine
        assert creative.cortisol <= base.cortisol + 1e-9

    def test_blind_signals_hold_neutral_not_assume_calm(self) -> None:
        # Honestly blind: if a signal is unreadable (None), the gland must NOT
        # fabricate "all calm" — it holds the previous/neutral level for that
        # axis rather than driving it to 0.
        blind = Signals(headroom_mb=None, alert_rate_1h=None, hour=14)
        p = gland.settle(blind, 400, start=Panel.neutral())
        # cortisol/noradrenaline stay at their neutral setpoints, not slammed to 0
        assert p.cortisol == pytest.approx(Regulator.for_hormone("cortisol").setpoint, abs=0.05)


class TestPathologyVsLegitimateCrisis:
    """The sentinel's cortisol-pinned-high page must NOT fire on a faithful read
    of a real crisis — only on a genuinely stuck axis. Expectation derived from
    the CONSUMER's threshold (STORM_CORTISOL = 0.97), not the producer's tiers."""

    STORM_CORTISOL = 0.97  # the sentinel's threshold (deploy/.../sentinel.py)

    def _settle_cortisol(self, **sig) -> float:
        import time

        sig.setdefault("hour", time.localtime().tm_hour)
        return gland.settle(Signals(**sig)).cortisol

    def test_catastrophic_memory_does_not_self_page_a_stuck_gland(self) -> None:
        # Genuine Catastrophic headroom (<0) is the worst legitimate cortisol
        # driver. Its settled cortisol must stay strictly BELOW the storm line so
        # the sentinel cannot raise a false "stuck stress axis" CRITICAL.
        cat = gland.settle(Signals(headroom_mb=-5000, alert_rate_1h=0, hour=3))
        assert cat.cortisol < self.STORM_CORTISOL
        path, _ = gland.is_pathological(cat)
        assert not path, "a real Catastrophic crisis must not read as pathological"

    def test_critical_plus_heavy_alert_flood_does_not_self_page(self) -> None:
        # Critical tier + a heavy sustained alert rate is the other worst case.
        crit = gland.settle(Signals(headroom_mb=1000, alert_rate_1h=40, hour=3))
        assert crit.cortisol < self.STORM_CORTISOL
        path, _ = gland.is_pathological(crit)
        assert not path

    def test_out_of_range_level_is_still_pathological(self) -> None:
        # The genuine "mis-running gland" signal (out-of-[0,1]) must still page.
        bad = Panel(
            dopamine=0.3, cortisol=1.7, noradrenaline=0.1,
            oxytocin=0.5, melatonin=0.2, serotonin=0.6,
        )
        path, reason = gland.is_pathological(bad)
        assert path and "out of [0,1]" in reason

    def test_genuinely_stuck_cortisol_still_pages(self) -> None:
        # A cortisol pinned ABOVE the reachable target (only a stuck axis can do
        # this) must still page — the detector isn't deleted, just made honest.
        stuck = Panel(
            dopamine=0.1, cortisol=0.99, noradrenaline=0.8,
            oxytocin=0.5, melatonin=0.2, serotonin=0.2,
        )
        path, reason = gland.is_pathological(stuck)
        assert path and "pinned high" in reason


# ───────────────── receptor contract (REAL receptor, REAL panel) ──────────


class _FakeSeat:
    """A stand-in seat with only the fields the receptor reads — derived from
    the real Seat's public attrs (model, persona), NOT from receptor internals,
    so the test and production don't share one mental model."""

    def __init__(self) -> None:
        self.label = "yoda"
        self.model = "council-max-thinking"
        self.persona = "You are Yoda."


class TestReceptorContract:
    def test_neutral_panel_is_byte_identical_to_today(self) -> None:
        # OFF-BY-DEFAULT: a neutral panel must add NOTHING to the payload.
        seat = _FakeSeat()
        delta = receptor.sampling_for(seat, Panel.neutral())
        assert delta == {}, "neutral panel must not touch sampling — off by default"

    def test_absent_gland_is_byte_identical_to_today(self) -> None:
        # No panel at all (gland down / not subscribed) → empty delta.
        seat = _FakeSeat()
        assert receptor.sampling_for(seat, None) == {}

    def test_creative_panel_actually_raises_temperature(self) -> None:
        # CONTRACT not field: feed a REAL high-dopamine/low-cortisol panel through
        # the REAL receptor and assert the EFFECTIVE temperature truly rises and
        # is a value proxyd will forward (0..2 range, the translate.rs key set).
        seat = _FakeSeat()
        creative = Panel(
            dopamine=0.95,
            cortisol=0.05,
            noradrenaline=0.1,
            oxytocin=0.2,
            melatonin=0.1,
            serotonin=0.7,
        )
        delta = receptor.sampling_for(seat, creative)
        assert "temperature" in delta
        assert delta["temperature"] > receptor.BASELINE_TEMPERATURE
        assert 0.0 <= delta["temperature"] <= 2.0  # proxyd-forwardable range

    def test_high_cortisol_panel_lowers_temperature_convergent(self) -> None:
        # Stress = focused/convergent: cortisol must pull temperature DOWN.
        seat = _FakeSeat()
        stressed = Panel(
            dopamine=0.1,
            cortisol=0.95,
            noradrenaline=0.8,
            oxytocin=0.6,
            melatonin=0.1,
            serotonin=0.3,
        )
        delta = receptor.sampling_for(seat, stressed)
        assert delta["temperature"] < receptor.BASELINE_TEMPERATURE
        assert delta["temperature"] >= 0.0

    def test_framing_clause_diverges_under_dopamine_converges_under_cortisol(self) -> None:
        creative = Panel(
            dopamine=0.95,
            cortisol=0.05,
            noradrenaline=0.1,
            oxytocin=0.2,
            melatonin=0.1,
            serotonin=0.7,
        )
        stressed = Panel(
            dopamine=0.1,
            cortisol=0.95,
            noradrenaline=0.8,
            oxytocin=0.6,
            melatonin=0.1,
            serotonin=0.3,
        )
        div = receptor.framing_clause(creative)
        con = receptor.framing_clause(stressed)
        assert div != con
        assert "diverg" in div.lower() or "explore" in div.lower() or "wild" in div.lower()
        assert "converg" in con.lower() or "focus" in con.lower() or "conserv" in con.lower()
        # neutral panel adds no clause at all (off by default)
        assert receptor.framing_clause(Panel.neutral()) == ""

    def test_creative_mode_engages_max_diversity_within_subscription(self) -> None:
        # "neurodiversity paramount" made dynamic — but SUBSCRIPTION-FIRST:
        # the engaged seat set must NEVER include a metered/openrouter seat.
        creative = Panel(
            dopamine=0.95,
            cortisol=0.05,
            noradrenaline=0.1,
            oxytocin=0.2,
            melatonin=0.1,
            serotonin=0.7,
        )
        all_seats = {
            "yoda": "council-max-thinking",  # subscription
            "windu": "council-spacial",  # subscription
            "quigon": "council-code",  # local/free
            "cilghal": "council-mlx",  # local/free
            "fallback_glm": "glm-4.6",  # METERED openrouter
        }
        engaged = receptor.diversity_seats(creative, all_seats, metered={"fallback_glm"})
        assert "fallback_glm" not in engaged, "creative mode must not route to metered"
        # max diversity engages MORE seats than the neutral baseline
        neutral_engaged = receptor.diversity_seats(
            Panel.neutral(), all_seats, metered={"fallback_glm"}
        )
        assert len(engaged) >= len(neutral_engaged)


# ───────────────── real gland→broadcast→receptor loop (no mocks) ──────────


class TestRealLoop:
    def test_gland_to_receptor_round_trip(self) -> None:
        # The REAL loop: real signals → real gland compute → serialize to the
        # broadcast wire shape → real receptor read → effective knob change.
        # No subprocess/network mocked; this is a pure in-process integration.
        sig = Signals(headroom_mb=30000, alert_rate_1h=1, hour=15, creative_mode=True)
        panel = gland.settle(sig, 400)

        wire = panel.to_wire()  # what gets POSTed to chitti / served on /panel
        assert set(HORMONES).issubset(wire.keys())
        assert all(0.0 <= wire[h] <= 1.0 for h in HORMONES)

        # a fresh receptor reading the wire (not the in-memory object) must act
        roundtripped = Panel.from_wire(wire)
        seat = _FakeSeat()
        delta = receptor.sampling_for(seat, roundtripped)
        assert (
            delta.get("temperature", receptor.BASELINE_TEMPERATURE) > receptor.BASELINE_TEMPERATURE
        )

    def test_samskara_record_shape_matches_existing_writers(self) -> None:
        # The timeseries record the gland appends must match the LIVE samskara
        # schema (ts/service/pattern/action/success) so existing readers parse it.
        # Expectation derived from a live row, NOT from gland code.
        live_keys = {"ts", "service", "pattern", "action", "success"}
        sig = Signals(headroom_mb=30000, alert_rate_1h=1, hour=15)
        rec = gland.samskara_record(gland.settle(sig, 400))
        assert live_keys.issubset(rec.keys())
        assert rec["service"] == "endocrine"
        assert isinstance(rec["success"], bool)
        # ISO-8601 Z timestamp like the live rows
        assert rec["ts"].endswith("Z")


# ───────────── bloodstream: the on-disk broadcast surface (real files) ─────


class TestBloodstream:
    """The query/lever file surface — real writes + reads, no mocks."""

    def test_publish_then_read_round_trips_the_panel(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))

        sig = Signals(headroom_mb=30000, alert_rate_1h=1, hour=15, creative_mode=True)
        published = gland.settle(sig, 400)
        bloodstream.publish_panel_file(published)

        # a fresh reader (off the file, not the in-memory object) gets it back
        got = bloodstream.read_panel()
        assert got is not None
        for h in HORMONES:
            assert getattr(got, h) == pytest.approx(getattr(published, h), abs=1e-3)

    def test_absent_bloodstream_reads_none_off_by_default(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path / "nonexistent"))
        # nothing published yet → None → the receptor's off-by-default path
        assert bloodstream.read_panel() is None

    def test_garbage_panel_file_reads_none_never_fabricates(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        bloodstream.panel_path().parent.mkdir(parents=True, exist_ok=True)
        bloodstream.panel_path().write_text("{not json at all")
        assert bloodstream.read_panel() is None  # garbage → None, not a guess

    def test_creative_lever_round_trips_and_ttl_expires(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))

        assert bloodstream.read_creative_mode() is False  # default resting
        bloodstream.set_creative_mode(True)
        assert bloodstream.read_creative_mode() is True
        bloodstream.set_creative_mode(False)
        assert bloodstream.read_creative_mode() is False
        # an expired TTL dose lapses back on its own (can't get stuck hot)
        bloodstream.set_creative_mode(True, ttl_seconds=-1)  # already expired
        assert bloodstream.read_creative_mode() is False


class TestBloodstreamPermissions:
    """CLI-4/CLI-5: the lever + panel are operator state the gland TRUSTS as an
    unauthenticated input — they must be written 0600 in a 0700 dir, not the
    world-readable 0644 a plain write_text leaves under the usual umask."""

    def test_lever_file_is_0600_and_dir_is_0700(self, tmp_path, monkeypatch) -> None:
        import stat

        from sanctum_cli.endocrine import bloodstream

        d = tmp_path / "endo"
        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(d))
        bloodstream.set_creative_mode(True, ttl_seconds=60)
        lever = bloodstream.creative_path()
        assert stat.S_IMODE(lever.stat().st_mode) == 0o600, "lever must be owner-only"
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, "state dir must be owner-only"

    def test_panel_file_is_0600(self, tmp_path, monkeypatch) -> None:
        import stat

        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        bloodstream.publish_panel_file(Panel.neutral())
        assert stat.S_IMODE(bloodstream.panel_path().stat().st_mode) == 0o600


class TestDurableOptOut:
    """CLI-9: the durable in-product off switch. `off` writes a marker that
    `_endocrine_subscribed()` reads; the per-shell env still wins over it."""

    def test_optout_marker_round_trips(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        assert bloodstream.read_optout() is False  # default: subscribed
        bloodstream.set_optout(True)
        assert bloodstream.read_optout() is True
        bloodstream.set_optout(False)  # `on` removes the marker
        assert bloodstream.read_optout() is False

    def test_subscribed_false_when_marker_present_no_env(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.delenv(council.ENDOCRINE_ENV, raising=False)
        bloodstream.set_optout(True)
        assert council._endocrine_subscribed() is False

    def test_env_truthy_overrides_durable_optout(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        bloodstream.set_optout(True)  # durably off
        monkeypatch.setenv(council.ENDOCRINE_ENV, "1")  # but the shell forces on
        assert council._endocrine_subscribed() is True

    def test_env_falsy_still_wins_when_no_marker(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        # no marker → default subscribed, but env=0 opts out
        monkeypatch.setenv(council.ENDOCRINE_ENV, "0")
        assert council._endocrine_subscribed() is False


class TestCreativeCommandHonesty:
    """CLI-2/CLI-4: the `creative` command surfaces an honest caveat when no
    gland is publishing, and the dose defaults to a bounded TTL."""

    def test_creative_default_ttl_is_bounded(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        # invoke with the DEFAULT ttl (no --ttl) → must set an until_epoch
        endocrine_cmd.creative_cmd(ttl=endocrine_cmd.DEFAULT_CREATIVE_TTL)
        import json

        rec = json.loads(bloodstream.creative_path().read_text())
        assert rec.get("until_epoch"), "default dose must auto-expire (bounded ttl)"
        # and the dose actually lapses when its epoch passes
        assert bloodstream.read_creative_mode() is True

    def test_creative_permanent_requires_explicit_ttl_zero(self, tmp_path, monkeypatch) -> None:
        import json

        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        endocrine_cmd.creative_cmd(ttl=0)  # explicit opt-in to permanent
        rec = json.loads(bloodstream.creative_path().read_text())
        assert "until_epoch" not in rec, "--ttl 0 is the explicit permanent dose"

    def test_no_gland_caveat_present_then_absent(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path / "no-gland"))
        # no panel published → the caveat must fire
        assert "No gland is publishing" in endocrine_cmd._gland_caveat()
        # publish a live panel → caveat must vanish
        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path / "live"))
        bloodstream.publish_panel_file(Panel.neutral())
        assert endocrine_cmd._gland_caveat() == ""


# ───────────── gland daemon: REAL signal reading + one real tick ───────────


class TestGlandDaemon:
    """The live organ wrapper. The network reads are stubbed at the SEAM the
    daemon owns (read_memory_headroom_mb / read_alert_rate_1h) using the chitti
    /fluid + force-flow shapes observed on the LIVE box (a different source than
    the daemon code), then the rest of the tick runs for real — the file write,
    the regulator step, the checkpoint resume — nothing else mocked."""

    def test_tick_reads_signals_steps_and_publishes_real_file(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))

        # live /fluid shape (2026-06-15): memory_available_gb under pressure.
        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", lambda **k: 1000)
        monkeypatch.setattr(gland_daemon, "read_alert_rate_1h", lambda **k: 0)
        bloodstream.set_creative_mode(False)

        # cold start: neutral checkpoint; chitti broadcast is best-effort → skip
        monkeypatch.setattr(bloodstream, "broadcast_to_chitti", lambda *a, **k: False)
        first = gland_daemon.tick()
        # 1000 MB headroom is castellan-CRITICAL → cortisol must rise off setpoint
        neutral_cort = Regulator.for_hormone("cortisol").setpoint
        assert first.cortisol > neutral_cort
        # and it was actually published to the file (a fresh read sees it)
        on_disk = bloodstream.read_panel()
        assert on_disk is not None
        assert on_disk.cortisol == pytest.approx(first.cortisol, abs=1e-3)

    def test_tick_resumes_from_checkpoint_not_neutral(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", lambda **k: 1000)
        monkeypatch.setattr(gland_daemon, "read_alert_rate_1h", lambda **k: 0)
        monkeypatch.setattr(bloodstream, "broadcast_to_chitti", lambda *a, **k: False)
        bloodstream.set_creative_mode(False)

        # SLOW modulation: one tick must NOT jump cortisol all the way to the
        # tier target — it lags. Two ticks must move it further than one (the
        # leaky integrator climbing), proving step-once-per-tick, not settle.
        c1 = gland_daemon.tick().cortisol
        c2 = gland_daemon.tick().cortisol
        assert c2 > c1, "second tick must continue climbing from the checkpoint"
        settled = gland.settle(
            Signals(headroom_mb=1000, alert_rate_1h=0, hour=__import__("time").localtime().tm_hour)
        ).cortisol
        assert c1 < settled, "one tick must lag the fixed point (slow, not reflexive)"

    def test_blind_reads_hold_neutral_not_fabricate_calm(self, tmp_path, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        # both reads blind (None) — the daemon must NOT invent "all calm"
        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", lambda **k: None)
        monkeypatch.setattr(gland_daemon, "read_alert_rate_1h", lambda **k: None)
        monkeypatch.setattr(bloodstream, "broadcast_to_chitti", lambda *a, **k: False)
        bloodstream.set_creative_mode(False)
        p = gland_daemon.tick()
        # cortisol stays near setpoint (held), not slammed to 0 by a fake calm
        assert p.cortisol == pytest.approx(Regulator.for_hormone("cortisol").setpoint, abs=0.05)


class TestTickDeadline:
    """A beat that does not return holds the launchd StartInterval slot and
    the panel freezes. The deadline is a BaseException so the blind-read
    helpers cannot swallow it, and the launchd wrapper kills the process
    even if the interpreter never arms the alarm."""

    def test_alarm_is_not_swallowed_by_except_exception(self) -> None:
        import time

        from sanctum_cli.endocrine.tick_deadline import (
            TickDeadlineExceeded,
            arm,
            disarm,
        )

        arm(0.2)
        try:
            try:
                time.sleep(2)
            except Exception:
                pytest.fail("wall deadline was swallowed by except Exception")
        except TickDeadlineExceeded:
            pass
        else:
            pytest.fail("wall deadline did not fire")
        finally:
            disarm()

    def test_zero_env_disables_the_alarm(self, monkeypatch) -> None:
        import time

        from sanctum_cli.endocrine import tick_deadline

        monkeypatch.setenv(tick_deadline.ENV, "0")
        assert tick_deadline.deadline_seconds() is None
        assert tick_deadline.arm() is None
        time.sleep(0.05)  # a disabled alarm must not fire

    def test_tick_cmd_abandons_a_wedged_read_without_publishing(
        self, tmp_path, monkeypatch
    ) -> None:
        import time

        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream, gland_daemon
        from sanctum_cli.endocrine.tick_deadline import EXIT_TEMPFAIL

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv("SANCTUM_ENDOCRINE_TICK_DEADLINE", "0.2")

        def hang(**_k: object) -> None:
            time.sleep(5)

        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", hang)
        with pytest.raises(SystemExit) as caught:
            endocrine_cmd.tick_cmd(dry_run=False)
        assert caught.value.code == EXIT_TEMPFAIL
        assert not (tmp_path / "panel.json").exists()

    def test_tick_cmd_refreshes_an_existing_panel_before_a_wedged_read(
        self, tmp_path, monkeypatch
    ) -> None:
        """A beat killed during signal I/O must not leave the last real panel stale.

        Four of those on 2026-10-27 aged panel.json past 600s while launchd
        was still spawning beats.
        """
        import json
        import time

        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream, gland_daemon
        from sanctum_cli.endocrine.gland import Panel
        from sanctum_cli.endocrine.tick_deadline import EXIT_TEMPFAIL

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv("SANCTUM_ENDOCRINE_TICK_DEADLINE", "0.2")
        prior = Panel(
            dopamine=0.3,
            cortisol=0.0,
            noradrenaline=0.0,
            oxytocin=0.5,
            melatonin=0.2,
            serotonin=0.6,
        )
        bloodstream.publish_panel_file(prior)
        written = json.loads((tmp_path / "panel.json").read_text())
        # publish_panel_file stamps ts with second resolution; step off it.
        stale_ts = "2020-01-01T00:00:00Z"
        written["ts"] = stale_ts
        (tmp_path / "panel.json").write_text(json.dumps(written))

        def hang(**_k: object) -> None:
            time.sleep(5)

        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", hang)
        with pytest.raises(SystemExit) as caught:
            endocrine_cmd.tick_cmd(dry_run=False)
        assert caught.value.code == EXIT_TEMPFAIL
        again = json.loads((tmp_path / "panel.json").read_text())
        assert again["ts"] != stale_ts
        assert again["panel"]["dopamine"] == 0.3
        assert again["panel"]["cortisol"] == 0.0

    def test_tick_cmd_happy_path_disarms(self, tmp_path, monkeypatch) -> None:
        import time

        from sanctum_cli.commands import endocrine_cmd
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        # Short enough that a leaked timer would fire before the sleep below.
        monkeypatch.setenv("SANCTUM_ENDOCRINE_TICK_DEADLINE", "0.4")
        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", lambda **k: 8000)
        monkeypatch.setattr(gland_daemon, "read_alert_rate_1h", lambda **k: 0)
        monkeypatch.setattr(bloodstream, "broadcast_to_chitti", lambda *a, **k: False)
        bloodstream.set_creative_mode(False)

        endocrine_cmd.tick_cmd(dry_run=False)
        assert bloodstream.read_panel() is not None
        time.sleep(0.6)

    def test_wrapper_kills_a_wedged_beat_and_reaps_its_watchdog(
        self, tmp_path
    ) -> None:
        import os
        import stat
        import subprocess
        import time
        from pathlib import Path

        script = Path(__file__).resolve().parents[1] / "deploy" / "endocrine" / "endocrine-tick.sh"
        fake = tmp_path / "sanctum"
        fake.write_text("#!/bin/bash\nsleep 30\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(script)],
            env={
                **os.environ,
                "SANCTUM_BIN": str(fake),
                "SANCTUM_ENDOCRINE_TICK_WALL": "1",
                "SANCTUM_ENDOCRINE_BEAT_SEEN": str(tmp_path / "beat-seen"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            timeout=8,
        )
        elapsed = time.monotonic() - started
        assert proc.returncode != 0
        assert elapsed < 6
        assert "outer deadline" in proc.stderr
        # The fake sleep and the watchdog sleep must both be gone.
        leftover = subprocess.run(
            ["pgrep", "-fl", "sleep 30"],
            capture_output=True,
            text=True,
        )
        assert str(fake) not in leftover.stdout
        # Noted before sanctum, so a beat killed in the wedge still counts.
        assert (tmp_path / "beat-seen").read_text().strip().isdigit()

    def test_wrapper_returns_a_fast_beats_exit_code(self, tmp_path) -> None:
        import os
        import stat
        import subprocess
        import time
        from pathlib import Path

        script = Path(__file__).resolve().parents[1] / "deploy" / "endocrine" / "endocrine-tick.sh"
        fake = tmp_path / "sanctum"
        fake.write_text("#!/bin/bash\nexit 0\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(script)],
            env={
                **os.environ,
                "SANCTUM_BIN": str(fake),
                "SANCTUM_ENDOCRINE_TICK_WALL": "10",
                "SANCTUM_ENDOCRINE_BEAT_SEEN": str(tmp_path / "beat-seen"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0
        assert time.monotonic() - started < 3
        assert (tmp_path / "beat-seen").read_text().strip().isdigit()

    def test_wrapper_kills_a_stall_before_sanctum_starts(self, tmp_path) -> None:
        """The 2026-10-01 beats blocked before the sleeper was armed and
        never logged a deadline. A pre-start stall must still die at the wall."""
        import os
        import stat
        import subprocess
        import time
        from pathlib import Path

        script = Path(__file__).resolve().parents[1] / "deploy" / "endocrine" / "endocrine-tick.sh"
        pre = tmp_path / "prehook"
        pre.write_text("#!/bin/bash\nsleep 30\n")
        pre.chmod(pre.stat().st_mode | stat.S_IEXEC)

        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(script)],
            env={
                **os.environ,
                "SANCTUM_ENDOCRINE_TICK_PREHOOK": str(pre),
                "SANCTUM_ENDOCRINE_TICK_WALL": "1",
                "SANCTUM_ENDOCRINE_BEAT_SEEN": str(tmp_path / "beat-seen"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            timeout=8,
        )
        assert proc.returncode != 0
        assert time.monotonic() - started < 6
        assert "outer deadline" in proc.stderr
        leftover = subprocess.run(
            ["pgrep", "-fl", str(pre)],
            capture_output=True,
            text=True,
        )
        assert str(pre) not in leftover.stdout
        # The stamp is written once the timer is armed, before sanctum.
        assert (tmp_path / "beat-seen").read_text().strip().isdigit()


class TestEndocrineReaper:
    """The reaper is a different process from the beat. It SIGKILLs a pid
    that is still the gland's launchd pid past the wall, and leaves a new
    or short-lived pid alone."""

    def _run(self, tmp_path, launchctl_text: str, state: str | None, wall: str = "25"):
        import os
        import stat
        import subprocess
        from pathlib import Path

        script = (
            Path(__file__).resolve().parents[1]
            / "deploy"
            / "endocrine"
            / "endocrine-tick-reaper.sh"
        )
        fake = tmp_path / "launchctl"
        fake.write_text("#!/bin/bash\n" + launchctl_text)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        seen = tmp_path / "reaper-seen"
        if state is not None:
            seen.write_text(state)
        proc = subprocess.run(
            ["bash", str(script)],
            env={
                **os.environ,
                "LAUNCHCTL": str(fake),
                "SANCTUM_ENDOCRINE_REAPER_STATE": str(seen),
                "SANCTUM_ENDOCRINE_BEAT_SEEN": str(tmp_path / "beat-seen"),
                "SANCTUM_ENDOCRINE_TICK_WALL": wall,
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc, seen

    def test_first_sight_records_the_pid(self, tmp_path) -> None:
        import subprocess

        sleep = subprocess.Popen(["sleep", "60"])
        try:
            proc, seen = self._run(tmp_path, f"echo 'pid = {sleep.pid}'\n", None)
            assert proc.returncode == 0
            assert "SIGKILL" not in proc.stderr
            assert seen.read_text().split()[0] == str(sleep.pid)
            assert sleep.poll() is None
            assert (tmp_path / "beat-seen").read_text().strip().isdigit()
        finally:
            sleep.kill()
            sleep.wait(timeout=5)

    def test_same_pid_past_the_wall_is_killed(self, tmp_path) -> None:
        import subprocess
        import time

        sleep = subprocess.Popen(["sleep", "60"])
        try:
            past = int(time.time()) - 30
            proc, seen = self._run(
                tmp_path,
                f"echo 'pid = {sleep.pid}'\n",
                f"{sleep.pid} {past}\n",
            )
            assert proc.returncode == 0
            assert "SIGKILL" in proc.stderr
            sleep.wait(timeout=5)
            assert not seen.exists()
            # The kill must not erase the liveness stamp the sentinel reads.
            assert (tmp_path / "beat-seen").read_text().strip().isdigit()
        finally:
            if sleep.poll() is None:
                sleep.kill()
                sleep.wait(timeout=5)

    def test_idle_job_clears_a_remembered_pid(self, tmp_path) -> None:
        proc, seen = self._run(
            tmp_path,
            "echo 'state = not running'\n",
            "999999 1\n",
        )
        assert proc.returncode == 0
        assert not seen.exists()

    def test_idle_job_leaves_an_existing_beat_stamp(self, tmp_path) -> None:
        stamp = tmp_path / "beat-seen"
        stamp.write_text("1\n")
        proc, seen = self._run(
            tmp_path,
            "echo 'state = not running'\n",
            "999999 1\n",
        )
        assert proc.returncode == 0
        assert not seen.exists()
        assert stamp.read_text() == "1\n"

    def test_a_new_pid_resets_the_clock(self, tmp_path) -> None:
        import subprocess

        sleep = subprocess.Popen(["sleep", "60"])
        try:
            proc, seen = self._run(
                tmp_path,
                f"echo 'pid = {sleep.pid}'\n",
                "4242 1\n",
            )
            assert proc.returncode == 0
            assert "SIGKILL" not in proc.stderr
            assert seen.read_text().split()[0] == str(sleep.pid)
            assert sleep.poll() is None
        finally:
            sleep.kill()
            sleep.wait(timeout=5)


class TestEndocrineSentinelBeatStamp:
    """GLAND_DOWN is a stopped loop. A stale panel with a fresh beat-seen is
    a beat dying before publish, which must not page."""

    def _sentinel(self):
        import importlib.util
        from pathlib import Path

        script = (
            Path(__file__).resolve().parents[1]
            / "deploy"
            / "endocrine"
            / "endocrine-gland-sentinel.py"
        )
        spec = importlib.util.spec_from_file_location("endocrine_gland_sentinel", script)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_stale_panel_with_a_fresh_beat_is_not_gland_down(self) -> None:
        mod = self._sentinel()
        panel = {
            "dopamine": 0.3,
            "cortisol": 0.2,
            "noradrenaline": 0.1,
            "oxytocin": 0.5,
            "melatonin": 0.2,
            "serotonin": 0.6,
        }
        state, detail = mod.diagnose(panel, 9000, True, 0, beat_age=30)
        assert state == "STEP_LAG"
        assert "tick loop is alive" in detail
        state, _ = mod.diagnose(panel, 9000, True, 0, beat_age=None)
        assert state == "GLAND_DOWN"
        state, _ = mod.diagnose(panel, 9000, True, 0, beat_age=9000)
        assert state == "GLAND_DOWN"
        storm = dict(panel)
        storm["cortisol"] = 0.99
        state, _ = mod.diagnose(storm, 9000, True, 0, beat_age=30)
        assert state == "HORMONE_STORM"

    def test_h15_sentinel_dynamic_now_and_safe_confirm_down(
        self, monkeypatch, tmp_path
    ) -> None:
        import json as _json
        import os as _os

        mod = self._sentinel()
        panel_path = tmp_path / "panel.json"
        panel_path.write_text(
            _json.dumps(
                {
                    "dopamine": 0.3,
                    "cortisol": 0.2,
                    "noradrenaline": 0.1,
                    "oxytocin": 0.5,
                    "melatonin": 0.2,
                    "serotonin": 0.6,
                }
            ),
            encoding="utf-8",
        )
        beat_path = tmp_path / "beat-seen"
        beat_path.write_text("1\n", encoding="utf-8")
        future_mtime = int(mod.time.time()) + 5
        _os.utime(panel_path, (future_mtime, future_mtime))
        _os.utime(beat_path, (future_mtime, future_mtime))

        monkeypatch.setattr(mod, "PANEL_FILE", str(panel_path))
        monkeypatch.setattr(mod, "BEAT_FILE", str(beat_path))
        # Advance clock beyond future_mtime -> dynamic _now() yields non-negative age!
        monkeypatch.setattr(mod.time, "time", lambda: float(future_mtime + 12))
        _, p_age = mod.read_panel()
        b_age = mod.read_beat_age()
        assert p_age == 12
        assert b_age == 12

        # Fallback confirm_down_via_lib passes gland_loaded/last_exit/beat_age to diagnose:
        # absent panel + loaded clean gland -> GLAND_STARTING (NOT GLAND_DOWN!)
        panel_path.unlink()
        monkeypatch.setattr(mod, "ALERT_CONFIRM", str(tmp_path / "missing-lib.sh"))
        monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(mod, "gland_status", lambda: (True, 0))
        assert mod.confirm_down_via_lib("GLAND_DOWN") is False

        # Real alert-confirm.sh path works with paths containing spaces/single quotes
        quote_dir = tmp_path / "dir with 'quote'"
        quote_dir.mkdir()
        lib_file = quote_dir / "alert-confirm.sh"
        lib_file.write_text(
            'confirm_down() { eval "$1" && eval "$1"; }\n'
            'alert_cooldown_ok() { [ "$1" = "endocrine-gland_down" ] && [ "$2" = "1800" ]; }\n',
            encoding="utf-8",
        )
        fake_check = quote_dir / "sentinel_check.py"
        fake_check.write_text(
            '#!/usr/bin/env python3\nimport json\nprint(json.dumps({"state": "GLAND_DOWN"}))\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "ALERT_CONFIRM", str(lib_file))
        monkeypatch.setattr(mod, "__file__", str(fake_check))
        assert mod.confirm_down_via_lib("GLAND_DOWN") is True
        assert mod.confirm_down_via_lib("HORMONE_STORM") is False
        assert mod.cooldown_ok_via_lib("endocrine-gland_down") is True


class TestAlertRateReadsRealForceFlowHistory:
    """Contracts-at-the-Boundary §2/§3: drive read_alert_rate_1h against a REAL
    /history response shape (a bare JSON array of notification rows with
    `severity` + ISO `timestamp`), served by a stub http.server — NOT by
    monkeypatching read_alert_rate_1h (that seam is exactly what hid the dead
    /recent fetch). The fixture rows are captured from the LIVE box, a different
    source than the daemon code."""

    def _serve(self, rows_by_severity: dict):
        import http.server
        import threading

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"  # close per response → no socket leak

            def do_GET(self) -> None:
                # /history?severity=<sev>&limit=N → bare JSON array for that sev
                sev = ""
                if "severity=" in self.path:
                    sev = self.path.split("severity=", 1)[1].split("&", 1)[0]
                body = json.dumps(rows_by_severity.get(sev, [])).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a) -> None:  # silence the test log
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        # close each connection socket promptly so no ResourceWarning leaks
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv

    def test_counts_hot_rows_in_window_excludes_stale(self, monkeypatch) -> None:
        import datetime as _dt

        from sanctum_cli.endocrine import bloodstream, gland_daemon

        now = _dt.datetime.now()
        # ISO strings shaped like the live /history rows (naive local time, microseconds).
        fresh = (now - _dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%f")
        stale = (now - _dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.%f")
        rows = {
            "critical": [
                {"id": 1, "severity": "critical", "timestamp": fresh, "title": "x"},
                {"id": 2, "severity": "critical", "timestamp": stale, "title": "old"},
            ],
            "error": [
                {"id": 3, "severity": "error", "timestamp": fresh, "title": "y"},
            ],
            "p0": [],
        }
        srv = self._serve(rows)
        try:
            host, port = srv.server_address
            monkeypatch.setenv(bloodstream.FORCE_FLOW_ENV, f"http://{host}:{port}")
            # 2 fresh hot rows (1 critical + 1 error); the 3h-old critical excluded
            assert gland_daemon.read_alert_rate_1h(timeout=5.0) == 2
        finally:
            srv.shutdown()
            srv.server_close()

    def test_unreachable_history_is_honest_none_not_zero(self, monkeypatch) -> None:
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        # point at a closed port → urlopen raises → honest blindness (None)
        monkeypatch.setenv(bloodstream.FORCE_FLOW_ENV, "http://127.0.0.1:1")
        assert gland_daemon.read_alert_rate_1h(timeout=2.0) is None


# ───────── council seat path: the receptor REALLY changes a seat's knobs ───
# Contracts-at-the-Boundary: test the produced REQUEST BODY (the artifact that
# crosses to proxyd), via the REAL build_completion_payload — not a mock, not a
# field assertion. Expectation derived from the council Seat's public shape, not
# from receptor internals.


class TestCouncilSeatReceptorContract:
    def _seat(self):
        from sanctum_cli.commands.council import SEATS

        return SEATS["yoda"]

    def test_opted_out_payload_is_byte_identical_to_today(self, tmp_path, monkeypatch) -> None:
        # The kill switch: SANCTUM_ENDOCRINE=0 explicitly opts a seat OUT, so even a
        # hot panel is ignored and the payload is byte-identical to today.
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(council.ENDOCRINE_ENV, "0")  # explicit opt-OUT
        bloodstream.publish_panel_file(
            Panel(
                dopamine=0.95,
                cortisol=0.05,
                noradrenaline=0.1,
                oxytocin=0.2,
                melatonin=0.1,
                serotonin=0.7,
            )
        )
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        assert "temperature" not in body and "top_p" not in body
        assert body["system"] == seat.persona  # no framing clause appended

    def test_default_on_reads_panel_and_modulates(self, tmp_path, monkeypatch) -> None:
        # ON by default (2026-06-15): with NO SANCTUM_ENDOCRINE env at all, a published
        # hot panel is read and modulates the REAL payload — no opt-in flag needed.
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.delenv(council.ENDOCRINE_ENV, raising=False)  # no env -> default ON
        bloodstream.publish_panel_file(
            Panel(
                dopamine=0.95,
                cortisol=0.05,
                noradrenaline=0.1,
                oxytocin=0.2,
                melatonin=0.1,
                serotonin=0.7,
            )
        )
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        assert "temperature" in body
        assert body["temperature"] > council.receptor.BASELINE_TEMPERATURE
        assert body["system"].startswith(seat.persona) and body["system"] != seat.persona

    def test_default_on_with_no_gland_is_byte_identical(self, tmp_path, monkeypatch) -> None:
        # ON by default stays SAFE: with no panel published (no gland), the read is
        # fail-soft -> no-op -> byte-identical, even though the seat is "subscribed".
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path / "no-gland-here"))
        monkeypatch.delenv(council.ENDOCRINE_ENV, raising=False)  # default ON
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        assert "temperature" not in body and "top_p" not in body
        assert body["system"] == seat.persona

    def test_subscribed_creative_panel_raises_real_payload_temperature(
        self, tmp_path, monkeypatch
    ) -> None:
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(council.ENDOCRINE_ENV, "1")  # seat opts in
        # publish a REAL high-dopamine/low-cortisol panel to the bloodstream file
        bloodstream.publish_panel_file(
            Panel(
                dopamine=0.95,
                cortisol=0.05,
                noradrenaline=0.1,
                oxytocin=0.2,
                melatonin=0.1,
                serotonin=0.7,
            )
        )
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        # the ACTUAL request body proxyd would receive now carries a hotter temp
        assert "temperature" in body
        assert body["temperature"] > council.receptor.BASELINE_TEMPERATURE
        assert 0.0 <= body["temperature"] <= 2.0  # proxyd-forwardable
        # and the system prompt was tilted divergent (additive, persona intact)
        assert body["system"].startswith(seat.persona)
        assert body["system"] != seat.persona
        low = body["system"].lower()
        assert "diverg" in low or "explore" in low or "wild" in low

    def test_subscribed_stress_panel_lowers_real_payload_temperature(
        self, tmp_path, monkeypatch
    ) -> None:
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(council.ENDOCRINE_ENV, "1")
        bloodstream.publish_panel_file(
            Panel(
                dopamine=0.1,
                cortisol=0.95,
                noradrenaline=0.8,
                oxytocin=0.6,
                melatonin=0.1,
                serotonin=0.3,
            )
        )
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        assert body["temperature"] < council.receptor.BASELINE_TEMPERATURE
        assert "converg" in body["system"].lower() or "focus" in body["system"].lower()

    def test_tool_gather_turn_is_never_modulated_even_when_subscribed_and_hot(
        self, tmp_path, monkeypatch
    ) -> None:
        # Pin the DOCUMENTED exemption: _post_with_tools (the armed seat's
        # tool-gather turn) stays at the backend sampling default for tool-call
        # determinism — no temperature/top_p and no appended framing clause —
        # even when the seat is subscribed and the live panel is hot. Capture
        # the REAL outbound payload by stubbing httpx.Client at the boundary
        # (we don't mock _post_with_tools itself — that's the seam under test).
        import httpx

        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(council.ENDOCRINE_ENV, "1")  # subscribed
        bloodstream.publish_panel_file(
            Panel(
                dopamine=0.95,
                cortisol=0.05,
                noradrenaline=0.1,
                oxytocin=0.2,
                melatonin=0.1,
                serotonin=0.7,
            )
        )

        captured: dict[str, object] = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict[str, object]:
                return {"content": [{"type": "text", "text": "ok"}]}

        class _FakeClient:
            def __init__(self, *a, **k) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a) -> None:
                return None

            def post(self, _url, *, headers, json):
                captured.update(json)
                return _FakeResp()

        monkeypatch.setattr(httpx, "Client", _FakeClient)

        seat = self._seat()
        council._post_with_tools(
            seat,
            [{"role": "user", "content": "hi"}],
            system=seat.persona,
            tools=[{"name": "noop", "description": "x", "input_schema": {}}],
        )
        # the gather turn is deliberately exempt from endocrine modulation
        assert "temperature" not in captured
        assert "top_p" not in captured
        assert captured["system"] == seat.persona  # no framing clause appended

    def test_subscribed_neutral_panel_still_off_by_default(self, tmp_path, monkeypatch) -> None:
        # Subscribed but the gland is at homeostasis → STILL no change (the
        # off-by-default property is the NEUTRAL panel, not just the unsubscribed
        # case). This is the "no behavior change until it departs" guarantee.
        from sanctum_cli.commands import council
        from sanctum_cli.endocrine import bloodstream

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setenv(council.ENDOCRINE_ENV, "1")
        bloodstream.publish_panel_file(Panel.neutral())
        seat = self._seat()
        body = council.build_completion_payload(
            seat, [{"role": "user", "content": "hi"}], system=seat.persona
        )
        assert "temperature" not in body
        assert body["system"] == seat.persona


class TestLaunchdDeferralAndImportBudget:
    """Regression suite for 2026-11-06 GLAND_DOWN (ts=1794015464, panel stale 1179s):
    1. LaunchAgent plists must run ProcessType=Standard with haus.sanctum.* labels so
       macOS launchd never coalesces/defers StartInterval=120 past STALE_SEC=600s or
       throttles cold imports under IOPOL_THROTTLE.
    2. Sum of per-probe default HTTP timeouts must sit well inside DEFAULT_DEADLINE_SEC.
    3. gland_daemon --once --compact runs the stdlib-only fast-path without importing
       Typer/Rich, and endocrine-tick.sh uses SANCTUM_PYTHON when SANCTUM_BIN is unset.
    """

    def test_plists_use_haus_labels_and_standard_process_type(self) -> None:
        import plistlib
        from pathlib import Path

        deploy_dir = Path(__file__).resolve().parents[1] / "deploy" / "endocrine"
        expected = {
            "haus.sanctum.endocrine-gland.plist": "haus.sanctum.endocrine-gland",
            "haus.sanctum.endocrine-gland-sentinel.plist": "haus.sanctum.endocrine-gland-sentinel",
        }
        for filename, want_label in expected.items():
            pl = plistlib.loads((deploy_dir / filename).read_bytes())
            assert pl["Label"] == want_label
            assert pl["ProcessType"] == "Standard"

    def test_default_probe_timeouts_fit_inside_inner_deadline(self) -> None:
        import inspect

        from sanctum_cli.endocrine import bloodstream, gland_daemon
        from sanctum_cli.endocrine.tick_deadline import DEFAULT_DEADLINE_SEC

        mem_t = float(inspect.signature(gland_daemon.read_memory_headroom_mb).parameters["timeout"].default)
        alert_t = float(inspect.signature(gland_daemon.read_alert_rate_1h).parameters["timeout"].default)
        chitti_t = float(inspect.signature(bloodstream.broadcast_to_chitti).parameters["timeout"].default)
        # 1 memory read + 3 Force Flow severity reads + 1 chitti broadcast
        worst_case = mem_t + 3.0 * alert_t + chitti_t
        assert worst_case <= 12.0
        assert worst_case < DEFAULT_DEADLINE_SEC - 5.0

    def test_gland_daemon_compact_mode_matches_tick_summary(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from sanctum_cli.endocrine import bloodstream, gland_daemon

        monkeypatch.setenv(bloodstream.STATE_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(gland_daemon, "read_memory_headroom_mb", lambda **k: 14000)
        monkeypatch.setattr(gland_daemon, "read_alert_rate_1h", lambda **k: 0)
        monkeypatch.setattr(bloodstream, "broadcast_to_chitti", lambda *a, **k: True)

        rc = gland_daemon.main(["--once", "--compact"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "tick: signals(headroom_mb=14000 alert_rate_1h=0" in out
        assert "broadcast→chitti OK" in out
        assert "endocrine: resting | disposition=" in out
        assert bloodstream.read_panel() is not None

    def test_wrapper_fast_paths_via_sanctum_python_when_sanctum_bin_unset(
        self, tmp_path
    ) -> None:
        import os
        import stat
        import subprocess
        from pathlib import Path

        script = Path(__file__).resolve().parents[1] / "deploy" / "endocrine" / "endocrine-tick.sh"
        args_file = tmp_path / "py_args.txt"
        fake_py = tmp_path / "fake-python"
        fake_py.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$@\" > '{args_file}'\nexit 0\n")
        fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)

        env = {
            k: v
            for k, v in os.environ.items()
            if k != "SANCTUM_BIN"
        }
        env.update(
            {
                "SANCTUM_PYTHON": str(fake_py),
                "SANCTUM_ENDOCRINE_TICK_WALL": "5",
                "SANCTUM_ENDOCRINE_BEAT_SEEN": str(tmp_path / "beat-seen"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
        )
        proc = subprocess.run(
            ["bash", str(script), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0
        assert args_file.read_text().splitlines() == [
            "-m",
            "sanctum_cli.endocrine.gland_daemon",
            "--once",
            "--compact",
            "--dry-run",
        ]
