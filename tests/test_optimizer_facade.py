"""Unit tests for OptimizerFacade."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from custom_components.localshift.const import BatteryMode
from custom_components.localshift.coordinator import CoordinatorData
from custom_components.localshift.engine.optimizer_facade import (
    OptimizerFacade,
)
from custom_components.localshift.engine.optimizer_runner import (
    _current_slot_debug_info,
)


class _StubSlotBuilder:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(self, _data, now_dt=None):
        return [], None


class _StubSlotBuilderWithOneSlot:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(self, _data, now_dt=None):
        return [
            SimpleNamespace(solar_kwh=1.0, timestamp_iso="2026-01-15T10:00:00+00:00")
        ], MagicMock()


class _ExplodingSlotBuilder:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(self, _data, now_dt=None):
        raise RuntimeError("boom")


def test_run_inline_no_slots_leaves_optimizer_fields():
    """Optimizer facade should return early when no slots are built."""
    data = CoordinatorData()
    data.optimizer_decisions = [{"action": "hold"}]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    now_dt = datetime(2026, 2, 16, 10, 0, 0, tzinfo=UTC)
    facade.run_inline(data=data, now_dt=now_dt, config_options={})

    assert data.optimizer_decisions == [{"action": "hold"}]
    # Mode-decision debug fields (PR C): the early exit marks a non-optimizer
    # fallback so the fields never go stale.
    assert data.debug_mode_source == "fallback"
    assert data.debug_forecast_slot_found is False


def test_facade_wires_solar_can_reach_target_in_dw_correctly():
    """Issue #633: Facade must use result.can_solar_reach_target_in_dw (not can_solar_reach_target).

    The two fields can diverge (e.g. broad horizon check passes but DW-specific fails).
    Facade must wire the DW-specific field.
    """
    mock_result = MagicMock()
    mock_result.success = True
    mock_result.decisions = []
    mock_result.projected_import_kwh = 0.0
    mock_result.projected_export_kwh = 0.0
    mock_result.projected_net_cost = 0.0
    mock_result.terminal_shortfall_pct = 0.0
    mock_result.can_solar_reach_target = False
    mock_result.can_solar_reach_target_in_dw = True
    mock_result.reason_code_histogram = {}
    mock_result.planner_version = "test"
    mock_result.total_slots = 0
    mock_result.states_explored = 0
    # Real numbers, not auto-created MagicMock attributes: the pre-charge
    # decision line formats these, and a MagicMock there raised inside
    # ``_log_precharge_decision``, which swallows it at DEBUG.
    mock_result.peak_soc_pct = 50.0
    mock_result.dw_entry_soc_pct = 50.0

    mock_metadata = MagicMock()
    mock_metadata.horizon_hours = 24
    mock_metadata.to_parity_dict.return_value = {}

    class _StubSlotBuilderWithSlots:
        def __init__(self, **_kwargs):
            pass

        def build_slots(self, _data, now_dt=None):
            return [MagicMock()], mock_metadata

    with patch(
        "custom_components.localshift.engine.optimizer_facade.DPPlanner"
    ) as MockPlanner:
        MockPlanner.return_value.plan.return_value = mock_result

        data = CoordinatorData()
        data.soc = 50.0
        config_options = {
            "allow_dw_entry_under_target": True,
            "demand_window_target_soc_pct": 80.0,
        }
        facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilderWithSlots)
        facade.run_inline(
            data=data,
            now_dt=datetime(2026, 1, 3, 10, 0, tzinfo=UTC),
            config_options=config_options,
        )

    assert data.solar_can_reach_target_in_dw is True, (
        "Facade must wire solar_can_reach_target_in_dw from result.can_solar_reach_target_in_dw"
    )


def _summary_mock_result() -> MagicMock:
    """A planner result with the numeric fields _build_summary/_log need."""
    result = MagicMock()
    result.success = True
    result.decisions = []
    result.planner_version = "test"
    result.total_slots = 0
    result.solve_time_seconds = 0.0
    result.projected_net_cost = 0.0
    result.projected_import_kwh = 0.0
    result.projected_export_kwh = 0.0
    result.terminal_shortfall_pct = 0.0
    result.reason_code_histogram = {}
    result.error_message = None
    result.forecast_accuracy = 1.0
    result.accuracy_discount_factor = 1.0
    result.peak_soc_pct = 95.0
    result.dw_entry_soc_pct = 95.0
    result.can_solar_reach_target = True
    result.can_solar_reach_target_in_dw = True
    return result


def _run_inline_with(result: MagicMock, data: CoordinatorData, config_options: dict):
    metadata = MagicMock()
    metadata.horizon_hours = 24
    metadata.to_parity_dict.return_value = {}

    class _StubSlotBuilderWithSlots:
        def __init__(self, **_kwargs):
            pass

        def build_slots(self, _data, now_dt=None):
            return [MagicMock()], metadata

    with patch(
        "custom_components.localshift.engine.optimizer_facade.DPPlanner"
    ) as MockPlanner:
        MockPlanner.return_value.plan.return_value = result
        facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilderWithSlots)
        facade.run_inline(
            data=data,
            now_dt=datetime(2026, 1, 3, 10, 0, tzinfo=UTC),
            config_options=config_options,
        )


def test_run_inline_populates_initial_soc_pct():
    """Regression: the live path dropped initial_soc_pct (read null next to a set
    dw_entry_soc_pct). The facade must thread soc_info into the summary."""
    data = CoordinatorData()
    data.soc = 50.0
    _run_inline_with(
        _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
    )

    assert data.optimizer_summary["initial_soc_pct"] == 50.0, (
        "initial_soc_pct must be populated from the normalized SOC, not null"
    )


def test_run_inline_mirrors_the_discharge_floor_including_away():
    """The floor the published window outlook compares against is the plan's."""
    data = CoordinatorData()
    data.soc = 50.0
    data.away_active = True
    _run_inline_with(_summary_mock_result(), data, {"away_reserve": 40})

    assert data.planner_discharge_floor_pct == 40.0


