"""Wired load-shift signal: surplus, headroom and plan gates (#1278).

Drives ``ExcessSolarSignalsEngine.compute_signals`` on a real ``ComputationEngine``
with the simulator and the excess-window forecast stubbed to the live case:
battery 96%, target 100%, 0.44 kW surplus, 1.7 kWh left before full, and a
simulator that passes every test load up to 5 kW. Before #1278 that produced
INCREASE_LOAD +5 kW for 60 minutes.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localshift.const import (
    BATTERY_CAPACITY_KWH,
    CHARGE_EFFICIENCY,
    DISCHARGE_EFFICIENCY,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.excess_solar import ExcessSolarEngine
from custom_components.localshift.engine.excess_solar_signals import (
    ExcessSolarSignalsEngine,
)
from custom_components.localshift.engine.soc_simulator import SocSimulator

# mock_entry's demand window starts at 18:00.
AFTERNOON = datetime(2026, 12, 10, 13, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE)
PLAN_CHARGE_REASON = "Plan buys grid energy before the demand window"
PLAN_TOP_UP_REASON = "Plan tops up from the grid to reach the demand-window target"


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
        assert data.load_shift_reason == PLAN_TOP_UP_REASON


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


# ---------------------------------------------------------------------------
# Real simulator and real excess windows (review of #1284)
# ---------------------------------------------------------------------------

UTC = UTC
LOAD_KW = 1.0
WINDOW = time(15, 0)


def _real_signals(target: float = 100) -> ExcessSolarSignalsEngine:
    """The production engines, with only the load estimate held at 1 kW."""
    entry = MagicMock()
    entry.options = {"battery_target": target, "demand_window_start": "15:00:00"}

    def estimate(*args, **kwargs):
        return LOAD_KW, "stub"

    simulator = SocSimulator(estimate)
    excess = ExcessSolarEngine(
        entry=entry,
        estimate_hourly_consumption_kw=estimate,
        simulate_with_additional_load=simulator._simulate_with_additional_load,
    )
    return ExcessSolarSignalsEngine(
        entry=entry,
        calculate_excess_by_windows=excess.calculate_excess_by_windows,
        find_nearest_negative_fit_window=excess.find_nearest_negative_fit_window,
        calculate_excess_until_negative_fit=excess.calculate_excess_until_negative_fit,
        find_battery_fill_point=simulator._find_battery_fill_point,
        calculate_safe_additional_load=excess.calculate_safe_additional_load,
        compute_load_shift_signal=excess.compute_load_shift_signal,
        get_historical_hourly_averages=lambda: dict.fromkeys(range(24), LOAD_KW),
        recent_load_1hr_getter=lambda: LOAD_KW,
        parse_time_option=lambda key, default: WINDOW,
    )


def _day_solar(kw: float):
    return lambda hour: kw if 9 <= hour < 17 else 0.0


def _real_run(
    now: datetime, soc: float, solar, price: float = 0.45
) -> tuple[CoordinatorData, float]:
    """Run compute_signals, then walk SOC to 15:00 with the advice applied.

    Returns the data and the SOC at window entry if a consumer adds
    ``recommended_additional_kw`` for ``recommended_duration_minutes``.
    """
    day = now.replace(hour=0, minute=0)
    data = CoordinatorData()
    data.soc = soc
    data.solcast_today = [
        {
            "period_start": (day + timedelta(minutes=30 * i)).isoformat(),
            "pv_estimate": solar(i // 2),
            "pv_estimate10": solar(i // 2),
        }
        for i in range(48)
    ]
    data.solar_power_kw = solar(now.hour)
    data.load_power_kw = LOAD_KW
    data.general_forecast = [
        {
            "start_time": (day + timedelta(minutes=30 * i)).isoformat(),
            "duration": 30,
            "per_kwh": price,
        }
        for i in range(48)
    ]
    data.effective_cheap_price = 0.10
    _real_signals().compute_signals(data, now)

    window = now.replace(hour=15, minute=0)
    soc_kwh = soc / 100 * BATTERY_CAPACITY_KWH
    t = now
    while t < window:
        added = (
            data.load_shift_recommended_kw
            if data.load_shift_signal == "INCREASE_LOAD"
            and t - now
            < timedelta(minutes=data.load_shift_recommended_duration_minutes)
            else 0.0
        )
        net = (solar(t.hour) - LOAD_KW - added) * 0.25
        soc_kwh += net * CHARGE_EFFICIENCY if net > 0 else net / DISCHARGE_EFFICIENCY
        soc_kwh = min(BATTERY_CAPACITY_KWH, soc_kwh)
        t += timedelta(minutes=15)
    return data, soc_kwh / BATTERY_CAPACITY_KWH * 100


AFTERNOON_1PM = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)


class TestRealSimulator:
    def test_1pm_80pct_solar_after_the_window_is_not_spare(self):
        """Before: INCREASE 1.5 kW for 105 min, entering the window at 82.6%."""
        data, entry_soc = _real_run(AFTERNOON_1PM, 80.0, _day_solar(2.5))

        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.safe_additional_load_kw == 0.0
        assert data.can_add_load_now is False
        assert entry_soc >= 99.9

    def test_half_past_two_92pct(self):
        """Before: INCREASE 1.5 kW for 30 min, entering the window at 92%."""
        data, entry_soc = _real_run(
            AFTERNOON_1PM.replace(hour=14, minute=30), 92.0, _day_solar(2.5)
        )

        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.can_add_load_now is False
        assert entry_soc > 92.0

    @pytest.mark.parametrize("hour", [11, 13])
    def test_two_hour_branch_far_below_target(self, hour):
        """Before: INCREASE 1.3 kW at SOC 50% with nothing spare after full."""
        data, _ = _real_run(AFTERNOON_1PM.replace(hour=hour), 50.0, _day_solar(2.5))

        assert data.excess_until_battery_full_kwh == 0.0
        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.load_shift_recommended_kw == 0.0
        assert data.safe_additional_load_kw == 0.0

    def test_2pm_90pct_maintain_bounds_safe_too(self):
        """Before: MAINTAIN, yet safe 0.8 kW and can_add_load_now true."""
        data, _ = _real_run(AFTERNOON_1PM.replace(hour=14), 90.0, _day_solar(1.8))

        assert data.current_excess_rate_kw == 0.8
        assert data.load_shift_signal == "MAINTAIN_LOAD"
        assert data.safe_additional_load_kw == 0.0
        assert data.can_add_load_now is False

    @pytest.mark.parametrize("price", [0.45, 1.20])
    def test_dear_afternoon_no_cheap_slot(self, price):
        """The issue's mechanism: no cheap slot, so the old simulator passed 5 kW."""
        data, entry_soc = _real_run(AFTERNOON_1PM, 85.0, _day_solar(2.5), price=price)

        assert data.load_shift_signal != "INCREASE_LOAD"
        assert data.safe_additional_load_kw == 0.0
        assert entry_soc >= 99.9

    def test_full_battery_still_shifts_the_surplus(self):
        """Positive control: 100% at noon, 4 kW exported, the window still full."""
        data, entry_soc = _real_run(
            AFTERNOON_1PM.replace(hour=12), 100.0, _day_solar(5.0)
        )

        assert data.load_shift_signal == "INCREASE_LOAD"
        assert data.load_shift_recommended_kw == 4.0
        assert data.can_add_load_now is True
        assert entry_soc >= 99.9

    def test_fills_early_then_spills_shifts_only_the_spill(self):
        """95% at 12:00 fills in ~30 min, then spills: any advice keeps it full."""
        data, entry_soc = _real_run(
            AFTERNOON_1PM.replace(hour=12), 95.0, _day_solar(3.0)
        )

        assert data.load_shift_signal == "INCREASE_LOAD"
        assert 0.5 < data.load_shift_recommended_kw <= 2.0
        assert entry_soc >= 99.9
