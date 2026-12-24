"""Demand peak sensor (issue #1419): this month's costliest half-hour so far.

Read-only. It runs on its own once-a-minute timer and takes no part in the
coordinator tick, so nothing here can reach planning or battery commands. The
calculation is in ``utils/demand_peak.py``.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_BILLING_RESET_DAY,
    CONF_DEMAND_RATE,
    CONF_DEMAND_WINDOW_END,
    CONF_DEMAND_WINDOW_START,
    CONF_GRID_IMPORT_METER,
    DEFAULT_BILLING_RESET_DAY,
    DEFAULT_DEMAND_WINDOW_END,
    DEFAULT_DEMAND_WINDOW_START,
)
from ..engine.slot_schedule import find_current_entry
from ..utils.demand_peak import DemandPeakTracker
from .base import LocalShiftSensorBase

_LOGGER = logging.getLogger(__name__)

_TICK = timedelta(minutes=1)
_SAVE_DELAY = 30
_KWH_PER_UNIT = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}


class DemandPeakSensor(LocalShiftSensorBase):
    """State: average kW of the highest demand-window half-hour of the bill."""

    _attr_unique_id = "localshift_demand_peak"
    _attr_name = "Demand Peak"
    _attr_icon = "mdi:transmission-tower-import"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = "kW"
    _attr_suggested_display_precision = 2
    _attr_should_poll = False
    # Replaced, never mutated, on each update.
    _attributes: dict[str, Any] = {}

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry)
        self._store: Store | None = None
        self._tracker: DemandPeakTracker | None = None
        self._meter: str | None = None
        self._failed = False
        self._bad_unit = False
        self._attr_native_value = None
        self._attributes: dict[str, Any] = {"meter_entity": None}

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attributes

    async def async_added_to_hass(self) -> None:
        # No coordinator listener: see the module docstring.
        try:
            self._store = Store(
                self.hass, 1, f"localshift.demand_peak.{self._entry.entry_id}"
            )
            saved = await self._store.async_load()
            if saved and saved.get("meter") == self._configured_meter():
                self._meter = saved["meter"]
                self._tracker = self._new_tracker(saved.get("tracker"))
        except Exception:
            _LOGGER.warning("Demand peak could not be restored", exc_info=True)
        self.async_on_remove(
            async_track_time_interval(self.hass, self._handle_tick, _TICK)
        )
        self._handle_tick(dt_util.utcnow(), write=False)

    async def async_will_remove_from_hass(self) -> None:
        if self._store is not None and self._tracker is not None:
            await self._store.async_save(self._record())

    @callback
    def _handle_tick(self, now: datetime, *, write: bool = True) -> None:
        try:
            before = (self._attr_native_value, self._attributes)
            self._update(now.timestamp())
            self._publish()
            if write and (self._attr_native_value, self._attributes) != before:
                self.async_write_ha_state()
        except Exception:
            if not self._failed:
                _LOGGER.warning("Demand peak could not be updated", exc_info=True)
                self._failed = True

    def _configured_meter(self) -> str | None:
        return self._entry.options.get(CONF_GRID_IMPORT_METER) or None

    def _new_tracker(self, saved: dict[str, Any] | None = None) -> DemandPeakTracker:
        return DemandPeakTracker(dt_util.DEFAULT_TIME_ZONE, saved)

    def _record(self) -> dict[str, Any]:
        return {"meter": self._meter, "tracker": self._tracker.to_dict()}

    def _update(self, now: float) -> None:
        meter = self._configured_meter()
        if meter != self._meter:
            self._meter, self._tracker = meter, None
        if meter is None:
            return
        if self._tracker is None:
            self._tracker = self._new_tracker()
        reading = self._read_meter(meter)
        added = reading is not None and self._tracker.add_reading(*reading)
        options = self._entry.options
        changed = self._tracker.tick(
            now,
            available=reading is not None,
            flag=self._amber_flag(),
            window=(
                self._window_time(
                    CONF_DEMAND_WINDOW_START, DEFAULT_DEMAND_WINDOW_START
                ),
                self._window_time(CONF_DEMAND_WINDOW_END, DEFAULT_DEMAND_WINDOW_END),
            ),
            reset_day=int(
                options.get(CONF_BILLING_RESET_DAY, DEFAULT_BILLING_RESET_DAY)
            ),
        )
        if (added or changed) and self._store is not None:
            self._store.async_delay_save(self._record, _SAVE_DELAY)

    def _read_meter(self, meter: str) -> tuple[float, float, str | None] | None:
        """Return (report time, kWh, last reset), or None if unreadable."""
        state = self.hass.states.get(meter)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        factor = _KWH_PER_UNIT.get(state.attributes.get("unit_of_measurement"))
        if factor is None:
            if not self._bad_unit:
                _LOGGER.warning("%s is not an energy meter (Wh, kWh or MWh)", meter)
                self._bad_unit = True
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        last_reset = state.attributes.get("last_reset")
        return (
            state.last_reported.timestamp(),
            value * factor,
            None if last_reset is None else str(last_reset),
        )

    def _amber_flag(self) -> bool | None:
        """Amber's demand flag for the interval covering now (as in #1104)."""
        current = find_current_entry(
            self.coordinator.data.general_forecast,
            dt_util.as_local(dt_util.utcnow()),
            self._entry.options.get("ha_timezone") or str(dt_util.DEFAULT_TIME_ZONE),
        )
        flag = current[0].get("demand_window") if current else None
        return flag if isinstance(flag, bool) else None

    def _window_time(self, key: str, default: str) -> time:
        value = self._entry.options.get(key, default)
        return dt_util.parse_time(value) or dt_util.parse_time(default)

    def _publish(self) -> None:
        tracker = self._tracker
        if tracker is None:
            self._attr_native_value = None
            self._attributes = {"meter_entity": self._meter}
            return
        peak = tracker.peak_kw
        attributes: dict[str, Any] = {
            "half_hour_start": _iso(tracker.peak_start),
            "billing_period_start": (
                tracker.period_start.isoformat() if tracker.period_start else None
            ),
            "incomplete_half_hours": tracker.incomplete_count,
            "peak_is_lower_bound": tracker.peak_is_lower_bound,
            "tracking_since": _iso(tracker.tracking_since),
            "meter_delay_seconds": tracker.meter_delay,
            "meter_entity": self._meter,
        }
        rate = self._entry.options.get(CONF_DEMAND_RATE)
        if rate is not None and peak is not None:
            # cents per kW per day x days in the billing period, unverified
            # against any bill.
            attributes["estimated_cost"] = round(
                peak * float(rate) * tracker.period_days / 100, 2
            )
        self._attr_native_value = None if peak is None else round(peak, 2)
        self._attributes = attributes


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    return datetime.fromtimestamp(int(stamp), dt_util.DEFAULT_TIME_ZONE).isoformat()
