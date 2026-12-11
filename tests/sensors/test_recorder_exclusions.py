"""Issue #1283: recorder exclusions for the bulky forecast sensors.

The recorder writes a new attribute row whenever any attribute changes, so a
large attribute that is rewritten every tick fills the database. These tests
pin the unrecorded set of each sensor changed for #1283, check every excluded
name is a real live attribute (a typo would silently record it again), and
check the live attributes themselves are unchanged.

``recorded_payload_bytes`` measures what the recorder would store per write
from a state built here; the PR's before/after table comes from it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.sensors.forecast import (
    DecisionLogSensor,
    ForecastDiagnosticsSensor,
    ForecastHistorySensor,
)

EXPECTED_UNRECORDED = {
    ForecastDiagnosticsSensor: frozenset({
        "forecast_consumption_source_counts",
        "load_forecast_profile_rungs",
        "consumption_hourly_sample_counts",
        "consumption_hourly_profile_kw",
        "weekday_sample_counts",
        "weekend_sample_counts",
        "weekday_hourly_profile_kw",
        "weekend_hourly_profile_kw",
        "weather_temperature_forecast",
        "load_forecast_slots_sample",
        "recent_load_1hr_kw",
        "recent_load_1hr_samples",
        "current_load_kw",
        "debug_forecast_slot_time",
        "debug_first_forecast_slot_time",
        "debug_time_gap_seconds",
        "weather_temperature_current",
        "weather_usable_hours",
        "weather_hours_with_data",
        "weather_avg_cooling_slope",
        "weather_avg_heating_slope",
        "weather_avg_r_squared",
        "weather_sample_count",
    }),
    DecisionLogSensor: frozenset({"history"}),
    ForecastHistorySensor: frozenset({"history"}),
}

# Attributes that must stay in history: small, slow-moving status values.
EXPECTED_RECORDED = {
    ForecastDiagnosticsSensor: frozenset({
        "consumption_source",
        "consumption_profile_hours",
        "consumption_profile_type",
        "forecast_profile_selected",
        "recent_load_1hr_statistic_id",
        "recent_load_1hr_last_error",
        "debug_forecast_slot_found",
        "debug_mode_source",
        "allow_export",
        "weather_entity_id",
        "weather_condition",
        "weather_correlation_confidence",
        "weather_adjustment_applied",
        "weather_learning_enabled",
        "away_active",
        "away_profile_source",
        "away_masked_hours",
        "weather_away_masked_hours",
        "away_floor_kw",
    }),
    DecisionLogSensor: frozenset({
        "reason",
        "soc",
        "buy_price",
        "sell_price",
        "timestamp",
    }),
    ForecastHistorySensor: frozenset(),
}


def _captured_data() -> CoordinatorData:
    """A CoordinatorData shaped like a running instance's state.

    Hourly profiles carry 24 entries, the decision log a full ten-decision
    tail, and forecast history its 200-entry cap, as the coordinator keeps
    them. Values are synthetic.
    """
    data = CoordinatorData()
    hours = range(24)
    data.consumption_source = "recorder_statistics"
    data.consumption_profile_hours = 336
    data.forecast_consumption_source_counts = {
        "same_day_last_week": 40,
        "aggregate_weekday": 36,
        "fallback": 20,
    }
    days = ["Thu", "Fri", "Sat", "Sun"]
    data.load_forecast_profile_rungs = {
        f"{days[(h // 24) % 4]} {h % 24:02d}:00": "aggregate_weekday"
        if h % 3
        else "same_day_last_week"
        for h in range(48)
    }
    data.consumption_hourly_sample_counts = {h: 14 for h in hours}
    data.consumption_hourly_profile_kw = {h: 0.4123 + h * 0.0371 for h in hours}
    data.consumption_profile_type = "weekday_weekend"
    data.forecast_profile_selected = "weekday"
    data.weekday_sample_counts = {h: 10 for h in hours}
    data.weekend_sample_counts = {h: 4 for h in hours}
    data.weekday_hourly_profile_kw = {h: 0.4512 + h * 0.0353 for h in hours}
    data.weekend_hourly_profile_kw = {h: 0.5021 + h * 0.0298 for h in hours}
    data.recent_load_1hr_kw = 0.8734
    data.recent_load_1hr_statistic_id = "sensor.home_load_power"
    data.recent_load_1hr_samples = 12
    data.recent_load_1hr_last_error = None
    data.load_power_kw = 0.9121
    data.debug_forecast_slot_found = True
    data.debug_forecast_slot_time = "2026-12-11T19:30:00+11:00"
    data.debug_first_forecast_slot_time = "2026-12-11T19:30:00+11:00"
    data.debug_time_gap_seconds = 143.27
    data.debug_mode_source = "optimizer"
    data.allow_export = True
    data.weather_entity_id = "weather.home"
    data.weather_temperature_current = 24.6
    data.weather_temperature_forecast = {h: 18.0 + (h % 12) * 0.9 for h in hours}
    data.weather_condition = "partlycloudy"
    data.weather_correlation_confidence = "medium"
    data.weather_usable_hours = 18
    data.weather_hours_with_data = 24
    data.weather_adjustment_applied = True
    data.weather_learning_enabled = True
    data.weather_avg_cooling_slope = 0.04213
    data.weather_avg_heating_slope = 0.02874
    data.weather_avg_r_squared = 0.31642
    data.weather_sample_count = 1432
    data.load_forecast_slots = [0.6 + (i % 48) * 0.0137 for i in range(96)]

    start = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
    data.decision_log = [
        {
            "timestamp": (start + timedelta(minutes=5 * i)).isoformat(),
            "old_mode": "self_consumption",
            "new_mode": "self_consumption",
            "old_mode_display": "Self Consumption",
            "new_mode_display": "Self Consumption",
            "buy_price": 0.27,
            "sell_price": 0.05,
            "soc": 62,
            "effective_threshold": 0.1834,
            "reason": "Status update: Self Consumption",
        }
        for i in range(12)
    ]
    data.forecast_history = [
        {
            "prediction_time": (start + timedelta(hours=i // 3)).isoformat(),
            "target_time": (start + timedelta(hours=i // 3, minutes=15)).isoformat(),
            "offset_minutes": (15, 60, 240)[i % 3],
            "predicted_soc": 61.4,
            "predicted_buy_price": 0.2712,
            "predicted_sell_price": 0.0498,
        }
        for i in range(200)
    ]
    return data


def _sensor(cls: type, data: CoordinatorData):
    coordinator = MagicMock()
    coordinator.data = data
    return cls(coordinator, MagicMock())


def recorded_payload_bytes(attrs: dict[str, Any], unrecorded: frozenset[str]) -> int:
    """Bytes of the attribute JSON the recorder stores, minus the excluded keys.

    Compact separators, as the recorder serialises shared_attrs.
    """
    kept = {k: v for k, v in attrs.items() if k not in unrecorded}
    return len(json.dumps(kept, separators=(",", ":"), default=str).encode())


@pytest.mark.parametrize("cls", list(EXPECTED_UNRECORDED), ids=lambda c: c.__name__)
class TestRecorderExclusions:
    def test_unrecorded_set_is_pinned(self, cls):
        assert cls._unrecorded_attributes == EXPECTED_UNRECORDED[cls]

    def test_every_excluded_name_is_a_live_attribute(self, cls):
        attrs = _sensor(cls, _captured_data()).extra_state_attributes
        assert cls._unrecorded_attributes <= set(attrs)

    def test_live_attributes_unchanged(self, cls):
        """Recording changes only: the live state still carries every key."""
        attrs = _sensor(cls, _captured_data()).extra_state_attributes
        assert set(attrs) == EXPECTED_UNRECORDED[cls] | EXPECTED_RECORDED[cls]

    def test_recorded_payload_shrinks(self, cls):
        attrs = _sensor(cls, _captured_data()).extra_state_attributes
        before = recorded_payload_bytes(attrs, frozenset())
        after = recorded_payload_bytes(attrs, cls._unrecorded_attributes)
        assert after < before / 2


def test_kept_diagnostics_attributes_are_small():
    """What stays recorded on forecast_diagnostics fits well under 1 KB."""
    attrs = _sensor(ForecastDiagnosticsSensor, _captured_data()).extra_state_attributes
    assert (
        recorded_payload_bytes(attrs, ForecastDiagnosticsSensor._unrecorded_attributes)
        < 1024
    )


if __name__ == "__main__":  # pragma: no cover - PR size table
    for cls in EXPECTED_UNRECORDED:
        sensor = _sensor(cls, _captured_data())
        attrs = sensor.extra_state_attributes
        before = recorded_payload_bytes(attrs, frozenset())
        after = recorded_payload_bytes(attrs, cls._unrecorded_attributes)
        print(f"| {sensor.unique_id} | {before:,} | {after:,} |")
