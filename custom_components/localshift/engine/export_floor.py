"""Load-sized export floor.

Battery export is a bet on the load forecast: every kWh sold is one the house
cannot use later. While prices stay elevated, running out is expensive, so the
EXPORT action may not drain below what the house is forecast to need for the
rest of the elevated-price period (and, in the demand window, the rest of the
window), times a margin for the forecast being low.

This is a discharge floor for EXPORT only. HOLD still serves load beneath it,
which is the point of holding the energy back, and it never adds a reason to
grid-charge. Consult docs/PLANNING_MODEL.md before changing it.
"""

from __future__ import annotations

from ..const import (
    EXPORT_FLOOR_ELEVATED_PRICE_FACTOR,
    EXPORT_FLOOR_HOLD_PRICE_RATIO,
    EXPORT_FLOOR_NORMAL_RUN_MINUTES,
)
from .types import OptimizerConfig, SlotContext


def _elevated_price(slots: list[SlotContext]) -> float | None:
    """Buy price above which a slot counts as elevated, or None if undefined."""
    prices = sorted(s.buy_price for s in slots)
    if not prices:
        return None
    median = prices[len(prices) // 2]
    if median <= 0:
        return None
    return median * EXPORT_FLOOR_ELEVATED_PRICE_FACTOR


def _window_cover_kwh(
    slots: list[SlotContext], i: int, worth_holding_price: float
) -> float:
    """Deepest net-of-solar deficit from slot ``i`` to the end of its window.

    Zero outside the demand window. Surplus later in the window recharges the
    battery, so only the worst running point counts. A later slot whose buy price
    is below ``worth_holding_price`` is skipped, the same release the price part
    uses.
    """
    if not slots[i].is_charge_window_slot:
        return 0.0
    deepest = running = 0.0
    for later in slots[i + 1 :]:
        if not later.is_charge_window_slot:
            break
        if later.buy_price < worth_holding_price:
            continue
        running += later.consumption_kwh - later.solar_kwh
        deepest = max(deepest, running)
    return deepest


def compute_export_floor_pct_by_slot(
    slots: list[SlotContext], config: OptimizerConfig
) -> list[float]:
    """Return, per slot, the SOC the EXPORT action may not drain below.

    For slot ``i`` this is the discharge floor plus the battery energy needed to
    serve forecast net load in the later slots of the same elevated-price
    period, scaled by ``export_floor_load_margin``. The period runs until prices
    have stayed normal for ``EXPORT_FLOOR_NORMAL_RUN_MINUTES``.

    A later slot only counts when buying there costs at least
    ``EXPORT_FLOOR_HOLD_PRICE_RATIO`` of what slot ``i`` sells for: when the
    sell price dwarfs every later buy price, exporting now and buying back wins
    however wrong the load forecast is, so nothing is held back.

    Inside the demand window the floor also covers the deepest net-of-solar
    deficit to the window's end, elevated or not, and takes the larger of the
    two. The same sell-price release applies: a single import in the window sets the demand charge, but
    selling at many times the later buy price pays for the risk (#1275).
    """
    base = config.discharge_floor_pct
    floors = [base] * len(slots)
    margin = config.export_floor_load_margin
    elevated_price = _elevated_price(slots)
    if (
        margin <= 0
        or elevated_price is None
        or config.battery_capacity_kwh <= 0
        or config.discharge_efficiency <= 0
    ):
        return floors

    for i, slot in enumerate(slots):
        worth_holding_price = slot.sell_price * EXPORT_FLOOR_HOLD_PRICE_RATIO
        reserve_kwh = 0.0
        normal_run_minutes = 0
        for later in slots[i + 1 :]:
            if later.buy_price > elevated_price:
                normal_run_minutes = 0
                if later.buy_price >= worth_holding_price:
                    reserve_kwh += max(0.0, later.consumption_kwh - later.solar_kwh)
                continue
            normal_run_minutes += later.slot_interval_minutes
            if normal_run_minutes >= EXPORT_FLOOR_NORMAL_RUN_MINUTES:
                break

        # The demand window is covered whatever the later slot's own price level: one
        # import there sets the period's demand charge (#1275). It is released only
        # by the same extreme-sell-price test as the price part.
        window_kwh = _window_cover_kwh(slots, i, worth_holding_price)

        reserve_pct = (
            max(reserve_kwh, window_kwh)
            * margin
            / config.discharge_efficiency
            / config.battery_capacity_kwh
            * 100.0
        )
        floors[i] = min(config.max_soc_pct, base + reserve_pct)

    return floors


def apply_export_floor(slots: list[SlotContext], config: OptimizerConfig) -> None:
    """Write the export floor onto each slot and publish the first on ``config``."""
    floors = compute_export_floor_pct_by_slot(slots, config)
    for slot, floor in zip(slots, floors, strict=True):
        slot.export_floor_pct = floor
    config.export_floor_pct_now = floors[0] if floors else config.discharge_floor_pct
