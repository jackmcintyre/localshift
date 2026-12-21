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

from datetime import UTC, datetime, time, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.localshift.const import (
    BATTERY_CAPACITY_KWH,
    CHARGE_EFFICIENCY,
    CHARGE_RATE_SOLAR_KW,
    DISCHARGE_EFFICIENCY,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.excess_solar import (
    ExcessSolarEngine,
    next_window_start,
    plan_grid_charge_before_window,
)

PLAN_CHARGE_REASON = "Plan buys grid energy before the demand window"
PLAN_TOP_UP_REASON = "Plan tops up from the grid to reach the demand-window target"
UTC = UTC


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
    excess_before_window: float | None = None,
    **kwargs,
) -> tuple[str, float, int, str, str]:
    windows = {
        "excess_until_battery_full_kwh": excess_until_full,
        "excess_next_2h_kwh": excess_next_2h,
    }
    if excess_before_window is not None:
        windows["excess_before_window_kwh"] = excess_before_window
    return _engine().compute_load_shift_signal(
        data=_data(),
        excess_by_windows=windows,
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

    def test_two_hour_branch_needs_energy_before_the_window(self):
        """Review of #1284: gross two-hour surplus is not spare at SOC 50%.

        ``excess_next_2h_kwh`` counts surplus the battery needs to reach the
        target; with nothing spare before the window there is nothing to shift.
        """
        signal, recommended_kw, _, _, _ = _signal(
            5.0, excess_until_full=0.0, excess_next_2h=3.0, excess_before_window=0.0
        )

        assert (signal, recommended_kw) == ("MAINTAIN_LOAD", 0.0)

    def test_two_hour_branch_with_spare_energy(self):
        signal, recommended_kw, duration, _, _ = _signal(
            5.0, excess_until_full=0.5, excess_next_2h=3.0, excess_before_window=4.0
        )

        assert (signal, recommended_kw, duration) == ("INCREASE_LOAD", 1.5, 60)

    def test_energy_before_the_window_bounds_every_branch(self):
        """4 h of excess after full, but only 0.9 kWh of it before the window."""
        signal, recommended_kw, _, _, _ = _signal(
            5.0, excess_until_full=6.0, fill_point_minutes=60, excess_before_window=0.9
        )

        assert (signal, recommended_kw) == ("INCREASE_LOAD", 0.9)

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

    def test_plan_top_up_reduces_with_its_own_reason(self):
        signal, recommended_kw, _, reason, _ = _signal(
            5.0,
            excess_until_full=6.0,
            plan_grid_charge=True,
            plan_shortfall_charge=True,
        )

        assert (signal, recommended_kw) == ("REDUCE_LOAD", -1.0)
        assert reason == PLAN_TOP_UP_REASON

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


def _slot(
    action: str = "hold", reason: str = "IDLE", dw: bool = False, at: str | None = None
) -> dict:
    slot = {
        "action": action,
        "reason_code": reason,
        "grid_charge": action.startswith("charge_grid"),
        "is_demand_window": dw,
    }
    if at is not None:
        slot["timestamp_iso"] = at
        slot["slot_interval_minutes"] = 15
    return slot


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

    def test_slots_that_already_ended_are_skipped(self):
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
        plan = [
            _slot(
                "charge_grid_boost",
                "TARGET_SHORTFALL_RISK",
                at="2026-12-10T12:30:00+00:00",
            ),
            _slot(at="2026-12-10T12:45:00+00:00"),
            _slot(at="2026-12-10T13:00:00+00:00"),
        ]

        assert plan_grid_charge_before_window(plan, now) == (False, False)

    def test_current_slot_counts(self):
        now = datetime(2026, 12, 10, 13, 5, tzinfo=UTC)
        plan = [
            _slot(
                "charge_grid_normal",
                "CHEAP_IMPORT_WINDOW",
                at="2026-12-10T13:00:00+00:00",
            )
        ]

        assert plan_grid_charge_before_window(plan, now) == (True, False)

    @pytest.mark.parametrize("stamp", ["not a time", "2026-12-10T12:00:00"])
    def test_unreadable_or_naive_stamps_are_kept(self, stamp):
        """A stamp that cannot be compared with now is not silently dropped."""
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
        plan = [_slot("charge_grid_normal", "CHEAP_IMPORT_WINDOW", at=stamp)]

        assert plan_grid_charge_before_window(plan, now) == (True, False)


class TestNegativeFitDurationUsesCycleTime:
    def test_duration_counts_from_the_cycle_time_not_the_wall_clock(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        signal, _, duration, reason, _ = _engine().compute_load_shift_signal(
            data=_data(),
            excess_by_windows={
                "excess_until_battery_full_kwh": 6.0,
                "excess_next_2h_kwh": 6.0,
            },
            negative_fit_start=now + timedelta(minutes=45),
            safe_additional_load=3.0,
            grid_charge_risk=False,
            fill_point_minutes=None,
            now=now,
        )

        assert signal == "INCREASE_LOAD"
        assert duration == 45
        assert "before negative FIT at 12:45" in reason


def _windows_engine(load_kw: float = 1.0) -> ExcessSolarEngine:
    entry = MagicMock()
    entry.options = {"battery_target": 100}
    return ExcessSolarEngine(
        entry=entry,
        estimate_hourly_consumption_kw=lambda *a, **k: (load_kw, "stub"),
        simulate_with_additional_load=lambda **k: False,
    )


def _solcast(day: datetime, kw_by_hour) -> list[dict]:
    return [
        {
            "period_start": (day + timedelta(minutes=30 * i)).isoformat(),
            "pv_estimate": kw_by_hour(i // 2),
        }
        for i in range(48)
    ]


def _before_window(now: datetime, soc: float, kw_by_hour, target: float = 100):
    windows = _windows_engine().calculate_excess_by_windows(
        base_slot=now,
        all_solcast=_solcast(now.replace(hour=0, minute=0), kw_by_hour),
        historical_avg_kw={},
        current_load_kw=1.0,
        recent_load_kw=1.0,
        current_soc=soc,
        target_pct=target,
        current_hour=now.hour,
        dw_start_time=time(15, 0),
    )
    return windows["excess_before_window_kwh"]


def _day_solar(kw: float):
    return lambda hour: kw if 9 <= hour < 17 else 0.0


class TestExcessBeforeWindow:
    def test_not_reported_without_a_window(self):
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
        windows = _windows_engine().calculate_excess_by_windows(
            base_slot=now,
            all_solcast=_solcast(now.replace(hour=0), _day_solar(2.5)),
            historical_avg_kw={},
            current_load_kw=1.0,
            recent_load_kw=1.0,
            current_soc=80,
            target_pct=100,
        )

        assert "excess_before_window_kwh" not in windows

    def test_solar_after_the_window_does_not_count(self):
        """Review case A: 80% at 13:00 only just fills by 15:00."""
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)

        assert _before_window(now, 80.0, _day_solar(2.5)) < 0.3

    def test_full_battery_spills_everything_before_the_window(self):
        """100% at 13:00, 1.5 kW net for 2 h: all 3 kWh would be exported."""
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)

        assert _before_window(now, 100.0, _day_solar(2.5)) == 3.0

    def test_charge_above_the_rate_limit_spills(self):
        """At 9 kW net only the solar charge rate fits in; the rest is spill."""
        now = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)

        assert _before_window(now, 10.0, _day_solar(10.0)) > 3.0

    def test_far_below_target_offers_nothing(self):
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)

        assert _before_window(now, 50.0, _day_solar(2.5)) == 0.0

    def test_room_above_a_lower_target_counts(self):
        """Full at 13:00, no solar, target 80%: the top 20% (less load) is spare."""
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)

        spare = _before_window(now, 100.0, lambda hour: 0.0, target=80)

        assert 0.0 < spare < 0.2 * 13.5

    def test_evening_drain_overnight_to_tomorrows_window(self):
        now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)

        assert _before_window(now, 30.0, lambda hour: 0.0) == 0.0