def test_run_inline_trips_soc_underprepared_guardrail(caplog):
    """A live demand window with the pack far below target must trip the loud
    guardrail warning (the 2026-06-30 silent-failure mode)."""
    import logging

    data = CoordinatorData()
    data.soc = 10.0
    data.demand_window_active = True
    with caplog.at_level(logging.WARNING):
        _run_inline_with(
            _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
        )

    assert "SOC UNDERPREPARED" in caplog.text


def test_run_inline_no_underprepared_when_charged(caplog):
    """Healthy SOC in the demand window must NOT trip the guardrail."""
    import logging

    data = CoordinatorData()
    data.soc = 96.0
    data.demand_window_active = True
    with caplog.at_level(logging.WARNING):
        _run_inline_with(
            _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
        )

    assert "SOC UNDERPREPARED" not in caplog.text


def test_apply_bias_correction_to_slots_uses_tracker_combined_correction():
    tracker = MagicMock()
    tracker.apply_bias_correction.side_effect = [0.5, 0.0]

    slots = [
        SimpleNamespace(solar_kwh=2.0, timestamp_iso="2026-01-15T10:00:00+00:00"),
        SimpleNamespace(solar_kwh=1.0, timestamp_iso="2026-01-15T10:15:00+00:00"),
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)

    with patch(
        "custom_components.localshift.engine.optimizer_facade.dt_util.now",
        return_value=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
    ):
        facade._apply_bias_correction_to_slots(slots, "sunny")

    assert slots[0].solar_kwh == 0.5
    assert slots[1].solar_kwh == 0.0
    tracker.apply_bias_correction.assert_any_call(2.0, "morning", "sunny", "summer")
    tracker.apply_bias_correction.assert_any_call(1.0, "morning", "sunny", "summer")


def test_apply_bias_correction_to_slots_includes_zero_forecasts():
    tracker = MagicMock()
    tracker.apply_bias_correction.return_value = 0.4

    slots = [
        SimpleNamespace(solar_kwh=0.0, timestamp_iso="2026-01-15T10:00:00+00:00"),
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)
    facade._apply_bias_correction_to_slots(slots, "sunny")

    assert slots[0].solar_kwh == 0.4
    tracker.apply_bias_correction.assert_called_once_with(
        0.0, "morning", "sunny", "summer"
    )


def test_apply_cloud_scale_factor_only_scales_rolling_30_minute_window():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.cloud_event_solar_scale_factor = 0.25
    now_dt = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    slots = [
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T09:45:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:00:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:15:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:30:00+00:00",
            slot_interval_minutes=15,
        ),
    ]

    facade._apply_cloud_scale_factor_to_slots(slots, data, now_dt)

    assert [slot.solar_kwh for slot in slots] == [4.0, 1.0, 1.0, 4.0]


def test_apply_cloud_scale_factor_scales_current_partially_elapsed_slot():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.cloud_event_solar_scale_factor = 0.25
    now_dt = datetime(2026, 1, 15, 10, 7, tzinfo=UTC)
    slots = [
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:00:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:15:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:30:00+00:00",
            slot_interval_minutes=15,
        ),
        SimpleNamespace(
            solar_kwh=4.0,
            timestamp_iso="2026-01-15T10:45:00+00:00",
            slot_interval_minutes=15,
        ),
    ]

    facade._apply_cloud_scale_factor_to_slots(slots, data, now_dt)

    assert [slot.solar_kwh for slot in slots] == [1.0, 1.0, 1.0, 4.0]


