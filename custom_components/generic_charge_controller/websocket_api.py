"""WebSocket API for Charge Controller."""

from __future__ import annotations

import inspect
import logging
import re
import uuid
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    CH_HOUSEHOLD,
    CH_PHASE_MAP,
    CH_TYPE,
    CHARGER_PHASES,
    CHARGER_TYPES,
    DOMAIN,
    EV_BATTERY_KWH,
    EV_BATTERY_KWH_RANGE,
    EV_CHARGER_ID,
    EV_DEFAULT_FALLBACK_POWER_KW,
    EV_DEFAULT_MAX_BLOCKS,
    EV_DEFAULT_MODEL,
    EV_ENTITY_DOMAINS,
    EV_FALLBACK_POWER_KW,
    EV_FALLBACK_POWER_KW_RANGE,
    EV_MAX_BLOCKS,
    EV_MAX_BLOCKS_RANGE,
    EV_MODEL,
    EV_MODELS,
    EV_NAME,
    EV_POWER_ENTITY,
    EV_READY_BY,
    EV_PLUGGED_ENTITY,
    EV_SOC_ENTITY,
    EV_TARGET_SOC_ENTITY,
    FUSE_MAX_A,
    HH_PRICE_AREA,
    HH_PRICE_CONFIG_ENTRY,
    PRICE_AREAS,
    FUSE_MIN_A,
    HH_FUSE,
    HH_NAME,
    HH_PHASE_ENTITIES,
    PHASES,
    SETTINGS_RANGES,
)
from .easee.discovery import async_discover_easee_chargers
from .unique_ids import (
    CHARGE_NOW_BUTTON_KEY,
    CHARGER_DATA_KEYS,
    CONTROL_SWITCH_KEY,
    charger_unique_id,
    ev_unique_id,
    household_load_unique_id,
)

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection
    from .store import ChargeControllerStore

_LOGGER = logging.getLogger(__name__)

ERR_HOUSEHOLD_IN_USE = "household_in_use"
ERR_RELEASE_FAILED = "release_failed"
ERR_NOT_LOADED = "not_loaded"

_READY_BY_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _unique_charger_phases(value: dict) -> dict:
    """Ensure no charger phase is mapped to more than one household phase."""
    if len(set(value.values())) != len(value):
        raise vol.Invalid("Each charger phase can only be mapped once")
    return value


HOUSEHOLD_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(HH_NAME): vol.All(str, vol.Strip, vol.Length(min=1, max=64)),
        vol.Required(HH_FUSE): vol.All(
            vol.Coerce(int), vol.Range(min=FUSE_MIN_A, max=FUSE_MAX_A)
        ),
        **{
            vol.Required(key): cv.entity_domain("sensor")
            for key in HH_PHASE_ENTITIES.values()
        },
        vol.Optional(HH_PRICE_CONFIG_ENTRY): vol.Any(None, str),
        vol.Optional(HH_PRICE_AREA): vol.Any(None, vol.In(PRICE_AREAS)),
    }
)

CHARGER_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(CH_TYPE): vol.In(CHARGER_TYPES),
        vol.Required(CH_HOUSEHOLD): str,
        vol.Required(CH_PHASE_MAP): vol.All(
            vol.Schema({vol.Required(p): vol.In(CHARGER_PHASES) for p in PHASES}),
            _unique_charger_phases,
        ),
    }
)

EV_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(EV_NAME): vol.All(str, vol.Strip, vol.Length(min=1, max=64)),
        vol.Required(EV_CHARGER_ID): str,
        vol.Required(EV_BATTERY_KWH): vol.All(
            vol.Coerce(float), vol.Range(min=EV_BATTERY_KWH_RANGE[0], max=EV_BATTERY_KWH_RANGE[1])
        ),
        vol.Optional(EV_SOC_ENTITY): vol.Any(None, cv.entity_id),
        vol.Optional(EV_TARGET_SOC_ENTITY): vol.Any(None, cv.entity_id),
        vol.Optional(EV_PLUGGED_ENTITY): vol.Any(None, cv.entity_id),
        vol.Required(EV_POWER_ENTITY): cv.entity_id,
        vol.Optional(EV_FALLBACK_POWER_KW, default=EV_DEFAULT_FALLBACK_POWER_KW): vol.All(
            vol.Coerce(float),
            vol.Range(min=EV_FALLBACK_POWER_KW_RANGE[0], max=EV_FALLBACK_POWER_KW_RANGE[1]),
        ),
        vol.Optional(EV_MAX_BLOCKS, default=EV_DEFAULT_MAX_BLOCKS): vol.All(
            vol.Coerce(int), vol.Range(min=EV_MAX_BLOCKS_RANGE[0], max=EV_MAX_BLOCKS_RANGE[1])
        ),
        vol.Optional(EV_READY_BY): vol.Any(None, vol.All(str, vol.Match(_READY_BY_RE))),
        vol.Optional(EV_MODEL, default=EV_DEFAULT_MODEL): vol.In(EV_MODELS),
    }
)

