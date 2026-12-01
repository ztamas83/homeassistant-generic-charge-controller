"""Tests for the offline replay harness (scripts/replay) on synthetic data."""

import json

from scripts.replay.adapter import ControllerAdapter, ControllerParams
from scripts.replay.charger_model import ChargerModel, ChargerParams
from scripts.replay.loader import load_rows
from scripts.replay.metrics import compute_metrics, count_stops
from scripts.replay.otherload import OtherLoadParams, derive_other_load
from scripts.replay.replay import open_loop, session_windows

PM = {"L1": "P1", "L2": "P3", "L3": "P2"}


def meter_row(ts, phase, value):
    return {"entity_id": f"sensor.current_l{phase}_x", "last_updated_ts": ts, "state": value, "attrs": "{}"}


def cc_row(ts, p1, p2, p3):
    attrs = {f"state_circuitTotalPhaseConductorCurrentL{i}": v for i, v in zip((1, 2, 3), (p1, p2, p3))}
    return {"entity_id": "sensor.ezrobot_circuit_current", "last_updated_ts": ts, "state": p1, "attrs": json.dumps(attrs)}


def status_row(ts, state):
    return {"entity_id": "sensor.ezrobot_status", "last_updated_ts": ts, "state": state,
            "attrs": json.dumps({"circuit_ratedCurrent": 16.0})}


def tick_row(ts, mode, last_sent, at, reasons=()):
    attrs = {"reasons": list(reasons), "last_sent": last_sent, "last_sent_at": at}
    return {"entity_id": "sensor.generic_charge_controller_abc_mode", "last_updated_ts": ts, "state": mode,
            "attrs": json.dumps(attrs)}


def test_loader_parses_series_and_dedupes_status():
    rows = [
        meter_row(110, 1, "5.5"), meter_row(100, 1, "5"), meter_row(105, 2, "unavailable"),
        cc_row(100, 1.5, 0, 2.5), status_row(100, "charging"), status_row(101, "charging"),
        status_row(150, "awaiting_start"),
        tick_row(120, "limited", {"P1": 6, "P2": 0, "P3": 0}, "1970-01-01T00:02:00+00:00"),
    ]
    rec = load_rows(rows)
    assert rec.meter["L1"].times == [100, 110] and rec.meter["L1"].values == [5.0, 5.5]
    assert len(rec.meter["L2"]) == 0  # unavailable skipped
    assert rec.charger["P3"].at(100) == 2.5
    assert rec.status == [(100, "charging"), (150, "awaiting_start")]
    assert rec.rated_a == 16.0
    assert rec.ticks[0].last_sent == {"P1": 6, "P2": 0, "P3": 0}
    assert rec.meter["L1"].at(99) is None and rec.meter["L1"].age(105) == 5


def test_other_load_uses_only_stable_charger_moments():
    # Charger on P1 (household L1): 0 A until t=100, 6 A from t=105 (reported late).
    rows = []
    for t in range(0, 300, 10):
        car = 6.0 if t >= 100 else 0.0
        rows.append(meter_row(t, 1, 4 + car))  # other load constant 4 A
        for ph in (2, 3):
            rows.append(meter_row(t, ph, 2.0))
    rows += [cc_row(0, 0, 0, 0), cc_row(105, 6.0, 0, 0)]
    rec = load_rows(rows)
    other = derive_other_load(rec, PM, OtherLoadParams(stable_s=20, report_lag_s=5))
    # t=100: meter already shows the car, report not yet -> not trusted
    assert 100 not in other["L1"].times
    # trusted points give the true other load
    assert other["L1"].times[0] == 0
    assert all(abs(v - 4.0) < 1e-9 for v in other["L1"].values)
    assert abs(other["L1"].at(100) - 4.0) < 1e-9  # interpolated over the untrusted moment
    assert abs(other["L2"].at(50) - 2.0) < 1e-9


