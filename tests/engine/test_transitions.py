"""Issue #1293: every transition conserves energy.

solar + grid import + battery output == load + grid export + battery input,
with the battery terms taken from the SOC change and the efficiencies.
"""

import random

import pytest

from custom_components.localshift.engine.transitions import transition
from custom_components.localshift.engine.types import (
    OptimizerConfig,
    PlannerAction,
    SlotContext,
)

CFG = OptimizerConfig(
    min_soc_pct=10.0,
    demand_window_target_soc_pct=100.0,
    charge_taper_start_pct=90.0,
    charge_taper_min_factor=0.2,
)
CAP = CFG.battery_capacity_kwh


def _slot(solar, load, floor=10.0, minutes=30):
    slot = SlotContext(
        slot_index=0,
        timestamp_iso="2026-10-12T17:00:00+11:00",
        slot_interval_minutes=minutes,
        buy_price=3.24,
        sell_price=2.93,
        solar_kwh=solar,
        consumption_kwh=load,
    )
    slot.export_floor_pct = floor
    return slot


def _imbalance(soc, action, slot):
    nxt, imp, exp = transition(soc, action, slot, CFG)
    d_kwh = (nxt - soc) / 100 * CAP
    batt_out = -d_kwh * CFG.discharge_efficiency if d_kwh < 0 else 0.0
    batt_in = d_kwh / CFG.charge_efficiency if d_kwh > 0 else 0.0
    return (slot.solar_kwh + imp + batt_out) - (slot.consumption_kwh + exp + batt_in)


def test_export_at_the_export_floor_imports_the_load_it_cannot_serve():
    """SOC 81.22 at an 81.5 floor, 0.951 kWh load, no solar: the battery cannot
    serve the house, so the grid does, and it is priced."""
    slot = _slot(solar=0.0, load=0.951, floor=81.5)
    nxt, imp, exp = transition(81.22, PlannerAction.EXPORT_PROACTIVE, slot, CFG)
    assert nxt == pytest.approx(81.22)
    assert imp == pytest.approx(0.951)
    assert exp == 0.0


def test_export_at_the_floor_no_longer_beats_hold_for_free():
    slot = _slot(solar=0.0, load=0.951, floor=81.5)
    _, export_import, _ = transition(81.22, PlannerAction.EXPORT_PROACTIVE, slot, CFG)
    hold_soc, hold_import, _ = transition(81.22, PlannerAction.HOLD, slot, CFG)
    assert export_import > hold_import  # HOLD serves the load from the battery
    assert hold_soc < 81.22


def test_export_partly_above_the_floor_imports_only_the_shortfall():
    slot = _slot(solar=0.0, load=2.0, floor=80.0)
    nxt, imp, exp = transition(80.5, PlannerAction.EXPORT_PROACTIVE, slot, CFG)
    served = (80.5 - nxt) / 100 * CAP * CFG.discharge_efficiency
    assert imp == pytest.approx(2.0 - served)
    assert exp == 0.0


def test_grid_charge_into_a_full_battery_exports_the_solar_it_cannot_store():
    slot = _slot(solar=3.0, load=0.5)
    nxt, imp, exp = transition(99.0, PlannerAction.CHARGE_GRID_NORMAL, slot, CFG)
    assert nxt == pytest.approx(CFG.max_soc_pct)
    assert imp == pytest.approx(0.0)
    room_ac = (CFG.max_soc_pct - 99.0) / 100 * CAP / CFG.charge_efficiency
    assert exp == pytest.approx(2.5 - room_ac)


@pytest.mark.parametrize("action", list(PlannerAction))
def test_random_states_balance(action):
    rng = random.Random(7)
    for _ in range(4000):
        soc = rng.uniform(10, 100)
        slot = _slot(
            rng.uniform(0, 3),
            rng.uniform(0, 3),
            floor=rng.choice([10.0, rng.uniform(10, 90)]),
            minutes=rng.choice([5, 30]),
        )
        assert abs(_imbalance(soc, action, slot)) < 1e-6, (soc, slot)


def test_grid_charge_caps_solar_into_the_battery_like_hold():
    """A big surplus is stored at the solar charge rate, not as fast as it arrives;
    the rest is exported. Otherwise CHARGE_GRID out-charges HOLD by overflowing it."""
    slot = _slot(solar=3.84, load=0.34)
    hold_soc, _, hold_export = transition(70.0, PlannerAction.HOLD, slot, CFG)
    nxt, imp, exp = transition(70.0, PlannerAction.CHARGE_GRID_NORMAL, slot, CFG)
    hold_stored = (hold_soc - 70.0) / 100 * CAP
    stored = (nxt - 70.0) / 100 * CAP
    grid_stored = imp * CFG.charge_efficiency
    # Solar's share is exactly HOLD's (capped); main stored the whole 3.5 kWh.
    assert stored - grid_stored == pytest.approx(hold_stored)
    assert hold_stored <= CFG.solar_charge_rate_kw * 0.5 * CFG.charge_efficiency + 1e-9
    assert exp == pytest.approx(hold_export)
    assert abs(_imbalance(70.0, PlannerAction.CHARGE_GRID_NORMAL, slot)) < 1e-6


def test_grid_charge_never_beats_hold_on_the_solar_it_stores():
    slot = _slot(solar=6.0, load=0.2)
    hold_soc, _, _ = transition(40.0, PlannerAction.HOLD, slot, CFG)
    for action in (PlannerAction.CHARGE_GRID_NORMAL, PlannerAction.CHARGE_GRID_BOOST):
        nxt, imp, _ = transition(40.0, action, slot, CFG)
        solar_part = (nxt - 40.0) / 100 * CAP - imp * CFG.charge_efficiency
        assert solar_part <= (hold_soc - 40.0) / 100 * CAP + 1e-9