SETTINGS_SCHEMA = vol.Schema(
    {
        vol.Optional(key): vol.All(vol.Coerce(int), vol.Range(min=minimum, max=maximum))
        for key, (_, minimum, maximum) in SETTINGS_RANGES.items()
    }
)


def _get_store(hass: HomeAssistant) -> ChargeControllerStore:
    return hass.data[DOMAIN]["store"]


@callback
def _async_reload_entries(hass: HomeAssistant) -> None:
    """Reload config entries so entities follow the stored configuration."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        hass.config_entries.async_schedule_reload(entry.entry_id)


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register WebSocket commands."""
    _LOGGER.info("Registering Charge Controller WebSocket commands")
    websocket_api.async_register_command(hass, websocket_discover_chargers)
    websocket_api.async_register_command(hass, websocket_get_chargers)
    websocket_api.async_register_command(hass, websocket_save_charger)
    websocket_api.async_register_command(hass, websocket_delete_charger)

    websocket_api.async_register_command(hass, websocket_get_households)
    websocket_api.async_register_command(hass, websocket_save_household)
    websocket_api.async_register_command(hass, websocket_delete_household)

    websocket_api.async_register_command(hass, websocket_get_evs)
    websocket_api.async_register_command(hass, websocket_save_ev)
    websocket_api.async_register_command(hass, websocket_delete_ev)
    websocket_api.async_register_command(hass, websocket_ev_plan)
    websocket_api.async_register_command(hass, websocket_ev_learning_reset)

    websocket_api.async_register_command(hass, websocket_get_settings)
    websocket_api.async_register_command(hass, websocket_save_settings)

    websocket_api.async_register_command(hass, websocket_get_entities)


