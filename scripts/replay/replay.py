"""Session windows, open-loop replay and closed-loop simulation."""

from __future__ import annotations

import random
import re
from datetime import datetime
from dataclasses import dataclass, field

from .adapter import ControllerAdapter, ControllerParams
from .charger_model import ChargerModel, ChargerParams
from .loader import CPHASES, LOADS, NOT_CONNECTED, Recording, StepSeries, Tick
from .diagnose import tick_info
from .metrics import Windows
from .otherload import OtherLoad

ACTIVE_STATES = {"charging", "awaiting_start", "ready_to_charge"}


def session_windows(
    rec: Recording,
    t_from: float,
    t_to: float,
    min_len_s: float = 60.0,
    exclude_modes: tuple[str, ...] = ("scheduled_pause",),
) -> Windows:
    """Spans where the car was charging/awaiting_start/ready_to_charge.

    Spans where the recorded controller mode was in exclude_modes (smart charging
    pause, which the replay does not model) are cut out.
    """
    spans: Windows = []
    for (ta, s), nxt in zip(rec.status, rec.status[1:] + [(t_to, "")]):
        if s in ACTIVE_STATES:
            a, b = max(ta, t_from), min(nxt[0], t_to)
            if b <= a:
                continue
            if spans and spans[-1][1] >= a:
                spans[-1] = (spans[-1][0], b)  # adjacent active states form one span
            else:
                spans.append((a, b))
    excl: Windows = []
    for tk, nxt in zip(rec.ticks, rec.ticks[1:] + [None]):
        if tk.mode in exclude_modes:
            excl.append((tk.t, nxt.t if nxt else t_to))
    out: Windows = []
    for a, b in spans:
        cur = a
        for e0, e1 in sorted(excl):
            if e1 <= cur or e0 >= b:
                continue
            if e0 > cur:
                out.append((cur, e0))
            cur = max(cur, e1)
        if cur < b:
            out.append((cur, b))
    return [(a, b) for a, b in out if b - a >= min_len_s]


_UNKNOWN = re.compile(r"Charger current unknown for ([L0-9, ]+),")
_NOVALID = re.compile(r"No valid household load for ([L0-9, ]+)")


@dataclass
class OpenLoopResult:
    ticks: int
    matches: int
    near_matches: int = 0  # every phase within 1 A (ramp-up state drift), includes matches
    mismatches: list[tuple[float, dict, dict]] = field(default_factory=list)

    @property
    def near_rate(self) -> float:
        return self.near_matches / self.ticks if self.ticks else 0.0

    @property
    def rate(self) -> float:
        return self.matches / self.ticks if self.ticks else 0.0


def _event_times(rec: Recording, t0: float, t1: float) -> list[float]:
    ev = set()
    for ser in (*rec.meter.values(), *rec.charger.values()):
        ev.update(t for t in ser.times if t0 <= t <= t1)
    ev.update(t for t, _ in rec.status if t0 <= t <= t1)
    return sorted(ev)


