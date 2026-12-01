"""Tests for SafeLoadBalancer."""

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.generic_charge_controller.loadbalancer.balancer import (
    BalancerConfig,
    PhaseLoad,
    SafeLoadBalancer,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
# Median and hysteresis off: the basic rules
CONFIG = BalancerConfig(
    fuse_a=20,
    safety_margin_a=1,
    min_current_a=6,
    ramp_up_a_per_min=2,
    other_load_window_s=0,
    start_delay_s=0,
    stop_delay_s=0,
)
MEDIAN = BalancerConfig(
    fuse_a=20, safety_margin_a=1, min_current_a=6, ramp_up_a_per_min=2,
    start_delay_s=0, stop_delay_s=0,
)
HYST = BalancerConfig(
    fuse_a=20, safety_margin_a=1, min_current_a=6, ramp_up_a_per_min=2,
    other_load_window_s=0,
)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def l1(household: float, charger: float = 0.0) -> dict[str, PhaseLoad]:
    return {"L1": PhaseLoad(household_a=household, charger_a=charger)}


def loads(l1, l2, l3, charger=(0.0, 0.0, 0.0)) -> dict[str, PhaseLoad]:
    return {
        phase: PhaseLoad(household_a=h, charger_a=c)
        for phase, h, c in zip(("L1", "L2", "L3"), (l1, l2, l3), charger)
    }


@pytest.mark.parametrize(
    ("phase_loads", "max_current", "expected", "limited"),
    [
        # Nothing else running: fuse 20 - margin 1 = 19 A
        (loads(0, 0, 0), None, {"L1": 19, "L2": 19, "L3": 19}, False),
        # Charger max below the fuse limit caps the target
        (loads(0, 0, 0), 16, {"L1": 16, "L2": 16, "L3": 16}, False),
        # Charger share is subtracted: other load 2, 1, 2 A
        (loads(10, 5, 2, charger=(8, 4, 0)), 16, {"L1": 16, "L2": 16, "L3": 16}, False),
        # Other load is rounded up: 4.1 A counts as 5 A
        (loads(4.1, 0, 0), None, {"L1": 14, "L2": 19, "L3": 19}, True),
        # Below the minimum charging current a phase is paused
        (loads(14.5, 0, 0), None, {"L1": 0, "L2": 19, "L3": 19}, True),
        # Unknown charger current counts as 0 A (other load = household load)
        (loads(10, 0, 0, charger=(None, 0, 0)), None, {"L1": 9, "L2": 19, "L3": 19}, True),
        # Load above the fuse never gives a negative target
        (loads(30, 0, 0), None, {"L1": 0, "L2": 19, "L3": 19}, True),
    ],
)
def test_targets(phase_loads, max_current, expected, limited):
    result = SafeLoadBalancer(CONFIG).calculate(phase_loads, max_current, T0)

    assert result.targets == expected
    assert result.limited is limited
    assert not result.failsafe


def test_unknown_household_load_is_failsafe():
    result = SafeLoadBalancer(CONFIG).calculate(loads(5, None, 5), 16, T0)

    assert result.failsafe
    assert result.targets == {"L1": 0, "L2": 0, "L3": 0}
    assert result.reasons == ["No valid household load for L2"]


def test_unknown_charger_current_is_reported():
    result = SafeLoadBalancer(CONFIG).calculate(
        loads(5, 5, 5, charger=(None, 1, None)), 16, T0
    )

    assert result.reasons == ["Charger current unknown for L1, L3, assuming 0 A"]


def test_spike_applies_immediately():
    balancer = SafeLoadBalancer(CONFIG)
    balancer.calculate(loads(2, 2, 2), None, T0)

    result = balancer.calculate(loads(9, 2, 2), None, T0 + timedelta(seconds=10))

    assert result.targets["L1"] == 10


def test_recovery_ramps_up():
    balancer = SafeLoadBalancer(CONFIG)
    balancer.calculate(loads(9, 0, 0), None, T0)  # L1 headroom 10

    # Load gone: headroom 19, but at most 2 A/min increase
    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(minutes=1))
    assert result.targets["L1"] == 12

    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(minutes=2, seconds=30))
    assert result.targets["L1"] == 15

    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(minutes=10))
    assert result.targets["L1"] == 19


def test_ramp_starts_from_paused_headroom():
    balancer = SafeLoadBalancer(CONFIG)
    balancer.calculate(loads(16, 0, 0), None, T0)  # headroom 3 -> paused

    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(minutes=1))
    assert result.targets["L1"] == 0  # headroom 5, still below 6 A

    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(minutes=2))
    assert result.targets["L1"] == 7