# Charger commands
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/chargers/discover",
    }
)
@callback
def websocket_discover_chargers(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return chargers found in HA that can be controlled."""
    connection.send_result(msg["id"], async_discover_easee_chargers(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/chargers/get",
    }
)
@callback
def websocket_get_chargers(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return all configured chargers."""
    connection.send_result(msg["id"], _get_store(hass).get_chargers())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/chargers/save",
        vol.Required("charger_id"): str,
        vol.Required("config"): CHARGER_CONFIG_SCHEMA,
    }
)
@websocket_api.async_response
async def websocket_save_charger(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Save charger configuration. The charger id is the HA device id."""
    store = _get_store(hass)
    config = msg["config"]

    if dr.async_get(hass).async_get(msg["charger_id"]) is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Charger device not found"
        )
        return
    if store.get_household(config[CH_HOUSEHOLD]) is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Household not found"
        )
        return

    charger = await store.async_save_charger(msg["charger_id"], config)
    _async_reload_entries(hass)
    connection.send_result(msg["id"], charger)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/chargers/delete",
        vol.Required("charger_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_charger(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Delete a charger configuration, releasing its limits if they are controlled."""
    charger_id = msg["charger_id"]
    coordinator = hass.data[DOMAIN].get("coordinator")
    if coordinator is not None and coordinator.is_active(charger_id):
        try:
            await coordinator.async_set_active(charger_id, False)
        except HomeAssistantError as err:
            connection.send_error(
                msg["id"],
                ERR_RELEASE_FAILED,
                f"Could not remove the limits from the charger: {err}",
            )
            return

    await _get_store(hass).async_delete_charger(charger_id)
    _async_reload_entries(hass)
    connection.send_result(msg["id"], {"success": True})


# Household commands
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/households/get",
    }
)
@callback
def websocket_get_households(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return all configured households."""
    connection.send_result(msg["id"], _get_store(hass).get_households())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/households/save",
        vol.Optional("household_id"): str,
        vol.Required("config"): HOUSEHOLD_CONFIG_SCHEMA,
    }
)
@websocket_api.async_response
async def websocket_save_household(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Create a household, or update it when household_id is given."""
    store = _get_store(hass)
    household_id = msg.get("household_id")

    if household_id is None:
        household_id = uuid.uuid4().hex
    elif store.get_household(household_id) is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Household not found"
        )
        return

    household = await store.async_save_household(household_id, msg["config"])
    _async_reload_entries(hass)
    connection.send_result(msg["id"], household)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/households/delete",
        vol.Required("household_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_household(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Delete a household configuration, unless a charger still uses it."""
    store = _get_store(hass)
    household_id = msg["household_id"]

    users = [
        charger_id
        for charger_id, charger in store.get_chargers().items()
        if charger.get(CH_HOUSEHOLD) == household_id
    ]
    if users:
        connection.send_error(
            msg["id"],
            ERR_HOUSEHOLD_IN_USE,
            "Household is used by a charger, remove the charger configuration first",
        )
        return

    await store.async_delete_household(household_id)
    _async_reload_entries(hass)
    connection.send_result(msg["id"], {"success": True})


# EV commands
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/evs/get"})
@callback
def websocket_get_evs(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return all configured EVs."""
    connection.send_result(msg["id"], _get_store(hass).get_evs())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/evs/save",
        vol.Optional("ev_id"): str,
        vol.Required("config"): EV_CONFIG_SCHEMA,
    }
)
@websocket_api.async_response
async def websocket_save_ev(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Create an EV, or update it when ev_id is given."""
    store = _get_store(hass)
    ev_id = msg.get("ev_id")
    config = msg["config"]

    if store.get_charger(config[EV_CHARGER_ID]) is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Charger not found"
        )
        return

    if ev_id is None:
        ev_id = uuid.uuid4().hex
    elif store.get_ev(ev_id) is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "EV not found")
        return

    await store.async_save_ev(ev_id, config)
    _async_reload_entries(hass)
    connection.send_result(msg["id"], {"ev_id": ev_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/evs/delete",
        vol.Required("ev_id"): str,
    }
)
@websocket_api.async_response
async def websocket_delete_ev(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Delete an EV configuration."""
    await _get_store(hass).async_delete_ev(msg["ev_id"])
    _async_reload_entries(hass)
    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/evs/plan",
        vol.Required("ev_id"): str,
    }
)
@websocket_api.async_response
async def websocket_ev_plan(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return the charge plan info of an EV."""
    manager = hass.data.get(DOMAIN, {}).get("smart")
    if manager is None:
        connection.send_error(msg["id"], ERR_NOT_LOADED, "Smart charging not loaded")
        return
    connection.send_result(msg["id"], await manager.async_get_plan_info(msg["ev_id"]))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/evs/learning/reset",
        vol.Required("ev_id"): str,
    }
)
@websocket_api.async_response
async def websocket_ev_learning_reset(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Reset the learned charging data of an EV."""
    learning = hass.data.get(DOMAIN, {}).get("learning")
    if learning is None:
        connection.send_error(msg["id"], ERR_NOT_LOADED, "Learning not loaded")
        return
    result = learning.reset(msg["ev_id"])
    if inspect.isawaitable(result):
        await result
    connection.send_result(msg["id"], {"success": True})


# Settings commands
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/settings/get",
    }
)
@callback
def websocket_get_settings(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Get global settings."""
    connection.send_result(msg["id"], _get_store(hass).get_settings())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/settings/save",
        vol.Required("changes"): SETTINGS_SCHEMA,
    }
)
@websocket_api.async_response
async def websocket_save_settings(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Save global settings and reload so they take effect."""
    settings = await _get_store(hass).async_save_settings(msg["changes"])
    _async_reload_entries(hass)
    connection.send_result(msg["id"], settings)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/entities",
    }
)
@callback
def websocket_get_entities(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict,
) -> None:
    """Return entity ids of the sensors per household and charger.

    Values are keyed like the coordinator data (e.g. "target_current_P1", "mode",
    "L1"), plus "control_switch" and "charge_now_button" per charger. Unregistered entities are left out.
    """
    store = _get_store(hass)
    ent_reg = er.async_get(hass)

    def lookup(keys_to_unique_ids: dict[str, str], domain: str = "sensor") -> dict[str, str]:
        result = {}
        for key, unique_id in keys_to_unique_ids.items():
            if entity_id := ent_reg.async_get_entity_id(domain, DOMAIN, unique_id):
                result[key] = entity_id
        return result

    connection.send_result(
        msg["id"],
        {
            "households": {
                household_id: lookup(
                    {p: household_load_unique_id(household_id, p) for p in PHASES}
                )
                for household_id in store.get_households()
            },
            "chargers": {
                charger_id: {
                    **lookup({k: charger_unique_id(charger_id, k) for k in CHARGER_DATA_KEYS}),
                    **lookup(
                        {"control_switch": charger_unique_id(charger_id, CONTROL_SWITCH_KEY)},
                        domain="switch",
                    ),
                    **lookup(
                        {"charge_now_button": charger_unique_id(charger_id, CHARGE_NOW_BUTTON_KEY)},
                        domain="button",
                    ),
                }
                for charger_id in store.get_chargers()
            },
            "evs": {
                ev_id: {
                    key: entity_id
                    for key, domain in EV_ENTITY_DOMAINS.items()
                    if (
                        entity_id := ent_reg.async_get_entity_id(
                            domain, DOMAIN, ev_unique_id(ev_id, key)
                        )
                    )
                }
                for ev_id in store.get_evs()
            },
        },
    )