def test_charger_model_stops_on_phase_set_shrink_and_restarts():
    p = ChargerParams()
    m = ChargerModel(p, {"P1": 7, "P2": 7, "P3": 7}, 0.0, charging=True)
    assert m.state == "charging"
    for t in range(0, 20):
        m.advance(t)
    assert m.currents(19) == {"P1": 6.2, "P2": 6.2, "P3": 6.2}
    m.send(20, {"P1": 0, "P2": 0, "P3": 7})
    for t in range(20, 60):
        m.advance(t)
    states = [s for _, s in m.log]
    assert states == ["charging", "awaiting_start", "ready_to_charge", "charging"]
    assert m.charge_set == frozenset({"P3"})
    stop_t = m.log[1][0]
    assert 20 + p.apply_delay_s + p.stop_delay_s <= stop_t <= 20 + p.apply_delay_s + p.stop_delay_s + 1


def test_charger_model_limit_change_without_set_change_does_not_stop_and_ramp():
    p = ChargerParams()
    m = ChargerModel(p, {"P1": 6, "P2": 6, "P3": 6}, 0.0, charging=False)
    for t in range(0, 12):
        m.advance(t)
    assert m.state == "charging"  # awaiting 5 s, ready 5 s
    start = m.started
    m.advance(start + 4)
    assert m.currents(start + 4)["P1"] == p.ramp_a  # ramping
    for t in range(int(start), int(start) + 12):
        m.advance(t)
    assert abs(m.currents(start + 11)["P1"] - 5.2) < 1e-9
    m.send(start + 12, {"P1": 7, "P2": 7, "P3": 7})
    for t in range(int(start) + 12, int(start) + 20):
        m.advance(t)
    assert abs(m.currents(start + 19)["P1"] - 6.2) < 1e-9
    assert [s for _, s in m.log].count("awaiting_start") == 1  # only the initial one


def test_charger_model_all_limits_below_minimum_stops():
    m = ChargerModel(ChargerParams(), {"P1": 6, "P2": 6, "P3": 6}, 0.0, charging=True)
    m.send(0, {"P1": 5, "P2": 0, "P3": 0})
    for t in range(0, 20):
        m.advance(t)
    assert m.state == "awaiting_start"
    assert m.currents(19) == {"P1": 0.0, "P2": 0.0, "P3": 0.0}


def test_metrics_counts_stops_time_weighted_means_and_overload_minutes():
    windows = [(0.0, 600.0)]
    status = [(0.0, "charging"), (100.0, "awaiting_start"), (110.0, "ready_to_charge"),
              (115.0, "charging"), (300.0, "awaiting_start"), (310.0, "charging")]
    assert count_stops(status, windows) == 2
    assert count_stops(status, [(150.0, 600.0)]) == 1  # the stop at 100 is before the window

    from scripts.replay.loader import StepSeries

    charger = {"P1": StepSeries([0, 300], [6.0, 0.0]), "P2": StepSeries([0], [0.0]), "P3": StepSeries([0], [0.0])}
    # L1 above 16 A for 60 s (of which 30 s above 17 A), otherwise below
    meter = {"L1": StepSeries([0, 100, 130, 160], [10, 17.5, 16.5, 10]),
             "L2": StepSeries([0], [5.0]), "L3": StepSeries([0], [5.0])}
    m = compute_metrics(windows, status, charger, meter, fuse_a=16.0, charger_hold_s=600, meter_hold_s=600)
    assert m.hours == 600 / 3600 and m.stops == 2
    assert abs(m.stops_per_hour - 12.0) < 1e-9
    assert abs(m.mean_a["P1"] - 3.0) < 1e-9  # 6 A for 300 of 600 s
    assert abs(m.mean_kw - 3.0 * 230 / 1000) < 1e-9
    assert abs(m.min_over_fuse - 1.0) < 1e-9 and abs(m.min_over_fuse1 - 0.5) < 1e-9


def test_session_windows_merge_active_states_and_cut_scheduled_pause():
    rows = [status_row(0, "disconnected"), status_row(100, "charging"), status_row(200, "awaiting_start"),
            status_row(300, "ready_to_charge"), status_row(450, "completed"),
            tick_row(100, "limited", None, None), tick_row(300, "scheduled_pause", None, None),
            tick_row(350, "limited", None, None)]
    rec = load_rows(rows)
    assert session_windows(rec, 0, 1000) == [(100, 300), (350, 450)]
    assert session_windows(rec, 150, 430) == [(150, 300), (350, 430)]


