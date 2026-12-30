"""Tests for misc.py sensors.

Tests cover:
- ExcessSolarSensor: native_value, extra_state_attributes
- LoadShiftSignalSensor: native_value, extra_state_attributes, icon variations
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.sensors.misc import (
    ExcessSolarSensor,
    LoadShiftSignalSensor,
)


def create_mock_coordinator_with_data(**kwargs) -> tuple[MagicMock, CoordinatorData]:
    """Create a mock coordinator with CoordinatorData for testing."""
    data = CoordinatorData()
    for key, value in kwargs.items():
        setattr(data, key, value)
    mock_coordinator = MagicMock()
    mock_coordinator.data = data
    return mock_coordinator, data


class TestExcessSolarSensor:
    """Tests for ExcessSolarSensor."""

    def test_native_value(self):
        """Test native_value returns rounded excess_until_battery_full_kwh."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            excess_until_battery_full_kwh=12.567
        )
        mock_entry = MagicMock()

        sensor = ExcessSolarSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor._attr_native_value == 12.57

    def test_extra_state_attributes(self):
        """Test extra_state_attributes contains all excess solar fields."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            excess_solar_current_hour_kwh=2.5,
            excess_solar_next_2h_kwh=5.0,
            excess_solar_next_4h_kwh=8.0,
            excess_until_battery_full_kwh=12.5,
            excess_until_negative_fit_kwh=15.0,
            time_until_battery_full_minutes=120,
            negative_fit_window_start=datetime(2026, 3, 13, 14, 0),
            negative_fit_window_duration_minutes=60,
            can_add_load_now=True,
            safe_additional_load_kw=2.5,
            load_shift_confidence="high",
            current_excess_rate_kw=3.2,
        )
        mock_entry = MagicMock()

        sensor = ExcessSolarSensor(mock_coordinator, mock_entry)
        attrs = sensor.extra_state_attributes

        assert attrs["excess_current_hour_kwh"] == 2.5
        assert attrs["excess_next_2h_kwh"] == 5.0
        assert attrs["excess_next_4h_kwh"] == 8.0
        assert attrs["excess_until_battery_full_kwh"] == 12.5
        assert attrs["excess_until_negative_fit_kwh"] == 15.0
        assert attrs["time_until_battery_full_minutes"] == 120
        assert attrs["negative_fit_window_start"] == "2026-03-13T14:00:00"
        assert attrs["negative_fit_window_duration_minutes"] == 60
        assert attrs["can_add_load_now"] is True
        assert attrs["safe_additional_load_kw"] == 2.5
        assert attrs["forecast_confidence"] == "high"
        assert attrs["current_excess_rate_kw"] == 3.2

    def test_extra_state_attributes_none_window_start(self):
        """Test extra_state_attributes handles None negative_fit_window_start."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            excess_solar_current_hour_kwh=0,
            excess_solar_next_2h_kwh=0,
            excess_solar_next_4h_kwh=0,
            excess_until_battery_full_kwh=0,
            excess_until_negative_fit_kwh=0,
            time_until_battery_full_minutes=0,
            negative_fit_window_start=None,
            negative_fit_window_duration_minutes=0,
            can_add_load_now=False,
            safe_additional_load_kw=0,
            load_shift_confidence="low",
            current_excess_rate_kw=0,
        )
        mock_entry = MagicMock()

        sensor = ExcessSolarSensor(mock_coordinator, mock_entry)
        attrs = sensor.extra_state_attributes

        assert attrs["negative_fit_window_start"] is None