def test_record_forecasts_for_slots_records_only_backfillable_timestamps():
    tracker = MagicMock()
    slots = [
        SimpleNamespace(solar_kwh=0.0, timestamp_iso="2026-01-15T10:00:00+00:00"),
        SimpleNamespace(solar_kwh=1.0, timestamp_iso="2026-01-15T10:15:00+00:00"),
        SimpleNamespace(solar_kwh=0.2, timestamp_iso="2026-01-15T10:30:00+00:00"),
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)
    facade._record_forecasts_for_slots(slots, "sunny")

    assert tracker.record_forecast.call_count == 2
    tracker.record_forecast.assert_any_call(
        period_start=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
        forecast_kwh=0.0,
        weather_condition="sunny",
        is_boost=False,
        forecast_p10_kwh=0.0,
    )
    tracker.record_forecast.assert_any_call(
        period_start=datetime(2026, 1, 15, 10, 30, tzinfo=UTC),
        forecast_kwh=0.2,
        weather_condition="sunny",
        is_boost=False,
        forecast_p10_kwh=0.0,
    )


def test_record_forecasts_for_slots_skips_5min_hybrid_slots():
    """A near-term 5-min hybrid slot landing on a :00/:30 boundary must not
    be recorded as the period forecast: its solar_kwh covers ~5 minutes, and
    comparing it against a 30-min actual reads as a systematic ~6x
    under-forecast."""
    tracker = MagicMock()
    slots = [
        SimpleNamespace(
            solar_kwh=0.1,
            timestamp_iso="2026-06-12T10:00:01+10:00",
            slot_interval_minutes=5,
        ),
        SimpleNamespace(
            solar_kwh=0.6,
            timestamp_iso="2026-06-12T10:30:01+10:00",
            slot_interval_minutes=30,
        ),
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)
    facade._record_forecasts_for_slots(slots, "sunny")

    assert tracker.record_forecast.call_count == 1
    assert (
        tracker.record_forecast.call_args.kwargs["period_start"].isoformat()
        == "2026-06-12T10:30:01+10:00"
    )


def test_record_forecasts_for_slots_passes_boost_flag():
    tracker = MagicMock()
    slots = [
        SimpleNamespace(solar_kwh=0.2, timestamp_iso="2026-01-15T10:30:00+00:00"),
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)
    facade._record_forecasts_for_slots(slots, "sunny", is_boost=True)

    tracker.record_forecast.assert_called_once_with(
        period_start=datetime(2026, 1, 15, 10, 30, tzinfo=UTC),
        forecast_kwh=0.2,
        weather_condition="sunny",
        is_boost=True,
        forecast_p10_kwh=0.0,
    )


def test_median_grades_higher_than_blend_on_realistic_spread():
    """Issue #1299: the slot carries the P10-blended forecast at low confidence,
    but the tracker is graded on Solcast's median, so an honest median reads
    well above the blend. The mix includes dawn/dusk periods whose small
    actuals would make a per-period percentage meaningless: the metric is
    energy-weighted, so they carry their share of the energy only."""
    from unittest.mock import patch

    from custom_components.localshift.forecast import solar_accuracy as sa
    from custom_components.localshift.forecast.solar import (
        get_solar_for_slot_by_interval,
    )

    def make(name):
        with patch.object(sa, "Store", MagicMock()):
            return sa.SolarAccuracyTracker(MagicMock(), name)

    low_confidence = 0.3
    first = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    solcast, slots, actuals = [], [], {}
    for n in range(30):  # 20 midday periods, 10 dawn/dusk periods
        start = first + timedelta(minutes=30 * n)
        midday = n % 3 != 0
        median = 2.0 if midday else 0.3
        solcast.append(
            {
                "period_start": start,
                "pv_estimate": median * 2,  # kW over the half hour
                "pv_estimate10": median * 2 * 0.25,
            }
        )
        slots.append(
            SimpleNamespace(
                solar_kwh=get_solar_for_slot_by_interval(
                    [solcast[-1]], start, 30, low_confidence
                ),
                timestamp_iso=start.isoformat(),
                slot_interval_minutes=30,
            )
        )
        # Midday is +-10% of the median; dawn/dusk comes in far under it.
        actuals[start] = median * (0.9 if n % 2 else 1.1) if midday else 0.05

    graded_on_median = make("median")
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(graded_on_median)
    facade._record_forecasts_for_slots(slots, "sunny", all_solcast=solcast)

    graded_on_blend = make("blend")
    for slot in slots:
        graded_on_blend.record_forecast(
            datetime.fromisoformat(slot.timestamp_iso), slot.solar_kwh, "sunny"
        )
    for start, actual in actuals.items():
        graded_on_median.backfill_actual(start, actual)
        graded_on_blend.backfill_actual(start, actual)

    assert graded_on_median.metrics.sample_count == 30
    assert graded_on_median.metrics.accuracy > 80.0
    assert graded_on_blend.metrics.accuracy < 60.0
    assert graded_on_median.accuracy_confidence_ceiling() > 0.9
    assert graded_on_blend.accuracy_confidence_ceiling() == pytest.approx(0.3)


