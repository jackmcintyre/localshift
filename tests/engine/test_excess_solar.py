"""Load-shift recommendation stays inside real headroom (#1278).

Live case: battery 96%, target 100% at window entry, 0.44 kW of surplus and
1.7 kWh of excess left before the battery is full. The signal said
INCREASE_LOAD +5 kW "safe" for 60 minutes, because the recommendation was the
simulator's largest passing test load and nothing tied it to the surplus or to
the energy left. These tests drive ``ExcessSolarEngine.compute_load_shift_signal``
and ``plan_grid_charge_before_window`` directly; the wired path through
``ExcessSolarSignalsEngine.compute_signals`` is in ``test_excess_solar_signals.py``.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.excess_solar import (
    ExcessSolarEngine,
    plan_grid_charge_before_window,
)

PLAN_CHARGE_REASON = "Plan buys grid energy before the demand window"


def _engine() -> ExcessSolarEngine:
    entry = MagicMock()
    entry.options = {"battery_target": 100}
    return ExcessSolarEngine(
        entry=entry,
        estimate_hourly_consumption_kw=lambda *a, **k: (0.5, "stub"),
        simulate_with_additional_load=lambda **k: False,
    )


def _data(**overrides) -> CoordinatorData:
    data = CoordinatorData()
    data.soc = 96.0
    data.solcast_today = [{"period_start": "2026-12-10T13:00:00", "pv_estimate": 5.0}]
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


def _signal(
    safe_additional_load: float,
    excess_until_full: float,
    excess_next_2h: float = 6.0,
    fill_point_minutes: int | None = None,
    **kwargs,
) -> tuple[str, float, int, str, str]:
    return _engine().compute_load_shift_signal(
        data=_data(),
        excess_by_windows={
            "excess_until_battery_full_kwh": excess_until_full,
            "excess_next_2h_kwh": excess_next_2h,
        },
        negative_fit_start=None,
        safe_additional_load=safe_additional_load,
        grid_charge_risk=False,
        fill_point_minutes=fill_point_minutes,
        **kwargs,
    )


class TestHeadroomCap:
    def test_issue_numbers_are_capped_below_the_increase_threshold(self):
        """0.44 kW surplus (the safe load after the surplus cap), 1.7 kWh, 60 min.

        Before #1278 this returned ("INCREASE_LOAD", 5.0, 60, ...) when given the
        simulator's 5.0; the surplus cap now hands in 0.44, and 0.4 kW is below
        the 0.5 kW threshold, so the signal maintains.
        """
        signal, recommended_kw, duration, _, _ = _signal(0.44, excess_until_full=1.7)

        assert (signal, recommended_kw, duration) == ("MAINTAIN_LOAD", 0.0, 0)

    def test_energy_left_bounds_the_rate_over_the_duration(self):
        """5 kW passes the simulation, but 1.7 kWh over an hour is 1.7 kW."""
        signal, recommended_kw, duration, reason, _ = _signal(
            5.0, excess_until_full=1.7, fill_point_minutes=60
        )

        assert (signal, recommended_kw, duration) == ("INCREASE_LOAD", 1.7, 60)
        assert reason == "Excess solar: 1.7kWh before battery full"
        assert recommended_kw * duration / 60 <= 1.7

    def test_longer_duration_lowers_the_rate(self):
        _, recommended_kw, duration, _, _ = _signal(
            5.0, excess_until_full=3.0, fill_point_minutes=120
        )

        assert (recommended_kw, duration) == (1.5, 120)

    def test_short_duration_does_not_stretch_the_energy(self):
        """Under an hour the budget is spread over an hour, not compressed."""
        _, recommended_kw, duration, _, _ = _signal(
            5.0, excess_until_full=1.2, fill_point_minutes=20
        )

        assert (recommended_kw, duration) == (1.2, 20)

    def test_recommendation_rounds_down_not_up(self):
        """0.46 kW must not be published as 0.5 kW; 1.66 kW not as 1.7 kW."""
        _, recommended_kw, _, _, _ = _signal(
            1.66, excess_until_full=5.0, fill_point_minutes=60
        )

        assert recommended_kw == 1.6

    def test_battery_full_all_surplus_is_shiftable(self):
        """At 100% everything forecast is excess, so the surplus alone binds."""
        signal, recommended_kw, _, _, _ = _signal(
            3.2, excess_until_full=12.0, fill_point_minutes=None
        )

        assert (signal, recommended_kw) == ("INCREASE_LOAD", 3.2)

    def test_two_hour_branch_is_still_half_the_two_hour_excess(self):
        signal, recommended_kw, duration, _, _ = _signal(
            5.0, excess_until_full=0.5, excess_next_2h=3.0
        )

        assert (signal, recommended_kw, duration) == ("INCREASE_LOAD", 1.5, 60)

    @pytest.mark.parametrize("safe_kw", [0.0, 0.3, 0.5])
    def test_no_surplus_maintains(self, safe_kw):
        signal, recommended_kw, _, reason, _ = _signal(safe_kw, excess_until_full=8.0)

        assert (signal, recommended_kw) == ("MAINTAIN_LOAD", 0.0)
        assert reason == "Current balance is optimal"


class TestNearTheWindow:
    def test_duration_ends_at_the_window(self):
        signal, recommended_kw, duration, _, _ = _signal(
            5.0, excess_until_full=6.0, fill_point_minutes=120, minutes_to_window=40
        )

        assert (signal, duration) == ("INCREASE_LOAD", 40)
        assert recommended_kw == 5.0

    @pytest.mark.parametrize("minutes", [0, 5, 14])
    def test_too_close_to_the_window_maintains(self, minutes):
        signal, recommended_kw, duration, _, _ = _signal(
            5.0,
            excess_until_full=6.0,
            fill_point_minutes=120,
            minutes_to_window=minutes,
        )

        assert (signal, recommended_kw, duration) == ("MAINTAIN_LOAD", 0.0, 0)


class TestPlanGridCharge:
    def test_plan_grid_charge_blocks_increase(self):
        signal, recommended_kw, duration, reason, confidence = _signal(
            5.0, excess_until_full=6.0, plan_grid_charge=True
        )

        assert (signal, recommended_kw, duration) == ("MAINTAIN_LOAD", 0.0, 0)
        assert reason == PLAN_CHARGE_REASON
        assert confidence == "high"

    def test_risk_still_reduces_ahead_of_plan_charge(self):
        signal, *_ = _engine().compute_load_shift_signal(
            data=_data(),
            excess_by_windows={"excess_until_battery_full_kwh": 6.0},
            negative_fit_start=None,
            safe_additional_load=0.0,
            grid_charge_risk=True,
            fill_point_minutes=None,
            plan_grid_charge=True,
        )

        assert signal == "REDUCE_LOAD"


def _slot(action: str = "hold", reason: str = "IDLE", dw: bool = False) -> dict:
    return {
        "action": action,
        "reason_code": reason,
        "grid_charge": action.startswith("charge_grid"),
        "is_demand_window": dw,
    }


class TestPlanGridChargeBeforeWindow:
    def test_empty_plan(self):
        assert plan_grid_charge_before_window([]) == (False, False)

    def test_no_grid_charge(self):
        assert plan_grid_charge_before_window([_slot(), _slot()]) == (False, False)

    def test_target_top_up_is_charge_and_shortfall(self):
        plan = [_slot(), _slot("charge_grid_boost", "TARGET_SHORTFALL_RISK")]

        assert plan_grid_charge_before_window(plan) == (True, True)

    def test_cheap_import_is_charge_without_shortfall(self):
        plan = [_slot("charge_grid_normal", "CHEAP_IMPORT_WINDOW"), _slot()]

        assert plan_grid_charge_before_window(plan) == (True, False)

    def test_charges_after_the_window_starts_do_not_count(self):
        plan = [
            _slot(),
            _slot(dw=True),
            _slot("charge_grid_normal", "TARGET_SHORTFALL_RISK"),
        ]

        assert plan_grid_charge_before_window(plan) == (False, False)

    def test_strict_hold_import_is_not_a_grid_charge(self):
        assert plan_grid_charge_before_window([_slot("hold_strict")]) == (False, False)