class TestLoadShiftSignalSensor:
    """Tests for LoadShiftSignalSensor."""

    def test_native_value(self):
        """Test native_value returns load_shift_signal."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="INCREASE_LOAD"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor._attr_native_value == "INCREASE_LOAD"

    def test_extra_state_attributes(self):
        """Test extra_state_attributes contains all signal fields."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="INCREASE_LOAD",
            load_shift_recommended_kw=2.5,
            load_shift_recommended_duration_minutes=60,
            load_shift_reason="Excess solar available",
            load_shift_confidence="high",
            current_excess_rate_kw=3.2,
            grid_charge_risk=False,
            safe_additional_load_kw=2.5,
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        attrs = sensor.extra_state_attributes

        assert attrs["recommended_additional_kw"] == 2.5
        assert attrs["recommended_duration_minutes"] == 60
        assert attrs["signal_reason"] == "Excess solar available"
        assert attrs["signal_confidence"] == "high"
        assert attrs["current_excess_rate_kw"] == 3.2
        assert attrs["grid_charge_risk"] is False
        assert attrs["safe_additional_load_kw"] == 2.5

    def test_latch_is_published_as_an_attribute(self):
        until = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)
        mock_coordinator, _ = create_mock_coordinator_with_data(
            load_shift_window_battery_empty_at=until,
            load_shift_window_plan_import_kwh=1.02,
            load_shift_reduce_latched_until=until,
        )

        attrs = LoadShiftSignalSensor(
            mock_coordinator, MagicMock()
        ).extra_state_attributes

        assert attrs["reduce_latched_until"] == until.isoformat()
        assert attrs["window_battery_empty_at"] == "2026-12-10T22:00:00+00:00"
        assert attrs["window_plan_import_kwh"] == 1.02

    def test_no_latch_publishes_none(self):
        mock_coordinator, _ = create_mock_coordinator_with_data(
            load_shift_reduce_latched_until=None
        )

        attrs = LoadShiftSignalSensor(
            mock_coordinator, MagicMock()
        ).extra_state_attributes

        assert attrs["reduce_latched_until"] is None

    @pytest.mark.parametrize(
        ("attributes", "restored"),
        [
            ({"reduce_latched_until": "FUTURE"}, True),
            ({"reduce_latched_until": "2020-01-01T00:00:00+00:00"}, False),
            ({"reduce_latched_until": None}, False),
            ({"reduce_latched_until": "not a time"}, False),
            ({}, False),
        ],
        ids=["future", "past", "none", "garbage", "absent"],
    )
    async def test_a_restart_in_the_window_restores_the_latch(
        self, attributes, restored
    ):
        """A restart must not end a reduction early: the latch is read back."""
        future = dt_util.now() + timedelta(hours=2)
        attributes = {
            key: future.isoformat() if value == "FUTURE" else value
            for key, value in attributes.items()
        }
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_reduce_latched_until=None
        )
        sensor = LoadShiftSignalSensor(mock_coordinator, MagicMock())
        sensor.hass = MagicMock()
        sensor.async_get_last_state = AsyncMock(
            return_value=SimpleNamespace(state="REDUCE_LOAD", attributes=attributes)
        )

        with patch.object(RestoreEntity, "async_added_to_hass", AsyncMock()):
            await sensor.async_added_to_hass()

        assert (data.load_shift_reduce_latched_until == future) is restored

    async def test_an_expired_latch_is_not_restored(self):
        expired = dt_util.now() - timedelta(minutes=1)
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_reduce_latched_until=None
        )
        sensor = LoadShiftSignalSensor(mock_coordinator, MagicMock())
        sensor.async_get_last_state = AsyncMock(
            return_value=SimpleNamespace(
                state="REDUCE_LOAD",
                attributes={"reduce_latched_until": expired.isoformat()},
            )
        )

        with patch.object(RestoreEntity, "async_added_to_hass", AsyncMock()):
            await sensor.async_added_to_hass()

        assert data.load_shift_reduce_latched_until is None

    async def test_nothing_to_restore_on_a_first_start(self):
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_reduce_latched_until=None
        )
        sensor = LoadShiftSignalSensor(mock_coordinator, MagicMock())
        sensor.async_get_last_state = AsyncMock(return_value=None)

        with patch.object(RestoreEntity, "async_added_to_hass", AsyncMock()):
            await sensor.async_added_to_hass()

        assert data.load_shift_reduce_latched_until is None

    async def test_a_live_latch_is_not_overwritten_by_the_restore(self):
        live = dt_util.now() + timedelta(hours=1)
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_reduce_latched_until=live
        )
        sensor = LoadShiftSignalSensor(mock_coordinator, MagicMock())
        sensor.async_get_last_state = AsyncMock(
            return_value=SimpleNamespace(
                state="REDUCE_LOAD",
                attributes={
                    "reduce_latched_until": (live + timedelta(hours=1)).isoformat()
                },
            )
        )

        with patch.object(RestoreEntity, "async_added_to_hass", AsyncMock()):
            await sensor.async_added_to_hass()

        assert data.load_shift_reduce_latched_until == live

    def test_icon_increase_load(self):
        """Test icon returns arrow-up-bold for INCREASE_LOAD."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="INCREASE_LOAD"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor.icon == "mdi:arrow-up-bold"

    def test_icon_reduce_load(self):
        """Test icon returns arrow-down-bold for REDUCE_LOAD."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="REDUCE_LOAD"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor.icon == "mdi:arrow-down-bold"

    def test_icon_maintain_load(self):
        """Test icon returns check-circle for MAINTAIN_LOAD."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="MAINTAIN_LOAD"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor.icon == "mdi:check-circle"

    def test_icon_hold(self):
        """Test icon returns pause-circle for HOLD."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="HOLD"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor.icon == "mdi:pause-circle"

    def test_icon_unknown(self):
        """Test icon returns pause-circle for unknown signal."""
        mock_coordinator, data = create_mock_coordinator_with_data(
            load_shift_signal="UNKNOWN_SIGNAL"
        )
        mock_entry = MagicMock()

        sensor = LoadShiftSignalSensor(mock_coordinator, mock_entry)
        sensor._update_from_coordinator()

        assert sensor.icon == "mdi:pause-circle"