def test_record_forecasts_for_slots_captures_p10_energy():
    """Issue #916: with all_solcast provided, each recorded slot also carries
    the pure-P10 energy (confidence=0.0 blend) so the tracker can learn the
    median/P10 spread it needs for the over-forecast cap."""
    tracker = MagicMock()
    tz = timezone(timedelta(hours=11))
    slots = [
        SimpleNamespace(solar_kwh=0.5, timestamp_iso="2026-08-26T10:00:00+11:00"),
    ]
    all_solcast = [
        {
            "period_start": "2026-08-26T10:00:00+11:00",
            "pv_estimate": 1.0,
            "pv_estimate10": 0.4,
        },
    ]

    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    facade.set_solar_accuracy_tracker(tracker)
    facade._record_forecasts_for_slots(slots, "cloudy", all_solcast=all_solcast)

    tracker.record_forecast.assert_called_once_with(
        period_start=datetime(2026, 8, 26, 10, 0, tzinfo=tz),
        forecast_kwh=0.5,
        weather_condition="cloudy",
        is_boost=False,
        # P10 = 0.4 kW over 30 min = 0.2 kWh.
        forecast_p10_kwh=pytest.approx(0.2),
    )


@pytest.mark.parametrize(
    ("hour", "expected"),
    [
        (13, "afternoon"),
        (19, "evening"),
        (3, "night"),
    ],
)
def test_get_time_of_day_maps_remaining_buckets(hour: int, expected: str):
    assert (
        OptimizerFacade._get_time_of_day(datetime(2026, 1, 15, hour, 0, tzinfo=UTC))
        == expected
    )


@pytest.mark.parametrize(
    ("month", "expected"),
    [
        (4, "autumn"),
        (7, "winter"),
        (10, "spring"),
    ],
)
def test_get_season_maps_remaining_buckets(month: int, expected: str):
    assert (
        OptimizerFacade._get_season(datetime(2026, month, 15, 10, 0, tzinfo=UTC))
        == expected
    )


def test_run_inline_skips_invalid_soc_before_planner_call():
    planner = MagicMock()
    data = CoordinatorData()
    data.soc = 50.0

    facade = OptimizerFacade(
        planner=planner, slot_builder_cls=_StubSlotBuilderWithOneSlot
    )

    with patch(
        "custom_components.localshift.engine.optimizer_facade._normalize_initial_soc",
        return_value=(None, {"error": "invalid_soc"}),
    ):
        facade.run_inline(
            data=data,
            now_dt=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            config_options={},
        )

    planner.plan.assert_not_called()


def _invalid_soc_levels(facade: OptimizerFacade, caplog, now_dt) -> list[str]:
    """Run one plan with an unread (0.0) SOC; return the skip line's levels."""
    data = CoordinatorData()
    data.soc = 0.0
    caplog.clear()
    with caplog.at_level("DEBUG"):
        facade.run_inline(data=data, now_dt=now_dt, config_options={})
    return [
        r.levelname
        for r in caplog.records
        if "DP optimizer: invalid SOC non_positive" in r.getMessage()
    ]


def test_unread_soc_in_the_first_plans_after_start_is_info(caplog):
    """#1143: the SOC entity is not loaded for the first second of a start.

    Two of these skip lines were logged at WARNING on every healthy restart.
    """
    planner = MagicMock()
    facade = OptimizerFacade(
        planner=planner, slot_builder_cls=_StubSlotBuilderWithOneSlot
    )
    start = datetime(2026, 10, 14, 10, 8, 16, tzinfo=UTC)

    a_second_later = start + timedelta(seconds=1)
    assert _invalid_soc_levels(facade, caplog, start) == ["INFO"]
    assert _invalid_soc_levels(facade, caplog, a_second_later) == ["INFO"]
    planner.plan.assert_not_called()


def test_unread_soc_past_the_startup_grace_still_warns(caplog):
    """A SOC sensor that never comes back must stay loud on every skipped plan."""
    planner = MagicMock()
    facade = OptimizerFacade(
        planner=planner, slot_builder_cls=_StubSlotBuilderWithOneSlot
    )
    start = datetime(2026, 10, 14, 10, 8, 16, tzinfo=UTC)

    _invalid_soc_levels(facade, caplog, start)
    for minutes in (1, 2):
        later = start + timedelta(minutes=minutes)
        assert _invalid_soc_levels(facade, caplog, later) == ["WARNING"]
    planner.plan.assert_not_called()


@pytest.mark.allow_swallowed_failure("inline_optimizer")
def test_run_inline_logs_and_swallows_unexpected_exception(caplog):
    facade = OptimizerFacade(slot_builder_cls=_ExplodingSlotBuilder)

    with caplog.at_level("WARNING"):
        facade.run_inline(
            data=CoordinatorData(),
            now_dt=datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            config_options={},
        )

    assert "Inline DP optimizer failed (non-blocking): boom" in caplog.text


