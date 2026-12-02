"""Simple Easee charger model, every constant a parameter.

Behavior (observed 2026-12-01 02:10-02:20 local):
- The charging phase set is the phases with limit >= min_a at the start. When a
  phase of it falls below min_a while charging (observed: 252 of 265 such changes
  stopped; adding phases did not stop in 257 of 277 cases, the car keeps its phases),
  the current drops to 0 after stop_delay_s, status is
  awaiting_start; after awaiting_s with a non-empty set it is ready_to_charge, after
  ready_s charging again. The current then ramps: 0 for ramp_delay_s, ramp_a for
  until ramp_full_s, then full.
- With an unchanged set a limit change takes effect at once, no stop.
- Draw per active phase = limit - draw_offset_a (3 phases) or draw_offset_1ph_a
  (1 phase), at most car_max_a.
- Limits sent reach the charger after apply_delay_s.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass
class ChargerParams:
    min_a: float = 6.0
    stop_delay_s: float = 3.0
    growth_stop_s: float = 24.0
    growth_stop_prob: float = 0.58
    seed: int = 1
    awaiting_s: float = 5.0
    ready_s: float = 5.0
    ramp_delay_s: float = 3.0
    ramp_a: float = 2.7
    ramp_full_s: float = 8.0
    draw_offset_a: float = 0.8
    draw_offset_1ph_a: float = 0.6
    car_max_a: float = 16.0
    apply_delay_s: float = 2.0


class ChargerModel:
    def __init__(self, params: ChargerParams, limits: dict[str, float], t0: float, charging: bool = False):
        self.p = params
        self.limits = dict(limits)
        self.pending: list[tuple[float, dict[str, float]]] = []
        self.state = "awaiting_start"
        self.since = t0
        self.charge_set: frozenset[str] = frozenset()
        self.started = t0
        self.stop_at: float | None = None
        self.grow_since: float | None = None
        self.grow_stops = False
        self._rng = random.Random(params.seed)
        self.log: list[tuple[float, str]] = []
        if charging and self._set():
            self.state, self.charge_set, self.started = "charging", self._set(), t0 - 1000
        self.log.append((t0, self.state))

    def _set(self) -> frozenset[str]:
        return frozenset(ph for ph, v in self.limits.items() if v >= self.p.min_a)

    def send(self, t: float, limits: dict[str, float]) -> None:
        self.pending.append((t + self.p.apply_delay_s, dict(limits)))

    def _enter(self, t: float, state: str) -> None:
        self.state, self.since = state, t
        self.log.append((t, state))

    def advance(self, t: float) -> None:
        while self.pending and self.pending[0][0] <= t:
            self.limits = self.pending.pop(0)[1]
        s, p = self._set(), self.p
        if self.state == "charging":
            if not self.charge_set <= s:  # a charging phase lost its limit
                self.grow_since = None
                if self.stop_at is None:
                    self.stop_at = t + p.stop_delay_s
            else:
                self.stop_at = None
                if s > self.charge_set:  # more phases allowed than in use
                    if self.grow_since is None:
                        self.grow_since = t
                        self.grow_stops = self._rng.random() < p.growth_stop_prob
                    if self.grow_stops and t - self.grow_since >= p.growth_stop_s:
                        self.stop_at = t
                else:
                    self.grow_since = None
            if self.stop_at is not None and t >= self.stop_at:
                self.stop_at = self.grow_since = None
                self.charge_set = frozenset()
                self._enter(t, "awaiting_start")
        elif self.state == "awaiting_start":
            if not s:
                self.since = t
            elif t - self.since >= p.awaiting_s:
                self._enter(t, "ready_to_charge")
        elif self.state == "ready_to_charge":
            if not s:
                self._enter(t, "awaiting_start")
            elif t - self.since >= p.ready_s:
                self.charge_set, self.started = s, t
                self._enter(t, "charging")

    def currents(self, t: float) -> dict[str, float]:
        out = {ph: 0.0 for ph in ("P1", "P2", "P3")}
        if self.state != "charging":
            return out
        p = self.p
        off = p.draw_offset_1ph_a if len(self.charge_set) == 1 else p.draw_offset_a
        age = t - self.started
        for ph in self.charge_set:
            if self.limits.get(ph, 0) < p.min_a:
                continue  # phase limit removed, stop pending
            v = max(0.0, min(self.limits[ph] - off, p.car_max_a))
            if age < p.ramp_delay_s:
                v = 0.0
            elif age < p.ramp_full_s:
                v = min(v, p.ramp_a)
            out[ph] = v
        return out
