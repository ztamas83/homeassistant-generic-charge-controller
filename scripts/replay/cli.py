"""python -m scripts.replay DATA.csv [--from ISO --to ISO] [--open-loop] [--closed-loop]"""

from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime
from zoneinfo import ZoneInfo

from .adapter import ControllerParams
from .charger_model import ChargerParams
from custom_components.generic_charge_controller.loadbalancer.balancer import SafeLoadBalancer

from .diagnose import diagnose, format_diagnosis
from .loader import load_csv
from .metrics import compute_metrics
from .otherload import derive_other_load
from .replay import SimParams, closed_loop, open_loop, session_windows

VARIANTS = {
    "baseline": {"other_load_window_s": 0, "start_delay_s": 0, "stop_delay_s": 0},
    "median": {"start_delay_s": 0, "stop_delay_s": 0},
    "hysteresis": {"other_load_window_s": 0},
    "both": {},
}


def balancer_factory(variant: str):
    overrides = VARIANTS[variant]
    return lambda cfg: SafeLoadBalancer(dataclasses.replace(cfg, **overrides))


TZ = ZoneInfo("Europe/Stockholm")


def parse_time(s: str) -> float:
    d = datetime.fromisoformat(s)
    return (d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.replay")
    ap.add_argument("data")
    ap.add_argument("--from", dest="t_from", help="ISO time (naive = Europe/Stockholm)")
    ap.add_argument("--to", dest="t_to")
    ap.add_argument("--open-loop", action="store_true")
    ap.add_argument("--closed-loop", action="store_true")
    ap.add_argument("--seed", type=int, default=1, help="random seed of the simulation")
    ap.add_argument("--balancer", choices=list(VARIANTS), default="both",
                    help="closed-loop balancer variant (steps on/off)")
    ap.add_argument("--report-model", choices=("event", "recorded-gaps"), default="event",
                    help="how the simulated Easee reports its current (default event)")
    ap.add_argument("--fixes", choices=("none", "send", "cap", "both"), default="both",
                    help="coordinator fixes: send = lower limits at once above fuse - margin, "
                         "cap = subtracted charger current <= limit sent (default both)")
    ap.add_argument("--diagnose", action="store_true",
                    help="closed-loop: attribute over-fuse seconds to causes (implies --closed-loop)")
    args = ap.parse_args(argv)
    if args.diagnose:
        args.closed_loop = True
    if not (args.open_loop or args.closed_loop):
        args.open_loop = args.closed_loop = True

    rec = load_csv(args.data)
    t0 = parse_time(args.t_from) if args.t_from else rec.start
    t1 = parse_time(args.t_to) if args.t_to else rec.end
    ctrl = ControllerParams(
        send_at_once_above_fuse=args.fixes in ("send", "both"), cap_charger_at_sent=args.fixes in ("cap", "both")
    )
    wins = session_windows(rec, t0, t1)
    hours = sum(b - a for a, b in wins) / 3600
    print(f"Period {datetime.fromtimestamp(t0, TZ):%Y-%m-%d %H:%M} to {datetime.fromtimestamp(t1, TZ):%Y-%m-%d %H:%M}"
          f" local, {len(wins)} session windows, {hours:.2f} h")

    cols: dict[str, object] = {
        "recording": compute_metrics(wins, rec.status, rec.charger, rec.meter, ctrl.fuse_a)
    }
    if args.closed_loop:
        other = derive_other_load(rec, ctrl.phase_map)
        sim = closed_loop(rec, other, wins, ctrl, ChargerParams(seed=args.seed), SimParams(seed=args.seed, report_model=args.report_model),
                          balancer_factory=balancer_factory(args.balancer), diagnose=args.diagnose)
        cols["closed-loop"] = compute_metrics(
            wins, sim.status, sim.charger, sim.meter, ctrl.fuse_a, charger_hold_s=5, meter_hold_s=15
        )
    if args.diagnose:
        print(format_diagnosis(diagnose(sim.diag, ctrl, ChargerParams())))
    rows = [
        ("stops", lambda m: f"{m.stops}"),
        ("stops/hour", lambda m: f"{m.stops_per_hour:.1f}"),
        ("mean A P1", lambda m: f"{m.mean_a['P1']:.2f}"),
        ("mean A P2", lambda m: f"{m.mean_a['P2']:.2f}"),
        ("mean A P3", lambda m: f"{m.mean_a['P3']:.2f}"),
        ("mean kW", lambda m: f"{m.mean_kw:.2f}"),
        (f"min > {ctrl.fuse_a:g} A", lambda m: f"{m.min_over_fuse:.1f}"),
        (f"min > {ctrl.fuse_a + 1:g} A", lambda m: f"{m.min_over_fuse1:.1f}"),
    ]
    print(f"{'':14}" + "".join(f"{k:>14}" for k in cols))
    for name, f in rows:
        print(f"{name:14}" + "".join(f"{f(m):>14}" for m in cols.values()))
    if args.open_loop:
        for label, flag in (("recorded unknown-reasons", True), ("age-based staleness", False)):
            r = open_loop(rec, dataclasses.replace(ctrl, send_at_once_above_fuse=False, cap_charger_at_sent=False), t0, t1, use_recorded_staleness=flag)
            print(f"open-loop match ({label}): {r.rate:.1%} of {r.ticks} ticks "
                  f"(within 1 A per phase: {r.near_rate:.1%})")
    return 0
