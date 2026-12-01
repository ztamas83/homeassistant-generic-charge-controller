"""Household load without the charger.

Method. For every meter sample (time t, phase Ln) the charger share is the Easee
reported current on the mapped charger phase. other(t) = meter(t) - charger(t) is
only trusted when the charger current was stable around t: the reported values in
force over [t - stable_s, t + report_lag_s] differ by at most stable_tol_a (a
charger that is not charging reports ~0 A and is stable). The look-ahead covers the
Easee report lag: the meter shows the car at once while the report arrives
`report_lag_s` later. Between trusted points the value is interpolated linearly
(held when the gap is longer than max_gap_s); before the first and after the last
trusted point it is held.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

from .loader import LOADS, Recording, StepSeries


@dataclass
class OtherLoadParams:
    stable_s: float = 20.0
    stable_tol_a: float = 0.3
    report_lag_s: float = 5.0
    max_gap_s: float = 600.0


class OtherLoad:
    """Piecewise linear series of other load for one phase."""

    def __init__(self, times: list[float], values: list[float], max_gap_s: float = 600.0):
        self.times, self.values, self.max_gap_s = times, values, max_gap_s

    def at(self, t: float) -> float:
        ts, vs = self.times, self.values
        if not ts:
            return 0.0
        i = bisect_right(ts, t) - 1
        if i < 0:
            return vs[0]
        if i >= len(ts) - 1:
            return vs[-1]
        gap = ts[i + 1] - ts[i]
        if gap > self.max_gap_s or gap <= 0:
            return vs[i]
        return vs[i] + (vs[i + 1] - vs[i]) * (t - ts[i]) / gap


def derive_other_load(
    rec: Recording, phase_map: dict[str, str], params: OtherLoadParams | None = None
) -> dict[str, OtherLoad]:
    p = params or OtherLoadParams()
    out: dict[str, OtherLoad] = {}
    for load in LOADS:
        cs: StepSeries = rec.charger[phase_map[load]]
        times, values = [], []
        for t, v in zip(rec.meter[load].times, rec.meter[load].values):
            rng = cs.window_range(t - p.stable_s, t + p.report_lag_s)
            cur = cs.at(t + p.report_lag_s)
            if rng is None:
                # no charger report yet: treat as not charging only if there never was one
                cur, rng = 0.0, (0.0, 0.0)
            if rng[1] - rng[0] > p.stable_tol_a or cur is None:
                continue
            times.append(t)
            values.append(max(0.0, v - cur))
        out[load] = OtherLoad(times, values, p.max_gap_s)
    return out
