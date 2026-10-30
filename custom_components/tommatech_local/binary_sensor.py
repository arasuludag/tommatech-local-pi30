"""Connectivity, charging-state, and fault binary sensors."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass, BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BATTERY_TRACKING_ENTITIES, DOMAIN
from .coordinator import warnings_excluding_informational
from .entity import InverterEntity

DIAG = EntityCategory.DIAGNOSTIC


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            add_entities: AddEntitiesCallback) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    eid = entry.entry_id
    entities: list[BinarySensorEntity] = [
        InverterOnline(coordinator, eid),
        InverterFault(coordinator, eid),
        StatusBit(coordinator, eid, "load_on", "Load On", icon="mdi:power-plug"),
        StatusBit(coordinator, eid, "charging", "Charging",
                  device_class=BinarySensorDeviceClass.BATTERY_CHARGING),
        StatusBit(coordinator, eid, "scc_charging", "Solar Charging", icon="mdi:solar-power"),
        StatusBit(coordinator, eid, "ac_charging", "AC Charging", icon="mdi:transmission-tower",
                  enabled_default=False),
        BatteryFlag(coordinator, eid, "absorption_complete_today",
                    "Absorption Complete Today", icon="mdi:battery-check"),
        BatteryFlag(coordinator, eid, "voltage_pinned", "Battery Voltage Pinned",
                    icon="mdi:arrow-collapse-up"),
    ]
    if not coordinator.battery_tracking:
        untracked = {f"{eid}_{k}" for k in BATTERY_TRACKING_ENTITIES["binary_sensor"]}
        entities = [e for e in entities if e.unique_id not in untracked]
    add_entities(entities)


class InverterOnline(InverterEntity, BinarySensorEntity):
    _attr_name = "Online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator, entry_id) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_online"

    @property
    def available(self) -> bool:  # meaningful even while disconnected
        return True

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.get("connected", False)


class InverterFault(InverterEntity, BinarySensorEntity):
    """On when any non-informational warning/fault bit is set.

    'Line fail' is excluded — on an off-grid site absent AC input is the
    permanent normal condition, not a fault. Grid-tied sites should watch
    operating mode or grid voltage for outages instead.
    """

    _attr_name = "Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = DIAG

    def __init__(self, coordinator, entry_id) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_fault"

    @property
    def is_on(self):
        warnings = self.coordinator.data.get("WARNINGS")
        if warnings is None:
            return None
        return len(warnings_excluding_informational(warnings)) > 0

    @property
    def extra_state_attributes(self):
        return {
            "active": self.coordinator.data.get("WARNINGS"),
            "raw_qpiws": self.coordinator.data.get("WARN_RAW"),
        }


class StatusBit(InverterEntity, BinarySensorEntity):
    def __init__(self, coordinator, entry_id, bit_key, name,
                 device_class=None, icon=None, enabled_default=True) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{bit_key}"
        self._attr_name = name
        self._attr_device_class = device_class
        self._attr_icon = icon
        self._attr_entity_registry_enabled_default = enabled_default
        self._bit_key = bit_key

    @property
    def is_on(self):
        bits = self.coordinator.data.get("GS", {}).get("status_bits")
        if not bits:
            return None
        return bits.get(self._bit_key)


class BatteryFlag(InverterEntity, BinarySensorEntity):
    """Boolean read straight off the charge tracker (see battery.py).

    `absorption_complete_today` is the daily health marker — the bank has had
    its absorption today, either by holding tail current (which also re-zeroes
    the SOC counter) or by accumulating `absorption_satisfied_s` at the
    setpoint (which does not). `voltage_pinned` is the surplus signal:
    the bank is sitting on a CV plateau, so it is voltage-limited rather than
    current-limited and the MPPT is throttling.
    """

    def __init__(self, coordinator, entry_id, attribute, name, icon=None) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{attribute}"
        self._attr_name = name
        self._attr_icon = icon
        self._attribute = attribute

    @property
    def is_on(self):
        return getattr(self.coordinator.battery, self._attribute)
