"""Attribute simulated over-fuse seconds to one primary cause each.

The closed loop (diagnose=True) records, for every second a meter phase is above the
fuse, the true state and the controller state after its latest tick (read from the
balancer's private attributes, nothing in the integration is changed). Causes, in
priority order:

other_alone    true other load alone > fuse - minimum charger draw; the controller's
               target for the phase is already 0, or it had no tick yet (< 3 s)
hold           the phase is in the hysteresis hold (target held at the minimum)
send_pending   latest target < last sent limit, held back by the LimitSender
charger_lag    lower limit sent but not applied yet (apply delay / stop delay)
estimate_low   other load used by the balancer < true other load - 1 A
other          anything else
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median

CAUSES = ("other_alone", "hold", "send_pending", "charger_lag", "estimate_low", "other")


def tick_info(ad, t, meter, report, out, ctrl) -> dict:
    """Controller state after a tick (private balancer attributes)."""
    bal, pm = ad.balancer, ctrl.phase_map
    cfg = bal.config
    used, hold = {}, {}
    for ph, hh in meter.items():
        raw = max(0.0, hh - ((ad.charger_in or report).get(pm[ph]) or 0.0))
        samples = getattr(bal, "_samples", {}).get(ph)
        if cfg.other_load_window_s > 0 and samples and hh <= cfg.fuse_a - cfg.safety_margin_a:
            used[ph] = float(median(v for _, v in samples))
        else:
            used[ph] = raw
        hold[ph] = bool(getattr(bal, "_on", {}).get(ph) and getattr(bal, "_since", {}).get(ph) is not None)
    return {"t": t, "targets": dict(out.targets), "last_sent": dict(ad.last_sent or {}),
            "used": used, "hold": hold, "failsafe": out.failsafe}


def classify(rec: dict, ep_start: dict[str, float], fuse: float, ctrl, cp) -> tuple[str, str]:
    """Return (phase, cause) for one over-fuse second."""
    pm, info, t = ctrl.phase_map, rec["info"], rec["t"]
    ph = max((p for p in rec["meter"] if rec["meter"][p] > fuse), key=lambda p: rec["meter"][p])
    c = pm[ph]
    min_draw = ctrl.min_current_a - cp.draw_offset_a
    tgt, sent = info["targets"][c], info["last_sent"].get(c)
    if rec["other"][ph] > fuse - min_draw and (tgt == 0 or t - ep_start[ph] < 3):
        return ph, "other_alone"
    if info["hold"][ph]:
        return ph, "hold"
    if sent is not None and tgt < sent:
        return ph, "send_pending"
    lim = rec["limits"].get(c, 0)
    if (sent is not None and sent < lim) or (lim < cp.min_a and rec["true"][c] > 0):
        return ph, "charger_lag"
    if info["used"][ph] < rec["other"][ph] - 1:
        return ph, "estimate_low"
    return ph, "other"


@dataclass
class Diagnosis:
    seconds: dict[str, int] = field(default_factory=lambda: {c: 0 for c in CAUSES})
    total: int = 0
    episodes: list[dict] = field(default_factory=list)  # start, dur, peak, phase, causes
    other_samples: list[dict] = field(default_factory=list)
    other_meter_held: int = 0  # 'other' seconds where the held meter value is >= 1 A above other + current draw


def diagnose(diag: list[dict], ctrl, cp) -> Diagnosis:
    d = Diagnosis()
    ep_start: dict[str, float] = {}
    prev_t = None
    prev_over: set[str] = set()
    cur: dict | None = None
    for rec in diag:
        t = rec["t"]
        over = {p for p, v in rec["meter"].items() if v > ctrl.fuse_a}
        contiguous = prev_t is not None and abs(t - prev_t - 1) < 1e-6 and rec["w0"] == cur["w0"] if cur else False
        for p in list(ep_start):
            if p not in over or not contiguous:
                del ep_start[p]
        for p in over:
            ep_start.setdefault(p, t)
        if not contiguous:
            cur = {"start": t, "w0": rec["w0"], "dur": 0, "peak": 0.0, "causes": {}, "phases": set()}
            d.episodes.append(cur)
        ph, cause = classify(rec, ep_start, ctrl.fuse_a, ctrl, cp)
        d.seconds[cause] += 1
        d.total += 1
        cur["dur"] += 1
        cur["peak"] = max(cur["peak"], max(rec["meter"].values()))
        cur["causes"][cause] = cur["causes"].get(cause, 0) + 1
        cur["phases"].add(ph)
        if cause == "other":
            if rec["meter"][ph] > rec["other"][ph] + rec["true"][ctrl.phase_map[ph]] + 1:
                d.other_meter_held += 1
            d.other_samples.append({"t": t, "ph": ph, "meter": rec["meter"][ph], "other": rec["other"][ph],
                                    "used": rec["info"]["used"][ph], "true": rec["true"][ctrl.phase_map[ph]],
                                    "limit": rec["limits"].get(ctrl.phase_map[ph]),
                                    "target": rec["info"]["targets"][ctrl.phase_map[ph]],
                                    "sent": rec["info"]["last_sent"].get(ctrl.phase_map[ph]),
                                    "state": rec["state"]})
        prev_t = t
    return d


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


def format_diagnosis(d: Diagnosis) -> str:
    lines = [f"over-fuse seconds {d.total} (sum of causes {sum(d.seconds.values())})"]
    lines += [f"  {c:14}{d.seconds[c]:>7}" for c in CAUSES]
    durs, peaks = [e["dur"] for e in d.episodes], [e["peak"] for e in d.episodes]
    lines.append(
        f"episodes {len(d.episodes)}: duration median {median(durs) if durs else 0:.0f} s, "
        f"p90 {_pct(durs, 0.9):.0f} s, max {max(durs, default=0)} s; "
        f"peak median {median(peaks) if peaks else 0:.1f} A, max {max(peaks, default=0):.1f} A"
    )
    if d.other_samples:
        lines.append(f"  of 'other': {d.other_meter_held} s with held meter value above other + current draw")
        lines.append("'other' seconds (first 10 of %d):" % len(d.other_samples))
        lines += [f"  {s}" for s in d.other_samples[:10]]
    return "\n".join(lines)
