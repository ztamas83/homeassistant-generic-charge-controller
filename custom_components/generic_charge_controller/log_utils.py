"""Helpers for readable log lines: subjects are named with a name and their full id."""

from __future__ import annotations

import uuid
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, EV_NAME


def charger_name(hass: HomeAssistant, charger_id: str) -> str:
    """Name of the charger device, resolved like in devices.charger_device_info."""
    device = dr.async_get(hass).async_get(charger_id)
    if device is not None:
        return device.name_by_user or device.name or "Charger"
    return "Charger"


def charger_label(hass: HomeAssistant, charger_id: str) -> str:
    """E.g. Charger "Garage" [cdabed2e...]."""
    return f'Charger "{charger_name(hass, charger_id)}" [{charger_id}]'


def ev_name(hass: HomeAssistant, ev_id: str) -> str:
    """Configured EV name, the id when unknown."""
    try:
        config = hass.data[DOMAIN]["store"].get_evs().get(ev_id)
        name = config.get(EV_NAME) if config else None
    except (KeyError, AttributeError, TypeError):
        name = None
    return name if isinstance(name, str) and name else ev_id


def ev_label(hass: HomeAssistant, ev_id: str) -> str:
    """E.g. EV "Hyundai" [ev_id]."""
    return f'EV "{ev_name(hass, ev_id)}" [{ev_id}]'


class PlugSessions:
    """Short id per charger for the current plug session (car connected)."""

    def __init__(self) -> None:
        self._ids: dict[str, str] = {}

    def start(self, charger_id: str) -> str:
        session = self._ids[charger_id] = uuid.uuid4().hex[:8]
        return session

    def end(self, charger_id: str) -> None:
        self._ids.pop(charger_id, None)

    def get(self, charger_id: str) -> str | None:
        return self._ids.get(charger_id)


def plug_sessions(hass: HomeAssistant) -> PlugSessions:
    """The plug sessions shared by the coordinator and the smart charging manager."""
    data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    sessions = data.get("plug_sessions")
    if sessions is None:
        sessions = data["plug_sessions"] = PlugSessions()
    return sessions


def with_session(label: str, session: str | None) -> str:
    """Append session=<id> to a label when a plug session is active."""
    return f"{label} session={session}" if session else label
