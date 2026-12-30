"""Excess solar signal orchestration for computation engine."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta

from homeassistant.config_entries import ConfigEntry

from ..const import (
    CONF_BATTERY_TARGET,
    CONF_DEMAND_WINDOW_END,
    CONF_DEMAND_WINDOW_START,
    CONF_LOAD_SHIFT_MARGIN,
    CONF_MINIMUM_TARGET_SOC,
    DEFAULT_BATTERY_TARGET,
    DEFAULT_DEMAND_WINDOW_END,
    DEFAULT_DEMAND_WINDOW_START,
    DEFAULT_LOAD_SHIFT_MARGIN,
    DEFAULT_MINIMUM_TARGET_SOC,
)
from ..coordinator.data import CoordinatorData
from ..forecast.solar import get_solar_for_15min_slot, solcast_span
from .excess_solar import (
    WINDOW_MAX_SPAN,
    floor_kw,
    next_window_start,
    plan_grid_charge_before_window,
    window_load_kw_at,
    window_spare_kwh,
)

_LOGGER = logging.getLogger(__name__)


class ExcessSolarSignalsEngine:
    """Compute high-level excess-solar load-shifting signals."""

    def __init__(
        self,
        entry: ConfigEntry,
        calculate_excess_by_windows: Callable[..., dict[str, float]],
        find_nearest_negative_fit_window: Callable[..., tuple[datetime | None, int]],
        calculate_excess_until_negative_fit: Callable[..., float],
        find_battery_fill_point: Callable[..., int | None],
        calculate_safe_additional_load: Callable[..., tuple[float, bool]],
        compute_load_shift_signal: Callable[..., tuple[str, float, int, str, str]],
        get_historical_hourly_averages: Callable[[], dict[int, float]],
        recent_load_1hr_getter: Callable[[], float],
        parse_time_option: Callable[[str, str], time],
    ) -> None:
        """Initialize engine dependencies (Phase 4, #441)."""
        self.entry = entry
        self._calculate_excess_by_windows = calculate_excess_by_windows
        self._find_nearest_negative_fit_window = find_nearest_negative_fit_window
        self._calculate_excess_until_negative_fit = calculate_excess_until_negative_fit
        self._find_battery_fill_point = find_battery_fill_point
        self._calculate_safe_additional_load = calculate_safe_additional_load
        self._compute_load_shift_signal = compute_load_shift_signal
        self._get_historical_hourly_averages = get_historical_hourly_averages
        self._recent_load_1hr_getter = recent_load_1hr_getter
        self._parse_time_option = parse_time_option

    def compute_signals(
        self,
        data: CoordinatorData,
        now_dt: datetime,
    ) -> None:
        """Compute excess-solar values and load-shift recommendations."""
        target_pct = float(
            self.entry.options.get(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )
        min_soc_pct = float(
            self.entry.options.get(CONF_MINIMUM_TARGET_SOC, DEFAULT_MINIMUM_TARGET_SOC)
        )
        demand_window_start = self._parse_time_option(
            CONF_DEMAND_WINDOW_START, DEFAULT_DEMAND_WINDOW_START
        )

        all_solcast = [*data.solcast_today, *data.solcast_tomorrow]

        hourly_avg_kw = self._get_historical_hourly_averages()
        recent_load_kw = self._recent_load_1hr_getter()

        # #1312: with the load unreadable there is no known surplus.
        current_excess_kw = (
            max(0.0, data.solar_power_kw - data.load_power_kw)
            if data.load_power_available
            else 0.0
        )
        data.current_excess_rate_kw = round(current_excess_kw, 2)

        current_5min = (now_dt.minute // 5) * 5
        base_slot = now_dt.replace(minute=current_5min, second=0, microsecond=0)
        current_hour = base_slot.hour

        excess_by_windows = self._calculate_excess_by_windows(
            base_slot=base_slot,
            all_solcast=all_solcast,
            historical_avg_kw=hourly_avg_kw,
            current_load_kw=data.load_power_kw,
            recent_load_kw=recent_load_kw,
            current_soc=data.soc,
            target_pct=target_pct,
            current_hour=current_hour,
            dw_start_time=demand_window_start,
        )

        data.excess_solar_current_hour_kwh = excess_by_windows.get(
            "excess_current_hour_kwh", 0.0
        )
        data.excess_solar_next_2h_kwh = excess_by_windows.get("excess_next_2h_kwh", 0.0)
        data.excess_solar_next_4h_kwh = excess_by_windows.get("excess_next_4h_kwh", 0.0)
        data.excess_until_battery_full_kwh = excess_by_windows.get(
            "excess_until_battery_full_kwh", 0.0
        )

        negative_fit_start, negative_fit_duration = (
            self._find_nearest_negative_fit_window(data.feed_in_forecast, now_dt)
        )
        data.negative_fit_window_start = negative_fit_start
        data.negative_fit_window_duration_minutes = negative_fit_duration

        data.excess_until_negative_fit_kwh = self._calculate_excess_until_negative_fit(
            base_slot=base_slot,
            negative_fit_start=negative_fit_start,
            all_solcast=all_solcast,
            historical_avg_kw=hourly_avg_kw,
            current_load_kw=data.load_power_kw,
            recent_load_kw=recent_load_kw,
            current_soc=data.soc,
            target_pct=target_pct,
            current_hour=current_hour,
        )

        fill_point_minutes = self._find_battery_fill_point(
            start_soc=data.soc,
            start_slot=base_slot,
            all_solcast=all_solcast,
            historical_avg_kw=hourly_avg_kw,
            current_load_kw=data.load_power_kw,
            recent_load_kw=recent_load_kw,
            current_hour=current_hour,
        )
        data.time_until_battery_full_minutes = fill_point_minutes or 0

        safe_additional_load, grid_charge_risk = self._calculate_safe_additional_load(
            base_slot=base_slot,
            all_solcast=all_solcast,
            historical_avg_kw=hourly_avg_kw,
            current_load_kw=data.load_power_kw,
            recent_load_kw=recent_load_kw,
            current_soc=data.soc,
            target_pct=target_pct,
            dw_start_time=demand_window_start,
            effective_cheap_price=data.effective_cheap_price,
            general_forecast=data.general_forecast,
            min_soc_pct=min_soc_pct,
            current_hour=current_hour,
        )
        # #1278: the simulator only says which test load avoids grid charging.
        # Anything above the live surplus is drawn from the battery or the grid,
        # anything beyond the energy the battery can spare before the window
        # leaves it short at window entry, and any load before a planned grid
        # charge is bought from the grid.
        before_window_kwh = excess_by_windows.get("excess_before_window_kwh")
        safe_additional_load = min(safe_additional_load, current_excess_kw)
        if before_window_kwh is not None:
            # Spread over at least an hour, as the recommendation is.
            safe_additional_load = min(safe_additional_load, before_window_kwh)
        plan_grid_charge, plan_shortfall_charge = plan_grid_charge_before_window(
            data.optimizer_decisions, now_dt
        )
        if plan_grid_charge:
            safe_additional_load = 0.0

        minutes_to_window = int(
            (next_window_start(now_dt, demand_window_start) - now_dt).total_seconds()
            // 60
        )

        window_end = None
        spare_kwh = None
        if data.demand_window_active:
            window_end = self._window_end(data, now_dt)
            spare_kwh = self._window_spare_kwh(
                data=data,
                now_dt=now_dt,
                window_end=window_end,
                all_solcast=all_solcast,
                hourly_avg_kw=hourly_avg_kw,
                recent_load_kw=recent_load_kw,
                floor_pct=min_soc_pct,
            )
        data.load_shift_window_spare_kwh = (
            round(spare_kwh, 2) if spare_kwh is not None else None
        )
        (
            data.load_shift_window_battery_empty_at,
            data.load_shift_window_plan_import_kwh,
        ) = self._window_plan_outlook(data, now_dt, window_end)

        signal, recommended_kw, duration, reason, confidence = (
            self._compute_load_shift_signal(
                data=data,
                excess_by_windows=excess_by_windows,
                negative_fit_start=negative_fit_start,
                safe_additional_load=safe_additional_load,
                grid_charge_risk=grid_charge_risk,
                fill_point_minutes=fill_point_minutes,
                minutes_to_window=minutes_to_window,
                plan_grid_charge=plan_grid_charge,
                plan_shortfall_charge=plan_shortfall_charge,
                now=now_dt,
                window_spare_kwh=spare_kwh,
                window_end=window_end,
                window_margin_kwh=float(
                    self.entry.options.get(
                        CONF_LOAD_SHIFT_MARGIN, DEFAULT_LOAD_SHIFT_MARGIN
                    )
                ),
            )
        )
        # An INCREASE_LOAD recommendation is also bounded by the energy left over
        # its duration, so the safe figure published with it is that bound too.
        if signal == "INCREASE_LOAD":
            safe_additional_load = min(safe_additional_load, recommended_kw)
        safe_additional_load = floor_kw(safe_additional_load)
        data.safe_additional_load_kw = safe_additional_load
        data.grid_charge_risk = grid_charge_risk or plan_shortfall_charge
        data.load_shift_signal = signal
        data.load_shift_recommended_kw = round(recommended_kw, 1)
        data.load_shift_recommended_duration_minutes = duration
        data.load_shift_reason = reason
        data.load_shift_confidence = confidence

        data.can_add_load_now = (
            data.excess_solar_next_2h_kwh > 0.5
            and safe_additional_load > 0.5
            and not grid_charge_risk
            and not data.demand_window_active
            and not data.manual_override
        )

        battery_charging = data.battery_power_kw < -0.1
        battery_near_full = data.soc > 80
        solar_exceeds_load = data.solar_power_kw > data.load_power_kw + 0.5

        data.excess_solar_available = (
            solar_exceeds_load
            and (battery_near_full or battery_charging)
            and not data.demand_window_active
            and data.can_add_load_now
        )

        _LOGGER.debug(
            "Excess solar: available=%s, can_add_load=%s, signal=%s, safe_kw=%.1f, next_2h=%.1fkWh",
            data.excess_solar_available,
            data.can_add_load_now,
            data.load_shift_signal,
            data.safe_additional_load_kw,
            data.excess_solar_next_2h_kwh,
        )

    def _window_end(self, data: CoordinatorData, now_dt: datetime) -> datetime | None:
        """When the active demand window ends: the plan's last window slot, else the clock.

        None when the plan has no window slot and the clock end has already passed
        (a window that runs past midnight with no plan): the answer is unknown,
        not a walk to tomorrow.
        """
        # The plan block the window is in: contiguous window slots that have
        # started and not yet all ended. A later block is a future window, not this.
        block_start: datetime | None = None
        end: datetime | None = None
        for decision in data.optimizer_decisions:
            if not decision.get("is_demand_window"):
                if (
                    end is not None
                    and block_start is not None
                    and block_start <= now_dt
                ):
                    break
                block_start = end = None
                continue
            try:
                start = datetime.fromisoformat(decision["timestamp_iso"])
                slot_end = start + timedelta(
                    minutes=decision.get("slot_interval_minutes") or 0
                )
            except (KeyError, TypeError, ValueError):
                continue
            if slot_end > now_dt:
                block_start = start if block_start is None else block_start
                end = slot_end
        if end is not None and block_start is not None and block_start <= now_dt:
            return end if end - now_dt <= WINDOW_MAX_SPAN else None
        end_time = self._parse_time_option(
            CONF_DEMAND_WINDOW_END, DEFAULT_DEMAND_WINDOW_END
        )
        clock_end = now_dt.replace(
            hour=end_time.hour, minute=end_time.minute, second=0, microsecond=0
        )
        if not now_dt < clock_end <= now_dt + WINDOW_MAX_SPAN:
            return None
        return clock_end

    @staticmethod
    def _window_plan_outlook(
        data: CoordinatorData, now_dt: datetime, window_end: datetime | None
    ) -> tuple[datetime | None, float | None]:
        """When the plan empties the battery this window, and its grid import.

        (None, None) is "don't know"; a plan that never empties is (None, kWh).
        """
        floor = data.planner_discharge_floor_pct
        if (
            window_end is None
            or floor is None
            or not data.plan_made  # a failed cycle leaves the old decisions
            or data.optimizer_summary.get("stale_inputs")
        ):
            return None, None
        slots: list[tuple[datetime, dict]] = []
        for decision in data.optimizer_decisions:
            if not decision.get("is_demand_window"):
                continue
            start = datetime.fromisoformat(decision["timestamp_iso"])
            end = start + timedelta(minutes=decision["slot_interval_minutes"])
            if end > now_dt and start < window_end:
                slots.append((start, decision))
        if not slots or slots[0][0] > now_dt:
            return None, None
        # A battery resting on its floor can read a fraction above it; the same
        # 0.5 point allowance as engine/reason_codes.py.
        floor += 0.5
        at_floor = data.soc <= floor  # already there: the current slot matches
        empty_at = next(
            (t for t, d in slots if at_floor or d["predicted_soc_pct"] <= floor), None
        )
        return empty_at, round(sum(d["grid_import_kwh"] for _, d in slots), 2)

    @staticmethod
    def _window_spare_kwh(
        data: CoordinatorData,
        now_dt: datetime,
        window_end: datetime | None,
        all_solcast: list[dict],
        hourly_avg_kw: dict[int, float],
        recent_load_kw: float,
        floor_pct: float,
    ) -> float | None:
        """Spare energy at the window's end (negative when short); None if unknown."""
        if window_end is None or not data.solcast_today:
            return None
        if not hourly_avg_kw or recent_load_kw <= 0:
            return None
        if not data.soc_available or data.soc is None:
            return None
        # A forecast that stops short of the window reads as no sun, which would
        # arm the signal on a stale feed.
        span = solcast_span(all_solcast)
        if span is None or span[0] > now_dt or span[1] < window_end:
            return None
        try:
            return window_spare_kwh(
                now=now_dt,
                window_end=window_end,
                soc_pct=data.soc,
                floor_pct=floor_pct,
                load_kw_at=window_load_kw_at(
                    now_dt,
                    recent_load_kw,
                    lambda hour: hourly_avg_kw.get(hour, recent_load_kw),
                ),
                solar_kwh_at=lambda slot: get_solar_for_15min_slot(all_solcast, slot),
            )
        except (TypeError, ValueError, ArithmeticError):
            return None