class TestNextWindowStart:
    def test_later_today(self):
        now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)

        assert next_window_start(now, time(15, 0)) == now.replace(hour=15)

    @pytest.mark.parametrize("hour", [15, 22])
    def test_at_or_after_the_start_is_tomorrow(self, hour):
        now = datetime(2026, 12, 10, hour, 0, tzinfo=UTC)

        assert next_window_start(now, time(15, 0)) == datetime(
            2026, 12, 11, 15, 0, tzinfo=UTC
        )


# --- #1390: window spare energy and the fading load estimate ---


class TestWindowSpareKwh:
    NOW = datetime(2026, 12, 10, 19, 0, tzinfo=UTC)

    @staticmethod
    def _spare(hours, soc, load_kw, solar_kwh_per_slot=0.0, floor=20.0):
        from custom_components.localshift.engine.excess_solar import window_spare_kwh

        now = TestWindowSpareKwh.NOW
        return window_spare_kwh(
            now,
            now + timedelta(hours=hours),
            soc,
            floor,
            lambda _slot: load_kw,
            lambda _slot: solar_kwh_per_slot,
        )

    def test_covered_by_the_battery(self):
        spare = self._spare(2, 80.0, 1.0)

        assert spare == pytest.approx(
            (
                (0.8 * BATTERY_CAPACITY_KWH - 2 / DISCHARGE_EFFICIENCY)
                - 0.2 * BATTERY_CAPACITY_KWH
            )
            * DISCHARGE_EFFICIENCY,
            abs=1e-6,
        )

    def test_short_is_negative_by_the_unmet_energy(self):
        spare = self._spare(3, 20.0, 1.0)

        assert spare == pytest.approx(-3.0, abs=1e-6)

    def test_solar_surplus_charges_up_to_capacity(self):
        # 2 kWh per slot of solar against 0.25 kWh of load: the battery fills.
        spare = self._spare(2, 95.0, 1.0, solar_kwh_per_slot=2.0)

        assert spare == pytest.approx(
            (BATTERY_CAPACITY_KWH - 0.2 * BATTERY_CAPACITY_KWH) * DISCHARGE_EFFICIENCY,
            abs=1e-6,
        )

    def test_charge_is_limited_by_the_charge_rate(self):
        # 10 kWh per slot is far above the 5 kW charge rate: one slot adds at most
        # rate * 0.25 h, converted at the charge efficiency.
        low = self._spare(0.25, 20.0, 0.0, solar_kwh_per_slot=10.0)

        assert low == pytest.approx(
            CHARGE_RATE_SOLAR_KW * 0.25 * CHARGE_EFFICIENCY * DISCHARGE_EFFICIENCY,
            abs=1e-6,
        )

    def test_last_slot_is_cut_to_the_window_end(self):
        full = self._spare(0.25, 80.0, 4.0)
        half = self._spare(0.125, 80.0, 4.0)

        gain = half - full
        assert gain == pytest.approx(0.5, abs=1e-6)


class TestWindowLoadFade:
    NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)

    def test_starts_at_the_recent_load_and_fades_to_the_profile(self):
        from custom_components.localshift.engine.excess_solar import window_load_kw_at

        load = window_load_kw_at(self.NOW, 6.0, lambda hour: 2.0)

        assert load(self.NOW) == pytest.approx(6.0)
        assert load(self.NOW + timedelta(hours=1)) == pytest.approx(4.0)
        assert load(self.NOW + timedelta(hours=6)) == pytest.approx(2.0, abs=0.07)

    def test_a_quiet_hour_fades_up_and_never_goes_negative(self):
        from custom_components.localshift.engine.excess_solar import window_load_kw_at

        load = window_load_kw_at(self.NOW, 0.0, lambda hour: 2.0)

        assert load(self.NOW) == pytest.approx(0.0)
        assert load(self.NOW + timedelta(hours=1)) == pytest.approx(1.0)
        assert load(self.NOW - timedelta(hours=1)) == pytest.approx(0.0)
