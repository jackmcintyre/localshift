"""#1391: near the demand-window target the live decision does not grid-charge.

Both charge modes park the battery at a reserve at or above its charge, so the
grid carries the whole house load while they run. A top-up of a few points is not
worth that; the top-up comes once the battery has drained out of the band, and
a battery that is genuinely short still charges now.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.localshift.engine.constraints import (
    NEAR_TARGET_NO_GRID_CHARGE_PCT,
    compute_max_normal_gain_pct_to_terminal,
    feasible_actions,
)
from custom_components.localshift.engine.core import DPPlanner
from custom_components.localshift.engine.types import (
    OptimizerConfig,
    OptimizerInputs,
    PlannerAction,
    SlotContext,
)

_CHARGE = (PlannerAction.CHARGE_GRID_NORMAL, PlannerAction.CHARGE_GRID_BOOST)
TARGET = 95.0
ENTRY = 7


def _slots(price: float = 0.24, load_kwh: float = 0.8) -> list[SlotContext]:
    base = datetime(2026, 12, 3, 13, 30)
    return [
        SlotContext(
            slot_index=i,
            timestamp_iso=(base + timedelta(minutes=30 * i)).isoformat(),
            slot_interval_minutes=30,
            buy_price=0.40 if i >= ENTRY else price,
            sell_price=0.05,
            solar_kwh=0.0 if i >= ENTRY else 0.3,
            consumption_kwh=load_kwh,
            is_demand_window_entry=i == ENTRY,
            is_demand_window_slot=i >= ENTRY,
        )
        for i in range(ENTRY + 1)
    ]


def _config(slots: list[SlotContext], **overrides) -> OptimizerConfig:
    config = OptimizerConfig(
        optimization_mode="self_consumption",
        demand_window_target_soc_pct=TARGET,
        battery_capacity_kwh=13.5,
        charge_rate_kw=3.3,
        charge_efficiency=0.92,
        effective_cheap_price=0.30,
        max_precharge_price=0.30,
        max_soc_pct=100.0,
        target_shortfall_penalty_per_pct=0.03,
        soc_bins=100,
        **overrides,
    )
    config.max_normal_gain_pct_to_terminal = compute_max_normal_gain_pct_to_terminal(
        slots, config, ENTRY
    )
    return config


def _actions(soc: float, slot_idx: int = 0, **overrides) -> list[PlannerAction]:
    slots = _slots()
    return feasible_actions(
        soc,
        slots[slot_idx],
        _config(slots, **overrides),
        slot_idx=slot_idx,
        slots=slots,
        terminal_penalty_idx=ENTRY,
    )


class TestFeasibleActionsNearTarget:
    def test_inside_the_band_the_live_slot_cannot_grid_charge(self):
        actions = _actions(TARGET - NEAR_TARGET_NO_GRID_CHARGE_PCT)

        assert not set(actions) & set(_CHARGE)
        assert PlannerAction.HOLD in actions

    def test_just_outside_the_band_it_still_can(self):
        actions = _actions(TARGET - NEAR_TARGET_NO_GRID_CHARGE_PCT - 0.1)

        assert set(actions) & set(_CHARGE)

    def test_later_slots_can_still_top_up(self):
        """The planned SOC drains, so the plan keeps the top-up for later slots."""
        actions = _actions(TARGET - 2.0, slot_idx=3)

        assert set(actions) & set(_CHARGE)

    def test_the_hard_floor_does_not_force_the_live_charge(self):
        actions = _actions(TARGET - 2.0, hard_target_floor=TARGET)

        assert not set(actions) & set(_CHARGE)

    @pytest.mark.parametrize(
        ("price", "gated"), [(-0.02, False), (0.0, True), (0.24, True)]
    )
    def test_only_a_negative_price_is_exempt(self, price, gated):
        """0.0 is what an unpriced slot is filled with, so it stays gated."""
        slots = _slots(price=price)
        actions = feasible_actions(
            TARGET - 2.0,
            slots[0],
            _config(slots),
            slot_idx=0,
            slots=slots,
            terminal_penalty_idx=ENTRY,
        )

        assert bool(set(actions) & set(_CHARGE)) is not gated

    def test_arbitrage_mode_is_unchanged(self):
        slots = _slots()
        config = _config(slots)
        config.optimization_mode = "arbitrage"

        actions = feasible_actions(98.0, slots[0], config, slot_idx=0)

        assert set(actions) & set(_CHARGE)


class TestPlanNearTarget:
    def _plan(self, soc: float, load_kwh: float = 1.5):
        slots = _slots(load_kwh=load_kwh)
        return DPPlanner().plan(
            OptimizerInputs(
                cycle_id="1391",
                initial_soc_pct=soc,
                slots=slots,
                config=_config(slots),
                all_solcast=[],
            )
        )

    def test_near_full_the_battery_keeps_serving_the_house(self):
        result = self._plan(TARGET - 2.0)

        assert result.success
        assert result.decisions[0].action not in _CHARGE

    def test_near_full_the_plan_still_reaches_the_target(self):
        """The top-up moves later, it is not dropped: the window is still entered at target."""
        result = self._plan(TARGET - 2.0)

        assert result.dw_entry_soc_pct is not None
        assert result.dw_entry_soc_pct >= TARGET
        assert any(d.action in _CHARGE for d in result.decisions[1:ENTRY])

    @pytest.mark.parametrize("soc", [50.0, 80.0])
    def test_genuinely_short_charges_now(self, soc):
        """A heavy load drains the battery well below target by the window."""
        result = self._plan(soc, load_kwh=3.0)

        assert result.decisions[0].action in _CHARGE


class TestClosedLoop:
    """Re-plan every slot and apply only slot 0, as the controller does."""

    def _entry_soc(self, soc: float) -> float:
        for k in range(ENTRY):
            full = _slots(load_kwh=0.4)
            slots = [
                SlotContext(**{**s.__dict__, "slot_index": j})
                for j, s in enumerate(full[k:])
            ]
            entry = ENTRY - k
            config = _config(slots)
            config.max_normal_gain_pct_to_terminal = (
                compute_max_normal_gain_pct_to_terminal(slots, config, entry)
            )
            result = DPPlanner().plan(
                OptimizerInputs(
                    cycle_id="1391-loop",
                    initial_soc_pct=soc,
                    slots=slots,
                    config=config,
                    all_solcast=[],
                )
            )
            soc = result.decisions[0].predicted_soc_pct
        return soc

    def test_entry_stays_within_the_band_of_the_target(self):
        """The accepted trade: entry is at least target minus the band, less one slot's drain."""
        drain_per_slot = (0.4 - 0.3) / 13.5 * 100
        entry = self._entry_soc(TARGET - 1.0)

        assert entry >= TARGET - NEAR_TARGET_NO_GRID_CHARGE_PCT - drain_per_slot - 0.5

    def test_the_gate_does_not_leave_a_short_battery_uncharged(self):
        assert self._entry_soc(TARGET - 15.0) >= TARGET - NEAR_TARGET_NO_GRID_CHARGE_PCT
