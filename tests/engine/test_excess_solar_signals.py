"""Wired load-shift signal: surplus, headroom and plan gates (#1278).

Drives ``ExcessSolarSignalsEngine.compute_signals`` on a real ``ComputationEngine``
with the simulator and the excess-window forecast stubbed to the live case:
battery 96%, target 100%, 0.44 kW surplus, 1.7 kWh left before full, and a
simulator that passes every test load up to 5 kW. Before #1278 that produced
INCREASE_LOAD +5 kW for 60 minutes.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localshift.coordinator.data import CoordinatorData

# mock_entry's demand window starts at 18:00.
AFTERNOON = datetime(2026, 12, 10, 13, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE)
PLAN_CHARGE_REASON = "Plan buys grid energy before the demand window"
SHORTFALL_REASON = "Current load may trigger grid charging"


def _slot(action: str = "hold", reason: str = "IDLE", dw: bool = False) -> dict:
    return {
        "action": action,
        "reason_code": reason,
        "grid_charge": action.startswith("charge_grid"),
        "is_demand_window": dw,
    }


@pytest.fixture
def wired(computation_engine):
    """Run compute_signals with stubbed forecasts; returns the data written."""
    excess_engine = computation_engine._excess_solar_engine
    signals = computation_engine._excess_solar_signals
    assert signals._compute_load_shift_signal == excess_engine.compute_load_shift_signal
    assert (
        signals._calculate_safe_additional_load
        == excess_engine.calculate_safe_additional_load
    )

    computation_engine.entry.options["battery_target"] = 100
    signals._get_historical_hourly_averages = lambda: dict.fromkeys(range(24), 1.0)
    signals._recent_load_1hr_getter = lambda: 1.0
    signals._find_battery_fill_point = lambda **kwargs: None

    def run(
        *,
        now: datetime = AFTERNOON,
        excess_until_full: float = 1.7,
        excess_next_2h: float = 1.9,
        sim_fails_from_kw: float | None = None,
        **overrides,
    ) -> CoordinatorData:
        excess_engine._simulate_with_additional_load = lambda **kw: (
            sim_fails_from_kw is not None
            and kw["additional_load_kw"] >= sim_fails_from_kw
        )
        signals._calculate_excess_by_windows = lambda **kwargs: {
            "excess_current_hour_kwh": excess_next_2h / 2,
            "excess_next_2h_kwh": excess_next_2h,
            "excess_next_4h_kwh": excess_next_2h,
            "excess_until_battery_full_kwh": excess_until_full,
        }
        data = CoordinatorData()
        data.soc = 96.0
        data.solar_power_kw = 2.44
        data.load_power_kw = 2.0
        data.battery_power_kw = -0.44
        data.solcast_today = [{"period_start": "2026-12-10T13:00:00", "pv_estimate": 3}]
        for key, value in overrides.items():
            setattr(data, key, value)
        signals.compute_signals(data, now)
        return data

    return run


class TestIssueCase:
    def test_small_surplus_little_headroom_does_not_increase(self, wired):
        """The #1278 numbers. Before: INCREASE_LOAD, 5.0 kW, safe 5.0, 60 min."""
        data = wired()

        assert data.current_excess_rate_kw == 0.44
        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.load_shift_recommended_kw == 0.0
        assert data.safe_additional_load_kw == 0.4
        assert data.safe_additional_load_kw <= data.current_excess_rate_kw
        assert data.grid_charge_risk is False
        assert data.can_add_load_now is False
        assert data.excess_solar_available is False

    def test_plan_top_up_before_window_is_risk(self, wired):
        """The same planner run bought grid energy to reach the window target."""
        plan = [_slot(), _slot("charge_grid_boost", "TARGET_SHORTFALL_RISK")]
        plan += [_slot(dw=True)]

        data = wired(optimizer_decisions=plan)

        assert data.grid_charge_risk is True
        assert data.safe_additional_load_kw == 0.0
        assert data.load_shift_signal == "REDUCE_LOAD"
        assert data.load_shift_reason == SHORTFALL_REASON


class TestEdgeCases:
    def test_battery_full_all_export_is_shiftable(self, wired):
        """At 100% the 3.4 kW being exported is all shiftable, no more."""
        data = wired(
            soc=100.0,
            solar_power_kw=5.4,
            load_power_kw=2.0,
            battery_power_kw=0.0,
            excess_until_full=10.0,
            excess_next_2h=7.0,
        )

        assert data.load_shift_signal == "INCREASE_LOAD"
        assert data.load_shift_recommended_kw == 3.4
        assert data.safe_additional_load_kw == 3.4
        assert data.load_shift_recommended_duration_minutes == 60
        assert data.can_add_load_now is True

    def test_no_surplus(self, wired):
        data = wired(solar_power_kw=1.5, load_power_kw=2.0, excess_until_full=10.0)

        assert data.current_excess_rate_kw == 0.0
        assert data.safe_additional_load_kw == 0.0
        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.can_add_load_now is False

    def test_near_the_window_maintains(self, wired):
        data = wired(
            now=AFTERNOON.replace(hour=17, minute=50),
            soc=100.0,
            solar_power_kw=5.4,
            excess_until_full=10.0,
        )

        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.load_shift_recommended_kw == 0.0

    def test_duration_stops_at_the_window(self, wired):
        data = wired(
            now=AFTERNOON.replace(hour=17, minute=20),
            soc=100.0,
            solar_power_kw=5.4,
            excess_until_full=10.0,
        )

        assert data.load_shift_signal == "INCREASE_LOAD"
        assert data.load_shift_recommended_duration_minutes == 40

    def test_after_the_window_counts_to_tomorrows(self, wired):
        data = wired(
            now=AFTERNOON.replace(hour=22, minute=30),
            soc=100.0,
            solar_power_kw=5.4,
            excess_until_full=10.0,
        )

        assert data.load_shift_signal == "INCREASE_LOAD"
        assert data.load_shift_recommended_duration_minutes == 60

    def test_cheap_plan_charge_maintains_without_risk(self, wired):
        plan = [_slot("charge_grid_normal", "CHEAP_IMPORT_WINDOW"), _slot(dw=True)]

        data = wired(
            soc=100.0,
            solar_power_kw=5.4,
            excess_until_full=10.0,
            optimizer_decisions=plan,
        )

        assert data.grid_charge_risk is False
        assert data.safe_additional_load_kw == 0.0
        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.load_shift_reason == PLAN_CHARGE_REASON
