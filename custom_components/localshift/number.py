"""Number platform for the LocalShift integration.

Provides user-configurable thresholds as NumberEntity instances.
These replace the YAML input_number entities and are backed by
config entry options for persistence.
"""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_AWAY_RESERVE,
    CONF_BATTERY_TARGET,
    CONF_CHARGE_TAPER_MIN_FACTOR,
    CONF_CHARGE_TAPER_START_PCT,
    CONF_CHEAP_PRICE_PERCENTILE,
    CONF_LOAD_SHIFT_MARGIN,
    CONF_MAX_PRECHARGE_PRICE,
    CONF_MIN_CYCLE_SAVING,
    CONF_MIN_HOLD_SAVING,
    CONF_MINIMUM_TARGET_SOC,
    CONF_PRECHARGE_RUNWAY_MARGIN_MIN,
    CONF_STALE_SOLAR_CONFIDENCE_CEILING,
    CONF_SWITCHING_PENALTY,
    CONF_SWITCHING_PENALTY_PER_KWH,
    CONF_TARGET_PENALTY,
    DEFAULT_AWAY_RESERVE,
    DEFAULT_BATTERY_TARGET,
    DEFAULT_CHARGE_TAPER_MIN_FACTOR,
    DEFAULT_CHARGE_TAPER_START_PCT,
    DEFAULT_CHEAP_PRICE_PERCENTILE,
    DEFAULT_LOAD_SHIFT_MARGIN,
    DEFAULT_MAX_PRECHARGE_PRICE,
    DEFAULT_MIN_CYCLE_SAVING,
    DEFAULT_MIN_HOLD_SAVING,
    DEFAULT_MINIMUM_TARGET_SOC,
    DEFAULT_PRECHARGE_RUNWAY_MARGIN_MIN,
    DEFAULT_STALE_SOLAR_CONFIDENCE_CEILING,
    DEFAULT_SWITCHING_PENALTY,
    DEFAULT_SWITCHING_PENALTY_PER_KWH,
    DEFAULT_TARGET_PENALTY,
    DOMAIN,
    THRESHOLD_RANGES,
)
from .coordinator import LocalShiftCoordinator

# Map of (config_key, name, default) for each number entity
# Simplified per Issue #214 - removed rarely-tuned parameters with sensible defaults
NUMBER_DEFINITIONS: list[tuple[str, str, float]] = [
    (
        CONF_CHEAP_PRICE_PERCENTILE,
        "Cheap Price Percentile",
        DEFAULT_CHEAP_PRICE_PERCENTILE,
    ),
    (CONF_MAX_PRECHARGE_PRICE, "Max Pre-charge Price", DEFAULT_MAX_PRECHARGE_PRICE),
    (
        CONF_MIN_CYCLE_SAVING,
        "Min Cycle Saving",
        DEFAULT_MIN_CYCLE_SAVING,
    ),
    (
        CONF_MIN_HOLD_SAVING,
        "Min Hold Saving",
        DEFAULT_MIN_HOLD_SAVING,
    ),
    (CONF_BATTERY_TARGET, "Battery Target", DEFAULT_BATTERY_TARGET),
    (
        CONF_MINIMUM_TARGET_SOC,
        "Minimum Target SOC",
        DEFAULT_MINIMUM_TARGET_SOC,
    ),
    (CONF_TARGET_PENALTY, "Target Shortfall Penalty", DEFAULT_TARGET_PENALTY),
    (
        CONF_STALE_SOLAR_CONFIDENCE_CEILING,
        "Stale Solar Confidence Ceiling",
        DEFAULT_STALE_SOLAR_CONFIDENCE_CEILING,
    ),
    (CONF_SWITCHING_PENALTY, "Switching Penalty", DEFAULT_SWITCHING_PENALTY),
    (
        CONF_SWITCHING_PENALTY_PER_KWH,
        "Switching Penalty Per kWh",
        DEFAULT_SWITCHING_PENALTY_PER_KWH,
    ),
    (
        CONF_PRECHARGE_RUNWAY_MARGIN_MIN,
        "Pre-charge Runway Margin",
        DEFAULT_PRECHARGE_RUNWAY_MARGIN_MIN,
    ),
    (
        CONF_CHARGE_TAPER_START_PCT,
        "Charge Taper Start",
        DEFAULT_CHARGE_TAPER_START_PCT,
    ),
    (
        CONF_CHARGE_TAPER_MIN_FACTOR,
        "Charge Taper Min Factor",
        DEFAULT_CHARGE_TAPER_MIN_FACTOR,
    ),
    (
        CONF_LOAD_SHIFT_MARGIN,
        "Load Shift Window Margin",
        DEFAULT_LOAD_SHIFT_MARGIN,
    ),
    (CONF_AWAY_RESERVE, "Away Reserve", DEFAULT_AWAY_RESERVE),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up LocalShift number entities."""
    coordinator: LocalShiftCoordinator = entry.runtime_data

    entities = [
        LocalShiftNumber(coordinator, entry, conf_key, name, default)
        for conf_key, name, default in NUMBER_DEFINITIONS
    ]

    async_add_entities(entities)


class LocalShiftNumber(NumberEntity):
    """A user-configurable threshold backed by config entry options."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: LocalShiftCoordinator,
        entry: ConfigEntry,
        conf_key: str,
        name: str,
        default: float,
    ) -> None:
        """Initialise the number entity."""
        self.coordinator = coordinator
        self._entry = entry
        self._conf_key = conf_key
        self._default = default

        spec = THRESHOLD_RANGES[conf_key]
        self._attr_unique_id = f"localshift_{conf_key}"
        self._attr_name = name
        self._attr_icon = spec["icon"]
        self._attr_native_min_value = spec["min"]
        self._attr_native_max_value = spec["max"]
        self._attr_native_step = spec["step"]
        self._attr_native_unit_of_measurement = spec["unit"]
        self._attr_mode = NumberMode.SLIDER

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information to link all entities under one device."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.entry_id)},
            name="LocalShift",
            manufacturer="Custom",
            model="Solar Battery Automation",
            sw_version="0.0.2",
        )

    @property
    def native_value(self) -> float:
        """Return the current value from options."""
        return self._entry.options.get(self._conf_key, self._default)

    async def async_set_native_value(self, value: float) -> None:
        """Update the value in config entry options and trigger re-evaluation."""
        new_options = {**self._entry.options, self._conf_key: value}
        self.hass.config_entries.async_update_entry(self._entry, options=new_options)
        self.async_write_ha_state()

        # Persisting the option above fires the entry update listener
        # (_async_options_updated in __init__.py), which is the single
        # recompute trigger for entity writes (issue #975) — do not also
        # call async_recompute_and_evaluate() here, or the decision
        # fingerprint gets invalidated twice per write.
