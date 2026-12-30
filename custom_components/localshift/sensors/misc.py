from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .base import LocalShiftSensorBase

if TYPE_CHECKING:
    pass


class ExcessSolarSensor(LocalShiftSensorBase):
    _attr_unique_id = "localshift_excess_solar_kwh"
    _attr_name = "Excess Solar"
    _attr_icon = "mdi:solar-power"
    _attr_native_unit_of_measurement = "kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def _update_from_coordinator(self) -> None:
        self._attr_native_value = round(
            self.coordinator.data.excess_until_battery_full_kwh, 2
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        return {
            "excess_current_hour_kwh": round(d.excess_solar_current_hour_kwh, 2),
            "excess_next_2h_kwh": round(d.excess_solar_next_2h_kwh, 2),
            "excess_next_4h_kwh": round(d.excess_solar_next_4h_kwh, 2),
            "excess_until_battery_full_kwh": round(d.excess_until_battery_full_kwh, 2),
            "excess_until_negative_fit_kwh": round(d.excess_until_negative_fit_kwh, 2),
            "time_until_battery_full_minutes": d.time_until_battery_full_minutes,
            "negative_fit_window_start": (
                d.negative_fit_window_start.isoformat()
                if d.negative_fit_window_start
                else None
            ),
            "negative_fit_window_duration_minutes": d.negative_fit_window_duration_minutes,
            "can_add_load_now": d.can_add_load_now,
            "safe_additional_load_kw": round(d.safe_additional_load_kw, 1),
            "forecast_confidence": d.load_shift_confidence,
            "current_excess_rate_kw": round(d.current_excess_rate_kw, 2),
        }


class LoadShiftSignalSensor(LocalShiftSensorBase, RestoreEntity):
    _attr_unique_id = "localshift_load_shift_signal"
    _attr_name = "Load Shift Signal"
    _attr_icon = "mdi:transfer"

    async def async_added_to_hass(self) -> None:
        """Restore an in-window REDUCE_LOAD latch across a restart (#1390).

        The latch lives in memory; without this a restart inside the window ends
        the reduction early and a consumer's back-off flaps back.
        """
        await RestoreEntity.async_added_to_hass(self)
        await super().async_added_to_hass()
        data = self.coordinator.data
        last = await self.async_get_last_state()
        if last is None or data.load_shift_reduce_latched_until is not None:
            return
        until = dt_util.parse_datetime(str(last.attributes.get("reduce_latched_until")))
        if until is not None and until > dt_util.now():
            data.load_shift_reduce_latched_until = until
            self._update_from_coordinator()

    def _update_from_coordinator(self) -> None:
        self._attr_native_value = self.coordinator.data.load_shift_signal

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        return {
            "recommended_additional_kw": round(d.load_shift_recommended_kw, 1),
            "recommended_duration_minutes": d.load_shift_recommended_duration_minutes,
            "signal_reason": d.load_shift_reason,
            "window_spare_kwh": d.load_shift_window_spare_kwh,
            "window_battery_empty_at": (
                d.load_shift_window_battery_empty_at.isoformat()
                if d.load_shift_window_battery_empty_at
                else None
            ),
            "window_plan_import_kwh": d.load_shift_window_plan_import_kwh,
            "reduce_latched_until": (
                d.load_shift_reduce_latched_until.isoformat()
                if d.load_shift_reduce_latched_until
                else None
            ),
            "signal_confidence": d.load_shift_confidence,
            "current_excess_rate_kw": round(d.current_excess_rate_kw, 2),
            "grid_charge_risk": d.grid_charge_risk,
            "safe_additional_load_kw": round(d.safe_additional_load_kw, 1),
        }

    @property
    def icon(self) -> str:
        signal = self._attr_native_value
        if signal == "INCREASE_LOAD":
            return "mdi:arrow-up-bold"
        elif signal == "REDUCE_LOAD":
            return "mdi:arrow-down-bold"
        elif signal == "MAINTAIN_LOAD":
            return "mdi:check-circle"
        else:
            return "mdi:pause-circle"
