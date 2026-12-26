"""Pure tests for sanctum net home product roll-up."""

from __future__ import annotations

from sanctum_cli.net.home import (
    ArmorState,
    Health,
    HubReach,
    InternetPath,
    MssGuard,
    Overall,
    WanPath,
    build_home_report,
)


def _ok_inputs(**overrides: object):
    base = {
        "internet": InternetPath(True, True, "Fastly+Google TLS OK"),
        "wan": WanPath("pppoe", "1.2.3.4", "pppoe0", "PPPoE"),
        "mss": MssGuard(True, True, "MSS 1400"),
        "armor": ArmorState("HEALTHY", True, False, "HEALTHY"),
        "hub": HubReach(False, "192.168.2.1", "unreachable"),
    }
    base.update(overrides)
    return base


def test_green_when_all_ok() -> None:
    r = build_home_report(**_ok_inputs())
    assert r.overall is Overall.GREEN
    assert r.improve_safe is False


def test_degraded_when_cdn_broken() -> None:
    r = build_home_report(
        **_ok_inputs(
            internet=InternetPath(False, True, "Fastly fail Google ok"),
            mss=MssGuard(False, False, "no clamp"),
        )
    )
    assert r.overall is Overall.DEGRADED
    assert r.improve_safe is True
    assert any(row.health is Health.DOWN for row in r.rows)


def test_hub_unreachable_is_ok_not_degraded() -> None:
    r = build_home_report(**_ok_inputs(hub=HubReach(False, "192.168.2.1", "no hub")))
    assert r.overall is Overall.GREEN
    hub_row = next(x for x in r.rows if x.label.startswith("Hub"))
    assert hub_row.health is Health.OK


def test_hub_reachable_is_attention() -> None:
    r = build_home_report(**_ok_inputs(hub=HubReach(True, "192.168.2.1", "up")))
    assert r.overall is Overall.ATTENTION
    hub_row = next(x for x in r.rows if x.label.startswith("Hub"))
    assert hub_row.health is Health.ATTENTION


def test_nothing_measured_is_no_alarm_and_no_all_clear() -> None:
    r = build_home_report(internet=None, wan=None, mss=None, armor=None, hub=None)
    assert r.overall is Overall.UNKNOWN
    assert "protected" not in r.headline
    assert all(row.health is Health.UNKNOWN for row in r.rows)


def test_a_check_that_did_not_run_is_named() -> None:
    r = build_home_report(**_ok_inputs(mss=None, armor=None))
    assert r.overall is Overall.UNKNOWN
    assert r.headline.endswith("Not measured: CDN guard, Armor.")


def test_half_a_measurement_is_no_all_clear() -> None:
    r = build_home_report(**_ok_inputs(mss=MssGuard(True, None, "MSS1400=yes · mtu_probing=?")))
    assert r.overall is Overall.UNKNOWN
    assert r.headline.endswith("Not measured: CDN guard.")
    assert r.improve_safe is False


def test_what_is_broken_comes_before_what_is_unknown() -> None:
    r = build_home_report(**_ok_inputs(mss=MssGuard(False, None, "no clamp"), armor=None))
    assert r.overall is Overall.DEGRADED


def test_the_optional_hub_does_not_take_the_green() -> None:
    assert build_home_report(**_ok_inputs(hub=None)).overall is Overall.GREEN


def test_private_wan_attention() -> None:
    r = build_home_report(**_ok_inputs(wan=WanPath("private", None, "eth0", "192.168.2.x")))
    assert r.overall is Overall.ATTENTION
