"""Wired load-shift signal: surplus, headroom and plan gates (#1278).

Drives ``ExcessSolarSignalsEngine.compute_signals`` on a real ``ComputationEngine``
with the simulator and the excess-window forecast stubbed to the live case:
battery 96%, target 100%, 0.44 kW surplus, 1.7 kWh left before full, and a
simulator that passes every test load up to 5 kW. Before #1278 that produced
INCREASE_LOAD +5 kW for 60 minutes.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from operator import attrgetter
from unittest.mock import MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localshift.const import (
    BATTERY_CAPACITY_KWH,
    CHARGE_EFFICIENCY,
    DISCHARGE_EFFICIENCY,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.excess_solar import (
    WINDOW_CONFIRM_MINUTES,
    ExcessSolarEngine,
)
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
        data = overrides.pop("data", None)
        if data is None:
            data = CoordinatorData()
            data.soc = 96.0
            data.solar_power_kw = 2.44
            data.load_power_kw = 2.0
            data.battery_power_kw = -0.44
            data.solcast_today = [
                {"period_start": "2026-12-10T13:00:00", "pv_estimate": 3}
            ]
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


# --- #1390: the demand window answers REDUCE_LOAD only when the estimate falls short ---

EVENING = datetime(2026, 12, 10, 19, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
"""Three hours before the window's end at 22:00 (mock_entry)."""
WINDOW_END = datetime(2026, 12, 10, 22, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)


def _dark_forecast(first: str = "19:00", slots: int = 6) -> list[dict]:
    """Half-hour periods with no sun, from ``first`` (covers 19:00 to 22:00)."""
    hour, minute = (int(part) for part in first.split(":"))
    start = datetime(2026, 12, 10, hour, minute)
    return [
        {
            "period_start": (start + timedelta(minutes=30 * i)).isoformat(),
            "pv_estimate": 0,
        }
        for i in range(slots)
    ]


@pytest.fixture
def short_window(window):
    """Run the window path from the first short cycle to the confirmation time."""

    def run(**kwargs):
        data = CoordinatorData()
        first = kwargs.pop("now", EVENING)
        window(data=data, now=first, **kwargs)
        window(
            data=data,
            now=first + timedelta(minutes=WINDOW_CONFIRM_MINUTES),
            **kwargs,
        )
        return data

    return run


@pytest.fixture
def window(wired):
    """Run the window path: 1 kW of load, no solar, 13.5 kWh battery, 20% floor."""

    def run(*, now: datetime = EVENING, soc: float = 80.0, **overrides):
        overrides.setdefault("solcast_today", _dark_forecast())
        return wired(
            now=now,
            soc=soc,
            demand_window_active=True,
            solar_power_kw=0.0,
            load_power_kw=1.0,
            battery_power_kw=0.0,
            **overrides,
        )

    return run


def _window_plan(start: datetime, slots: int) -> list[dict]:
    return [
        {
            **_slot(dw=True),
            "timestamp_iso": (start + timedelta(minutes=15 * i)).isoformat(),
            "slot_interval_minutes": 15,
        }
        for i in range(slots)
    ]


