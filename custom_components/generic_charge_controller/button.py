"""Buttons per EV."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .devices import charger_device_info
from .ev_entity import EvEntity
from .smart.manager import SmartChargingManager
from .unique_ids import CHARGE_NOW_BUTTON_KEY, charger_unique_id


class StartChargingButton(EvEntity, ButtonEntity):
    """Charge now: turns smart charging off and releases the charger."""

    _key = "start_charging"
    _attr_icon = "mdi:lightning-bolt"

    async def async_press(self) -> None:
        await self._manager.async_start_charging(self._ev_id)


class ChargerChargeNowButton(ButtonEntity):
    """Charge now for a charger: overrides smart charging pauses until the car is unplugged."""

    _attr_has_entity_name = True
    _attr_translation_key = "charger_charge_now"
    _attr_icon = "mdi:lightning-bolt"

    def __init__(self, hass: HomeAssistant, manager: SmartChargingManager, charger_id: str) -> None:
        self._manager = manager
        self._charger_id = charger_id
        self._attr_unique_id = charger_unique_id(charger_id, CHARGE_NOW_BUTTON_KEY)
        self._attr_device_info = charger_device_info(hass, charger_id)

    async def async_press(self) -> None:
        await self._manager.async_charge_now(self._charger_id)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager: SmartChargingManager = hass.data[DOMAIN]["smart"]
    async_add_entities(StartChargingButton(manager, ev_id) for ev_id in manager.ev_ids())
    store = hass.data[DOMAIN]["store"]
    async_add_entities(
        ChargerChargeNowButton(hass, manager, charger_id) for charger_id in store.get_chargers()
    )