def open_loop(
    rec: Recording,
    params: ControllerParams,
    t_from: float,
    t_to: float,
    use_recorded_staleness: bool = False,
    max_current: float | None = None,
    warmup_s: float = 3600.0,
    debounce_s: float = 3.0,
    watchdog_s: float = 30.0,
    meter_stale_s: float = 1800.0,
    tolerance_s: float = 3.0,
) -> OpenLoopResult:
    """Feed recorded meter and Easee currents at the recorded controller tick times.

    The mode sensor only records a row when its attributes change, so the recorded
    ticks are a subset of the real updates. The balancer's ramp-up state depends on
    every update, therefore the adapter also runs on synthetic ticks: at each
    recorded input change (debounced debounce_s) and every watchdog_s.
    At each recorded tick while a car is connected the adapter's last_sent is
    compared with the recorded last_sent of the ticks within tolerance_s (update
    and row timing jitters by about a second). Ticks in the warmup_s before t_from only
    build up the balancer state.

    Easee currents older than params.stale_after_s count as unknown (the export has
    no last_reported; the charger sensor does not report while idle). The meter holds
    its value (meter_stale_s) because an unchanged meter value is still reported. With use_recorded_staleness the unknown inputs are taken from
    the recorded tick reasons instead (synthetic ticks use the age rule).
    The inputs of a recorded tick that sent are read at last_sent_at (the update's
    own "now"; the row is written after the blocking send).
    """
    t_start = t_from - warmup_s
    recorded = [tk for tk in rec.ticks if t_start <= tk.t <= t_to]
    res = OpenLoopResult(0, 0)
    if not recorded:
        return res
    maxc = max_current or rec.rated_a or params.fuse_a
    pm = params.phase_map

    # (time of inputs, recorded tick or None), sorted
    plan: list[tuple[float, Tick | None]] = []
    prev_at = None
    for tk in recorded:
        te = tk.t
        if tk.last_sent_at and tk.last_sent_at != prev_at:
            te = min(tk.t, datetime.fromisoformat(tk.last_sent_at).timestamp())
        prev_at = tk.last_sent_at
        plan.append((te, tk))
    plan.sort(key=lambda x: x[0])
    items = sorted(
        [(t, tk, 0) for t, tk in plan] + [(t, None, 1) for t in _event_times(rec, t_start, t_to)],
        key=lambda x: (x[0], x[2]),
    )
    merged: list[tuple[float, Tick | None]] = []
    last = items[0][0]
    for t, tk, kind in items:
        while t - last > watchdog_s:
            last += watchdog_s
            merged.append((last, None))
        if kind == 0:
            merged.append((t, tk))
            last = t
        elif t - last >= debounce_s:
            merged.append((t, None))
            last = t
    plan = merged

    ad = ControllerAdapter(params, started_at=t_start - 1e6)
    try:
        first = next((tk for tk in recorded if tk.last_sent), None)
        if first and first.last_sent_at:
            ad.set_last_sent(first.last_sent, datetime.fromisoformat(first.last_sent_at).timestamp())
        for te, tk in plan:
            hh = {ph: _fresh(rec.meter[ph], te, meter_stale_s) for ph in LOADS}
            ch = {ph: _fresh(rec.charger[ph], te, params.stale_after_s) for ph in CPHASES}
            if use_recorded_staleness and tk is not None:
                hh = {ph: rec.meter[ph].at(te) for ph in LOADS}
                ch = {ph: rec.charger[ph].at(te) for ph in CPHASES}
                for r in tk.reasons:
                    if m := _NOVALID.search(r):
                        for ph in m.group(1).split(", "):
                            hh[ph] = None
                    if m := _UNKNOWN.search(r):
                        for ph in m.group(1).split(", "):
                            ch[pm[ph]] = None
            status = rec.status_at(te)
            connected = status is not None and status not in NOT_CONNECTED
            out = ad.step(te, hh, ch, maxc, connected=connected, charging=status == "charging")
            if tk is None or not connected or not tk.last_sent or tk.t < t_from:
                continue
            res.ticks += 1
            near = [x.last_sent for x in recorded if abs(x.t - tk.t) <= tolerance_s and x.last_sent]
            if out.last_sent in near:
                res.matches += 1
                res.near_matches += 1
            else:
                if out.last_sent and any(
                    all(abs(out.last_sent[p] - n[p]) <= 1 for p in n) for n in near
                ):
                    res.near_matches += 1
                res.mismatches.append((tk.t, out.last_sent, tk.last_sent))
    finally:
        ad.close()
    return res


def _fresh(series: StepSeries, t: float, stale_after_s: float) -> float | None:
    age = series.age(t)
    return series.at(t) if age is not None and age <= stale_after_s else None


@dataclass
class SimParams:
    meter_period_s: float = 10.0
    report_lag_s: float = 4.0
    # Easee report gaps while charging in the recording: (quantile, seconds) points,
    # sampled by linear interpolation of the quantile function.
    report_gap_quantiles: tuple = (
        (0.0, 1.0), (0.1, 1.0), (0.25, 2.0), (0.5, 5.0), (0.75, 28.0), (0.9, 43.0), (0.97, 94.0), (1.0, 120.0),
    )
    # "event": the Easee reports shortly after its current changed by >= report_threshold_a
    # (latency quantiles from `python -m scripts.replay.latency`: first report after a limit
    # decrease or a status change, 1.1 s p10, 3 s median, 4.8 s p97), and also refreshes at
    # report_steady_quantiles while the current is steady (gaps between recorded rows with an
    # unchanged current, repeated rows within 0.5 s merged; 5 % exceed 89 s and make the
    # integration see the current as unknown, as the recorded mode reasons do).
    # "recorded-gaps": old model, gaps sampled from report_gap_quantiles regardless of changes.
    report_model: str = "event"
    report_threshold_a: float = 0.3
    report_latency_quantiles: tuple = (
        (0.0, 1.0), (0.1, 1.1), (0.25, 2.0), (0.5, 3.0), (0.75, 3.8), (0.9, 4.0), (0.97, 4.8), (1.0, 31.4),
    )
    report_steady_quantiles: tuple = (
        (0.0, 0.5), (0.1, 1.0), (0.25, 1.9), (0.5, 28.1), (0.75, 33.3), (0.9, 62.9), (0.97, 97.1), (1.0, 175.1),
    )
    tick_s: float = 3.0
    watchdog_s: float = 30.0
    seed: int = 1