def test_assign_active_mode_sets_mode_and_apply_status():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.active_mode = BatteryMode.SELF_CONSUMPTION
    # #622 gate replacement: an allowed evaluation may commit a fresh mode.
    data.mode_decision_allowed = True
    # A decision whose window brackets "now" (huge interval) so the current-slot
    # lookup reports a real match and the debug_* fields are populated.
    data.optimizer_decisions = [
        {
            "action": "charge_grid_normal",
            "timestamp_iso": "2020-01-01T00:00:00+00:00",
            "slot_interval_minutes": 9_999_999,
        }
    ]
    result = MagicMock()
    optimizer_config = MagicMock()
    decision_time = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)

    with (
        patch(
            "custom_components.localshift.engine.optimizer_facade.OptimizerSafetyGate"
        ) as mock_gate,
        patch(
            "custom_components.localshift.engine.optimizer_facade._derive_runtime_apply_plan",
            return_value={
                "battery_mode": BatteryMode.GRID_CHARGING.value,
                "action": "charge_grid_normal",
            },
        ),
        patch(
            "custom_components.localshift.engine.optimizer_facade.dt_util.now",
            return_value=decision_time,
        ),
    ):
        mock_gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=True,
            block_reason=None,
        )
        facade._assign_active_mode(data, result, optimizer_config, {})

    assert data.optimizer_apply_plan == {
        "battery_mode": BatteryMode.GRID_CHARGING.value,
        "action": "charge_grid_normal",
    }
    assert data.active_mode == BatteryMode.GRID_CHARGING
    assert data.optimizer_last_apply_status == "ready_to_apply"
    assert data.decision_timestamp == decision_time
    assert data.decision_mode == BatteryMode.GRID_CHARGING
    # Mode-decision debug fields (PR C): a real slot match attributed to the
    # optimizer.
    assert data.debug_mode_source == "optimizer"
    assert data.debug_forecast_slot_found is True
    assert data.debug_forecast_slot_time == "00:00"
    assert data.debug_first_forecast_slot_time == "00:00"
    assert data.debug_time_gap_seconds > 0


def test_assign_active_mode_falls_back_on_invalid_battery_mode():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.active_mode = BatteryMode.GRID_CHARGING
    # #622 gate replacement: an allowed evaluation may commit a fresh mode.
    data.mode_decision_allowed = True
    data.optimizer_decisions = [{"action": "hold"}]
    result = MagicMock()
    optimizer_config = MagicMock()

    with (
        patch(
            "custom_components.localshift.engine.optimizer_facade.OptimizerSafetyGate"
        ) as mock_gate,
        patch(
            "custom_components.localshift.engine.optimizer_facade._derive_runtime_apply_plan",
            return_value={"battery_mode": "not-a-mode", "action": "hold"},
        ),
    ):
        mock_gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=True,
            block_reason=None,
        )
        facade._assign_active_mode(data, result, optimizer_config, {})

    assert data.active_mode == BatteryMode.SELF_CONSUMPTION
    assert data.optimizer_last_apply_status == "fallback"
    assert data.debug_mode_source == "fallback"


def _frozen_data_with_decided_mode(decided: BatteryMode) -> CoordinatorData:
    """A frozen evaluation: active_mode already decided, decision NOT allowed."""
    data = CoordinatorData()
    data.active_mode = decided
    data.mode_decision_allowed = False
    data.debug_mode_source = "optimizer"  # source of the held decision
    return data


def test_assign_active_mode_frozen_optimizer_branch_pins_mode():
    """#622 gate replacement: frozen + normal optimizer branch holds active_mode
    and records debug_plan_mode_pending instead."""
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = _frozen_data_with_decided_mode(BatteryMode.SELF_CONSUMPTION)
    data.optimizer_decisions = [
        {
            "action": "charge_grid_normal",
            "timestamp_iso": "2020-01-01T00:00:00+00:00",
            "slot_interval_minutes": 9_999_999,
        }
    ]

    with (
        patch(
            "custom_components.localshift.engine.optimizer_facade.OptimizerSafetyGate"
        ) as mock_gate,
        patch(
            "custom_components.localshift.engine.optimizer_facade._derive_runtime_apply_plan",
            return_value={
                "battery_mode": BatteryMode.GRID_CHARGING.value,
                "action": "charge_grid_normal",
            },
        ),
    ):
        mock_gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=True, block_reason=None
        )
        facade._assign_active_mode(data, MagicMock(), MagicMock(), {})

    # Mode held, no decision-lag write, plan surfaced as pending.
    assert data.active_mode == BatteryMode.SELF_CONSUMPTION
    assert data.decision_timestamp is None
    assert data.decision_mode is None
    assert data.debug_plan_mode_pending == BatteryMode.GRID_CHARGING.value
    # debug_mode_source reflects the HELD decision, not the frozen plan.
    assert data.debug_mode_source == "optimizer"
    # Observability (apply status) still refreshes.
    assert data.optimizer_last_apply_status == "ready_to_apply"


