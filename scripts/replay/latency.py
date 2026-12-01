"""Easee report latency measured from a recorder export.

python -m scripts.replay.latency DATA.csv [--from ISO --to ISO]

For every change of the applied limits (dynamic circuit limit P1-P3) and every
status change to or from charging: delay until the first circuit current row whose
per-phase current changed on an affected phase (any phase for a status change).
Also counts the seconds the recorded mode sensor listed "Charger current unknown"
in its reasons while the charger was charging.
"""

from __future__ import annotations

import argparse
from statistics import median

from .cli import parse_time
from .loader import CPHASES, Recording, load_csv

EPS = 0.05
NO_REPORT_S = 60.0


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def _delay(rec: Recording, t: float, phases: tuple[str, ...], horizon: float) -> float | None:
    """Seconds from t to the first row changing the current on one of phases."""
    base = {p: rec.charger[p].at(t) for p in phases}
    rows = sorted({s for p in phases for s in rec.charger[p].times if t < s <= t + horizon})
    for ts in rows:
        for p in phases:
            v, b = rec.charger[p].at(ts), base[p]
            if v is not None and (b is None or abs(v - b) > EPS):
                return ts - t
    return None


def limit_changes(rec: Recording, t0: float, t1: float) -> list[tuple[float, tuple[str, ...]]]:
    times = sorted({t for p in CPHASES for t in rec.limits[p].times if t0 <= t <= t1})
    out = []
    for t in times:
        i = {p: rec.limits[p].index(t) for p in CPHASES}
        ch = tuple(
            p for p in CPHASES
            if i[p] >= 1 and rec.limits[p].times[i[p]] == t and rec.limits[p].values[i[p]] != rec.limits[p].values[i[p] - 1]
        )
        if ch:
            out.append((t, ch))
    return out


def status_changes(rec: Recording, t0: float, t1: float) -> list[float]:
    out = []
    for (ta, sa), (tb, sb) in zip(rec.status, rec.status[1:]):
        if t0 <= tb <= t1 and ((sa == "charging") != (sb == "charging")):
            out.append(tb)
    return out


def summary(name: str, delays: list[float | None]) -> str:
    got = [d for d in delays if d is not None]
    miss = len(delays) - len(got)
    if not got:
        return f"{name}: n={len(delays)}, none reported"
    return (f"{name}: n={len(delays)}, reported {len(got)}, none within {NO_REPORT_S:.0f} s {miss}; "
            f"median {median(got):.1f} s, p75 {_pct(got, .75):.1f}, p90 {_pct(got, .9):.1f}, "
            f"p97 {_pct(got, .97):.1f}, max {max(got):.1f}")


def unknown_stats(rec: Recording, t0: float, t1: float) -> str:
    charging_s = unknown_s = 0.0
    ticks = unknown_ticks = 0
    for tk, nxt in zip(rec.ticks, rec.ticks[1:] + [None]):
        a, b = max(tk.t, t0), min(nxt.t if nxt else t1, t1)
        if b <= a or rec.status_at(a) != "charging":
            continue
        # a row is written on attribute changes only: the row spans until the next one
        charging_s += b - a
        ticks += 1
        if any("Charger current unknown" in r for r in tk.reasons):
            unknown_s += b - a
            unknown_ticks += 1
    h = charging_s / 3600
    return (f"charging time covered by mode rows {charging_s:.0f} s ({h:.2f} h); "
            f"'Charger current unknown' in force {unknown_s:.0f} s ({unknown_s / h if h else 0:.1f} s/h), "
            f"rows {unknown_ticks} of {ticks} ({unknown_ticks / h if h else 0:.1f} rows/h)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.replay.latency")
    ap.add_argument("data")
    ap.add_argument("--from", dest="t_from")
    ap.add_argument("--to", dest="t_to")
    args = ap.parse_args(argv)
    rec = load_csv(args.data)
    t0 = parse_time(args.t_from) if args.t_from else rec.start
    t1 = parse_time(args.t_to) if args.t_to else rec.end
    lim = [_delay(rec, t, ph, NO_REPORT_S) for t, ph in limit_changes(rec, t0, t1)]
    sts = [_delay(rec, t, CPHASES, NO_REPORT_S) for t in status_changes(rec, t0, t1)]
    print(summary("limit changes", lim))
    print(summary("status changes to/from charging", sts))
    print(summary("all", lim + sts))
    print(unknown_stats(rec, t0, t1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
