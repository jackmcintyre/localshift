"""Solar reach counts only SOC inside the demand window, never the SOC now (#1270).

A battery that is full now but drained before the window, with no solar to recover
it, must not read as "solar reaches target". The terminal-shortfall report shares the
same rule.
"""

from __future__ import annotations

import math

from custom_components.localshift.engine.core import DPPlanner
from custom_components.localshift.engine.dp_math import (
    _simulate_max_soc_in_demand_window,
)
from custom_components.localshift.engine.solar import (
    can_solar_reach_target,
    discounted_in_window_solar_soc,
)
from custom_components.localshift.engine.types import (
    OptimizerConfig,
    OptimizerInputs,
    SlotContext,
)

_BOUNDS: dict[str, int | None] = {"entry_idx": 4, "end_idx": 5}


def _config(*, switch: bool = True) -> OptimizerConfig:
    return OptimizerConfig(
        battery_capacity_kwh=10.0,
        demand_window_target_soc_pct=90.0,
        allow_dw_entry_under_target=switch,
        solar_charge_rate_kw=5.0,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        min_soc_pct=10.0,
        solar_forecast_accuracy=1.0,
    )


def _drained_slots() -> list[SlotContext]:
    """Evening load drains the battery to the floor; no solar to recover in the window."""
    return [
        SlotContext(
            slot_index=i,
            timestamp_iso=f"2024-01-01T{9 + i:02d}:00:00+00:00",
            slot_interval_minutes=60,
            buy_price=0.12,
            sell_price=0.05,
            solar_kwh=0.0,
            consumption_kwh=5.0,
            is_demand_window_slot=i >= 4,
        )
        for i in range(6)
    ]


def test_full_now_but_drained_before_window_is_not_solar_reach():
    config = _config()
    slots = _drained_slots()
    inputs = OptimizerInputs(
        cycle_id="t", config=config, slots=slots, initial_soc_pct=100.0
    )
    assert can_solar_reach_target(inputs, slots, config, _BOUNDS) is False
    in_window = discounted_in_window_solar_soc(inputs, slots, config, _BOUNDS)
    assert in_window is not None
    assert in_window == 10.0  # the floor, not the 100% we have now


def test_in_window_max_never_seeded_with_current_soc():
    config = _config()
    result = _simulate_max_soc_in_demand_window(
        100.0, _drained_slots(), config, _BOUNDS
    )
    assert result == 10.0


def test_in_window_max_is_neg_inf_when_no_window_slots():
    config = _config()
    slots = _drained_slots()
    for s in slots:
        s.is_demand_window_slot = False
    result = _simulate_max_soc_in_demand_window(100.0, slots, config, _BOUNDS)
    assert result == -math.inf


def test_no_window_slots_publishes_no_discounted_value():
    config = _config()
    slots = _drained_slots()
    for s in slots:
        s.is_demand_window_slot = False
    inputs = OptimizerInputs(
        cycle_id="t", config=config, slots=slots, initial_soc_pct=100.0
    )
    assert discounted_in_window_solar_soc(inputs, slots, config, _BOUNDS) is None


def test_terminal_shortfall_report_is_zero_when_solar_reaches_target_in_window():
    """Consistent with solar_capable=True: in-window solar recovers past the target.

    The solver only reports the shortfall branch when solar reaches target inside the
    window, so the in-window max (not the SOC now) is what the report measures.
    """
    config = _config()
    slots = _drained_slots()
    for s in slots[4:]:
        s.solar_kwh = 10.0  # window slots: net +5 kWh, capped at the charge rate
    inputs = OptimizerInputs(
        cycle_id="t", config=config, slots=slots, initial_soc_pct=20.0
    )
    assert can_solar_reach_target(inputs, slots, config, _BOUNDS) is True
    shortfall = DPPlanner()._compute_terminal_shortfall(
        inputs=inputs,
        decisions=[],
        config=config,
        terminal_penalty_idx=4,
        demand_bounds=_BOUNDS,
        solar_capable=True,
    )
    assert shortfall == 0.0