def test_assign_active_mode_frozen_safety_block_pins_mode():
    """#622 gate replacement: frozen + safety-gate block holds active_mode."""
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = _frozen_data_with_decided_mode(BatteryMode.GRID_CHARGING)

    with patch(
        "custom_components.localshift.engine.optimizer_facade.OptimizerSafetyGate"
    ) as mock_gate:
        mock_gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=False, block_reason="stale forecast"
        )
        facade._assign_active_mode(data, MagicMock(), MagicMock(), {})

    # Block would default to SELF_CONSUMPTION, but frozen → hold GRID_CHARGING.
    assert data.active_mode == BatteryMode.GRID_CHARGING
    assert data.decision_timestamp is None
    assert data.debug_plan_mode_pending == BatteryMode.SELF_CONSUMPTION.value
    # Block status is observability and still recorded.
    assert data.optimizer_last_apply_status == "blocked"


def test_assign_active_mode_frozen_valueerror_pins_mode():
    """#622 gate replacement: frozen + invalid-mode fallback holds active_mode."""
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = _frozen_data_with_decided_mode(BatteryMode.GRID_CHARGING)
    data.optimizer_decisions = [{"action": "hold"}]

    with (
        patch(
            "custom_components.localshift.engine.optimizer_facade.OptimizerSafetyGate"
        ) as mock_gate,
        patch(
            "custom_components.localshift.engine.optimizer_facade._derive_runtime_apply_plan",
            return_value={"battery_mode": "not-a-mode", "action": "hold"},
        ),
    ):
        mock_gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=True, block_reason=None
        )
        facade._assign_active_mode(data, MagicMock(), MagicMock(), {})

    # Fallback would default to SELF_CONSUMPTION, but frozen → hold GRID_CHARGING.
    assert data.active_mode == BatteryMode.GRID_CHARGING
    assert data.decision_timestamp is None
    assert data.debug_plan_mode_pending == BatteryMode.SELF_CONSUMPTION.value
    assert data.optimizer_last_apply_status == "fallback"


def test_current_slot_debug_info_matched():
    """A decision whose window brackets now reports a real match."""
    data = CoordinatorData()
    data.optimizer_decisions = [
        {
            "timestamp_iso": "2020-01-01T00:00:00+00:00",
            "slot_interval_minutes": 9_999_999,
        }
    ]
    idx, found, matched, first, gap = _current_slot_debug_info(data)
    assert idx == 0
    assert found is True
    assert matched == "00:00"
    assert first == "00:00"
    assert gap > 0


def test_current_slot_debug_info_past_window_no_match():
    """A past slot whose window has closed reports found=False with the
    first-slot diagnostics still populated (the silent idx=0 fallback)."""
    data = CoordinatorData()
    data.optimizer_decisions = [
        {"timestamp_iso": "2020-01-01T00:00:00+00:00", "slot_interval_minutes": 30}
    ]
    idx, found, matched, first, gap = _current_slot_debug_info(data)
    assert idx == 0
    assert found is False
    assert matched == ""
    assert first == "00:00"
    assert gap > 0


def test_current_slot_debug_info_empty_decisions():
    """No decisions -> no match and no diagnostics."""
    data = CoordinatorData()
    data.optimizer_decisions = []
    assert _current_slot_debug_info(data) == (0, False, "", "", 0.0)


def test_current_slot_debug_info_malformed_timestamp():
    """An unparsable timestamp is skipped; with no parsable slot, no match."""
    data = CoordinatorData()
    data.optimizer_decisions = [{"timestamp_iso": "not-a-timestamp"}]
    assert _current_slot_debug_info(data) == (0, False, "", "", 0.0)


class _ShadowSlotBuilderWithOneSlot:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(
        self,
        _data,
        now_dt=None,
        override_general_forecast=None,
        override_feed_in_forecast=None,
    ):
        assert now_dt is not None
        assert override_general_forecast is not None
        assert override_feed_in_forecast is not None
        return [SimpleNamespace(timestamp_iso="2026-01-15T10:00:00+00:00")], MagicMock()


class _ShadowSlotBuilderEmpty:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(self, *_args, **_kwargs):
        return [], MagicMock()


class _ShadowSlotBuilderBoom:
    def __init__(self, **_kwargs) -> None:
        pass

    def build_slots(self, *_args, **_kwargs):
        raise RuntimeError("shadow boom")


def test_run_shadow_comparison_disabled_returns_early():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.general_price_shadow = 0.25
    data.comparison_match = False

    facade._run_shadow_comparison(
        data,
        datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
        {"comparison_mode": "disabled"},
        MagicMock(all_solcast=[]),
    )

    assert data.comparison_match is False


def test_run_shadow_comparison_resets_when_shadow_price_unavailable():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.general_price_shadow = 0.0
    data.comparison_match = False
    data.price_delta = 99.0

    facade._run_shadow_comparison(
        data,
        datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
        {"comparison_mode": "enabled"},
        MagicMock(all_solcast=[]),
    )

    assert data.comparison_match is True
    assert data.price_delta == 0.0


