"""Load a Home Assistant recorder export (CSV) into time series.

CSV columns: entity_id, last_updated_ts (epoch seconds UTC), state, attrs (JSON).
"""

from __future__ import annotations

import csv
import json
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Iterable

LOADS = ("L1", "L2", "L3")
CPHASES = ("P1", "P2", "P3")
NOT_CONNECTED = {"disconnected", "offline", "unavailable", "unknown", "unknown 0"}


class StepSeries:
    """Sorted (time, value) samples; the value holds until the next sample."""

    def __init__(self, times: list[float] | None = None, values: list[float] | None = None):
        self.times: list[float] = times if times is not None else []
        self.values: list[float] = values if values is not None else []

    def add(self, t: float, v: float) -> None:
        self.times.append(t)
        self.values.append(v)

    def __len__(self) -> int:
        return len(self.times)

    def index(self, t: float) -> int:
        """Index of the sample in force at t, -1 if before the first."""
        return bisect_right(self.times, t) - 1

    def at(self, t: float) -> float | None:
        i = self.index(t)
        return self.values[i] if i >= 0 else None

    def age(self, t: float) -> float | None:
        i = self.index(t)
        return t - self.times[i] if i >= 0 else None

    def window_range(self, t0: float, t1: float) -> tuple[float, float] | None:
        """(min, max) of the values in force at any time in [t0, t1]."""
        i0 = max(self.index(t0), 0)
        i1 = self.index(t1)
        if i1 < 0:
            return None
        vals = self.values[i0 : i1 + 1]
        return (min(vals), max(vals)) if vals else None


@dataclass
class Tick:
    """One coordinator update as recorded on the mode sensor."""

    t: float
    mode: str
    reasons: list[str]
    last_sent: dict[str, int] | None
    last_sent_at: str | None


@dataclass
class Recording:
    meter: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in LOADS})
    charger: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in CPHASES})
    allocated: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in CPHASES})
    limits: dict[str, StepSeries] = field(default_factory=lambda: {p: StepSeries() for p in CPHASES})
    power_kw: StepSeries = field(default_factory=StepSeries)
    status: list[tuple[float, str]] = field(default_factory=list)
    ticks: list[Tick] = field(default_factory=list)
    rated_a: float | None = None

    def status_at(self, t: float) -> str | None:
        times = [s[0] for s in self.status]
        i = bisect_right(times, t) - 1
        return self.status[i][1] if i >= 0 else None

    @property
    def start(self) -> float:
        return min(s.times[0] for s in self.meter.values() if len(s))

    @property
    def end(self) -> float:
        return max(s.times[-1] for s in self.meter.values() if len(s))


def _float(state: str) -> float | None:
    try:
        return float(state)
    except (TypeError, ValueError):
        return None


def load_rows(rows: Iterable[dict]) -> Recording:
    """Build a Recording from dict rows with the CSV columns (any order in time)."""
    rec = Recording()
    parsed = []
    for row in rows:
        try:
            ts = float(row["last_updated_ts"])
        except (TypeError, ValueError):
            continue
        parsed.append((ts, row))
    parsed.sort(key=lambda x: x[0])  # stable: file order kept for equal timestamps

    for ts, row in parsed:
        eid, state = row["entity_id"], row["state"]
        try:
            attrs = json.loads(row.get("attrs") or "{}") or {}
        except json.JSONDecodeError:
            attrs = {}
        if eid.startswith("sensor.current_l") and eid[len("sensor.current_l")] in "123":
            v = _float(state)
            if v is not None:
                rec.meter[f"L{eid[len('sensor.current_l')]}"].add(ts, v)
        elif eid.endswith("_circuit_current"):
            if _float(state) is None:
                continue
            for n in (1, 2, 3):
                cur = attrs.get(f"state_circuitTotalPhaseConductorCurrentL{n}")
                alloc = attrs.get(f"state_circuitTotalAllocatedPhaseConductorCurrentL{n}")
                if _float(cur) is not None:
                    rec.charger[f"P{n}"].add(ts, float(cur))
                if _float(alloc) is not None:
                    rec.allocated[f"P{n}"].add(ts, float(alloc))
        elif eid.endswith("_dynamic_circuit_limit"):
            for n in (1, 2, 3):
                v = attrs.get(f"state_dynamicCircuitCurrentP{n}")
                if _float(v) is not None:
                    rec.limits[f"P{n}"].add(ts, float(v))
        elif eid.endswith("ezrobot_status") or eid.endswith("_status"):
            if not rec.status or rec.status[-1][1] != state:
                rec.status.append((ts, state))
            if _float(attrs.get("circuit_ratedCurrent")):
                rec.rated_a = float(attrs["circuit_ratedCurrent"])
        elif eid.endswith("_power"):
            v = _float(state)
            if v is not None:
                rec.power_kw.add(ts, v)
        elif eid.startswith("sensor.generic_charge_controller") and eid.endswith("_mode"):
            rec.ticks.append(
                Tick(ts, state, list(attrs.get("reasons") or []), attrs.get("last_sent"), attrs.get("last_sent_at"))
            )
    return rec


def load_csv(path: str) -> Recording:
    with open(path, newline="") as fh:
        return load_rows(csv.DictReader(fh))
