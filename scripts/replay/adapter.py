"""Thin adapter around the real integration code, as the coordinator combines it.

Uses SafeLoadBalancer (target calculation), OverloadDetector and LimitSender (when
limits are sent), with the same household-phase -> charger-phase mapping as
coordinator._async_update_charger. Swap the balancer with `balancer_factory`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from custom_components.generic_charge_controller.control import LimitSender, OverloadDetector, cap_at_sent
from custom_components.generic_charge_controller.loadbalancer.balancer import (
    BalancerConfig,
    PhaseLoad,
    SafeLoadBalancer,
)


@dataclass
class ControllerParams:
    fuse_a: float = 16.0
    safety_margin_a: float = 0.0
    min_current_a: float = 6.0
    ramp_up_a_per_min: float = 2.0
    update_interval_s: float = 30.0
    stale_after_s: float = 89.0
    phase_map: dict[str, str] = field(default_factory=lambda: {"L1": "P1", "L2": "P3", "L3": "P2"})
    # coordinator behavior, as in the integration (switchable for measurements)
    send_at_once_above_fuse: bool = True  # lower limits bypass the update interval above fuse - margin
    cap_charger_at_sent: bool = True  # subtracted charger current <= limit last sent


@dataclass
class StepResult:
    targets: dict[str, int]  # per charger phase
    sent: dict[str, int] | None  # limits sent at this step, None if nothing sent
    last_sent: dict[str, int] | None
    mode: str
    failsafe: bool
    overload: bool
    reasons: list[str]


class _Recorder:
    """Stands in for the charger: remembers what LimitSender sends."""

    def __init__(self) -> None:
        self.sent: dict[str, int] | None = None

    async def async_set_limits(self, limits: dict[str, int]) -> None:
        self.sent = dict(limits)


def to_dt(t: float) -> datetime:
    return datetime.fromtimestamp(t, timezone.utc)


class ControllerAdapter:
    def __init__(
        self,
        params: ControllerParams,
        started_at: float,
        balancer_factory: Callable[[BalancerConfig], object] = SafeLoadBalancer,
    ) -> None:
        self.params = params
        cfg = BalancerConfig(
            fuse_a=params.fuse_a,
            safety_margin_a=params.safety_margin_a,
            min_current_a=params.min_current_a,
            ramp_up_a_per_min=params.ramp_up_a_per_min,
        )
        self.balancer = balancer_factory(cfg)
        self.detector = OverloadDetector()
        self.sender = LimitSender(to_dt(started_at), timedelta(seconds=params.update_interval_s))
        self._charger = _Recorder()
        self._loop = asyncio.new_event_loop()
        self.charger_in: dict[str, float | None] = {}

    def close(self) -> None:
        self._loop.close()

    def set_last_sent(self, limits: dict[str, int] | None, at: float) -> None:
        """Continue from limits that were already sent."""
        if limits:
            self.sender.last_sent = {k: int(v) for k, v in limits.items()}
            self.sender.last_sent_at = to_dt(at)

    @property
    def last_sent(self) -> dict[str, int] | None:
        return self.sender.last_sent

    def seconds_until_due(self, now: float) -> float | None:
        return self.sender.seconds_until_due(to_dt(now))

    def step(
        self,
        now: float,
        household: dict[str, float | None],
        charger: dict[str, float | None],
        max_current: float | None,
        connected: bool = True,
        charging: bool = True,
        active: bool = True,
    ) -> StepResult:
        """One coordinator update. household: L1-L3 (None = unknown/stale), charger: P1-P3."""
        pm, now_dt = self.params.phase_map, to_dt(now)
        if self.params.cap_charger_at_sent:
            charger = cap_at_sent(charger, self.sender.last_sent)
        self.charger_in = dict(charger)  # what the balancer got (diagnose)
        result = self.balancer.calculate(
            {
                ph: PhaseLoad(household_a=household[ph], charger_a=charger[pm[ph]])
                for ph in household
            },
            max_current,
            now_dt,
        )
        targets = {pm[ph]: int(v) for ph, v in result.targets.items()}
        if result.failsafe:
            mode = "failsafe"
        elif not charging:
            mode = "idle"
        elif result.limited:
            mode = "limited"
        else:
            mode = "charging"
        overload, _ = self.detector.update(household, self.params.fuse_a, now_dt)

        above_fuse = self.params.send_at_once_above_fuse and any(
            v is not None and v > self.params.fuse_a - self.params.safety_margin_a for v in household.values()
        )
        self._charger.sent = None
        if active and connected:
            self._loop.run_until_complete(
                self.sender.async_apply(self._charger, targets, result.failsafe, overload, now_dt, above_fuse)
            )
        return StepResult(
            targets, self._charger.sent, self.sender.last_sent, mode, result.failsafe, overload,
            list(result.reasons),
        )
