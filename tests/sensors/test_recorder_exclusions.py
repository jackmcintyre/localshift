"""Issues #1283 and #1317: recorder exclusions for the bulky sensors.

The recorder writes a new attribute row whenever any attribute changes, so a
large attribute that is rewritten every tick fills the database. These tests
pin the unrecorded set of each sensor changed for them, check every excluded
name is a real live attribute (a typo would silently record it again), check
the live attributes themselves are unchanged, and run each through HA's own
recorder attribute filter.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.recorder.db_schema import (
    MAX_STATE_ATTRS_BYTES,
    StateAttributes,
)
from homeassistant.core import State

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.sensors.forecast import (
    DecisionLogSensor,
    ForecastDiagnosticsSensor,
    ForecastHistorySensor,
    ForecastPricesSensor,
)
from custom_components.localshift.sensors.optimizer import (
    OptimizerPlanDetailedSensor,
    OptimizerSummarySensor,
)
from custom_components.localshift.sensors.status import (
    LearningDecisionHistorySensor,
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
    ForecastPricesSensor: frozenset({"buy_prices", "sell_prices"}),
    LearningDecisionHistorySensor: frozenset({"decisions"}),
    OptimizerPlanDetailedSensor: frozenset({
        "decisions",
        "computed_at",
        "solar_confidence_avg",
    }),
    OptimizerSummarySensor: frozenset({
        "config_options",
        "cycle_id",
        "solve_time_seconds",
    }),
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
        # The only record of the temperature forecast as it was issued (#1414).
        "weather_temperature_forecast",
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
    ForecastPricesSensor: frozenset({
        "effective_cheap_price",
        "cheap_charge_stop_price",
        "planner_threshold_used",
    }),
    LearningDecisionHistorySensor: frozenset(),
    OptimizerPlanDetailedSensor: frozenset({
        "enabled",
        "success",
        "error_message",
        "total_slots",
        "forecast_horizon_hours",
        "solar_confidence_regime",
        "solar_blend_applied",
    }),
    OptimizerSummarySensor: frozenset({
        "enabled",
        "success",
        "error_message",
        "computed_at",
        "parity_completeness_pct",
        "parity_defaulted_fields",
        "alignment_valid",
        "alignment_issues",
        "alignment_warnings",
        "planner_version",
        "projected_net_cost",
        "terminal_shortfall_pct",
        "initial_soc_pct",
        "peak_soc_pct",
        "dw_entry_soc_pct",
        "dw_entry_solar_only_soc_pct",
        "dw_entry_solar_only_discounted_soc_pct",
        "next_window_tail_status",
        "next_window_gap_min",
        "next_window_tail_start_idx",
        "next_window_required_soc_pct",
        "next_window_entry_soc_pct",
        "spike_funding_slot_count",
        "spike_funding_accepted",
        "spike_funding_net_cost_delta",
        "negative_fit_spill_cost",
        "negative_fit_spill_exposure",
        "negative_fit_spill_threshold",
        "negative_fit_suppressed",
        "negative_fit_window_open",
        "negative_fit_held_open",
        "negative_fit_recovery_solar_factor",
        "negative_fit_floor_now_pct",
        "dw_entry_actual_soc_pct",
        "dw_entry_actual_at",
        "dw_entry_actual_shortfall_pct",
        "dw_entry_actual_target_pct",
        "precharge_backstop_active",
        "tesla_hold_active",
        "tesla_hold_branch",
        "tesla_hold_slack_min",
        "boost_solar_only",
        "solar_topup_slack_min",
        "precharge_runway_slack_min",
        "export_floor_pct",
        "slot0_price",
        "spike_export",
        "hard_floor_suppressed_by_solar",
        "forecast_accuracy",
        "accuracy_discount_factor",
        "solar_confidence_avg",
        "solar_confidence_regime",
        "solar_blend_applied",
    }),
}

# Sensors whose excluded attributes are most of the payload.
MOSTLY_EXCLUDED = [
    ForecastDiagnosticsSensor,
    DecisionLogSensor,
    ForecastHistorySensor,
    ForecastPricesSensor,
    LearningDecisionHistorySensor,
    OptimizerPlanDetailedSensor,
]

# One learning decision record, shaped as the coordinator writes it (#1317).
DECISION_RECORD = {
    "timestamp": "2026-12-07T14:10:28.501016+11:00",
    "mode_chosen": "hold",
    "previous_mode": "charge_grid_boost",
    "soc_at_decision": 96.4250248262165,
    "general_price_at_decision": 0.2019124,
    "feed_in_price_at_decision": 0.1135037,
    "forecast_solar_remaining_kwh": 71.96,
    "forecast_consumption_remaining_kwh": 28.11314397578378,
    "cheap_price_threshold": 0.21,
    "battery_target_soc": 100.0,
    "weather_condition": "rainy",
    "day_of_week": 0,
    "hour_of_day": 14,
    "is_demand_window": False,
    "actual_cost_during_period": 0.03905813401000002,
    "actual_soc_change": 0.7944389275074002,
    "actual_export_kwh": 0.0,
    "actual_import_kwh": 0.18290000000000006,
    "duration_minutes": 10.423083100000001,
    "next_mode": "charge_grid_normal",
    "outcome_score": 0.6611806033108858,
    "energy_at_decision": {
        "grid_import_kwh_today": 2.3239499999999995,
        "grid_export_kwh_today": 0.08405000000000001,
        "grid_import_cost": 0.4588635763699999,
        "grid_export_revenue": 0.007797482295,
    },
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

    start = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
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
    data.recent_decision_log = [dict(DECISION_RECORD) for _ in range(20)]
    data.optimizer_decisions = [
        {
            "slot_index": i,
            "timestamp_iso": (start + timedelta(minutes=30 * i)).isoformat(),
            "action": "HOLD",
            "reason_code": "HOLD_SOLAR",
            "buy_price": 0.2712,
            "sell_price": 0.0498,
        }
        for i in range(58)
    ]
    data.optimizer_summary = {
        "enabled": True,
        "success": True,
        "cycle_timestamp_iso": start.isoformat(),
        "cycle_id": "0123456789ab",
        "solve_time_seconds": 0.0687,
        "config_options": {"battery_target": 100.0, "pricing_source": "amber"},
    }
    return data


def _sensor(cls: type, data: CoordinatorData):
    coordinator = MagicMock()
    coordinator.data = data
    return cls(coordinator, MagicMock())


def stored_by_recorder(cls: type, attrs: dict[str, Any]) -> dict[str, Any]:
    """The attributes HA's recorder would store for this sensor's state.

    ``{}`` when nothing is left to store, and also when what is left is over
    ``MAX_STATE_ATTRS_BYTES`` and HA drops the lot.
    """
    state = State(
        "sensor.test",
        "x",
        attrs,
        state_info={
            "unrecorded_attributes": cls._Entity__combined_unrecorded_attributes
        },
    )
    event = SimpleNamespace(data={"new_state": state})
    return json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))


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

    def test_the_recorder_stores_only_the_recorded_set(self, cls):
        attrs = _sensor(cls, _captured_data()).extra_state_attributes
        # Lists are cut short so the payload is under the limit: over it HA
        # stores ``{}`` whatever is excluded, and the case could not fail.
        attrs = {k: v[:3] if isinstance(v, list) else v for k, v in attrs.items()}
        assert recorded_payload_bytes(attrs, frozenset()) < MAX_STATE_ATTRS_BYTES
        assert set(stored_by_recorder(cls, attrs)) == EXPECTED_RECORDED[cls]


@pytest.mark.parametrize("cls", MOSTLY_EXCLUDED, ids=lambda c: c.__name__)
def test_recorded_payload_shrinks(cls):
    attrs = _sensor(cls, _captured_data()).extra_state_attributes
    before = recorded_payload_bytes(attrs, frozenset())
    after = recorded_payload_bytes(attrs, cls._unrecorded_attributes)
    assert after < before / 2


def test_a_live_shaped_decision_history_fits_the_recorder():
    """#1317: twenty records are over the limit, so HA stored ``{}`` and warned."""
    cls = LearningDecisionHistorySensor
    attrs = _sensor(cls, _captured_data()).extra_state_attributes
    assert recorded_payload_bytes(attrs, frozenset()) > MAX_STATE_ATTRS_BYTES
    # The entity's other attributes, as HA adds them to the state.
    shown = {"friendly_name": "Learning Decision History", "icon": "mdi:history"}
    assert stored_by_recorder(cls, {**attrs, **shown}) == shown


def test_kept_diagnostics_attributes_are_small():
    """What stays recorded on forecast_diagnostics fits well under 1.5 KB."""
    attrs = _sensor(ForecastDiagnosticsSensor, _captured_data()).extra_state_attributes
    assert (
        recorded_payload_bytes(attrs, ForecastDiagnosticsSensor._unrecorded_attributes)
        < 1536
    )
