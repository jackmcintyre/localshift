"""Solar-only top-up runway (issue #1282).

How much longer LocalShift can wait before surplus solar alone must start
charging the battery to reach the demand-window target on time. One consumer in
``OptimizerFacade``: when to release Tesla's midday hold with a solar-only nudge
(the slack has fallen under ``precharge_runway_margin_min``: as late as is safe).
None (solar alone is not known to reach target) never latches a nudge; in a
recognised hold the facade still waits, and the backstops cover a shortfall.

Pure function of the slots the planner already built, so the bias and live
cloud corrections the facade applies to solar are already in it.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from .transitions import _tapered_stored_kwh

if TYPE_CHECKING:
    from .types import OptimizerConfig, SlotContext


def _surplus_segments(
    slots: list[SlotContext], terminal_penalty_idx: int, accuracy: float
) -> list[tuple[int, float]]:
    """Forecast surplus solar per slot, as ``(minutes, kW)``, from the END of
    slot 0 to the demand-window entry: solar minus load, floored at 0, scaled by
    ``accuracy``.

    Slot 0 already contains ``now``, so its solar is not counted: the same
    under-report-slack anchor ``DPPlanner._precharge_runway_slack_min`` uses.
    The ``accuracy`` scale matches the #1266 DW-entry gate: charge decisions
    trust only ``solar_forecast_accuracy`` of the forecast.
    """
    segments: list[tuple[int, float]] = []
    for slot in slots[1:terminal_penalty_idx]:
        width = int(slot.slot_interval_minutes)
        if width <= 0:
            continue
        surplus_kw = max(0.0, (slot.solar_kwh - slot.consumption_kwh) * 60.0 / width)
        segments.append((width, surplus_kw * accuracy))
    return segments


def _reaches_target(
    segments: list[tuple[int, float]],
    start_min: int,
    soc_pct: float,
    config: OptimizerConfig,
) -> bool:
    """Whether charging on surplus alone from ``start_min`` reaches target.

    One taper step per slot (the DP's own granularity); the slot ``start_min``
    falls in contributes only its remaining minutes.
    """
    target = config.demand_window_target_soc_pct
    capacity = config.battery_capacity_kwh
    rate_cap = config.solar_charge_rate_kw
    soc = soc_pct
    skip = start_min
    for width, kw in segments:
        if skip >= width:
            skip -= width
            continue
        minutes = width - skip
        skip = 0
        if soc >= target:
            return True
        rate = min(kw, rate_cap)
        if rate <= 0.0:
            continue
        soc += _tapered_stored_kwh(soc, rate, minutes / 60.0, config) / capacity * 100.0
    return soc >= target


def solar_topup_slack_min(
    slots: list[SlotContext],
    config: OptimizerConfig,
    terminal_penalty_idx: int | None,
    initial_soc_pct: float,
) -> float | None:
    """Minutes LocalShift can still wait before a solar-only top-up must start.

    The latest start minute (measured from the end of slot 0) from which the
    forecast surplus, discounted by ``solar_forecast_accuracy`` (as the #1266
    gate does), capped at ``solar_charge_rate_kw`` and run through the
    engine's own CV-taper charge model, still lifts SOC to
    ``demand_window_target_soc_pct`` by the demand-window entry.

    None means "solar alone is not known to reach target": the surplus does not
    cover the gap even starting now, there is no demand window in the horizon,
    or the battery constants are degenerate. A recognised hold treats None as
    "wait", not as a nudge; the backstops run first and still cover a shortfall.
    """
    if (
        terminal_penalty_idx is None
        or terminal_penalty_idx <= 1
        or terminal_penalty_idx >= len(slots)
        or config.battery_capacity_kwh <= 0.0
        or config.charge_efficiency <= 0.0
        or config.solar_charge_rate_kw <= 0.0
    ):
        return None
    try:
        datetime.fromisoformat(slots[terminal_penalty_idx].timestamp_iso)
    except (ValueError, TypeError):
        return None

    accuracy = max(0.0, min(1.0, config.solar_forecast_accuracy))
    surplus = _surplus_segments(slots, terminal_penalty_idx, accuracy)
    runway = sum(width for width, _ in surplus)
    if config.demand_window_target_soc_pct - initial_soc_pct <= 0.0:
        return float(runway)
    if not _reaches_target(surplus, 0, initial_soc_pct, config):
        return None
    # Reaching target is monotone in the start minute (surplus is never negative),
    # so the latest feasible start is a binary search.
    lo, hi = 0, runway
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _reaches_target(surplus, mid, initial_soc_pct, config):
            lo = mid
        else:
            hi = mid
    return float(lo)
