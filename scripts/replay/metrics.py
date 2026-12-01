"""Metrics over session windows, for the recording and for a simulation."""

from __future__ import annotations

from dataclasses import dataclass

from .loader import StepSeries

Windows = list[tuple[float, float]]
VOLT = 230.0


@dataclass
class Metrics:
    hours: float
    stops: int
    stops_per_hour: float
    mean_a: dict[str, float]
    mean_kw: float
    min_over_fuse: float
    min_over_fuse1: float


def _segments(series: dict[str, StepSeries], windows: Windows, max_hold: float):
    """Yield (duration, {key: value}) where all values are constant and known."""
    for w0, w1 in windows:
        pts = {w0, w1}
        for s in series.values():
            lo = max(s.index(w0), 0)
            pts.update(t for t in s.times[lo:] if w0 < t < w1)
            # expire points of held values
            pts.update(
                t + max_hold for t in s.times[lo:] if w0 < t + max_hold < w1
            )
        ordered = sorted(pts)
        for a, b in zip(ordered, ordered[1:]):
            vals = {}
            for k, s in series.items():
                v, age = s.at(a), s.age(a)
                if v is not None and age is not None and age <= max_hold + 1e-9:
                    vals[k] = v
            yield b - a, vals


def count_stops(status: list[tuple[float, str]], windows: Windows) -> int:
    n = 0
    for (ta, sa), (tb, sb) in zip(status, status[1:]):
        if sa == "charging" and sb == "awaiting_start":
            # tb > w0: a state entry at a window start is the initial state, not a transition
            if any(w0 < tb < w1 for w0, w1 in windows):
                n += 1
    return n


def compute_metrics(
    windows: Windows,
    status: list[tuple[float, str]],
    charger: dict[str, StepSeries],
    meter: dict[str, StepSeries],
    fuse_a: float,
    charger_hold_s: float = 300.0,
    meter_hold_s: float = 60.0,
) -> Metrics:
    total = sum(b - a for a, b in windows)
    hours = total / 3600
    stops = count_stops(status, windows)
    sums = {ph: 0.0 for ph in charger}
    known = 0.0
    for dur, vals in _segments(charger, windows, charger_hold_s):
        if len(vals) == len(charger):
            known += dur
            for ph, v in vals.items():
                sums[ph] += v * dur
    mean_a = {ph: (sums[ph] / known if known else 0.0) for ph in sums}
    over = over1 = 0.0
    for dur, vals in _segments(meter, windows, meter_hold_s):
        if vals and max(vals.values()) > fuse_a:
            over += dur
        if vals and max(vals.values()) > fuse_a + 1:
            over1 += dur
    return Metrics(
        hours, stops, stops / hours if hours else 0.0, mean_a,
        sum(mean_a.values()) * VOLT / 1000, over / 60, over1 / 60,
    )