class TestDemandWindowSignal:
    def test_covered_window_holds(self, window):
        data = window(soc=80.0)

        assert data.load_shift_signal == "HOLD"
        assert (
            data.load_shift_reason
            == "Demand window active - enough battery for the window at the recent load"
        )
        assert data.load_shift_window_spare_kwh == pytest.approx(4.6, abs=0.1)
        assert data.load_shift_reduce_latched_until is None

    def test_short_window_reduces_load(self, short_window):
        data = short_window(soc=30.0)

        assert data.load_shift_signal == "REDUCE_LOAD"
        assert data.load_shift_window_spare_kwh < 0
        assert "under the 1.0 kWh margin" in data.load_shift_reason
        # counted from the cycle that confirmed it, 10 minutes after the first
        assert (
            data.load_shift_recommended_duration_minutes == 180 - WINDOW_CONFIRM_MINUTES
        )
        assert data.load_shift_reduce_latched_until == WINDOW_END

    def test_margin_decides_the_edge(self, short_window, computation_engine):
        """About 0.5 kWh spare: under the default 1 kWh margin, over a 0 margin."""
        assert short_window(soc=47.3).load_shift_signal == "REDUCE_LOAD"

        computation_engine.entry.options["load_shift_margin_kwh"] = 0.0
        assert short_window(soc=47.3).load_shift_signal == "HOLD"

    def test_a_short_plan_must_persist_before_it_latches(self, window):
        """Repeated computes of one input, or one noisy reading, do not latch."""
        data = CoordinatorData()
        for minutes in (0, 0, 1, WINDOW_CONFIRM_MINUTES - 1):
            window(data=data, soc=30.0, now=EVENING + timedelta(minutes=minutes))
            assert data.load_shift_signal == "HOLD"
            assert "confirming" in data.load_shift_reason
            # #1410: the window answer is the signal's estimate, not the plan's.
            assert "plan" not in data.load_shift_reason
            assert data.load_shift_reduce_latched_until is None

        window(
            data=data,
            soc=30.0,
            now=EVENING + timedelta(minutes=WINDOW_CONFIRM_MINUTES),
        )

        assert data.load_shift_signal == "REDUCE_LOAD"
        assert data.load_shift_reduce_latched_until == WINDOW_END
        assert "plan" not in data.load_shift_reason

    def test_a_covered_cycle_restarts_the_confirmation(self, window):
        data = CoordinatorData()
        window(data=data, soc=30.0)
        window(data=data, soc=80.0, now=EVENING + timedelta(minutes=5))
        assert data.load_shift_window_short_since is None

        window(data=data, soc=30.0, now=EVENING + timedelta(minutes=10))

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_reduce_latched_until is None

    def test_an_unknown_cycle_restarts_the_confirmation(self, window):
        data = CoordinatorData()
        window(data=data, soc=30.0)
        window(
            data=data,
            soc=30.0,
            solcast_today=[],
            now=EVENING + timedelta(minutes=5),
        )

        window(data=data, soc=30.0, now=EVENING + timedelta(minutes=10))

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_reduce_latched_until is None

    def test_latched_reduce_survives_a_covered_plan(self, window):
        """A consumer's back-off removes the shortfall; the signal does not flap."""
        data = window(soc=80.0, load_shift_reduce_latched_until=WINDOW_END)

        assert data.load_shift_signal == "REDUCE_LOAD"
        assert "estimate fell short" in data.load_shift_reason
        assert data.load_shift_recommended_duration_minutes == 180
        assert data.load_shift_window_spare_kwh > 1.0

    def test_latch_ends_with_the_window(self, window):
        past = EVENING - timedelta(minutes=1)
        data = window(soc=80.0, load_shift_reduce_latched_until=past)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_reduce_latched_until is None

    def test_outside_the_window_the_latch_clears_and_meanings_stay(self, wired):
        data = wired(
            load_shift_reduce_latched_until=WINDOW_END,
            load_shift_window_spare_kwh=-2.0,
        )

        assert data.load_shift_reduce_latched_until is None
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_signal == "MAINTAIN_LOAD"

    def test_no_forecast_is_hold(self, window):
        data = window(soc=30.0, solcast_today=[])

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_reason == "Demand window active - maintain current loads"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_no_load_history_is_hold(self, short_window, computation_engine):
        computation_engine._excess_solar_signals._recent_load_1hr_getter = lambda: 0.0

        data = short_window(soc=30.0)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_no_load_profile_is_hold(self, short_window, computation_engine):
        computation_engine._excess_solar_signals._get_historical_hourly_averages = (
            lambda: {}
        )

        data = short_window(soc=30.0)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_a_partial_profile_falls_back_to_recent_load(
        self, window, computation_engine
    ):
        """An hour missing from the profile is read as the recent load, not zero."""
        signals = computation_engine._excess_solar_signals
        full = window(soc=80.0).load_shift_window_spare_kwh
        signals._get_historical_hourly_averages = lambda: {19: 1.0}

        assert window(soc=80.0).load_shift_window_spare_kwh == pytest.approx(
            full, abs=0.05
        )

    def test_unknown_soc_is_hold(self, short_window):
        data = short_window(soc=30.0, soc_available=False)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_an_empty_battery_is_not_unknown(self, short_window):
        """0% from an available sensor is a real reading, and the plan is short."""
        data = short_window(soc=0.0)

        assert data.load_shift_signal == "REDUCE_LOAD"
        assert data.load_shift_window_spare_kwh < 0

    def test_a_stale_forecast_is_hold(self, short_window):
        """A forecast that ends before the window reads as no sun: unknown, not short."""
        data = short_window(soc=30.0, solcast_today=_dark_forecast(slots=2))

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_a_forecast_that_starts_after_now_is_hold(self, short_window):
        data = short_window(soc=30.0, solcast_today=_dark_forecast("20:00", slots=4))

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None

    def test_a_forecast_that_just_covers_the_window_is_used(self, short_window):
        data = short_window(soc=30.0, solcast_today=_dark_forecast(slots=6))

        assert data.load_shift_signal == "REDUCE_LOAD"

    def test_forecast_error_is_hold(self, window, monkeypatch):
        def boom(*args, **kwargs):
            raise ValueError("bad forecast")

        monkeypatch.setattr(
            "custom_components.localshift.engine.excess_solar_signals."
            "get_solar_for_15min_slot",
            boom,
        )

        data = window(soc=30.0)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_window_end_comes_from_the_plan(self, window, short_window):
        """Plan window ends 20:00: one hour of load, so 40% covers it."""
        plan = _window_plan(EVENING, 4)

        assert window(soc=40.0, optimizer_decisions=plan).load_shift_signal == "HOLD"
        assert short_window(soc=40.0).load_shift_signal == "REDUCE_LOAD"

    def test_window_end_skips_past_and_malformed_slots(self, window):
        past = _window_plan(EVENING - timedelta(hours=2), 4)
        bad = [{**_slot(dw=True), "timestamp_iso": "not a time"}]
        plan = [_slot(), *past, *bad, *_window_plan(EVENING, 4)]

        data = window(soc=80.0, optimizer_decisions=plan)

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh == pytest.approx(
            window(soc=80.0).load_shift_window_spare_kwh + 2.0, abs=0.1
        )

    def test_an_overrun_past_the_plans_last_window_block_is_hold(self, short_window):
        """Only tomorrow's window is left in the plan: that is not this window's end."""
        tomorrow = EVENING + timedelta(days=1)
        late = datetime(2026, 12, 10, 22, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        data = short_window(
            now=late,
            soc=30.0,
            solcast_today=_dark_forecast("22:00"),
            optimizer_decisions=[
                *_window_plan(EVENING - timedelta(hours=2), 8),
                *_window_plan(tomorrow, 4),
            ],
        )

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_a_far_off_plan_end_is_unknown(self, short_window):
        """An end more than 12 h away is a different window."""
        data = short_window(
            soc=30.0,
            solcast_today=_dark_forecast(slots=48),
            optimizer_decisions=_window_plan(EVENING, 4 * 13),
        )

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None

    def test_a_far_off_clock_end_is_unknown(self, short_window):
        """Active at 03:00 with no plan: the 22:00 end is 19 h away, not this window's."""
        early = datetime(2026, 12, 10, 3, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        data = short_window(
            now=early, soc=30.0, solcast_today=_dark_forecast("00:00", 48)
        )

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None

    def test_a_shortfall_left_over_from_an_earlier_window_restarts(self, window):
        """A manual override skips the signals, so nothing reset the clock between."""
        data = CoordinatorData()
        data.load_shift_window_short_since = EVENING - timedelta(days=1)

        window(data=data, soc=30.0)

        assert data.load_shift_signal == "HOLD"
        assert "confirming" in data.load_shift_reason
        assert data.load_shift_reduce_latched_until is None
        assert data.load_shift_window_short_since == EVENING

    def test_a_shortfall_dated_in_the_future_restarts(self, window):
        data = CoordinatorData()
        data.load_shift_window_short_since = EVENING + timedelta(hours=1)

        window(data=data, soc=30.0)

        assert data.load_shift_window_short_since == EVENING

    def test_a_late_window_with_no_plan_is_hold(self, short_window):
        """Past the clock end with no plan slot the end is unknown, not tomorrow's."""
        late = datetime(2026, 12, 10, 22, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE)

        data = short_window(now=late, soc=30.0, solcast_today=_dark_forecast("22:00"))

        assert data.load_shift_signal == "HOLD"
        assert data.load_shift_window_spare_kwh is None
        assert data.load_shift_reduce_latched_until is None


def _outlook_plan(socs, start: datetime = EVENING) -> list[dict]:
    plan = _window_plan(start, len(socs))
    for slot, soc in zip(plan, socs, strict=True):
        slot.update(predicted_soc_pct=soc, grid_import_kwh=0.254)
    return plan


_outlook = attrgetter(
    "load_shift_window_battery_empty_at", "load_shift_window_plan_import_kwh"
)
EMPTIES = (30, 20.4, 20, 20)
SECOND_SLOT = EVENING + timedelta(minutes=15)
TOMORROW = [_slot(), *_outlook_plan((20, 20), EVENING + timedelta(days=1))]


class TestWindowPlanOutlook:
    @pytest.mark.parametrize(
        ("plan", "overrides", "expected"),
        [
            (_outlook_plan(EMPTIES), {}, (SECOND_SLOT, 1.02)),
            ([*_outlook_plan((60, 50)), *TOMORROW], {}, (None, 0.51)),
            (
                _outlook_plan((45, 40)),
                {"planner_discharge_floor_pct": 40.0},
                (SECOND_SLOT, 0.51),
            ),
            (_outlook_plan((35, 30)), {"soc": 20.3}, (EVENING, 0.51)),
            (_outlook_plan(EMPTIES), {"plan_made": False}, (None, None)),
            (
                _outlook_plan(EMPTIES),
                {"optimizer_summary": {"stale_inputs": ["soc"]}},
                (None, None),
            ),
            (TOMORROW, {}, (None, None)),
            (_outlook_plan((20,), SECOND_SLOT), {}, (None, None)),
        ],
        ids="empties lasts away at_floor failed stale tomorrow_only no_now".split(),
    )
    def test_outlook(self, window, plan, overrides, expected):
        overrides = {"soc": 80.0, "planner_discharge_floor_pct": 20.0, **overrides}

        assert _outlook(window(optimizer_decisions=plan, **overrides)) == expected

    def test_outside_the_window_clears_and_the_signal_is_untouched(self, window, wired):
        plan = _outlook_plan(EMPTIES)
        with_outlook = window(
            optimizer_decisions=plan, planner_discharge_floor_pct=20.0
        )
        without = window(optimizer_decisions=plan)

        assert _outlook(without) == (None, None)
        for field in ("signal", "reason", "recommended_kw", "window_spare_kwh"):
            name = f"load_shift_{field}"
            assert getattr(with_outlook, name) == getattr(without, name)
        cleared = wired(data=with_outlook, demand_window_active=False)
        assert _outlook(cleared) == (None, None)

    def test_manual_override_clears_earlier_values(self, computation_engine):
        data = CoordinatorData()
        data.manual_override = True
        data.load_shift_window_battery_empty_at = EVENING
        data.load_shift_window_plan_import_kwh = 1.0

        computation_engine.compute_derived_values(data)

        assert _outlook(data) == (None, None)


class TestWindowSignalDirect:
    def test_now_defaults_to_the_wall_clock(self):
        data = CoordinatorData()
        end = datetime.now(tz=UTC) + timedelta(hours=2)

        ExcessSolarEngine._window_signal(data, None, -1.0, end, 1.0)
        later = datetime.now(tz=UTC) + timedelta(
            minutes=WINDOW_CONFIRM_MINUTES, seconds=5
        )
        signal, kw, _, _, _ = ExcessSolarEngine._window_signal(
            data, later, -1.0, end, 1.0
        )

        assert (signal, kw) == ("REDUCE_LOAD", -1.0)
        assert data.load_shift_reduce_latched_until == end

    def test_now_defaults_without_a_window_end(self):
        signal, kw, _, _, _ = ExcessSolarEngine._window_signal(
            CoordinatorData(), None, None, None, 1.0
        )

        assert (signal, kw) == ("HOLD", 0.0)


@pytest.mark.parametrize("load_available", [True, False])
def test_an_unreadable_load_is_not_surplus_solar(wired, load_available):
    """#1312: a 0.0 placeholder load is not a house drawing nothing."""
    data = wired(load_power_kw=0.0, load_power_available=load_available)

    assert data.excess_solar_available is load_available
    assert (data.current_excess_rate_kw > 0) is load_available
