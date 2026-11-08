"""Tommatech Local (PI30 over EyBond WiFi collector)."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (
    BATTERY_TRACKING_ENTITIES, CONF_DEVADDR, CONF_HOST, DEFAULT_DEVADDR, DOMAIN,
    USABLE_SOC_ENTITIES,
)
from .coordinator import (
    InverterCoordinator, battery_tracking_enabled, usable_soc_enabled,
)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SELECT]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = InverterCoordinator(
        hass,
        host=entry.data[CONF_HOST],
        devaddr=entry.data.get(CONF_DEVADDR, DEFAULT_DEVADDR),
        entry_id=entry.entry_id,
        options=entry.options,
    )
    await coordinator.async_start()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    if not coordinator.battery_tracking:
        _remove_entities(hass, entry, BATTERY_TRACKING_ENTITIES)
    if not coordinator.usable_soc_enabled:
        _remove_entities(hass, entry, USABLE_SOC_ENTITIES)
    entry.async_on_unload(entry.add_update_listener(async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply changed options without tearing down the collector session.

    Except the battery tracking switch, and setting or clearing the bank
    temperature sensor: those change which entities exist, and only a reload
    can do that.
    """
    coordinator: InverterCoordinator = hass.data[DOMAIN][entry.entry_id]
    if (
        battery_tracking_enabled(entry.options) != coordinator.battery_tracking
        or usable_soc_enabled(entry.options) != coordinator.usable_soc_enabled
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    coordinator.apply_options(entry.options)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator: InverterCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_stop()
    return unloaded


def _remove_entities(
    hass: HomeAssistant, entry: ConfigEntry, keys_by_platform: dict[str, tuple[str, ...]]
) -> None:
    """Drop entities from the registry while the option behind them is off.

    Left in place they would sit there permanently unavailable. Turning the
    option back on recreates them.
    """
    registry = er.async_get(hass)
    for platform, keys in keys_by_platform.items():
        for key in keys:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, f"{entry.entry_id}_{key}"
            )
            if entity_id:
                registry.async_remove(entity_id)