def test_failsafe_resets_history():
    balancer = SafeLoadBalancer(CONFIG)
    balancer.calculate(loads(9, 0, 0), None, T0)
    balancer.calculate(loads(None, 0, 0), None, T0 + timedelta(seconds=10))

    result = balancer.calculate(loads(0, 0, 0), None, T0 + timedelta(seconds=20))

    assert result.targets["L1"] == 19


def test_median_rejects_single_high_sample():
    balancer = SafeLoadBalancer(MEDIAN)
    for t in (0, 10, 20):
        balancer.calculate(l1(2), None, at(t))

    result = balancer.calculate(l1(12), None, at(25))  # one out-of-sync reading

    assert result.targets["L1"] == 17  # other load 2 A, not 12 A


def test_median_window_forgets_old_samples():
    balancer = SafeLoadBalancer(MEDIAN)
    balancer.calculate(l1(2), None, at(0))
    for t in (40, 50, 60):
        result = balancer.calculate(l1(9), None, at(t))

    assert result.targets["L1"] == 10  # 2 A sample is older than 30 s


def test_meter_above_fuse_bypasses_median():
    balancer = SafeLoadBalancer(MEDIAN)
    for t in (0, 10, 20):
        balancer.calculate(l1(2), None, at(t))

    result = balancer.calculate(l1(25), None, at(25))  # above 20 - 1 A

    assert result.targets["L1"] == 0


def _off(balancer):
    """Phase without enough headroom: off."""
    assert balancer.calculate(l1(16), None, at(-1)).targets["L1"] == 0


def test_first_update_starts_without_delay():
    assert SafeLoadBalancer(HYST).calculate(l1(2), None, at(0)).targets["L1"] == 17


def test_start_delay():
    balancer = SafeLoadBalancer(HYST)
    _off(balancer)

    assert balancer.calculate(l1(2), None, at(0)).targets["L1"] == 0
    assert balancer.calculate(l1(2), None, at(59)).targets["L1"] == 0
    # Turns on at the minimum, not at the headroom
    assert balancer.calculate(l1(2), None, at(60)).targets["L1"] == 6


def test_start_delay_restarts_when_headroom_dips():
    balancer = SafeLoadBalancer(HYST)
    _off(balancer)
    balancer.calculate(l1(2), None, at(0))
    balancer.calculate(l1(16), None, at(30))  # headroom 3, below minimum

    assert balancer.calculate(l1(2), None, at(60)).targets["L1"] == 0
    assert balancer.calculate(l1(2), None, at(120)).targets["L1"] == 6


def _on(balancer):
    _off(balancer)
    balancer.calculate(l1(2), None, at(0))
    assert balancer.calculate(l1(2), None, at(60)).targets["L1"] == 6


def test_stop_delay_holds_minimum():
    balancer = SafeLoadBalancer(HYST)
    _on(balancer)

    # headroom 5, 1 A below minimum: hold at 6 A for 60 s
    assert balancer.calculate(l1(14, 0), None, at(70)).targets["L1"] == 6
    assert balancer.calculate(l1(14, 0), None, at(129)).targets["L1"] == 6
    assert balancer.calculate(l1(14, 0), None, at(130)).targets["L1"] == 0


def test_stop_delay_resets_when_headroom_recovers():
    balancer = SafeLoadBalancer(HYST)
    _on(balancer)
    balancer.calculate(l1(14), None, at(70))
    balancer.calculate(l1(2), None, at(100))

    assert balancer.calculate(l1(14), None, at(150)).targets["L1"] == 6


def test_stops_at_once_below_minimum_minus_deficit():
    balancer = SafeLoadBalancer(HYST)
    _on(balancer)

    # headroom 3: more than 1 A below the minimum
    assert balancer.calculate(l1(16), None, at(61)).targets["L1"] == 0


def test_ramp_starts_at_minimum_after_turning_on():
    balancer = SafeLoadBalancer(HYST)
    _on(balancer)

    assert balancer.calculate(l1(2), None, at(90)).targets["L1"] == 7
    assert balancer.calculate(l1(2), None, at(150)).targets["L1"] == 9


def test_hysteresis_per_phase():
    balancer = SafeLoadBalancer(HYST)
    both = {"L1": PhaseLoad(2, 0), "L2": PhaseLoad(16, 0)}
    balancer.calculate({"L1": PhaseLoad(16, 0), "L2": PhaseLoad(16, 0)}, None, at(-1))
    balancer.calculate(both, None, at(0))

    result = balancer.calculate(both, None, at(60))

    assert result.targets == {"L1": 6, "L2": 0}
