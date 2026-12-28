"""Button platform for the LocalShift integration.

Provides utility buttons:
- Update Forecast
- Reset Learning Data

Issue #382: Mode control buttons removed - replaced by select entity.
"""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    BUTTON_ICONS,
    BUTTON_NAMES,
    BUTTON_RESET_LEARNING,
    BUTTON_UPDATE_FORECAST,
    DOMAIN,
)
from .coordinator import LocalShiftCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up LocalShift button entities."""
    coordinator: LocalShiftCoordinator = entry.runtime_data

    entities = [
        UpdateForecastButton(coordinator, entry),
        ResetLearningDataButton(coordinator, entry),
    ]

    _LOGGER.info("Setting up %d LocalShift button entities", len(entities))
    for entity in entities:
        _LOGGER.debug("Registering button entity: %s", entity.unique_id)

    async_add_entities(entities)


class LocalShiftButtonBase(ButtonEntity):
    """Base class for utility buttons."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: LocalShiftCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        """Initialise the button."""
        self.coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"localshift_{key}"
        self._attr_name = BUTTON_NAMES[key]
        self._attr_icon = BUTTON_ICONS[key]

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


class UpdateForecastButton(LocalShiftButtonBase):
    """Re-read the load history and update the forecast."""

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, BUTTON_UPDATE_FORECAST)

    async def async_press(self) -> None:
        """Handle button press."""
        # Re-read the load history first, so the plan below is built on it
        refreshed = await self.coordinator.async_refresh_historical_cache()

        # Trigger coordinator refresh to regenerate forecast
        await self.coordinator.async_evaluate_state_machine()

        if not refreshed:
            raise HomeAssistantError(
                "Forecast updated, but the load history could not be re-read. "
                + (
                    "The earlier load profile is still in use."
                    if self.coordinator.has_load_history
                    else "There is no load profile yet, so the forecast uses live load."
                )
            )

        if self.coordinator._notification_service is not None:
            await (
                self.coordinator._notification_service.send_manual_action_notification(
                    "Forecast Update", self.coordinator.data
                )
            )


class ResetLearningDataButton(LocalShiftButtonBase):
    """Clear the decision-telemetry record set and start fresh.

    Drops the decision records, the published status, and the weather
    correlation history. Nothing consumes these to change behaviour — see
    learning/telemetry.py — so this only discards accumulated observations.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, BUTTON_RESET_LEARNING)

    async def async_press(self) -> None:
        """Handle button press - reset all learning data."""
        _LOGGER.info("Resetting decision telemetry")

        # Clear decision tracker data
        tracker = getattr(self.coordinator, "decision_tracker", None)
        if tracker is not None:
            tracker._pending_decisions.clear()
            tracker._completed_decisions.clear()
            await tracker.async_save()

        coordinator_dict = getattr(self.coordinator, "__dict__", {})
        computation_engine = coordinator_dict.get("_computation_engine")
        weather_correlation = None
        if computation_engine is not None:
            if hasattr(type(computation_engine), "weather_correlation"):
                weather_correlation = getattr(
                    computation_engine, "weather_correlation", None
                )
            if weather_correlation is None:
                weather_correlation = getattr(
                    computation_engine, "_weather_correlation", None
                )
        if weather_correlation is not None:
            await weather_correlation.async_reset()

        # Reset learning status
        self.coordinator.data.learning_status = "observing"

        # Clear recent decision log
        self.coordinator.data.recent_decision_log.clear()

        # Reset performance metrics to defaults
        from .coordinator import PerformanceMetrics

        self.coordinator.data.performance_metrics = PerformanceMetrics()

        _LOGGER.info("Decision telemetry reset complete")

        if self.coordinator._notification_service is not None:
            await (
                self.coordinator._notification_service.send_manual_action_notification(
                    "Reset Learning Data", self.coordinator.data
                )
            )
