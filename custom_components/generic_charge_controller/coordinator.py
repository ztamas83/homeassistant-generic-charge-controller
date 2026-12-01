"""DataUpdateCoordinator for ChargeController."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .charger_factory import create_charger
from .const import (
    CH_HOUSEHOLD,
    CH_PHASE_MAP,
    CHARGER_PHASES,
    DOMAIN,
    HH_FUSE,
    HH_PHASE_ENTITIES,
    MIN_CHARGING_CURRENT_A,
    MODE_CHARGING,
    MODE_FAILSAFE,
    MODE_IDLE,
    MODE_LIMITED,
    MODE_SCHEDULED_PAUSE,
    OVERLOAD_DURATION_S,
    OVERLOAD_FACTOR,
    PHASES,
    REFRESH_COOLDOWN_S,
    SETTING_CHARGER_UPDATE_INTERVAL,
    SETTING_RAMP_UP,
    SETTING_SAFETY_MARGIN,
    SETTING_STALE_AFTER,
    UPDATE_INTERVAL,
)
from .control import LimitSender, OverloadDetector, PauseController, cap_at_sent
from .log_utils import charger_label, plug_sessions, with_session
from .loadbalancer.balancer import BalancerConfig, PhaseLoad, SafeLoadBalancer
from .readings import read_current_a

_LOGGER = logging.getLogger(__name__)


class ChargeControllerCoordinator(DataUpdateCoordinator):
    """Central coordinator for ChargeController for charger data, state and load balancing.

    Targets are always calculated and exposed as sensors. They are sent to a charger
    only while its "load balancing active" switch is on and a car is connected.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_COOLDOWN_S, immediate=True
            ),
        )
        self.entry = entry
        # Settings are read once; saving settings reloads the integration
        self._settings = hass.data[DOMAIN]["store"].get_settings()
        self.stale_after = timedelta(seconds=self._settings[SETTING_STALE_AFTER])
        self._balancers: dict[str, SafeLoadBalancer] = {}
        self._started_at = dt_util.utcnow()
        self._active: dict[str, bool] = {}
        self._senders: dict[str, LimitSender] = {}
        self._overload_detectors: dict[str, OverloadDetector] = {}
        self._recheck_cancel: CALLBACK_TYPE | None = None
        self._recheck_at: datetime | None = None
        self._pausers: dict[str, PauseController] = {}
        # Last seen values per charger, for logging transitions only
        self._seen: dict[str, dict[str, Any]] = {}
        self._sessions = plug_sessions(hass)

    def _label(self, charger_id: str) -> str:
        """Charger name and id, plus the plug session id while a car is connected."""
        return with_session(
            charger_label(self.hass, charger_id), self._sessions.get(charger_id)
        )

    def _track_connection(self, charger_id: str, charger: Any) -> None:
        """Log car connect/disconnect and charging start/stop; manage the plug session id."""
        seen = self._seen.setdefault(charger_id, {})
        status = charger.status()
        connected = charger.is_connected()
        charging = charger.is_charging()
        old_status = seen.get("status")
        old_connected = seen.get("connected")
        old_charging = seen.get("charging")
        seen.update(status=status, connected=connected, charging=charging)

        if connected and not old_connected:
            self._sessions.start(charger_id)
            _LOGGER.info(
                "%s: car connected status=%s -> %s",
                self._label(charger_id),
                old_status or "unknown",
                status,
            )
        elif old_connected and not connected:
            _LOGGER.info(
                "%s: car disconnected status=%s -> %s",
                self._label(charger_id),
                old_status,
                status,
            )
            seen["session_ending"] = True
        if charging and not old_charging:
            _LOGGER.info("%s: charging started", self._label(charger_id))
        elif old_charging and not charging:
            _LOGGER.info("%s: charging stopped status=%s", self._label(charger_id), status)

    def _track_safety(
        self, charger_id: str, failsafe: bool, reasons: list[str], overload: bool
    ) -> None:
        """Log failsafe and sustained overload transitions."""
        seen = self._seen.setdefault(charger_id, {})
        if failsafe and not seen.get("failsafe"):
            _LOGGER.warning(
                "%s: failsafe entered reasons=%s", self._label(charger_id), "; ".join(reasons)
            )
        elif seen.get("failsafe") and not failsafe:
            _LOGGER.info("%s: failsafe left", self._label(charger_id))
        if overload and not seen.get("overload"):
            _LOGGER.warning(
                "%s: sustained overload detected, household above %s of the fuse for more than %s s",
                self._label(charger_id),
                f"{OVERLOAD_FACTOR:.0%}",
                OVERLOAD_DURATION_S,
            )
        elif seen.get("overload") and not overload:
            _LOGGER.info("%s: overload cleared", self._label(charger_id))
        seen.update(failsafe=failsafe, overload=overload)

    def _charger_update_interval(self) -> timedelta:
        return timedelta(seconds=self._settings[SETTING_CHARGER_UPDATE_INTERVAL])

    @callback
    def _schedule_recheck(self, delay_s: float, now: datetime) -> None:
        """Recalculate after delay_s, unless an earlier recalculation is scheduled.

        Used when limits are held back by the update interval, or an overload is
        about to count as sustained, while input sensors might not change.
        """
        when = now + timedelta(seconds=delay_s)
        if self._recheck_cancel is not None and self._recheck_at is not None:
            if self._recheck_at <= when:
                return
            self._recheck_cancel()

        @callback
        def _async_recheck(_now: datetime) -> None:
            self._recheck_cancel = None
            self._recheck_at = None
            self.hass.async_create_task(self.async_request_refresh())

        self._recheck_cancel = async_call_later(self.hass, delay_s, _async_recheck)
        self._recheck_at = when

    async def async_refresh_now(self, charger_id: str) -> None:
        """Recalculate at once, so a smart charging change pauses or resumes the charger now."""
        await self.async_refresh()

    async def async_shutdown(self) -> None:
        """Cancel a scheduled recalculation."""
        if self._recheck_cancel is not None:
            self._recheck_cancel()
            self._recheck_cancel = None
        await super().async_shutdown()

    @callback
    def async_track_inputs(self) -> CALLBACK_TYPE:
        """Recalculate when a household phase sensor or a charger entity changes.

        Returns a function that stops tracking.
        """
        store = self.hass.data[DOMAIN]["store"]
        entity_ids = {
            entity_id
            for household in store.get_households().values()
            for key in HH_PHASE_ENTITIES.values()
            if (entity_id := household.get(key))
        }
        for charger_id, config in store.get_chargers().items():
            entity_ids.update(create_charger(self.hass, charger_id, config).tracked_entity_ids())

        _LOGGER.debug("Tracking %s", sorted(entity_ids))

        @callback
        def _async_input_changed(event: Event[EventStateChangedData]) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(
            self.hass, sorted(entity_ids), _async_input_changed
        )

    def is_active(self, charger_id: str) -> bool:
        """Whether limits are sent to the charger."""
        return self._active.get(charger_id, False)

    def restore_active(self, charger_id: str, active: bool) -> None:
        """Set the active flag from restored state, without touching the charger."""
        if active:
            _LOGGER.info(
                "%s: load balancing active restored on", self._label(charger_id)
            )
        self._active[charger_id] = active

    async def async_set_active(self, charger_id: str, active: bool) -> None:
        """Start or stop sending limits to a charger.

        Stopping sets the charger back to its circuit rated current.
        """
        if active != self._active.get(charger_id, False):
            _LOGGER.info(
                "%s: load balancing active switched %s",
                self._label(charger_id),
                "on" if active else "off",
            )
        self._active[charger_id] = active
        if not active:
            self._senders.pop(charger_id, None)
            config = self.hass.data[DOMAIN]["store"].get_charger(charger_id)
            if config is not None:
                await create_charger(self.hass, charger_id, config).async_release()
        await self.async_request_refresh()

    def _balancer(self, charger_id: str, fuse_a: float) -> SafeLoadBalancer:
        """Return the balancer of a charger; it keeps state between updates."""
        config = BalancerConfig(
            fuse_a=fuse_a,
            safety_margin_a=self._settings[SETTING_SAFETY_MARGIN],
            min_current_a=MIN_CHARGING_CURRENT_A,
            ramp_up_a_per_min=self._settings[SETTING_RAMP_UP],
        )
        balancer = self._balancers.get(charger_id)
        if balancer is None or balancer.config != config:
            balancer = SafeLoadBalancer(config)
            self._balancers[charger_id] = balancer
        return balancer

    async def _async_update_data(self) -> dict[str, Any]:
        """Read household loads and calculate charger targets."""
        store = self.hass.data[DOMAIN]["store"]
        now = dt_util.utcnow()
        stored_households = store.get_households()

        households = {
            household_id: {
                phase: read_current_a(
                    self.hass,
                    household.get(HH_PHASE_ENTITIES[phase]),
                    stale_after=self.stale_after,
                    now=now,
                )
                for phase in PHASES
            }
            for household_id, household in stored_households.items()
        }

        chargers = {}
        for charger_id, config in store.get_chargers().items():
            household_id = config.get(CH_HOUSEHOLD)
            household = stored_households.get(household_id)
            if household is None:
                continue
            chargers[charger_id] = await self._async_update_charger(
                charger_id, config, household, households[household_id], now
            )

        return {"households": households, "chargers": chargers}

    async def _async_update_charger(
        self,
        charger_id: str,
        config: dict,
        household: dict,
        household_loads: dict[str, float | None],
        now: datetime,
    ) -> dict[str, Any]:
        """Calculate targets and mode for one charger."""
        charger = create_charger(
            self.hass, charger_id, config, stale_after=self.stale_after, now=now
        )
        self._track_connection(charger_id, charger)
        phase_map: dict[str, str] = config[CH_PHASE_MAP]  # household phase -> charger phase
        charger_currents = charger.phase_currents()
        # The car cannot draw more than the limit sent: a higher report is old
        sender = self._senders.get(charger_id)
        balancer_currents = cap_at_sent(
            charger_currents, sender.last_sent if sender else None
        )
        fuse_a = float(household[HH_FUSE])
        above_fuse = any(
            v is not None and v > fuse_a - self._settings[SETTING_SAFETY_MARGIN]
            for v in household_loads.values()
        )

        result = self._balancer(charger_id, float(household[HH_FUSE])).calculate(
            {
                phase: PhaseLoad(
                    household_a=household_loads[phase],
                    charger_a=balancer_currents[phase_map[phase]],
                )
                for phase in PHASES
            },
            charger.max_current(),
            now,
        )

        if result.failsafe:
            mode = MODE_FAILSAFE
        elif not charger.is_charging():
            mode = MODE_IDLE
        elif result.limited:
            mode = MODE_LIMITED
        else:
            mode = MODE_CHARGING

        targets_by_charger_phase = {
            phase_map[phase]: target for phase, target in result.targets.items()
        }
        reasons = list(result.reasons)

        # Smart charging pauses the session with the charger's native pause command;
        # load balancing limits are sent as usual. None means no opinion.
        smart = self.hass.data[DOMAIN].get("smart")
        pause = smart is not None and smart.charging_allowed(charger_id) is False
        if pause:
            if mode != MODE_FAILSAFE:
                mode = MODE_SCHEDULED_PAUSE
            reasons.append("smart_charging")
        if smart is not None and smart.is_charge_now(charger_id):
            reasons.append(
                "Charge now: smart charging pauses are skipped until the car is unplugged"
            )

        overload, overload_pending_s = self._overload_detectors.setdefault(
            config[CH_HOUSEHOLD], OverloadDetector()
        ).update(household_loads, float(household[HH_FUSE]), now)
        if overload:
            reasons.append(
                f"Household load above {OVERLOAD_FACTOR:.0%} of the fuse "
                f"for more than {OVERLOAD_DURATION_S} s"
            )
        elif overload_pending_s is not None:
            self._schedule_recheck(overload_pending_s + 0.5, now)

        self._track_safety(charger_id, result.failsafe, list(result.reasons), overload)

        active = self.is_active(charger_id)
        if active:
            if charger.is_connected():
                sender = self._senders.get(charger_id)
                if sender is None:
                    sender = self._senders[charger_id] = LimitSender(
                        self._started_at,
                        self._charger_update_interval(),
                        lambda cid=charger_id: self._label(cid),
                    )
                pending, send_reasons = await sender.async_apply(
                    charger,
                    {p: int(v) for p, v in targets_by_charger_phase.items()},
                    result.failsafe,
                    overload,
                    now,
                    above_fuse,
                )
                reasons += send_reasons
                if pending and (due := sender.seconds_until_due(now)) is not None:
                    self._schedule_recheck(due + 0.5, now)
            else:
                reasons.append("No car connected, limits not sent")

        if smart is not None and smart.paused_loaded:
            pauser = self._pausers.get(charger_id)
            if pauser is None:
                pauser = self._pausers[charger_id] = PauseController(
                    smart.is_paused(charger_id),
                    lambda paused, cid=charger_id: smart.set_paused(cid, paused),
                    lambda cid=charger_id: self._label(cid),
                )
            if (
                due := await pauser.async_apply(
                    charger, pause, charger.is_connected(), active, now
                )
            ) is not None:
                self._schedule_recheck(due + 0.5, now)

        for reason in reasons:
            _LOGGER.debug("Charger %s: %s", charger_id, reason)

        if smart is not None:
            smart.feed_learning(charger_id, now, mode, charger.is_connected())

        seen = self._seen[charger_id]
        if seen.pop("session_ending", False):
            self._sessions.end(charger_id)  # after the EV events of the disconnect tick

        sender = self._senders.get(charger_id)
        return {
            "mode": mode,
            "reasons": reasons,
            "control_active": active,
            "overload": overload,
            "last_sent": sender.last_sent if sender else None,
            "last_sent_at": sender.last_sent_at.isoformat()
            if sender and sender.last_sent_at
            else None,
            **{
                f"target_current_{phase}": targets_by_charger_phase[phase]
                for phase in CHARGER_PHASES
            },
            **{
                f"charger_current_{phase}": charger_currents[phase]
                for phase in CHARGER_PHASES
            },
        }