@dataclass
class SimResult:
    status: list[tuple[float, str]] = field(default_factory=list)
    charger: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in CPHASES})
    meter: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in LOADS})
    sends: int = 0
    trace: list = field(default_factory=list)  # (t, meter, report, targets, sent) per controller tick
    diag: list = field(default_factory=list)  # per over-fuse second, see diagnose.py (diagnose=True)


def closed_loop(
    rec: Recording,
    other: dict[str, OtherLoad],
    windows: Windows,
    ctrl: ControllerParams,
    charger_params: ChargerParams | None = None,
    sim: SimParams | None = None,
    balancer_factory=None,
    max_current: float | None = None,
    diagnose: bool = False,
) -> SimResult:
    """Simulate each window: other load + charger model -> meter/Easee reports -> controller."""
    cp, sp = charger_params or ChargerParams(), sim or SimParams()
    maxc = max_current or rec.rated_a or ctrl.fuse_a
    pm = ctrl.phase_map
    res = SimResult()
    rng = random.Random(sp.seed)
    kw = {"balancer_factory": balancer_factory} if balancer_factory else {}

    def sample(pts: tuple) -> float:
        u = rng.random()
        for (q0, g0), (q1, g1) in zip(pts, pts[1:]):
            if u <= q1:
                return g0 + (g1 - g0) * (u - q0) / (q1 - q0)
        return pts[-1][1]

    def gap() -> float:
        return sample(sp.report_gap_quantiles if sp.report_model == "recorded-gaps" else sp.report_steady_quantiles)

    event_model = sp.report_model == "event"
    if sp.report_model not in ("event", "recorded-gaps"):
        raise ValueError(f"unknown report model {sp.report_model!r}")

    for w0, w1 in windows:
        init_tick = next((tk for tk in reversed(rec.ticks) if tk.t <= w0 and tk.last_sent), None)
        limits = {k: float(v) for k, v in (init_tick.last_sent if init_tick else {}).items()} or {
            p: 0.0 for p in CPHASES
        }
        model = ChargerModel(cp, limits, w0, charging=rec.status_at(w0) == "charging")
        ad = ControllerAdapter(ctrl, started_at=w0 - 1e6, **kw)
        try:
            ad.set_last_sent({p: int(v) for p, v in limits.items()}, w0 - ctrl.update_interval_s)
            history: list[dict[str, float]] = []
            n = int(w1 - w0)
            true0 = model.currents(w0)
            meter = {ph: other[ph].at(w0) + true0[pm[ph]] for ph in LOADS}
            report = dict(true0)
            report_at = w0
            next_meter, next_report = w0 + sp.meter_period_s, w0 + gap()
            pending_at: float | None = None  # event model: report of a changed current
            last_tick, event = w0 - 1e9, True
            info: dict | None = None  # controller state after the latest tick (diagnose)
            for i in range(n):
                t = w0 + i
                model.advance(t)
                true = model.currents(t)
                history.append(true)
                if t >= next_meter:
                    meter = {ph: other[ph].at(t) + true[pm[ph]] for ph in LOADS}
                    next_meter += sp.meter_period_s
                    event = True
                if event_model:
                    if pending_at is None and any(
                        abs(true[ph] - report[ph]) >= sp.report_threshold_a for ph in CPHASES
                    ):
                        pending_at = t + sample(sp.report_latency_quantiles)
                    if (pending_at is not None and t >= pending_at) or t >= next_report:
                        report = dict(true)
                        next_report, report_at, pending_at = t + gap(), t, None
                        event = True
                elif t >= next_report:
                    report = dict(history[max(0, i - int(round(sp.report_lag_s)))])
                    next_report, report_at = t + gap(), t
                    event = True
                if (event and t - last_tick >= sp.tick_s) or t - last_tick >= sp.watchdog_s:
                    stale = t - report_at > ctrl.stale_after_s  # Easee current unknown
                    out = ad.step(t, dict(meter), {k: None for k in report} if stale else dict(report), maxc, charging=model.state == "charging")
                    last_tick, event = t, False
                    res.trace.append((t, dict(meter), dict(report), out.targets, out.sent))
                    if diagnose:
                        info = tick_info(ad, t, meter, report, out, ctrl)
                    if out.sent:
                        model.send(t, out.sent)
                        res.sends += 1
                if diagnose and info is not None and max(meter.values()) > ctrl.fuse_a:
                    res.diag.append({
                        "t": t, "w0": w0, "meter": dict(meter),
                        "other": {ph: other[ph].at(t) for ph in LOADS}, "true": dict(true),
                        "limits": dict(model.limits), "state": model.state, "info": info,
                    })
                for ph in CPHASES:
                    res.charger[ph].add(t, true[ph])
                if i % int(sp.meter_period_s) == 0 or t == w0:
                    for ph in LOADS:
                        res.meter[ph].add(t, meter[ph])
            res.status += model.log
        finally:
            ad.close()
    return res