def test_run_shadow_comparison_threads_solcast_analysis_and_logs_mismatch():
    facade = OptimizerFacade(slot_builder_cls=_ShadowSlotBuilderWithOneSlot)
    facade._planner = MagicMock(
        plan=MagicMock(return_value=SimpleNamespace(decisions=[SimpleNamespace()]))
    )
    data = CoordinatorData()
    data.general_price_shadow = 0.15
    data.general_price = 0.25
    data.general_forecast_shadow = cast(Any, [{"start": "shadow"}])
    data.feed_in_forecast_shadow = cast(Any, [{"start": "shadow-fit"}])
    data.soc = 55.0
    data.active_mode = BatteryMode.SELF_CONSUMPTION
    data.solcast_analysis_today = cast(Any, object())
    data.solcast_analysis_tomorrow = cast(Any, object())
    data.decision_log = []

    with (
        patch(
            "custom_components.localshift.engine.optimizer_facade._build_optimizer_config",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.localshift.engine.optimizer_facade._normalize_initial_soc",
            return_value=(55.0, {}),
        ),
        patch(
            "custom_components.localshift.engine.optimizer_facade._serialize_decision",
            return_value={"action": "hold"},
        ),
        patch(
            "custom_components.localshift.engine.optimizer_facade._find_current_slot_index",
            return_value=0,
        ),
        patch(
            "custom_components.localshift.engine.optimizer_facade._derive_runtime_apply_plan",
            return_value={"battery_mode": BatteryMode.GRID_CHARGING.value},
        ),
    ):
        facade._run_shadow_comparison(
            data,
            datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            {"comparison_mode": "enabled"},
            MagicMock(all_solcast=[{"period_start": "2026-01-15T10:00:00+00:00"}]),
        )

    inputs = facade._planner.plan.call_args.args[0]
    assert inputs.solcast_analysis_today is data.solcast_analysis_today
    assert inputs.solcast_analysis_tomorrow is data.solcast_analysis_tomorrow
    assert data.comparison_match is False
    assert data.price_delta == pytest.approx(0.10)
    assert len(data.decision_log) == 1


@pytest.mark.allow_swallowed_failure("shadow_optimizer")
def test_run_shadow_comparison_handles_empty_slots_invalid_soc_and_exceptions(caplog):
    data = CoordinatorData()
    data.general_price_shadow = 0.15
    data.general_forecast_shadow = cast(Any, [{"start": "shadow"}])
    data.feed_in_forecast_shadow = cast(Any, [{"start": "shadow-fit"}])
    data.soc = 55.0

    empty_facade = OptimizerFacade(slot_builder_cls=_ShadowSlotBuilderEmpty)
    with caplog.at_level("WARNING"):
        empty_facade._run_shadow_comparison(
            data,
            datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            {"comparison_mode": "enabled"},
            MagicMock(all_solcast=[]),
        )
    assert "Shadow optimizer: no slots available" in caplog.text

    invalid_soc_facade = OptimizerFacade(slot_builder_cls=_ShadowSlotBuilderWithOneSlot)
    with patch(
        "custom_components.localshift.engine.optimizer_facade._normalize_initial_soc",
        return_value=(None, {"error": "invalid"}),
    ):
        with caplog.at_level("WARNING"):
            invalid_soc_facade._run_shadow_comparison(
                data,
                datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
                {"comparison_mode": "enabled"},
                MagicMock(all_solcast=[]),
            )
    assert "Shadow optimizer: invalid SOC" in caplog.text

    exploding_facade = OptimizerFacade(slot_builder_cls=_ShadowSlotBuilderBoom)
    with caplog.at_level("WARNING"):
        exploding_facade._run_shadow_comparison(
            data,
            datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            {"comparison_mode": "enabled"},
            MagicMock(all_solcast=[]),
        )
    assert "Shadow optimizer failed: shadow boom" in caplog.text


def test_log_comparison_mismatch_trims_decision_log_to_50_entries():
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.decision_log = [{"idx": i} for i in range(50)]

    facade._log_comparison_mismatch(data, "self_consumption", "grid_charging", 0.12)

    assert len(data.decision_log) == 50
    assert data.decision_log[-1]["old_mode"] == "self_consumption"
    assert data.decision_log[-1]["new_mode"] == "grid_charging"


# =============================================================================
# FIX 3 (2026-07-27) — the DW-entry actual, on the log line and in the summary
# =============================================================================
#
# The projected dw_entry_soc_pct rolls over to *tomorrow's* window the instant
# today's demand window starts. On 2026-07-27 that rollover meant the 15:00 log
# line and every sensor read a healthy 98.5% / shortfall 0.0 while the battery
# had actually entered the window at 64% against a 95% target. The captured
# actual is a separate, per-day field the rollover cannot touch; the facade's
# job is only to surface it.