def test_adapter_sends_first_then_waits_for_update_interval():
    ad = ControllerAdapter(ControllerParams(), started_at=-1e6)
    try:
        household = {"L1": 8.0, "L2": 8.0, "L3": 8.0}
        charger = {"P1": 0.0, "P2": 0.0, "P3": 0.0}
        out = ad.step(1000, household, charger, 16.0)
        assert out.sent == {"P1": 8, "P2": 8, "P3": 8}
        household = {"L1": 10.0, "L2": 8.0, "L3": 8.0}
        out = ad.step(1010, household, charger, 16.0)  # decrease, interval not passed
        assert out.targets["P1"] == 7 and out.sent is None  # median of 8 A and 10 A
        out = ad.step(1031, household, charger, 16.0)
        assert out.sent == {"P1": 6, "P2": 8, "P3": 8}
        # phase map: L3 -> P2
        out = ad.step(1100, {"L1": 4.0, "L2": 4.0, "L3": 12.0}, charger, 16.0)
        assert out.targets["P2"] == 0  # L3 -> P2, headroom 4 A < 6 A
        assert out.failsafe is False
        out = ad.step(1101, {"L1": None, "L2": 4.0, "L3": 4.0}, charger, 16.0)
        assert out.failsafe and out.mode == "failsafe"
    finally:
        ad.close()


def test_open_loop_matches_when_inputs_and_recorded_limits_agree():
    rows = [status_row(0, "charging")]
    for t in (0, 30, 60):
        for ph in (1, 2, 3):
            rows.append(meter_row(t, ph, "8"))
        rows.append(cc_row(t, 0, 0, 0))
    sent = {"P1": 8, "P2": 8, "P3": 8}
    rows += [tick_row(t, "limited", sent, "1970-01-01T00:00:00+00:00") for t in (1, 31, 61)]
    rec = load_rows(rows)
    res = open_loop(rec, ControllerParams(), 0, 100, warmup_s=0)
    assert res.ticks == 3 and res.matches == 3 and res.rate == 1.0


def _diag_rec(t, meter, other, true, limits, info, w0=0.0):
    return {"t": t, "w0": w0, "meter": meter, "other": other, "true": true, "limits": limits,
            "state": "charging", "info": info}


def test_diagnose_attributes_each_over_fuse_second_to_one_cause_and_counts_episodes():
    from scripts.replay.diagnose import diagnose

    ctrl, cp = ControllerParams(), ChargerParams()
    base = {"t": 0.0, "targets": {"P1": 8, "P2": 0, "P3": 0}, "last_sent": {"P1": 8, "P2": 0, "P3": 0},
            "used": {"L1": 9.5, "L2": 0.0, "L3": 0.0}, "hold": {"L1": False, "L2": False, "L3": False}}
    m = {"L1": 17.0, "L2": 3.0, "L3": 3.0}
    z = {"P1": 7.2, "P2": 0.0, "P3": 0.0}
    lim = {"P1": 8, "P2": 0, "P3": 0}
    o = {"L1": 9.8, "L2": 3.0, "L3": 3.0}
    recs = [
        _diag_rec(0.0, m, {**o, "L1": 12.0}, z, lim, {**base, "targets": {**base["targets"], "P1": 0}}),  # other_alone
        _diag_rec(1.0, m, o, z, lim, {**base, "hold": {**base["hold"], "L1": True}}),  # hold
        _diag_rec(2.0, m, o, z, lim, {**base, "targets": {**base["targets"], "P1": 6}}),  # send_pending
        _diag_rec(3.0, m, o, z, lim, {**base, "last_sent": {**base["last_sent"], "P1": 6}}),  # charger_lag
        _diag_rec(4.0, m, o, z, lim, base | {"used": {"L1": 6.0, "L2": 0.0, "L3": 0.0}}),  # estimate_low
        _diag_rec(5.0, m, o, z, lim, base),  # other
        _diag_rec(20.0, m, o, z, lim, base),  # second episode
    ]
    d = diagnose(recs, ctrl, cp)
    assert d.seconds == {"other_alone": 1, "hold": 1, "send_pending": 1, "charger_lag": 1,
                         "estimate_low": 1, "other": 2}
    assert d.total == sum(d.seconds.values()) == 7
    assert [(e["dur"], e["peak"]) for e in d.episodes] == [(6, 17.0), (1, 17.0)]
