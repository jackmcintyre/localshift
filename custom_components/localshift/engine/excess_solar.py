"""Excess-solar and load-shifting helpers for forecast computation."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from ..const import (
    BATTERY_CAPACITY_KWH,
    CHARGE_EFFICIENCY,
    CHARGE_RATE_SOLAR_KW,
    DEFAULT_LOAD_SHIFT_MARGIN,
    DISCHARGE_EFFICIENCY,
)
from ..coordinator.data import CoordinatorData
from ..forecast.solar import get_solar_for_15min_slot
from .price_calculator import get_price_for_slot_or_none
from .types import PlannerReasonCode

MIN_INCREASE_KW = 0.5
"""A recommendation must exceed this to be worth acting on."""

MIN_INCREASE_LEAD_MINUTES = 15
"""No INCREASE_LOAD with less than this left before the demand window (#1278)."""

PLAN_GRID_CHARGE_REASON = "Plan buys grid energy before the demand window"
PLAN_TOP_UP_REASON = "Plan tops up from the grid to reach the demand-window target"


WINDOW_LOAD_HALF_LIFE_HOURS = 1.0
"""Hours for the recent load's departure from the profile to halve (#1390)."""

WINDOW_HOLD_REASON = "Demand window active - maintain current loads"
WINDOW_COVERED_REASON = (
    "Demand window active - enough battery for the window at the recent load"
)

WINDOW_SLOT_MINUTES = 15
# The estimate must stay under the margin this long before REDUCE_LOAD latches: one
# noisy reading, or several computes of the same input, must not hold the signal
# for the rest of the window.
WINDOW_CONFIRM_MINUTES = 10
# A window end, or a shortfall first seen, further than this from now belongs to a
# different window: the answer is unknown, not a walk (or a confirmation) across it.
WINDOW_MAX_SPAN = timedelta(hours=12)
WINDOW_CONFIRMING_REASON = "Demand window active - the estimate looks short, confirming"


def window_spare_kwh(
    now: datetime,
    window_end: datetime,
    soc_pct: float,
    floor_pct: float,
    load_kw_at: Callable[[datetime], float],
    solar_kwh_at: Callable[[datetime], float],
) -> float:
    """Energy the battery has left at the window's end, after any shortfall (#1390).

    Walks the battery from ``now`` to ``window_end`` in 15-minute slots: solar
    first covers the house, a surplus charges the battery (to its capacity, at
    the solar charge rate), a deficit is drawn from the energy above the floor.
    Whatever the battery cannot cover once it reaches the floor is unmet, which
    is what would be bought from the grid. The result is the usable energy still
    above the floor at the end, minus the unmet energy: negative when short.

    ``solar_kwh_at(slot_start)`` is the forecast energy of a whole 15-minute
    slot; the last slot is cut to the window's end.
    """
    capacity = BATTERY_CAPACITY_KWH
    floor_kwh = floor_pct / 100 * capacity
    stored_kwh = soc_pct / 100 * capacity
    unmet_kwh = 0.0
    slot = timedelta(minutes=WINDOW_SLOT_MINUTES)
    start = now
    while start < window_end:
        step = min(slot, window_end - start)
        scale = step / slot
        net_kwh = solar_kwh_at(start) * scale - load_kw_at(start) * (
            step.total_seconds() / 3600
        )
        if net_kwh >= 0:
            room_kwh = (capacity - stored_kwh) / CHARGE_EFFICIENCY
            charge_kwh = min(
                net_kwh,
                CHARGE_RATE_SOLAR_KW * step.total_seconds() / 3600,
                max(0.0, room_kwh),
            )
            stored_kwh += charge_kwh * CHARGE_EFFICIENCY
        else:
            draw_kwh = -net_kwh / DISCHARGE_EFFICIENCY
            available_kwh = max(0.0, stored_kwh - floor_kwh)
            if draw_kwh <= available_kwh:
                stored_kwh -= draw_kwh
            else:
                unmet_kwh += (draw_kwh - available_kwh) * DISCHARGE_EFFICIENCY
                stored_kwh -= available_kwh
        start += step
    return max(0.0, stored_kwh - floor_kwh) * DISCHARGE_EFFICIENCY - unmet_kwh


def window_load_kw_at(
    now: datetime,
    recent_load_kw: float,
    profile_kw: Callable[[int], float],
) -> Callable[[datetime], float]:
    """In-window load estimate: the recent actual load, fading into the profile (#1390).

    The profile gives the load for each hour. The gap between the recent actual
    load and the profile for the current hour is carried forward and halves every
    ``WINDOW_LOAD_HALF_LIFE_HOURS``, so a hot afternoon's load is not assumed to
    last until the window ends, and a quiet one is not either.
    """
    gap_kw = recent_load_kw - profile_kw(now.hour)

    def load_kw_at(slot_start: datetime) -> float:
        hours_ahead = max(0.0, (slot_start - now).total_seconds() / 3600)
        fade = 0.5 ** (hours_ahead / WINDOW_LOAD_HALF_LIFE_HOURS)
        return max(0.0, profile_kw(slot_start.hour) + gap_kw * fade)

    return load_kw_at


def floor_kw(kw: float) -> float:
    """Round a kW figure down to 0.1 kW, so a published value never exceeds its bound."""
    return math.floor(kw * 10 + 1e-9) / 10


def plan_grid_charge_before_window(
    decisions: list[dict[str, Any]],
    now: datetime | None = None,
) -> tuple[bool, bool]:
    """Whether the plan grid-charges before its next demand-window slot (#1278).

    Returns ``(grid_charge, shortfall_charge)``: any grid-charge slot ahead of the
    first demand-window slot, and whether one of them is a top-up to reach the
    window-entry target (``TARGET_SHORTFALL_RISK``). Extra load before such a slot
    is bought from the grid, whatever the simulator says. Slots that ended
    before ``now`` are skipped.
    """
    grid_charge = shortfall_charge = False
    for decision in decisions:
        if now is not None and _slot_ended(decision, now):
            continue
        if decision.get("is_demand_window"):
            break
        if decision.get("grid_charge"):
            grid_charge = True
            if decision.get("reason_code") == PlannerReasonCode.TARGET_SHORTFALL_RISK:
                shortfall_charge = True
    return grid_charge, shortfall_charge


def _slot_ended(decision: dict[str, Any], now: datetime) -> bool:
    """True when a plan slot with a parseable ``timestamp_iso`` ended by ``now``."""
    stamp = decision.get("timestamp_iso")
    if not stamp:
        return False
    try:
        start = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    if (start.tzinfo is None) != (now.tzinfo is None):
        return False
    minutes = decision.get("slot_interval_minutes") or 0
    return start + timedelta(minutes=minutes) <= now


def next_window_start(now: datetime, dw_start_time: time) -> datetime:
    """The next demand-window start strictly after ``now`` (daily window)."""
    start = now.replace(
        hour=dw_start_time.hour,
        minute=dw_start_time.minute,
        second=0,
        microsecond=0,
    )
    if start <= now:
        start += timedelta(days=1)
    return start


class ExcessSolarEngine:
    """Compute excess-solar metrics and load-shift recommendations."""

    def __init__(
        self,
        entry: ConfigEntry,
        estimate_hourly_consumption_kw: Callable[..., tuple[float, str]],
        simulate_with_additional_load: Callable[..., bool],
    ) -> None:
        """Initialize engine dependencies."""
        self.entry = entry
        self._estimate_hourly_consumption_kw = estimate_hourly_consumption_kw
        self._simulate_with_additional_load = simulate_with_additional_load

    def _calculate_excess_by_windows(
        self,
        base_slot: datetime,
        all_solcast: list[dict],
        historical_avg_kw: dict[int, float],
        current_load_kw: float,
        recent_load_kw: float,
        current_soc: float,
        target_pct: float,
        current_hour: int | None = None,
        dw_start_time: time | None = None,
    ) -> dict[str, float]:
        """Calculate excess solar energy for different time windows.

        Args:
            base_slot: Starting slot time
            all_solcast: Full Solcast forecast
            historical_avg_kw: Historical hourly load profile
            current_load_kw: Current load power
            recent_load_kw: Recent 1-hour average load
            current_soc: Current battery SOC percentage
            target_pct: Target SOC percentage
            current_hour: Current hour for load estimation

        Returns:
            Dict with excess amounts for different windows:
            - excess_current_hour_kwh
            - excess_next_2h_kwh
            - excess_next_4h_kwh
            - excess_until_battery_full_kwh
            - excess_before_window_kwh, only when ``dw_start_time`` is given

        """
        slot_fraction = 15 / 60.0  # 0.25 hours
        current_kwh = current_soc / 100 * BATTERY_CAPACITY_KWH
        target_kwh = target_pct / 100 * BATTERY_CAPACITY_KWH
        space_to_target_kwh = max(target_kwh - current_kwh, 0)

        excess_current_hour = 0.0
        excess_next_2h = 0.0
        excess_next_4h = 0.0
        excess_until_full = 0.0
        accumulated_space = space_to_target_kwh

        # Calculate for each time window
        for offset in range(16):  # 4 hours = 16 slots
            slot_start = base_slot + timedelta(minutes=15 * offset)
            slot_hour = slot_start.hour
            hours_ahead = offset / 4.0

            solar_kwh = get_solar_for_15min_slot(all_solcast, slot_start)
            load_kw, _ = self._estimate_hourly_consumption_kw(
                historical_avg_kw,
                slot_hour,
                current_hour,
                current_load_kw,
                recent_load_kw,
                hours_ahead=hours_ahead,
                day_of_week=slot_start.weekday(),
            )
            consumption_kwh = load_kw * slot_fraction
            net_kwh = solar_kwh - consumption_kwh

            if net_kwh > 0:
                # Apply charging efficiency
                excess_kwh = net_kwh * CHARGE_EFFICIENCY

                # Accumulate for time windows
                if offset < 4:  # First hour (4 slots)
                    excess_current_hour += excess_kwh
                if offset < 8:  # First 2 hours (8 slots)
                    excess_next_2h += excess_kwh
                excess_next_4h += excess_kwh  # Full 4 hours

                # Track excess until battery would be full
                if accumulated_space > 0:
                    used_for_target = min(excess_kwh, accumulated_space)
                    accumulated_space -= used_for_target
                else:
                    # Battery would be full, this is true excess
                    excess_until_full += excess_kwh

        result = {
            "excess_current_hour_kwh": round(excess_current_hour, 2),
            "excess_next_2h_kwh": round(excess_next_2h, 2),
            "excess_next_4h_kwh": round(excess_next_4h, 2),
            "excess_until_battery_full_kwh": round(excess_until_full, 2),
        }
        if dw_start_time is not None:
            result["excess_before_window_kwh"] = self._excess_before_window(
                base_slot,
                next_window_start(base_slot, dw_start_time),
                all_solcast,
                historical_avg_kw,
                current_load_kw,
                recent_load_kw,
                current_soc,
                target_pct,
                current_hour,
            )
        return result

    def _excess_before_window(
        self,
        base_slot: datetime,
        window_start: datetime,
        all_solcast: list[dict],
        historical_avg_kw: dict[int, float],
        current_load_kw: float,
        recent_load_kw: float,
        current_soc: float,
        target_pct: float,
        current_hour: int | None,
    ) -> float:
        """Energy that extra load can use before the window without a shortfall (#1278).

        Walks the battery from now to the window start with no added load. The
        divertible energy is what would be exported in that time (the battery is
        full, or solar exceeds the charge rate) plus whatever the battery would
        hold above the target at window entry. Solar after the window starts
        does not count, and a battery projected to enter under target offers
        nothing beyond its export.
        """
        slot_fraction = 15 / 60.0
        max_slot_transfer_kwh = CHARGE_RATE_SOLAR_KW * slot_fraction
        stored_kwh = current_soc / 100 * BATTERY_CAPACITY_KWH
        spill_kwh = 0.0
        slots = int((window_start - base_slot).total_seconds() // 900)

        for offset in range(max(0, min(slots, 96))):
            slot_start = base_slot + timedelta(minutes=15 * offset)
            load_kw, _ = self._estimate_hourly_consumption_kw(
                historical_avg_kw,
                slot_start.hour,
                current_hour,
                current_load_kw,
                recent_load_kw,
                hours_ahead=offset / 4.0,
                day_of_week=slot_start.weekday(),
            )
            net_kwh = get_solar_for_15min_slot(all_solcast, slot_start) - (
                load_kw * slot_fraction
            )
            if net_kwh >= 0:
                charge_kwh = min(net_kwh, max_slot_transfer_kwh)
                room_kwh = (BATTERY_CAPACITY_KWH - stored_kwh) / CHARGE_EFFICIENCY
                charge_kwh = min(charge_kwh, room_kwh)
                stored_kwh += charge_kwh * CHARGE_EFFICIENCY
                spill_kwh += net_kwh - charge_kwh
            else:
                stored_kwh = max(0.0, stored_kwh + net_kwh / DISCHARGE_EFFICIENCY)

        target_kwh = target_pct / 100 * BATTERY_CAPACITY_KWH
        above_target_kwh = max(0.0, stored_kwh - target_kwh) * DISCHARGE_EFFICIENCY
        return round(spill_kwh + above_target_kwh, 2)

    def _find_nearest_negative_fit_window(
        self,
        feed_in_forecast: list[dict],
        start_time: datetime,
        max_hours: int = 24,
    ) -> tuple[datetime | None, int]:
        """Find the next negative FIT window.

        Args:
            feed_in_forecast: Feed-in price forecast
            start_time: Start time for search
            max_hours: How many hours to search ahead

        Returns:
            (window_start, duration_minutes) or (None, 0) if no window found

        """
        # Issue #987: floor to 5 minutes, not the hour, or a window that ended
        # up to 59 minutes ago is returned as the nearest.
        base_slot = start_time.replace(
            minute=start_time.minute - start_time.minute % 5, second=0, microsecond=0
        )
        current_window_start = None
        window_duration_minutes = 0

        for offset in range(max_hours * 12):  # 5-min intervals = 12 per hour
            slot_time = base_slot + timedelta(minutes=5 * offset)
            price = get_price_for_slot_or_none(feed_in_forecast, slot_time)

            if price is not None and price <= 0:
                if current_window_start is None:
                    current_window_start = slot_time
                    window_duration_minutes = 5
                else:
                    window_duration_minutes += 5
            elif current_window_start is not None:
                # Window ended - return the first one found
                return current_window_start, window_duration_minutes

        # If window extends to end of search period
        if current_window_start is not None:
            return current_window_start, window_duration_minutes

        return None, 0

    def _calculate_excess_until_negative_fit(
        self,
        base_slot: datetime,
        negative_fit_start: datetime | None,
        all_solcast: list[dict],
        historical_avg_kw: dict[int, float],
        current_load_kw: float,
        recent_load_kw: float,
        current_soc: float,
        target_pct: float,
        current_hour: int | None = None,
    ) -> float:
        """Calculate excess solar available before negative FIT window.

        Args:
            base_slot: Starting slot time
            negative_fit_start: When negative FIT window starts (or None)
            all_solcast: Full Solcast forecast
            historical_avg_kw: Historical hourly load profile
            current_load_kw: Current load power
            recent_load_kw: Recent 1-hour average load
            current_soc: Current battery SOC percentage
            target_pct: Target SOC percentage
            current_hour: Current hour for load estimation

        Returns:
            Excess kWh available before negative FIT window

        """
        if negative_fit_start is None:
            return 0.0

        slot_fraction = 15 / 60.0  # 0.25 hours
        current_kwh = current_soc / 100 * BATTERY_CAPACITY_KWH
        target_kwh = target_pct / 100 * BATTERY_CAPACITY_KWH
        space_to_target_kwh = max(target_kwh - current_kwh, 0)

        excess_until_fit = 0.0

        # Calculate slots until negative FIT window
        slots_until_fit = int((negative_fit_start - base_slot).total_seconds() / 900)
        slots_until_fit = max(0, min(slots_until_fit, 96))  # Cap at 24 hours

        for offset in range(slots_until_fit):
            slot_start = base_slot + timedelta(minutes=15 * offset)
            slot_hour = slot_start.hour
            hours_ahead = offset / 4.0

            solar_kwh = get_solar_for_15min_slot(all_solcast, slot_start)
            load_kw, _ = self._estimate_hourly_consumption_kw(
                historical_avg_kw,
                slot_hour,
                current_hour,
                current_load_kw,
                recent_load_kw,
                hours_ahead=hours_ahead,
                day_of_week=slot_start.weekday(),
            )
            consumption_kwh = load_kw * slot_fraction
            net_kwh = solar_kwh - consumption_kwh

            if net_kwh > 0:
                excess_kwh = net_kwh * CHARGE_EFFICIENCY

                if space_to_target_kwh > 0:
                    used_for_target = min(excess_kwh, space_to_target_kwh)
                    space_to_target_kwh -= used_for_target
                else:
                    excess_until_fit += excess_kwh

        return round(excess_until_fit, 2)

    def _calculate_safe_additional_load(
        self,
        base_slot: datetime,
        all_solcast: list[dict],
        historical_avg_kw: dict[int, float],
        current_load_kw: float,
        recent_load_kw: float,
        current_soc: float,
        target_pct: float,
        dw_start_time: time,
        effective_cheap_price: float,
        general_forecast: list[dict],
        min_soc_pct: float = 0.0,
        current_hour: int | None = None,
    ) -> tuple[float, bool]:
        """Calculate max additional load that won't trigger grid charging.

        Uses simulation to find the safe threshold. Simulates the current load
        first, then progressively higher additional loads until grid charging
        would be required.

        grid_charge_risk means the current load, with nothing added, is forecast
        to need grid charging. Headroom below the largest tested load is not
        risk (#1100). An added load fails when the battery would miss the
        target at window entry, whether or not a cheap slot exists (#1278).

        Args:
            base_slot: Starting slot time
            all_solcast: Full Solcast forecast
            historical_avg_kw: Historical hourly load profile
            current_load_kw: Current load power
            recent_load_kw: Recent 1-hour average load
            current_soc: Current battery SOC percentage
            target_pct: Target SOC percentage
            dw_start_time: Demand window start time
            effective_cheap_price: Cheap price threshold
            general_forecast: Buy price forecast
            min_soc_pct: Minimum SOC floor
            current_hour: Current hour for load estimation

        Returns:
            (safe_additional_load_kw, grid_charge_risk)

        """

        def would_grid_charge(
            additional_load_kw: float, require_target: bool = False
        ) -> bool:
            return self._simulate_with_additional_load(
                base_slot=base_slot,
                all_solcast=all_solcast,
                historical_avg_kw=historical_avg_kw,
                current_load_kw=current_load_kw,
                recent_load_kw=recent_load_kw,
                current_soc=current_soc,
                target_pct=target_pct,
                dw_start_time=dw_start_time,
                effective_cheap_price=effective_cheap_price,
                general_forecast=general_forecast,
                additional_load_kw=additional_load_kw,
                min_soc_pct=min_soc_pct,
                current_hour=current_hour,
                require_target=require_target,
            )

        # The current load alone is forecast to need grid charging
        if would_grid_charge(0.0):
            return 0.0, True

        # Simulate with progressively higher loads
        # Test loads: 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0 kW
        test_loads = [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0]
        safe_load = 0.0

        for additional_load in test_loads:
            # Added load must still let the battery reach the target at window
            # entry, at any price (#1278).
            if would_grid_charge(additional_load, require_target=True):
                # This load would trigger grid charging
                # Return the previous safe value
                return safe_load, False

            safe_load = additional_load

        # All tested loads are safe
        return safe_load, False

    @staticmethod
    def _increase_candidate(
        excess_by_windows: dict[str, float],
        negative_fit_start: datetime | None,
        fill_point_minutes: int | None,
        now: datetime,
    ) -> tuple[int, float, str, str] | None:
        """Pick the INCREASE_LOAD case that applies, if any.

        Returns ``(duration_minutes, budget_kwh, reason, confidence)``, where
        ``budget_kwh`` is the excess energy that can be diverted without leaving
        the battery short (#1278), or None when there is no excess to shift.
        Every budget is also bounded by ``excess_before_window_kwh`` when present.
        """
        excess_until_full = excess_by_windows.get("excess_until_battery_full_kwh", 0)
        excess_next_2h = excess_by_windows.get("excess_next_2h_kwh", 0)

        if negative_fit_start is not None and excess_until_full > 2.0:
            duration = min(int((negative_fit_start - now).total_seconds() / 60), 120)
            return (
                max(duration, 30),
                excess_until_full,
                f"Excess solar: {excess_until_full:.1f}kWh before negative FIT at {negative_fit_start.strftime('%H:%M')}",
                "high" if excess_next_2h > 3 else "medium",
            )
        if excess_until_full > 1.0:
            return (
                min(fill_point_minutes or 60, 120),
                excess_until_full,
                f"Excess solar: {excess_until_full:.1f}kWh before battery full",
                "medium",
            )
        if excess_next_2h > 2.0:
            return (
                60,
                excess_next_2h / 2,
                f"Excess solar: {excess_next_2h:.1f}kWh available in next 2 hours",
                "medium",
            )
        return None

    @staticmethod
    def _size_increase(
        increase: tuple[int, float, str, str],
        safe_additional_load: float,
        before_window_kwh: float | None,
        minutes_to_window: int | None,
    ) -> tuple[str, float, int, str, str] | None:
        """Size an INCREASE_LOAD case, or None when too small or too late (#1278).

        The recommendation is the safe load (already capped at the live surplus)
        or the divertible energy spread over the duration, whichever is smaller.
        The energy is the case's own budget, bounded by what the battery can
        spare before the window, and is never spread over less than an hour.
        The duration ends at the window.
        """
        duration, budget_kwh, reason, confidence = increase
        if before_window_kwh is not None:
            budget_kwh = min(budget_kwh, before_window_kwh)
        if minutes_to_window is not None:
            duration = min(duration, minutes_to_window)
        recommended_kw = floor_kw(
            min(safe_additional_load, budget_kwh / max(duration / 60, 1.0))
        )
        if duration < MIN_INCREASE_LEAD_MINUTES or recommended_kw <= MIN_INCREASE_KW:
            return None
        return "INCREASE_LOAD", recommended_kw, duration, reason, confidence

    @staticmethod
    def _window_signal(
        data: CoordinatorData,
        now: datetime | None,
        spare_kwh: float | None,
        window_end: datetime | None,
        margin_kwh: float,
    ) -> tuple[str, float, int, str, str]:
        """REDUCE_LOAD or HOLD inside the demand window (#1390).

        REDUCE_LOAD only when the signal's own estimate leaves less than the margin
        above the floor at the window's end, and then it stays until the window ends: a consumer's
        back-off removes the shortfall, and the signal must not flap back with it.
        An unknown answer is HOLD, which asks nothing of a consumer.
        """
        now = now or datetime.now(tz=window_end.tzinfo if window_end else None)
        latched_until = data.load_shift_reduce_latched_until
        if latched_until is not None and now < latched_until:
            return (
                "REDUCE_LOAD",
                -1.0,
                max(1, int((latched_until - now).total_seconds() // 60)),
                "Demand window active - the estimate fell short; reducing until it ends",
                "high",
            )
        data.load_shift_reduce_latched_until = None
        if spare_kwh is None or window_end is None:
            data.load_shift_window_short_since = None
            return "HOLD", 0.0, 0, WINDOW_HOLD_REASON, "high"
        if spare_kwh >= margin_kwh:
            data.load_shift_window_short_since = None
            return "HOLD", 0.0, 0, WINDOW_COVERED_REASON, "high"
        since = data.load_shift_window_short_since
        if since is None or not timedelta(0) <= now - since <= WINDOW_MAX_SPAN:
            # none yet, or left over from an earlier window (a manual override
            # skips the signals, so nothing reset it in between)
            data.load_shift_window_short_since = since = now
        if now - since < timedelta(minutes=WINDOW_CONFIRM_MINUTES):
            return "HOLD", 0.0, 0, WINDOW_CONFIRMING_REASON, "high"
        data.load_shift_reduce_latched_until = window_end
        return (
            "REDUCE_LOAD",
            -1.0,
            max(1, int((window_end - now).total_seconds() // 60)),
            f"Demand window active - {spare_kwh:.1f} kWh spare at its end, "
            f"under the {margin_kwh:.1f} kWh margin",
            "high",
        )

    def _compute_load_shift_signal(
        self,
        data: CoordinatorData,
        excess_by_windows: dict[str, float],
        negative_fit_start: datetime | None,
        safe_additional_load: float,
        grid_charge_risk: bool,
        fill_point_minutes: int | None,
        minutes_to_window: int | None = None,
        plan_grid_charge: bool = False,
        plan_shortfall_charge: bool = False,
        now: datetime | None = None,
        window_spare_kwh: float | None = None,
        window_end: datetime | None = None,
        window_margin_kwh: float = DEFAULT_LOAD_SHIFT_MARGIN,
    ) -> tuple[str, float, int, str, str]:
        """Determine the load shift signal based on current state and forecast.

        Args:
            data: CoordinatorData with current state
            excess_by_windows: Excess amounts for different time windows
            negative_fit_start: When negative FIT window starts
            safe_additional_load: Max safe additional load in kW
            grid_charge_risk: Whether the current load, with nothing added, is
                forecast to need grid charging
            fill_point_minutes: Minutes until battery fills (or None)
            minutes_to_window: Minutes until the next demand window starts; the
                recommended duration ends there (or None for no limit)
            plan_grid_charge: The plan grid-charges before the next demand
                window, so added load would be bought from the grid
            plan_shortfall_charge: One of those charges is a top-up to reach the
                window-entry target, so the signal reduces load
            now: The cycle's time (defaults to the wall clock)
            window_spare_kwh: Energy left above the floor at the window's end,
                negative when short, or None when it could not be computed
            window_end: When the active demand window ends
            window_margin_kwh: Spare energy below which the window reads REDUCE_LOAD

        Returns:
            (signal, recommended_kw, duration_minutes, reason, confidence)

        """
        # HOLD conditions (highest priority)
        if data.demand_window_active:
            return self._window_signal(
                data, now, window_spare_kwh, window_end, window_margin_kwh
            )
        data.load_shift_reduce_latched_until = None
        data.load_shift_window_short_since = None

        if data.manual_override:
            return "HOLD", 0.0, 0, "Manual override active", "high"

        if not data.solcast_today:
            return "HOLD", 0.0, 0, "No solar forecast available", "low"

        # REDUCE_LOAD conditions
        if grid_charge_risk:
            return (
                "REDUCE_LOAD",
                -1.0,  # Suggest reducing by 1kW
                60,
                "Current load may trigger grid charging",
                "high",
            )

        if plan_shortfall_charge:
            return "REDUCE_LOAD", -1.0, 60, PLAN_TOP_UP_REASON, "high"

        if plan_grid_charge:
            return "MAINTAIN_LOAD", 0.0, 0, PLAN_GRID_CHARGE_REASON, "high"

        if safe_additional_load > MIN_INCREASE_KW:
            increase = self._increase_candidate(
                excess_by_windows,
                negative_fit_start,
                fill_point_minutes,
                now or dt_util.now(),
            )
            if increase is not None:
                sized = self._size_increase(
                    increase,
                    safe_additional_load,
                    excess_by_windows.get("excess_before_window_kwh"),
                    minutes_to_window,
                )
                if sized is not None:
                    return sized

        # Default: MAINTAIN_LOAD
        return (
            "MAINTAIN_LOAD",
            0.0,
            0,
            "Current balance is optimal",
            "medium",
        )

    def calculate_excess_by_windows(self, *args, **kwargs) -> dict[str, float]:
        """Public wrapper for excess-by-window calculation."""
        return self._calculate_excess_by_windows(*args, **kwargs)

    def find_nearest_negative_fit_window(
        self, *args, **kwargs
    ) -> tuple[datetime | None, int]:
        """Public wrapper for negative FIT window lookup."""
        return self._find_nearest_negative_fit_window(*args, **kwargs)

    def calculate_excess_until_negative_fit(self, *args, **kwargs) -> float:
        """Public wrapper for excess-before-negative-FIT calculation."""
        return self._calculate_excess_until_negative_fit(*args, **kwargs)

    def calculate_safe_additional_load(self, *args, **kwargs) -> tuple[float, bool]:
        """Public wrapper for safe additional load calculation."""
        return self._calculate_safe_additional_load(*args, **kwargs)

    def compute_load_shift_signal(
        self, *args, **kwargs
    ) -> tuple[str, float, int, str, str]:
        """Public wrapper for load-shift signal calculation."""
        return self._compute_load_shift_signal(*args, **kwargs)