def _with_dw_entry_actual(data: CoordinatorData) -> CoordinatorData:
    """Stamp the live 2026-07-27 capture onto ``data``."""
    data.dw_entry_actual_soc_pct = 64.0
    data.dw_entry_actual_at = datetime(2026, 7, 27, 15, 0, tzinfo=UTC)
    data.dw_entry_actual_date = datetime(2026, 7, 27, 15, 0, tzinfo=UTC).date()
    data.dw_entry_actual_target_pct = 95.0
    data.dw_entry_actual_shortfall_pct = 31.0
    return data


def test_summary_carries_dw_entry_actual_alongside_the_projection():
    """Projected and actual must sit in the same payload and be allowed to
    disagree — that disagreement is the whole diagnostic."""
    data = _with_dw_entry_actual(CoordinatorData())
    data.soc = 64.0
    result = _summary_mock_result()
    result.dw_entry_soc_pct = 98.5  # tomorrow's window, post-rollover

    _run_inline_with(result, data, {"demand_window_target_soc_pct": 95.0})

    summary = data.optimizer_summary
    assert summary["dw_entry_soc_pct"] == 98.5
    assert summary["dw_entry_actual_soc_pct"] == 64.0
    assert summary["dw_entry_actual_shortfall_pct"] == 31.0
    assert summary["dw_entry_actual_target_pct"] == 95.0
    assert summary["dw_entry_actual_at"] == "2026-07-27T15:00:00+00:00"
    assert summary["dw_entry_actual_date"] == "2026-07-27"


def test_summary_dw_entry_actual_keys_present_before_any_capture():
    """Before the first capture of the day the keys exist and read null — a
    missing key would render as 'unknown' rather than 'not yet'."""
    data = CoordinatorData()
    data.soc = 50.0

    _run_inline_with(
        _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
    )

    summary = data.optimizer_summary
    assert summary["dw_entry_actual_soc_pct"] is None
    assert summary["dw_entry_actual_at"] is None
    assert summary["dw_entry_actual_date"] is None


def test_precharge_decision_log_carries_actual_and_backstop(caplog):
    """One line, diagnosable on its own: projected next to actual, plus whether
    the execution backstop had to fire."""
    import logging

    data = _with_dw_entry_actual(CoordinatorData())
    data.soc = 64.0
    data.optimizer_precharge_backstop_active = True

    with caplog.at_level(logging.INFO):
        _log = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)._log_precharge_decision
        _log(data, _summary_mock_result(), 64.0, SimpleNamespace())

    assert "dw_entry_actual=64.0%@15:00" in caplog.text
    assert "backstop=True" in caplog.text


def test_precharge_decision_log_reports_this_cycle_not_the_last(caplog):
    """The line is logged AFTER _assign_active_mode, so backstop= is this cycle's
    state. It used to be logged before, and reported the PREVIOUS cycle's flag on
    every line — the exact confusion the line exists to remove."""
    import logging

    data = _with_dw_entry_actual(CoordinatorData())
    data.soc = 64.0
    # Stale True left by an earlier cycle. This cycle's safety gate blocks, so the
    # backstop cannot have fired and the line must not claim it did.
    data.optimizer_precharge_backstop_active = True

    with caplog.at_level(logging.INFO):
        _run_inline_with(
            _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
        )

    assert "dw_entry_actual=64.0%@15:00" in caplog.text
    assert "backstop=False" in caplog.text
    assert "backstop=True" not in caplog.text


def test_precharge_decision_log_reads_na_without_a_capture(caplog):
    import logging

    data = CoordinatorData()
    data.soc = 50.0

    with caplog.at_level(logging.INFO):
        _run_inline_with(
            _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
        )

    assert "dw_entry_actual=n/a" in caplog.text
    assert "backstop=False" in caplog.text


def test_underprepared_warning_carries_the_captured_entry_soc(caplog):
    """#889's guardrail line must quote the real entry SOC, not only the live
    one — by the time it trips the pack may have partly recovered."""
    import logging

    data = _with_dw_entry_actual(CoordinatorData())
    data.soc = 70.0
    data.demand_window_active = True

    with caplog.at_level(logging.WARNING):
        _run_inline_with(
            _summary_mock_result(), data, {"demand_window_target_soc_pct": 95.0}
        )

    assert "SOC UNDERPREPARED" in caplog.text
    assert "entered at 64.0%@15:00" in caplog.text


def test_mark_mode_debug_fallback_clears_stale_plan_pending():
    """A pending left by an earlier tick must not survive a cycle that produced
    no decision at all — it would feed the state machine a phantom grant."""
    facade = OptimizerFacade(slot_builder_cls=_StubSlotBuilder)
    data = CoordinatorData()
    data.debug_plan_mode_pending = BatteryMode.GRID_CHARGING.value

    facade._mark_mode_debug_fallback(data)

    assert data.debug_plan_mode_pending is None
    assert data.debug_mode_source == "fallback"
    assert data.optimizer_precharge_backstop_active is False
