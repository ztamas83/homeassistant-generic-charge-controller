"""Per-phase charging current calculation that protects the household main fuse.

Pure calculation without Home Assistant dependencies, so it can be tested in isolation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median

from ..const import (
    HOLD_MAX_DEFICIT_A,
    OTHER_LOAD_WINDOW_S,
    START_DELAY_S,
    STOP_DELAY_S,
)


@dataclass(frozen=True)
class BalancerConfig:
    """Parameters for the load balancer."""

    fuse_a: float
    safety_margin_a: float
    min_current_a: float
    ramp_up_a_per_min: float
    other_load_window_s: float = OTHER_LOAD_WINDOW_S
    start_delay_s: float = START_DELAY_S
    stop_delay_s: float = STOP_DELAY_S
    hold_max_deficit_a: float = HOLD_MAX_DEFICIT_A


@dataclass(frozen=True)
class PhaseLoad:
    """Measured currents on one household phase.

    household_a: total load on the phase including the charger, None if unknown.
    charger_a: the charger's share of that load, None if unknown.
    """

    household_a: float | None
    charger_a: float | None


@dataclass(frozen=True)
class BalancerResult:
    """Target charging current per household phase."""

    targets: dict[str, float]
    failsafe: bool = False
    limited: bool = False
    reasons: list[str] = field(default_factory=list)


class SafeLoadBalancer:
    """Calculates charging current per phase from the load of everything else.

    Safety rules:
    - Unknown household load on any phase: fail-safe, every phase 0 A.
    - Unknown charger load: assumed 0 A, which overestimates the other load.
    - The other load is rounded up to whole ampere.
    - Lower targets apply immediately; higher targets ramp up over time.
    - The other load is the median of the last other_load_window_s, so a single
      out-of-sync reading does not matter. A meter reading above fuse - margin is
      used as it is.
    - Hysteresis at the minimum current: a phase starts after the headroom has been
      at least the minimum for start_delay_s, and stops after it has been below the
      minimum for stop_delay_s (the target is held at the minimum meanwhile). Below
      minimum - hold_max_deficit_a it stops at once. Ramp-up applies above the
      minimum only. Both delays 0 turns the hysteresis off.
    - Targets are whole ampere, at most max_current_a; below the minimum
      charging current a phase gets 0 A.
    """

    def __init__(self, config: BalancerConfig) -> None:
        self.config = config
        self._headroom: dict[str, float] = {}
        self._last_update: datetime | None = None
        self._samples: dict[str, list[tuple[datetime, float]]] = {}
        self._on: dict[str, bool] = {}
        self._since: dict[str, datetime | None] = {}

    def calculate(
        self,
        loads: dict[str, PhaseLoad],
        max_current_a: float | None,
        now: datetime,
    ) -> BalancerResult:
        """Return the target current per household phase."""
        cfg = self.config

        missing = [phase for phase, load in loads.items() if load.household_a is None]
        if missing:
            # Start without history when readings come back
            self._headroom.clear()
            self._samples.clear()
            self._on.clear()
            self._since.clear()
            self._last_update = None
            return BalancerResult(
                targets={phase: 0.0 for phase in loads},
                failsafe=True,
                reasons=[f"No valid household load for {', '.join(missing)}"],
            )

        reasons = []
        unknown_charger = [p for p, load in loads.items() if load.charger_a is None]
        if unknown_charger:
            reasons.append(
                f"Charger current unknown for {', '.join(unknown_charger)}, assuming 0 A"
            )

        elapsed_min = (
            max(0.0, (now - self._last_update).total_seconds() / 60)
            if self._last_update is not None
            else 0.0
        )
        cap = cfg.fuse_a - cfg.safety_margin_a
        if max_current_a is not None:
            cap = min(cap, max_current_a)

        targets = {}
        limited = False
        for phase, load in loads.items():
            raw_other = max(0.0, load.household_a - (load.charger_a or 0.0))
            other_load = self._other_load(phase, raw_other, load.household_a, now)
            headroom = cfg.fuse_a - cfg.safety_margin_a - math.ceil(other_load)

            previous = self._headroom.get(phase)
            hysteresis = cfg.start_delay_s > 0 or cfg.stop_delay_s > 0
            if previous is not None and hysteresis:
                previous = max(previous, cfg.min_current_a)
            if previous is not None and headroom > previous:
                limit = previous + cfg.ramp_up_a_per_min * elapsed_min
                ramped = min(headroom, limit)
            else:
                ramped = headroom
            self._headroom[phase] = ramped

            if hysteresis:
                target = self._hysteresis_target(phase, headroom, ramped, cap, now)
            else:
                target = float(math.floor(min(ramped, cap)))
                if target < cfg.min_current_a:
                    target = 0.0
            if target < cap:
                limited = True
            targets[phase] = target

        self._last_update = now
        return BalancerResult(targets=targets, limited=limited, reasons=reasons)

    def _other_load(
        self, phase: str, raw: float, household_a: float, now: datetime
    ) -> float:
        """Median of the other load over the window, raw value when overloaded."""
        cfg = self.config
        if cfg.other_load_window_s <= 0:
            return raw
        samples = self._samples.setdefault(phase, [])
        samples.append((now, raw))
        oldest = now - timedelta(seconds=cfg.other_load_window_s)
        samples[:] = [s for s in samples if s[0] >= oldest]
        if household_a > cfg.fuse_a - cfg.safety_margin_a:
            return raw
        return float(median(v for _, v in samples))

    def _hysteresis_target(
        self, phase: str, headroom: float, ramped: float, cap: float, now: datetime
    ) -> float:
        """Target of a phase with on/off state around the minimum current."""
        cfg = self.config
        minimum = cfg.min_current_a
        if cap < minimum:
            self._on[phase] = False
            self._since[phase] = None
            return 0.0

        # No history (first update, or after fail-safe): assume the phase was on, so
        # a restart does not delay charging that was already running
        if not self._on.setdefault(phase, True):
            if headroom < minimum:
                self._since[phase] = None
                return 0.0
            since = self._since.get(phase) or now
            self._since[phase] = since
            if (now - since).total_seconds() < cfg.start_delay_s:
                return 0.0
            self._on[phase] = True
            self._since[phase] = None
            self._headroom[phase] = float(minimum)
            return float(minimum)

        if headroom >= minimum:
            self._since[phase] = None
            return float(max(minimum, math.floor(min(ramped, cap))))
        if headroom < minimum - cfg.hold_max_deficit_a:
            self._on[phase] = False
            self._since[phase] = None
            return 0.0
        since = self._since.get(phase) or now
        self._since[phase] = since
        if (now - since).total_seconds() >= cfg.stop_delay_s:
            self._on[phase] = False
            self._since[phase] = None
            return 0.0
        return float(minimum)
