"""Core DPPlanner implementation for battery optimization."""

from __future__ import annotations

import copy
import logging
import math
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from custom_components.localshift.engine.constraints import (
    check_global_solar_sufficiency,
    compute_max_feasible_terminal_soc,
    compute_max_normal_gain_pct_to_terminal,
    compute_pre_dw_charge_thresholds,
    solar_only_dw_entry_soc,
)
from custom_components.localshift.engine.constraints import (
    feasible_actions as _constraints_feasible_actions,
)
from custom_components.localshift.engine.cost import (
    stage_cost as _cost_stage_cost,
)
from custom_components.localshift.engine.cost import (
    terminal_cost as _cost_terminal_cost,
)
from custom_components.localshift.engine.cost import (
    terminal_salvage_value as _cost_terminal_salvage_value,
)
from custom_components.localshift.engine.dp_math import (
    _build_soc_grid,
    _interpolate_cost_to_soc,
    _map_soc_to_bin,
    _simulate_max_soc_in_demand_window,
    urgency_window_hours,
)
from custom_components.localshift.engine.export_floor import apply_export_floor
from custom_components.localshift.engine.negative_fit import (
    assess_negative_fit_avoidance,
)
from custom_components.localshift.engine.penalties import (
    cheap_recovery_charge_relief,
    get_futile_cycling_penalty_factor,
    get_solar_opportunity_penalty_factor,
)
from custom_components.localshift.engine.price_block import apply_price_block
from custom_components.localshift.engine.reason_codes import classify_reason
from custom_components.localshift.engine.solar import (
    can_solar_reach_target,
    can_solar_reach_target_feasible,
    discounted_in_window_solar_soc,
    get_forecast_accuracy,
)
from custom_components.localshift.engine.solar_topup import solar_topup_slack_min
from custom_components.localshift.engine.spike_event import find_funding_slots
from custom_components.localshift.engine.spike_export import (
    apply_spike_export_admission,
)
from custom_components.localshift.engine.transitions import _tapered_stored_kwh
from custom_components.localshift.engine.transitions import transition as _transition
from custom_components.localshift.engine.types import (
    NEXT_WINDOW_TAIL_MIN_LEAD_MIN,
    TAIL_APPLIED,
    TAIL_AWAY_RESERVE_COVERS,
    TAIL_DISABLED,
    TAIL_FAILED,
    TAIL_GAP_TOO_LONG,
    TAIL_MAIN_UNSUCCESSFUL,
    TAIL_NO_CHARGE_WINDOW,
    TAIL_NO_GAP,
    TAIL_NO_TAIL_SLOTS,
    TAIL_SOLVE_UNSUCCESSFUL,
    TAIL_TOO_CLOSE,
    TAIL_UNDER_TARGET_MODE,
    TAIL_WHOLE_PLAN_SKIPPED,
    NegativeFitAvoidanceContext,
    OptimizerConfig,
    OptimizerInputs,
    OptimizerResult,
    PlannedSlotDecision,
    PlannerAction,
    SlotContext,
)

_LOGGER = logging.getLogger(__name__)

# -----------------------------------------------------------------------------
# Action priority for deterministic tie-breaking (lower index = higher priority)
# -----------------------------------------------------------------------------

_ACTION_PRIORITY: dict[PlannerAction, int] = {
    PlannerAction.HOLD: 0,
    PlannerAction.CHARGE_GRID_NORMAL: 1,
    PlannerAction.CHARGE_GRID_BOOST: 2,
    PlannerAction.EXPORT_PROACTIVE: 3,
    PlannerAction.HOLD_STRICT: 4,
}

_GRID_CHARGE_ACTIONS = (
    PlannerAction.CHARGE_GRID_NORMAL,
    PlannerAction.CHARGE_GRID_BOOST,
)


def _evaluate_action_cost(
    action: PlannerAction,
    soc: float,
    slot: SlotContext,
    slot_idx: int,
    slots: list[SlotContext],
    soc_grid: list[float],
    dp_next: dict,
    config: OptimizerConfig,
    inputs: OptimizerInputs,
    terminal_penalty_idx: int | None,
) -> tuple[float, int, float, float, float, float]:
    """Compute per-action cost for a single (slot, soc-bin, action) triple.

    Returns a plain tuple of (next_soc, next_bin, grid_import, grid_export,
    charge_kwh, total_cost) with all intermediate quantities already applied:
    SOC clamping, bin lookup with inf-fallback interpolation, switching cost,
    Issue #610 solar-opportunity factor, Issue #638 futile-cycling factor, and
    stage + future cost summation.

    Args:

        action: Action to evaluate.
        soc: Current SOC percentage.
        slot: Current slot context.
        slot_idx: Index of the current slot.
        slots: All slot contexts.
        soc_grid: SOC discretisation grid.
        dp_next: dp[slot_idx + 1] — the next-slot value table (NOT the whole dp list).
        config: Optimizer config.
        inputs: Optimizer inputs (for current_action and all_solcast).
        terminal_penalty_idx: Terminal penalty index or None.

    Returns:

        Tuple of (next_soc, next_bin, grid_import, grid_export, charge_kwh, total_cost).

    """

    next_soc, grid_import, grid_export = _transition(soc, action, slot, config)
    next_soc = max(config.min_soc_pct, min(config.max_soc_pct, next_soc))
    next_bin = _map_soc_to_bin(next_soc, soc_grid)
    future_cost = dp_next.get(next_bin, (float("inf"),))[0]

    if future_cost == float("inf") and dp_next:
        future_cost = _interpolate_cost_to_soc(
            next_soc, soc_grid, {k: v[0] for k, v in dp_next.items()}
        )

    is_switch = (
        slot_idx == 0
        and inputs.current_action is not None
        and action != inputs.current_action
    )

    # Issue #610: horizon-aware solar opportunity cost

    solar_opp_factor = get_solar_opportunity_penalty_factor(
        action=action,
        grid_import_kwh=grid_import,
        slot=slot,
        slot_idx=slot_idx,
        slots=slots,
        config=config,
        terminal_penalty_idx=terminal_penalty_idx,
        all_solcast=inputs.all_solcast,
    )

    # Issue #638: futile cycling penalty

    charge_kwh = max(0.0, next_soc - soc) / 100.0 * config.battery_capacity_kwh

    futile_factor = get_futile_cycling_penalty_factor(
        action=action,
        slot_idx=slot_idx,
        slots=slots,
        config=config,
        soc_after_charge_pct=next_soc,
        charge_kwh=charge_kwh,
        terminal_penalty_idx=terminal_penalty_idx,
    )
    # Issue #918: on a recovery day (hard target floor active) with a genuinely
    # distinct cheap window, charging at the day's minimum must not be pushed
    # later by the futile-cycling penalty — that is exactly the mistiming the
    # issue documents. Relief only fires inside the cheapest window of a day
    # whose min is clearly below its median; flat-price days keep the full
    # penalty (the #406 overnight-sawtooth guard).
    if futile_factor > 0.0 and cheap_recovery_charge_relief(
        slot_idx=slot_idx,
        slots=slots,
        config=config,
        terminal_penalty_idx=terminal_penalty_idx,
    ):
        futile_factor = 0.0

    stage = _cost_stage_cost(
        action,
        grid_import,
        grid_export,
        slot,
        config,
        soc_pct=soc,
        is_switch=is_switch,
        solar_opportunity_penalty_factor=solar_opp_factor,
        futile_cycling_penalty_factor=futile_factor,
    )
    total_cost = stage.net_cost + future_cost

    return next_soc, next_bin, grid_import, grid_export, charge_kwh, total_cost


def _is_urgency_precharge(
    slot_idx: int,
    soc: float,
    buy_price: float,
    terminal_penalty_idx: int | None,
    config: OptimizerConfig,
) -> bool:
    """Return True when this slot qualifies as a demand-window pre-charge that must be exempted from the min-cycle-saving gate.

    Demand-window pre-charge exemption (2026-06-11 sub-target incident): a charge
    inside the urgency window that is still below the DW target is needed to reach
    that target, not speculative cycling. Without exempting it, the min-cycle-saving
    gate drops each early pre-charge slot — its per-slot margin over simply deferring
    the charge is below the threshold because the charge "could" happen later — and
    those deferrals compound: by the time charging is forced it is deep in the
    taper region with too few slots left, so the plan enters the DW under target
    (live: 91.8% vs a 95% target, holding the first slots instead of charging).
    Mirrors the SOC-floor anti-sawtooth guard's urgency-window exemption below.
    Safe vs the #800 overnight sawtooth: those slots are post-DW / far pre-DW and
    never inside an urgency window, so the gate stays fully active there.

    Target-first eligibility (2026-06-12): a pre-DW charge at/below the funding
    water level (config.pre_dw_funding_water_level — the marginal price of the
    cheapest sufficient slot set) is target-driven even outside the 4-8h urgency
    window, so it is exempted too. Without this, min-cycle-saving re-introduces
    the procrastination the per-slot thresholds exist to fix (each early slot's
    margin over deferring is thin, the deferrals compound, and the plan
    undershoots — the #860 incident shape).

    The water-level test is deliberately NOT "pre_dw_charge_thresholds is not
    None": those thresholds are max(legacy, ramp, water), and the LEGACY
    component keeps slots eligible for reasons unrelated to funding the target.
    A blanket exemption re-enabled the #800 overnight sawtooth (2026-06-13
    regression: a 12.5¢ floor-bounce charge at 03:00, fully drained before the
    8.3¢ midday slots that actually fund the DW target). Energy charged in a
    far-out, above-water slot drains to the SOC floor before the DW, funds
    nothing, and must face the gate. Post-DW slots are never exempted by either
    branch.

    Args:

        slot_idx: Index of the current slot.
        soc: Current SOC percentage.
        buy_price: The slot's grid buy price ($/kWh).
        terminal_penalty_idx: Terminal penalty index or None.
        config: Optimizer config.

    Returns:

        True when the slot should be exempt from the min-cycle-saving gate.

    """

    # NOTE: spike-event funding slots are deliberately NOT exempted here.
    #
    # #908 exempted them, reasoning that qualification already uses min_cycle_saving as
    # its bar so the gate is redundant. It is not: the two compare different quantities.
    # ``spike_event.find_funding_slots`` compares SLOT PRICES
    # (``slots[i].buy_price - slots[j].buy_price >= spread``); this gate compares the DP's
    # REAL COSTS (``hold_total_cost - charge_total_cost >= min_cycle_saving * charge_kwh``),
    # which nets off round-trip losses, the switching penalty, solar that would have filled
    # the battery for free anyway, and — decisively — whether the stored energy actually
    # survives to the dear slot instead of bleeding into overnight load first. A slot can
    # pass the price-spread test and still fail the real economics, and exempting it left
    # the codebase's ONLY hard anti-cycling gate switched off across up to half the horizon
    # (measured: qualification fires on 55% of ordinary days). That is the #800 sawtooth's
    # entry point, and ``_solve_guarded`` cannot catch it — it selects on the DP objective,
    # which is exactly the metric this gate exists to correct.
    #
    # The anti-procrastination rationale borrowed from the demand-window branches below
    # does not transfer either. Those exist because deferring a pre-charge can miss a
    # DEADLINE (the DW target, with its terminal penalty). A price spike has no deadline:
    # charging one slot later still captures it. Measured on the live 2026-08-05 fixture,
    # keeping the gate on still serves the $1.65 slot entirely from the battery
    # (spike-slot import $0.00) and still halves the morning block; it costs $0.28 of
    # capture by charging at 06:00 rather than 05:30. That is the gate doing its job.
    #
    # Non-monotonicity — the other reason #908 gave — is already dominated by
    # ``_solve_guarded``, which keeps whichever plan is cheaper.

    return (
        terminal_penalty_idx is not None
        and slot_idx < terminal_penalty_idx
        and soc < config.demand_window_target_soc_pct
        and (
            (
                config.pre_dw_funding_water_level is not None
                and buy_price <= config.pre_dw_funding_water_level
            )
            or (
                config.urgency_window_start_idx is not None
                and config.urgency_window_start_idx <= slot_idx
            )
        )
    )


def _round_or_none(value: float | None) -> float | None:
    """Round a display value to 2 places, passing None through."""
    return None if value is None else round(value, 2)


def _min_cycle_saving_blocks(
    action: PlannerAction,
    charge_kwh: float,
    total_cost: float,
    hold_total_cost: float | None,
    is_urgency_precharge: bool,
    config: OptimizerConfig,
) -> bool:
    """Return True when the min-cycle-saving gate blocks the given charge action.

    Min-cycle-saving gate (anti-micro-cycling): a grid charge is only worth
    a battery cycle if it beats simply holding by at least
    config.min_cycle_saving dollars per kWh charged. The margin
    (hold_total_cost - total_cost) is the DP's real cost difference, so it
    already credits every value source the optimizer sees — evening-peak
    avoidance, the demand-window target, backup readiness — via future_cost.
    That preserves genuine pre-charge and spike capture while dropping thin
    speculative arbitrage. A HARD skip; unlike the soft penalties (#606/#804)
    it cannot be paid through. HOLD is appended first by feasible_actions, so
    hold_total_cost is set before any charge action is evaluated.

    Args:

        action: Action being evaluated.
        charge_kwh: kWh of charge gained by the action (from clamped next_soc).
        total_cost: Total DP cost of the action (stage + future).
        hold_total_cost: Total DP cost of the HOLD action for this state (or None
            when HOLD has not yet been evaluated — should not happen in practice).
        is_urgency_precharge: Whether this slot is exempt from the gate.
        config: Optimizer config.

    Returns:

        True when the action should be skipped (gate fires).

    """

    if not (
        config.min_cycle_saving > 0.0
        and charge_kwh > 0.0
        and hold_total_cost is not None
        and not is_urgency_precharge
        and action in _GRID_CHARGE_ACTIONS
    ):
        return False
    saving = hold_total_cost - total_cost
    return 0.0 < saving < config.min_cycle_saving * charge_kwh


def _min_hold_saving_blocks(
    action: PlannerAction,
    total_cost: float,
    hold_total_cost: float | None,
    config: OptimizerConfig,
) -> bool:
    """Return True when the min_hold_saving gate blocks HOLD_STRICT.

    Issue #906: HOLD_STRICT preserves SOC by importing the entire load deficit
    from the grid instead of discharging the battery. It only fires when the
    saved round-trip loss (cost difference vs ordinary HOLD) exceeds
    config.min_hold_saving dollars per kWh of discharge avoided. 0.0 disables
    the gate (legacy behaviour).
    """
    if not (
        action == PlannerAction.HOLD_STRICT
        and config.min_hold_saving > 0.0
        and hold_total_cost is not None
    ):
        return False
    saving = hold_total_cost - total_cost
    # Use a nominal 1.0 kWh basis: min_hold_saving is $/kWh of discharge avoided.
    # The actual discharge avoided depends on the slot's load deficit; using 1.0
    # is a conservative normalisation that matches the min_cycle_saving contract.
    return 0.0 < saving < config.min_hold_saving


def _floor_guard_blocks(
    action: PlannerAction,
    soc: float,
    next_soc: float,
    slot_idx: int,
    terminal_penalty_idx: int | None,
    config: OptimizerConfig,
) -> bool:
    """Return True when the SOC-floor anti-sawtooth guard blocks the given charge action.

    SOC-floor anti-sawtooth guard: at SOC floor, only allow charging if:
    1. Charge amount is meaningful (> min_floor_charge_gain_pct SOC), OR
    2. We are within the urgency window before the demand window.

    Tiny charges at the SOC floor without an urgent need produce sawtooth
    oscillation — the optimizer charges by a hair, decays back to floor,
    and repeats — so they are skipped. The urgency-window exemption mirrors
    the min-cycle-saving gate's exemption: slots inside the urgency window
    are target-driven and must not be blocked.

    Args:

        action: Action being evaluated.
        soc: Current SOC percentage.
        next_soc: Next SOC percentage (after clamping).
        slot_idx: Index of the current slot.
        terminal_penalty_idx: Terminal penalty index or None.
        config: Optimizer config.

    Returns:

        True when the action should be skipped (guard fires).

    """

    buffer = config.min_soc_floor_buffer_pct
    # The min_soc band is the original guard, byte-identical when not away. The
    # away band is bounded below at the away floor: under it HOLD no longer
    # drains, so there is no sawtooth to guard against and a small charge on a
    # trip that started low must not be blocked.
    in_floor_band = soc <= config.min_soc_pct + buffer or (
        config.discharge_floor_pct <= soc <= config.discharge_floor_pct + buffer
    )
    if not (in_floor_band and action in _GRID_CHARGE_ACTIONS):
        return False
    charge_soc_gain = next_soc - soc
    in_urgency_window = (
        terminal_penalty_idx is not None
        and config.urgency_window_start_idx is not None
        and slot_idx >= config.urgency_window_start_idx
    )
    return charge_soc_gain < config.min_floor_charge_gain_pct and not in_urgency_window


def _soc_after_normal_charge(
    config: OptimizerConfig, start_soc_pct: float, minutes: float
) -> float:
    """SOC after ``minutes`` of normal-rate grid charging, taper included."""
    soc = start_soc_pct
    target = config.demand_window_target_soc_pct
    for _ in range(int(minutes)):
        if soc >= target:
            break
        stored_kwh = _tapered_stored_kwh(soc, config.charge_rate_kw, 1.0 / 60.0, config)
        soc += stored_kwh / config.battery_capacity_kwh * 100.0
    return soc


def _soc_required_before_gap(config: OptimizerConfig, gap_min: float) -> float:
    """SOC needed ``gap_min`` minutes before a demand window to enter it on target.

    Issue #1033. The price feed can end short of the next demand window, and the
    planner cannot price the slots in between. What it can say is how much SOC
    those minutes are able to add: normal-rate grid charging for the whole gap,
    stepped through the engine's own charge model so the CV taper above
    ``charge_taper_start_pct`` is counted. The target less that gain is the least
    the battery may hold when the horizon ends.

    Normal rate, not boost: boost is what the planner unlocks when normal cannot
    reach target, so a tail that already depended on it would leave no margin.
    Solar in the gap is not credited.

    Returns the target for a zero gap and ``min_soc_pct`` once the gap is long
    enough to refill the battery from the floor (about five hours).
    """
    target = config.demand_window_target_soc_pct
    floor = config.min_soc_pct
    if gap_min < 1.0 or config.battery_capacity_kwh <= 0.0:
        return target
    if _soc_after_normal_charge(config, floor, gap_min) >= target:
        return floor
    # The end SOC rises with the start SOC, so bisect for the lowest start that
    # still reaches target. 20 halvings of a 90-point range is far below one bin.
    low, high = floor, target
    for _ in range(20):
        mid = (low + high) / 2.0
        if _soc_after_normal_charge(config, mid, gap_min) >= target:
            high = mid
        else:
            low = mid
    return high


def _usable_gap(gap_min: Any) -> bool:
    """True when ``gap_min`` is a measured, finite, non-negative gap."""
    return (
        isinstance(gap_min, (int, float))
        and not isinstance(gap_min, bool)
        and math.isfinite(gap_min)
        and gap_min >= 0.0
    )


# The date of the last plan whose tail failure was logged at WARNING, and the
# failures (exception type and message) already logged at WARNING on that date.
# Module level so the primary and shadow planners share one budget.
_TAIL_FAILURE_LOGGED_DAY: str | None = None
_TAIL_FAILURE_LOGGED_KINDS: set[tuple[str, str]] = set()
# A message carrying a value that moves every replan would make every failure
# a new one; past this many distinct failures in a day the rest go to DEBUG.
_TAIL_FAILURE_MAX_WARNINGS_PER_DAY = 5


def _reset_tail_failure_log() -> None:
    """Forget what has been logged. For tests."""
    global _TAIL_FAILURE_LOGGED_DAY
    _TAIL_FAILURE_LOGGED_DAY = None
    _TAIL_FAILURE_LOGGED_KINDS.clear()


def _log_tail_failure(slots: list[SlotContext], exc: Exception) -> None:
    """Log a failed tail solve: WARNING once a day per failure, DEBUG after that.

    Must be called from the ``except`` block, so the traceback is attached. The
    tail runs on every replan from early afternoon until about 15:30, so one
    bug would otherwise repeat every five minutes for hours. A failure of a
    different exception type or message is a different bug and is a WARNING
    again, up to ``_TAIL_FAILURE_MAX_WARNINGS_PER_DAY`` a day. "Day" is the date
    slot 0 is stamped with, in the feed's own offset: the planner has no clock.
    Amber stamps local time, so that is the local day; a feed stamped in UTC
    would roll the day over mid-morning instead, which is still once a day.
    """
    global _TAIL_FAILURE_LOGGED_DAY
    day = slots[0].timestamp_iso[:10] if slots else None
    if day is None or day != _TAIL_FAILURE_LOGGED_DAY:
        _TAIL_FAILURE_LOGGED_KINDS.clear()
    _TAIL_FAILURE_LOGGED_DAY = day
    kind = (type(exc).__name__, str(exc))
    new_today = (
        kind not in _TAIL_FAILURE_LOGGED_KINDS
        and len(_TAIL_FAILURE_LOGGED_KINDS) < _TAIL_FAILURE_MAX_WARNINGS_PER_DAY
    )
    if new_today:
        _TAIL_FAILURE_LOGGED_KINDS.add(kind)
    _LOGGER.log(
        logging.WARNING if new_today else logging.DEBUG,
        "Next-window tail failed, keeping the main plan (logged at WARNING "
        "once a day per distinct failure, repeats at DEBUG): %s",
        exc,
        exc_info=True,
    )


def _no_flagged_window(config: OptimizerConfig, slots: list[SlotContext]) -> bool:
    """Switch on and Amber flags no window anywhere in the horizon (#1104)."""
    return config.demand_window_from_amber and not any(
        slot.is_charge_window_slot for slot in slots
    )


class DPPlanner:
    """Deterministic dynamic-programming battery optimizer.

    State space: (slot_index, soc_bin)
    Actions: PlannerAction enum
    Objective: minimize total net cost including shortfall penalty

    Phase C: Full DP implementation with deterministic tie-breaking.
    """

    VERSION = "dp_v1"

    # NOTE: no __init__ and no constructor configuration on purpose (issue #985).
    # DPPlanner takes ALL of its configuration from ``OptimizerInputs.config``
    # inside ``plan()``; a constructor ``config`` argument was stored on
    # ``self._config`` and never read, so it silently misdirected callers into
    # believing they had configured the solver. With no ``__init__`` at all,
    # ``DPPlanner(config)`` raises ``TypeError`` loudly instead.

    # ------------------------------------------------------------------

    # Public API

    # ------------------------------------------------------------------

    def plan(self, inputs: OptimizerInputs) -> OptimizerResult:
        """

        Run the DP optimizer over the provided inputs.
        Returns an OptimizerResult. On success, decisions contains one
        PlannedSlotDecision per slot in inputs.slots.

        """

        start = time.monotonic()

        try:
            # Before anything reads the deadline flags or the target (#1104).
            apply_price_block(
                inputs.slots,
                inputs.config,
                get_forecast_accuracy(inputs.solar_accuracy_tracker),
                inputs.minutes_since_window_end,
            )
            apply_export_floor(inputs.slots, inputs.config)
            apply_spike_export_admission(inputs.slots, inputs.config)
            result = self._solve_guarded(inputs)
            result = self._plan_next_window_tail(inputs, result)

        except Exception as exc:  # noqa: BLE001
            _LOGGER.error(
                "DPPlanner.plan() failed for cycle %s: %s", inputs.cycle_id, exc
            )

            return OptimizerResult(
                success=False,
                planner_version=self.VERSION,
                solve_time_seconds=time.monotonic() - start,
                error_message=str(exc),
            )

        result.solve_time_seconds = time.monotonic() - start

        return result

    def _solve_guarded(
        self, inputs: OptimizerInputs, log_label: str = ""
    ) -> OptimizerResult:
        """Solve with and without spike funding, keeping the cheaper plan.

        ``log_label`` is appended to the ``SPIKE PRECHARGE`` log tag. The
        next-window tail (issue #1033) passes one so its lines cannot be read as
        the main solve's; the tail's funding fields never reach the result.

        WHY A GUARD RATHER THAN A BETTER GATE
        -------------------------------------
        This DP is approximate: the min-cycle-saving gate prunes actions using a
        comparison that is not part of the (slot, soc_bin) state, so enlarging the
        feasible set is NOT guaranteed to improve the optimum. A 200-scenario sweep
        of the qualification rule on its own found ~4% of firing scenarios came out
        WORSE than the unmodified planner (worst case $0.49) — the same shape as the
        long tail of anti-cycling regressions (#800/#804/#816).

        Rather than chase monotonicity in an approximate solver, dominate it: solve
        both ways and keep the winner on projected net cost. Harm becomes impossible
        by construction, and the sweep's no-harm and monotonicity properties both go
        from FAIL to PASS. Cost is one extra solve (~0.04 s live) and it is only paid
        on days where something actually qualifies.

        Falls back to the baseline plan on any failure in the spike path, so a bug
        here can degrade the feature but never the planner.
        """
        baseline = self._solve(inputs)

        config = inputs.config
        if not getattr(config, "spike_precharge_enabled", True):
            return baseline

        try:
            funding = find_funding_slots(inputs.slots, config)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Spike funding detection failed%s, using baseline: %s", log_label, exc
            )
            return baseline

        if not funding:
            return baseline

        try:
            config.spike_funding_slots = funding
            candidate = self._solve(inputs)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Spike-funded solve failed%s, using baseline: %s", log_label, exc
            )
            return baseline
        finally:
            config.spike_funding_slots = None

        if not candidate.success:
            return baseline

        # Positive => the widening would save money. Recorded either way: the common
        # outcome is a dead-on tie (qualification fires, the DP declines to use the
        # extra option, plans are identical), and lumping ties in with genuine
        # rejections makes a benign 40%-of-firing-cycles look like a 40% failure rate.
        delta = baseline.projected_net_cost - candidate.projected_net_cost

        # Strictly cheaper only — ties keep the baseline so the plan never churns
        # for nothing.
        #
        # A strict comparison is a knife edge, and this planner re-solves every few
        # minutes against a revised forecast, so a near-tie flips sign under ordinary
        # jitter and takes the committed action with it. That is survivable only because
        # qualification is now scoped to genuine spikes: an ordinary day produces no
        # funding slots at all, so there is no near-tie to flip (measured: 0 of 400
        # ordinary-day scenarios qualify, and the committed action no longer flaps in any
        # of them). Adding a margin HERE was tried and rejected — the per-slot
        # min-cycle-saving gate already charges the operator's cycle bar against this
        # same energy, so charging it a second time at plan level left just $0.06 of
        # headroom on the live 2026-08-05 spike, i.e. it made the incident fix fragile
        # while protecting against a case qualification no longer admits.
        if delta > 0:
            _LOGGER.info(
                "SPIKE PRECHARGE%s: %d funding slot(s) accepted, "
                "projected net cost $%.4f -> $%.4f (saves $%.4f)",
                log_label,
                len(funding),
                baseline.projected_net_cost,
                candidate.projected_net_cost,
                delta,
            )
            candidate.spike_funding_slot_count = len(funding)
            candidate.spike_funding_accepted = True
            candidate.spike_funding_net_cost_delta = delta
            return candidate

        if delta < 0:
            _LOGGER.debug(
                "SPIKE PRECHARGE%s: %d funding slot(s) REJECTED by guard — "
                "$%.4f would have been worse than $%.4f",
                log_label,
                len(funding),
                candidate.projected_net_cost,
                baseline.projected_net_cost,
            )
        else:
            _LOGGER.debug(
                "SPIKE PRECHARGE%s: %d funding slot(s) qualified but changed nothing",
                log_label,
                len(funding),
            )
        baseline.spike_funding_slot_count = len(funding)
        baseline.spike_funding_accepted = False
        baseline.spike_funding_net_cost_delta = delta
        return baseline

    # ------------------------------------------------------------------

    # Next-window tail (issue #1033)

    # ------------------------------------------------------------------

    def _plan_next_window_tail(
        self, inputs: OptimizerInputs, main: OptimizerResult
    ) -> OptimizerResult:
        """Re-plan the tail of the horizon for a demand window that starts past it.

        WHY A SECOND SOLVE
        ------------------
        ``_solve`` handles one demand window per plan: the first entry it finds.
        The price feed is 24 hours long, so in the afternoon the horizon ends at
        or just short of tomorrow's window. Before 15:00 the one window in view is
        today's; from 15:00 until tomorrow's entry slot appears there is none.
        Either way nothing asked for charge before tomorrow's window, and the
        published tail drained to the SOC floor (2026-09-07: 9.3% against a 95%
        target) until the entry slot came into the feed and the plan corrected
        itself.

        The whole target machinery (funding water level, hard floor, urgency
        window, boost unlock) is built around a single entry index and the SOC at
        the start of the plan, so a second target cannot be added to the same
        solve. Instead the slots after the handled window are solved again as
        their own plan: they start from the SOC the main solve left, and end on a
        zero-energy entry slot standing in for the window, with the target
        lowered by what the gap before the window can still add
        (``_soc_required_before_gap``). That is the same code path that plans
        those slots once the real entry slot is in the feed.

        WHAT CANNOT CHANGE
        ------------------
        #1033 is a reporting defect, so this must not be able to change a command.
        The tail always starts after a demand window the main solve handled or
        was already inside, which puts it at index 1 or later: slot 0 is never
        the tail's. Index 1 is not far enough, because the executor picks the
        slot to act on by wall clock when it applies the plan: the tail's first
        slot must also start ``NEXT_WINDOW_TAIL_MIN_LEAD_MIN`` or more after slot
        0 starts, or it is refused (``tail_too_close``) and the main plan
        stands. Decisions before the tail start are the main solve's,
        untouched, and so is every summary field about that window. The tail
        solve runs on a copy of the config, so the telemetry the main solve wrote
        there (``terminal_penalty_idx``, the hard floor, runway slack) still
        describes the window the backstops act on.

        A feed that ends short of the next window with no window in view, on a
        plan that does not start inside one, would make the tail the whole plan.
        That is refused (``whole_plan_skipped``) and the main plan stands: the
        tail credits no solar in the unseen gap, so its slot 0 could command a
        grid charge the main solve would not.

        Not applied under ``allow_dw_entry_under_target`` when solar reaches the
        target in the window, which keeps its target on the horizon boundary. Falls back to the main plan on any
        failure, so a bug here can cost the tail but never the plan. Why the tail
        was or was not applied is always published as
        ``next_window_tail_status``.
        """
        gap_min = inputs.next_demand_window_gap_min
        try:
            if _no_flagged_window(inputs.config, inputs.slots):
                # Off-season, or any day the tariff does not charge: Amber flags no window, so the
                # clock gap measures the distance to one that will not open (#1104).
                # The price block, if any, is the only deadline.
                status, result = TAIL_NO_CHARGE_WINDOW, main
            else:
                status, result = self._solve_next_window_tail(inputs, main)
        except Exception as exc:  # noqa: BLE001
            _log_tail_failure(inputs.slots, exc)
            status, result = TAIL_FAILED, main
        result.next_window_tail_status = status
        result.next_window_gap_min = (
            float(gap_min) if gap_min is not None and _usable_gap(gap_min) else None
        )
        return result

    def _solve_next_window_tail(
        self, inputs: OptimizerInputs, main: OptimizerResult
    ) -> tuple[str, OptimizerResult]:
        """Solve the tail and splice it onto the main plan. See the caller.

        Returns the status to publish and the plan: the main plan itself on every
        path except ``TAIL_APPLIED``.
        """
        skip, split, required_soc = self._next_window_tail_scope(inputs, main)
        if skip is not None:
            return skip, main
        config = inputs.config
        slots = inputs.slots
        gap_min = inputs.next_demand_window_gap_min

        tail_slots = [
            replace(slot, slot_index=i) for i, slot in enumerate(slots[split:])
        ]
        last = tail_slots[-1]
        horizon_end = datetime.fromisoformat(last.timestamp_iso) + timedelta(
            minutes=last.slot_interval_minutes
        )
        # Stand-in for the window's entry slot. No load and no solar, so it moves
        # no energy and costs nothing; it exists so ``_solve`` finds an entry.
        tail_slots.append(
            SlotContext(
                slot_index=len(tail_slots),
                timestamp_iso=horizon_end.isoformat(),
                slot_interval_minutes=last.slot_interval_minutes,
                buy_price=last.buy_price,
                sell_price=last.sell_price,
                solar_kwh=0.0,
                consumption_kwh=0.0,
                is_demand_window_entry=True,
                is_demand_window_slot=True,
                price_source="synthetic",
                export_available=False,
                export_floor_pct=last.export_floor_pct,
            )
        )

        tail_config = copy.copy(config)
        tail_config.demand_window_target_soc_pct = required_soc
        tail = self._solve_guarded(
            replace(
                inputs,
                initial_soc_pct=main.decisions[split - 1].predicted_soc_pct,
                slots=tail_slots,
                config=tail_config,
                # The switching term only exists on slot 0 of a solve; an interior
                # slot of the main plan carries none, so the seam carries none.
                current_action=None,
                # Carried state about the window open now, at slot 0 of the main
                # plan. The tail starts hours later and inherits none of it.
                negative_fit_window_open=False,
                next_demand_window_gap_min=None,
            ),
            log_label=" (next-window tail)",
        )
        if not tail.success or len(tail.decisions) != len(tail_slots):
            return TAIL_SOLVE_UNSUCCESSFUL, main

        decisions = main.decisions[:split] + [
            replace(decision, slot_index=decision.slot_index + split)
            for decision in tail.decisions[:-1]
        ]
        reason_histogram: dict[str, int] = {}
        for decision in decisions:
            key = decision.reason_code.value
            reason_histogram[key] = reason_histogram.get(key, 0) + 1

        _LOGGER.debug(
            "Next-window tail: re-planned %d slot(s) from index %d, required SOC "
            "%.1f%% at the horizon end (gap %.0f min), reached %.1f%%",
            len(decisions) - split,
            split,
            required_soc,
            gap_min,
            decisions[-1].predicted_soc_pct,
        )
        return TAIL_APPLIED, replace(
            main,
            decisions=decisions,
            states_explored=main.states_explored + tail.states_explored,
            projected_import_kwh=sum(d.grid_import_kwh for d in decisions),
            projected_export_kwh=sum(d.grid_export_kwh for d in decisions),
            projected_net_cost=sum(d.objective_terms.net_cost for d in decisions),
            reason_code_histogram=reason_histogram,
            # The main solve's peak covered the tail it has just lost. None stays
            # None: the main solve publishes no peak on a plan with no window.
            peak_soc_pct=(
                round(max(d.predicted_soc_pct for d in decisions), 2)
                if main.peak_soc_pct is not None
                else None
            ),
            next_window_tail_start_idx=split,
            next_window_required_soc_pct=required_soc,
            next_window_entry_soc_pct=decisions[-1].predicted_soc_pct,
        )

    def _next_window_tail_scope(
        self, inputs: OptimizerInputs, main: OptimizerResult
    ) -> tuple[str | None, int, float]:
        """Decide whether the tail is re-planned, and from where to what SOC.

        Returns ``(skip_status, tail_start, required_soc_pct)``. A status means
        the main plan stands and is the reason to publish; None means solve the
        tail from ``tail_start`` (always 1 or later, and at least
        ``NEXT_WINDOW_TAIL_MIN_LEAD_MIN`` after slot 0) to ``required_soc_pct``.
        """
        config = inputs.config
        slots = inputs.slots
        gap_min = inputs.next_demand_window_gap_min
        if not config.next_window_tail_enabled:
            return TAIL_DISABLED, 0, 0.0
        if config.allow_dw_entry_under_target and main.can_solar_reach_target_in_dw:
            return TAIL_UNDER_TARGET_MODE, 0, 0.0
        if not main.success or len(main.decisions) != len(slots):
            return TAIL_MAIN_UNSUCCESSFUL, 0, 0.0
        if gap_min is None or not _usable_gap(gap_min):
            return TAIL_NO_GAP, 0, 0.0

        split = self._next_window_tail_start(slots)
        if split is None:
            return TAIL_NO_TAIL_SLOTS, 0, 0.0
        if split < 1:
            # No window in view and slot 0 outside one: the tail would be the
            # whole plan and slot 0 would come from it. Never.
            return TAIL_WHOLE_PLAN_SKIPPED, 0, 0.0

        required_soc = _soc_required_before_gap(config, gap_min)
        if required_soc <= config.min_soc_pct:
            # The gap alone can refill the battery: the tail may rest on the floor.
            return TAIL_GAP_TOO_LONG, split, required_soc
        if (
            required_soc <= config.discharge_floor_pct
            and main.decisions[split - 1].predicted_soc_pct
            >= config.discharge_floor_pct
        ):
            # The away reserve already holds the battery above the requirement.
            # Only true of a battery that is at or above the reserve when the
            # tail starts: the reserve stops discharge, it does not add charge.
            # Below it, the tail is planned the normal way.
            return TAIL_AWAY_RESERVE_COVERS, split, required_soc

        # Last gate before a tail is solved, after the reasons there is nothing
        # for one to do. The executor selects the slot to act on by wall clock
        # at apply time, not by the time these slots were built from. The tail
        # must start far enough ahead that no clock drift within a compute
        # cycle can land on it: a plan built at 20:55 with the tail at index 1
        # (21:00) would hand the executor a tail decision if the clock crossed
        # 21:00 mid-cycle. By time, not index, so it holds for 5 and 30 minute
        # slots alike. Every path that returns None passes through here.
        lead_min = (
            datetime.fromisoformat(slots[split].timestamp_iso)
            - datetime.fromisoformat(slots[0].timestamp_iso)
        ).total_seconds() / 60.0
        if lead_min < NEXT_WINDOW_TAIL_MIN_LEAD_MIN:
            return TAIL_TOO_CLOSE, 0, 0.0
        return None, split, required_soc

    def _next_window_tail_start(self, slots: list[SlotContext]) -> int | None:
        """Index of the first slot after the window the main solve handled.

        That window is the first entry ``_find_demand_window_bounds`` returns, or
        the one in progress at slot 0 when it returns none. None when there is
        nothing to re-plan: the handled window runs to the end of the horizon, or
        a later window is already inside it (a feed longer than a day, where the
        gap past the horizon belongs to a window after that one).

        0 when there is no window in view at all and slot 0 is outside one. The
        caller refuses that: a tail from index 0 would be the whole plan.
        """
        bounds = self._find_demand_window_bounds(slots)
        entry_idx, end_idx = bounds["entry_idx"], bounds["end_idx"]
        if entry_idx is not None:
            if end_idx is None or end_idx >= len(slots) - 1:
                return None
            split = end_idx + 1
        else:
            split = next(
                (i for i, slot in enumerate(slots) if not slot.is_demand_window_slot),
                None,
            )
            if split is None:
                return None
        if any(slot.is_demand_window_slot for slot in slots[split:]):
            return None
        return split

    # ------------------------------------------------------------------

    # Internal solve — Full DP Implementation (Phase C)

    # ------------------------------------------------------------------

    def _solve(self, inputs: OptimizerInputs) -> OptimizerResult:
        """

        Full DP solver implementation.
        Algorithm:

          1. Build SOC grid from config

          2. Forward pass: compute cost-to-go for all (slot, soc_bin) states

          3. Backward pass: reconstruct optimal action sequence

          4. Build PlannedSlotDecision list with reason codes

        """

        config = inputs.config
        slots = inputs.slots
        n_slots = len(slots)

        if n_slots == 0:
            return self._empty_result()

        soc_grid = _build_soc_grid(config)
        demand_bounds = self._find_demand_window_bounds(slots)

        terminal_penalty_idx = self._determine_terminal_penalty_idx(
            config, demand_bounds
        )

        # Publish the DW-entry slot index on the config alongside its siblings below.
        # urgency_window_start_idx is only interpretable against this bound, and
        # out-of-solver consumers (the pre-charge execution backstop) need "before the
        # demand window" without re-deriving the window. Must be assigned, not merely
        # local: the backstop reads it off the config after the plan returns.
        config.terminal_penalty_idx = terminal_penalty_idx

        # Issue #800 follow-up: the urgency-inflated effective_cheap_price is only valid
        # near the demand window. Record where the urgency window begins so the cheap-price
        # gate uses the inflated value only there and the un-inflated base elsewhere
        # (otherwise tonight's overnight — far before tomorrow's DW — sawtooths).
        config.urgency_window_start_idx = self._determine_urgency_window_start_idx(
            slots, terminal_penalty_idx, inputs.initial_soc_pct, config
        )

        # Feed live forecast accuracy into the pre-charge feasibility gate so it
        # discounts projected solar the same way the shortfall cost model does
        # (check_global_solar_sufficiency / _is_target_shortfall_risk). Prevents the
        # gate over-trusting an inaccurate forecast and blocking grid pre-charge
        # (2026-06-09 demand-window undercharge; recurrence of #816). Must come before
        # compute_pre_dw_charge_thresholds, whose required-charge estimate applies the
        # same discount.
        config.solar_forecast_accuracy = get_forecast_accuracy(
            inputs.solar_accuracy_tracker
        )
        # Needs the accuracy just set: the switch gate uses the same discounted solar
        # bar as the hard floor (#1266).
        solar_capable = can_solar_reach_target(inputs, slots, config, demand_bounds)

        # Target-first eligibility (2026-06-12): per-slot pre-DW charge thresholds sized
        # so the demand-window target is fundable from the cheapest sufficient slots up
        # to max_precharge_price, and time-consistent (each slot gated at the urgency it
        # will have when it arrives, not today's now-scalar). Reset first: the precompute
        # reads legacy thresholds via cheap_threshold_for_slot, which consults this field,
        # and its inert early-returns never write the water level.
        config.pre_dw_charge_thresholds = None
        config.pre_dw_funding_water_level = None
        config.hard_target_floor = None
        # Same reset discipline as the fields above: the config object is reused across
        # planning cycles, so stale runway telemetry from a previous cycle must never
        # survive into one whose early-return path never recomputes it.
        config.hard_floor_suppressed_by_solar = False
        config.precharge_runway_slack_min = None
        config.precharge_runway_quantum_min = 0.0
        config.solar_topup_slack_min = None
        config.pre_dw_charge_thresholds = compute_pre_dw_charge_thresholds(
            slots, config, terminal_penalty_idx, inputs.initial_soc_pct
        )

        # Shortfall-aware boost (2026-06-11 incident): precompute, per slot, the most SOC
        # normal-rate grid charging could add from that slot to the demand-window entry, so
        # the boost gate can unlock boost when normal alone cannot reach target. Must come
        # after urgency_window_start_idx and pre_dw_charge_thresholds (the precompute calls
        # cheap_threshold_for_slot, which reads both) and before _initialize_dp_tables.
        # Follows the existing config-attach precedent (urgency_window_start_idx /
        # solar_forecast_accuracy); per-call cost in the DP inner loop is one index + compare.
        config.max_normal_gain_pct_to_terminal = (
            compute_max_normal_gain_pct_to_terminal(slots, config, terminal_penalty_idx)
        )

        # Hard DW-target feasibility gate (issue #885). In strict mode
        # (allow_dw_entry_under_target=False, self-consumption) the soft shortfall penalty
        # is structurally capped below grid-charge prices, so the DP holds and enters the
        # demand window under target. Compute the HARD floor the terminal-penalty slot
        # must clear: min(target, max physically/eligibly reachable SOC). Below-floor
        # terminal states are pruned (effectively infinite penalty) in
        # _initialize_dp_tables, so backward induction routes through the CHEAPEST eligible
        # pre-DW slots. The floor degrades to the max feasible SOC when target is
        # unreachable (no infeasible/empty plan), is None when solar alone reaches target
        # (don't fight #816/#849), and is None outside strict self-consumption (legacy).
        config.hard_target_floor = self._compute_hard_target_floor(
            slots, config, terminal_penalty_idx, inputs, solar_capable
        )

        # Pre-charge runway telemetry (fast-follow to #901). Purely additive: publishes
        # WHY the hard floor is dormant and how much physical runway is left, without
        # touching the floor itself or anything the DP reads. Deliberately a separate
        # call rather than an extra return value from _compute_hard_target_floor — that
        # function feeds _initialize_dp_tables and feasible_actions, and this codebase's
        # DP-core regression history (#800/#804/#816) says not to reshape it for telemetry.
        self._publish_precharge_runway_telemetry(
            slots, config, terminal_penalty_idx, inputs, solar_capable
        )

        dp, terminal_penalty_by_bin = self._initialize_dp_tables(
            n_slots,
            soc_grid,
            config,
            terminal_penalty_idx,
            solar_capable,
            inputs,
            config.hard_target_floor,
        )

        # Issue #719: Derive negative-FIT avoidance context before backward induction

        negative_fit_assessment = assess_negative_fit_avoidance(inputs)
        negative_fit_avoidance_context = negative_fit_assessment.context

        states_explored = self._backward_induction(
            dp,
            slots,
            soc_grid,
            config,
            terminal_penalty_idx,
            inputs,
            negative_fit_avoidance_context,
            terminal_penalty_by_bin,
        )

        decisions, totals, reason_histogram = self._forward_reconstruct(
            dp,
            inputs,
            slots,
            soc_grid,
            config,
            terminal_penalty_idx,
            negative_fit_avoidance_context,
        )

        terminal_shortfall = self._compute_terminal_shortfall(
            inputs,
            decisions,
            config,
            terminal_penalty_idx,
            demand_bounds,
            solar_capable,
        )

        # Compute terminal diagnostics (PR #789 wiring fix). Issue #973: this
        # used to also require ``not solar_capable``, so dw_entry_soc_pct /
        # peak_soc_pct were always None on any day solar alone could reach the
        # demand-window target. That is an observability gap, not a decision
        # one (issue #1025): the fields feed the precharge decision log line
        # (OptimizerFacade._log_precharge_decision) and the attributes on
        # sensor.localshift_optimizer_summary, which were blank on those days.
        # No backstop was blind. The runway backstop reads neither field (it
        # gates on the live SOC gap and runway slack), and the only
        # decision-path reader, _projected_shortfall_pct in the #901 backstop,
        # runs after that arm has already returned for a None
        # hard_target_floor, which is what a solar-capable day produces. The
        # compute is cheap (one accuracy-tracker read plus a max() over
        # decisions), so publish it whenever there is a terminal penalty slot
        # at all; "no demand window" is still the one case with nothing to
        # report.
        terminal_diags: dict[str, Any] = {}
        forecast_accuracy_val: float | None = None

        if terminal_penalty_idx is not None:
            forecast_accuracy_val = get_forecast_accuracy(inputs.solar_accuracy_tracker)
            accuracy_discount = max(0.5, min(1.0, forecast_accuracy_val))

            terminal_diags = self._get_terminal_diagnostics(
                soc_pct=inputs.initial_soc_pct,
                accuracy_discount=accuracy_discount,
                decisions=decisions,
                terminal_penalty_idx=terminal_penalty_idx,
            )

        can_solar = can_solar_reach_target_feasible(
            inputs, slots, config, terminal_penalty_idx
        )

        # Display only (#1271, #1273): the accuracy-discounted values the charge
        # decisions and the early-DW-entry gate compare with the target. Nothing
        # on the planning path reads these.
        gate_soc = discounted_in_window_solar_soc(inputs, slots, config, demand_bounds)
        solar_only_raw: float | None = None
        solar_only_discounted: float | None = None
        if terminal_penalty_idx is not None:
            solar_only_raw, solar_only_discounted = solar_only_dw_entry_soc(
                slots, config, terminal_penalty_idx, inputs.initial_soc_pct
            )

        return OptimizerResult(
            success=True,
            planner_version=self.VERSION,
            total_slots=n_slots,
            states_explored=states_explored,
            decisions=decisions,
            projected_import_kwh=totals["import"],
            projected_export_kwh=totals["export"],
            projected_net_cost=totals["net_cost"],
            terminal_shortfall_pct=terminal_shortfall,
            can_solar_reach_target=can_solar,
            can_solar_reach_target_in_dw=solar_capable,
            reason_code_histogram=reason_histogram,
            # Terminal diagnostics (Issue #816: removed adjusted_solar_gain_pct, effective_soc_at_terminal)
            forecast_accuracy=forecast_accuracy_val,
            accuracy_discount_factor=terminal_diags.get("accuracy_discount_factor"),
            peak_soc_pct=terminal_diags.get("peak_soc_pct"),
            dw_entry_soc_pct=terminal_diags.get("dw_entry_soc_pct"),
            solar_forecast_accuracy_used=_round_or_none(config.solar_forecast_accuracy),
            dw_entry_gate_soc_pct=_round_or_none(gate_soc),
            dw_entry_solar_only_soc_pct=_round_or_none(solar_only_raw),
            dw_entry_solar_only_discounted_soc_pct=_round_or_none(
                solar_only_discounted
            ),
            # Issue #1103: why a negative-FIT window did or did not open.
            negative_fit_spill_cost=negative_fit_assessment.spill_cost,
            negative_fit_spill_exposure=negative_fit_assessment.spill_exposure,
            negative_fit_spill_threshold=negative_fit_assessment.spill_threshold,
            negative_fit_suppressed=negative_fit_assessment.suppressed,
            negative_fit_window_open=negative_fit_assessment.context is not None,
            negative_fit_held_open=negative_fit_assessment.held_open,
            negative_fit_recovery_solar_factor=(
                negative_fit_assessment.recovery_solar_factor
            ),
            negative_fit_floor_now_pct=negative_fit_assessment.floor_now_pct,
        )

    def _empty_result(self) -> OptimizerResult:
        """Return empty optimizer result."""

        return OptimizerResult(
            success=True,
            planner_version=self.VERSION,
            total_slots=0,
            states_explored=0,
            decisions=[],
            reason_code_histogram={},
        )

    def _find_demand_window_bounds(
        self, slots: list[SlotContext]
    ) -> dict[str, int | None]:
        """Find demand window entry and end indices for the FIRST DW block.

        When cross-day scenarios have multiple DW blocks, only the first block

        is considered (Issue #633).

        Args:

            slots: List of slot contexts

        Returns:

            Dict with 'entry_idx' and 'end_idx' keys

        """

        entry_idx = None
        end_idx = None
        in_demand_window = False

        # When the plan is computed mid-demand-window, slot 0 is already inside the DW and
        # slots.py flags it as an entry (prev_in_demand_window is seeded False). That
        # in-progress DW is not a future deadline the optimizer can pre-charge for — taking
        # it as terminal_penalty_idx pins the target penalty at the present instant and
        # leaves the next REAL DW entry (e.g. tomorrow's) with no pre-charge incentive. So
        # ignore entries until we have exited that initial in-progress block.
        started_in_dw = bool(slots) and slots[0].is_demand_window_slot
        exited_initial_dw = not started_in_dw

        for i, slot in enumerate(slots):
            if not exited_initial_dw:
                if not slot.is_demand_window_slot:
                    exited_initial_dw = True
                else:
                    # Still inside the initial in-progress DW block: skip its (false) entry.
                    continue

            if slot.is_demand_window_entry:
                if entry_idx is None:
                    entry_idx = i

                elif in_demand_window:
                    end_idx = i - 1
                    break

            if slot.is_demand_window_slot:
                in_demand_window = True

            if in_demand_window and not slot.is_demand_window_slot:
                end_idx = i - 1
                break

        if in_demand_window and end_idx is None:
            end_idx = len(slots) - 1

        return {"entry_idx": entry_idx, "end_idx": end_idx}

    def _determine_terminal_penalty_idx(
        self, config: OptimizerConfig, demand_bounds: dict[str, int | None]
    ) -> int | None:
        """Determine where to apply terminal penalty.

        Args:

            config: Optimizer config
            demand_bounds: Demand window bounds

        Returns:

            Terminal penalty index or None

        """

        # Always apply penalty at DW entry to incentivize charging before DW

        return demand_bounds["entry_idx"]

    def _determine_urgency_window_start_idx(
        self,
        slots: list[SlotContext],
        terminal_penalty_idx: int | None,
        initial_soc_pct: float,
        config: OptimizerConfig,
    ) -> int | None:
        """Index of the first slot within the urgency window before the DW entry.

        The urgency-inflated ``effective_cheap_price`` only legitimately applies to slots
        within the urgency window of the demand-window entry (matching the urgency ramp in
        ``price_calculator``). The window width is deficit-derived (floor 4h, cap 8h) via
        ``dp_math.urgency_window_hours`` — a deep SOC deficit needs more pre-charge runway
        than a fixed 4h allows (2026-06-11 incident: 11.6% -> 95% needs ~4.2h). Slots earlier
        than that — notably tonight's overnight when the next horizon DW is tomorrow
        evening — must be gated on the un-inflated base instead (Issue #800 follow-up).
        Returns None when there is no demand window.
        """
        if terminal_penalty_idx is None:
            return None
        try:
            dw_time = datetime.fromisoformat(slots[terminal_penalty_idx].timestamp_iso)
        except (ValueError, IndexError, TypeError):
            return None
        window_hours = urgency_window_hours(
            initial_soc_pct,
            config.demand_window_target_soc_pct,
            config.battery_capacity_kwh,
            config.charge_rate_kw,
            config.charge_efficiency,
        )
        cutoff = dw_time - timedelta(hours=window_hours)
        for i in range(terminal_penalty_idx + 1):
            try:
                slot_time = datetime.fromisoformat(slots[i].timestamp_iso)
            except (ValueError, TypeError):
                continue
            if slot_time >= cutoff:
                return i
        return terminal_penalty_idx

    def _compute_hard_target_floor(
        self,
        slots: list[SlotContext],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        inputs: OptimizerInputs,
        solar_capable: bool,
    ) -> float | None:
        """Hard SOC floor the DW-entry slot must clear (issue #885), or None when inert.

        Returns ``min(target, max_feasible_terminal_soc)`` so the gate forces charging up
        to — but never beyond — the target, routing the DP through the cheapest eligible
        pre-DW slots. Returns ``None`` (gate dormant, legacy soft-penalty behaviour) when:

        - ``allow_dw_entry_under_target`` is True AND solar alone reaches the target during
          the DW (``solar_capable``; the penalty stays at the horizon boundary and
          pre-charge must not be forced, #505/#1266), or
        - the mode is not self-consumption / there is no demand window / the entry is slot
          0 (``compute_max_feasible_terminal_soc`` returns None), or
        - solar alone is projected to reach the target by the DW entry — either at the DW
          entry slot (``check_global_solar_sufficiency`` from the current SOC) or anywhere
          during the DW (``solar_capable``). Forcing grid charge then would fight the
          stale-solar / over-optimistic-solar protections (#816/#849).

        The floor is the SOC the battery must reach ENTERING the demand window (the SOC at
        the START of ``terminal_penalty_idx``), matching where the DP applies the terminal
        penalty (``dp[terminal_penalty_idx][bin]``) and how the shortfall is measured.
        """
        # ``solar_capable`` is only ever True when the switch is on (#1266), so under
        # ``allow_dw_entry_under_target`` the floor is waived only when solar alone
        # reaches target during the DW; otherwise it behaves as with the switch off.
        if solar_capable:
            return None
        # Solar alone reaches target by the DW entry: don't force grid charge (#816/#849).
        if check_global_solar_sufficiency(
            inputs.initial_soc_pct, 0, slots, config, terminal_penalty_idx
        ):
            return None
        max_feasible = compute_max_feasible_terminal_soc(
            slots, config, terminal_penalty_idx, inputs.initial_soc_pct
        )
        if max_feasible is None:
            return None
        return min(config.demand_window_target_soc_pct, max_feasible)

    def _publish_precharge_runway_telemetry(
        self,
        slots: list[SlotContext],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        inputs: OptimizerInputs,
        solar_capable: bool,
    ) -> None:
        """Publish ``hard_floor_suppressed_by_solar`` / ``precharge_runway_slack_min``.

        Fast-follow to #901. The pre-charge execution backstop is gated on
        ``hard_target_floor``, which ``_compute_hard_target_floor`` deliberately returns
        None from on any day solar looks sufficient (don't fight #816/#849) — so the
        backstop is fully dormant exactly on the days a late cloud event can strand the
        battery. These two fields give an out-of-solver consumer what it needs to
        distinguish "dormant because pre-charge genuinely is not required" from "dormant
        only because a solar forecast said so", and to measure the physical runway left.

        Pure telemetry: writes only the two config fields, reads only functions the solve
        already called, and MUST NOT be allowed to change any plan. Call it AFTER
        ``config.hard_target_floor`` has been assigned — the suppression flag is defined
        relative to that value.
        """
        config.hard_floor_suppressed_by_solar = self._hard_floor_suppressed_by_solar(
            slots, config, terminal_penalty_idx, inputs, solar_capable
        )
        config.precharge_runway_slack_min = self._precharge_runway_slack_min(
            slots, config, terminal_penalty_idx, inputs
        )
        # Issue #1282: the same runway question asked of surplus solar alone.
        config.solar_topup_slack_min = solar_topup_slack_min(
            slots, config, terminal_penalty_idx, inputs.initial_soc_pct
        )
        # The slack reading is quantized to slot 0's width (the DP has no clock, so the
        # time term can only step at slot boundaries while the SOC gap closes
        # continuously). Publishing the quantum lets the consumer size its hysteresis
        # band against the sawtooth instead of against a hardcoded constant that happens
        # to clear a 5-minute slot and not a 30-minute one.
        config.precharge_runway_quantum_min = (
            float(slots[0].slot_interval_minutes) if slots else 0.0
        )

    def _hard_floor_suppressed_by_solar(
        self,
        slots: list[SlotContext],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        inputs: OptimizerInputs,
        solar_capable: bool,
    ) -> bool:
        """True when the hard floor is dormant ONLY because solar looked sufficient.

        Mirrors ``_compute_hard_target_floor``'s early-return ladder in the same order, so
        the two can never disagree about which branch fired:

        1. floor is set        -> not suppressed (the gate is live)
        2. allow_dw_entry_under_target and solar_capable -> policy dormancy, NOT solar
        3. neither solar check fired   -> dormant for some other reason
        4. max feasible is None        -> structural dormancy (no DW / slot-0 entry /
           non-self-consumption), NOT solar

        Only a case that survives all four is a genuine solar suppression.
        """
        if config.hard_target_floor is not None:
            return False
        if config.allow_dw_entry_under_target and solar_capable:
            return False
        if not solar_capable and not check_global_solar_sufficiency(
            inputs.initial_soc_pct, 0, slots, config, terminal_penalty_idx
        ):
            return False
        return (
            compute_max_feasible_terminal_soc(
                slots, config, terminal_penalty_idx, inputs.initial_soc_pct
            )
            is not None
        )

    def _precharge_runway_slack_min(
        self,
        slots: list[SlotContext],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        inputs: OptimizerInputs,
    ) -> float | None:
        """Spare minutes between now and the last moment boost could still reach target.

        ``minutes_to_dw_entry - minutes_of_boost_needed_to_close_the_gap``.

        Both terms are deliberately biased to under-report slack, because the only safe
        error direction for a guardrail is "fires slightly early":

        * **Time.** The DP is clock-free by construction (deterministic and replayable),
          so the only anchor available is a slot boundary — and
          ``_ensure_current_slot_coverage`` guarantees ``slots[0].start <= now``, which
          means measuring from slot 0's *start* over-reports the real runway by however
          much of that slot has already elapsed (up to a full 30 minutes when the horizon
          opens on a 30-minute slot). The anchor is therefore the *end* of slot 0, the
          only bound that is never later than ``now``.
        * **Rate.** Minutes-needed is integrated through ``transitions._tapered_stored_kwh``
          — the same CV-taper charge model the DP's own transitions use — rather than a
          flat ``rate x efficiency``. Above ``charge_taper_start_pct`` (80% by default) the
          Powerwall derates toward ``charge_taper_min_factor``, and *every* pre-charge to a
          95% target crosses that knee. The flat form understated the 2026-07-28 live case
          (59.1% -> 95%) by 15 minutes — larger than the whole default margin, and enough
          to keep the arm shut on the very incident it was written for.

        Returns None when the quantity is not interpretable rather than guessing.
        """
        if (
            terminal_penalty_idx is None
            or terminal_penalty_idx <= 0
            or not slots
            or terminal_penalty_idx >= len(slots)
        ):
            return None
        try:
            dw_time = datetime.fromisoformat(slots[terminal_penalty_idx].timestamp_iso)
            start_time = datetime.fromisoformat(slots[0].timestamp_iso)
        except (ValueError, TypeError):
            return None
        # Anchor at the END of slot 0 — see the docstring: slot 0 already contains ``now``,
        # so its start would credit runway that has already been spent.
        minutes_to_dw = (dw_time - start_time).total_seconds() / 60.0 - float(
            slots[0].slot_interval_minutes
        )

        gap_pct = config.demand_window_target_soc_pct - inputs.initial_soc_pct
        if gap_pct <= 0.0:
            # Already at/above target: the whole remaining runway is slack.
            return minutes_to_dw
        minutes_needed = self._boost_minutes_to_close_gap(
            config, inputs.initial_soc_pct
        )
        if minutes_needed is None:
            return None
        return minutes_to_dw - minutes_needed

    @staticmethod
    def _boost_minutes_to_close_gap(
        config: OptimizerConfig, initial_soc_pct: float
    ) -> float | None:
        """Minutes of boost charging needed to lift SOC to target, taper included.

        Steps the engine's own charge model (``transitions._tapered_stored_kwh``) at
        one-minute resolution so the answer cannot disagree with the transition function
        that actually moves SOC inside the DP. A closed-form ``gap / (rate * eff)``
        cannot express the CV taper, and the taper is not a rounding error: it is worth
        ~15 minutes on a realistic pre-charge to a 95% target.

        Returns None on degenerate constants (zero capacity/rate/efficiency) or when the
        target is unreachable at any duration, which is never the same thing as zero.
        """
        target = config.demand_window_target_soc_pct
        if config.battery_capacity_kwh <= 0.0:
            return None
        if config.boost_charge_rate_kw <= 0.0 or config.charge_efficiency <= 0.0:
            return None

        soc = initial_soc_pct
        minutes = 0.0
        # Ceiling: the untapered traversal of the whole SOC range can never take longer
        # than this many minutes divided by the taper's own worst-case factor, so it
        # bounds the loop without capping a legitimate answer.
        untapered_full_range_min = 100.0 / (
            config.boost_charge_rate_kw
            * config.charge_efficiency
            / config.battery_capacity_kwh
            * 100.0
            / 60.0
        )
        limit = untapered_full_range_min / max(1e-3, config.charge_taper_min_factor)
        # A float residue (99.99999999999999 against 100) counts as reached: the
        # next step would be ~1e-14 and read as a stalled taper (issue #1290).
        reached = target - 1e-6
        while soc < reached and minutes < limit:
            stored_kwh = _tapered_stored_kwh(
                soc, config.boost_charge_rate_kw, 1.0 / 60.0, config
            )
            delta = stored_kwh / config.battery_capacity_kwh * 100.0
            if delta <= 1e-9:
                return None
            soc += delta
            minutes += 1.0
        if soc < reached:
            return None
        return minutes

    def _initialize_dp_tables(
        self,
        n_slots: int,
        soc_grid: list[float],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        solar_can_reach_target: bool,
        inputs: OptimizerInputs,
        hard_target_floor: float | None = None,
    ) -> tuple[
        list[dict[int, tuple[float, PlannerAction, int, float, float, float]]],
        dict[int, float],
    ]:
        """Initialize DP tables and compute the per-bin demand-window-entry penalty.

        Issue #624: In self_consumption mode, treat target as a hard constraint by
        using a very high cost for states below target.

        Issue #811/#816 (horizon-end myopia): in the strict target mode
        (``allow_dw_entry_under_target=False``) the target/shortfall penalty is applied
        at the DEMAND-WINDOW ENTRY (``terminal_penalty_idx``) during backward induction,
        NOT at the end of the planning horizon. Applying it at the horizon boundary made
        the optimizer grid-charge overnight to hit a target at an arbitrary cutoff (which
        moves every cycle as the rolling horizon slides), contradicting the Control
        Philosophy and producing horizon-dependent overnight charging.

        When ``allow_dw_entry_under_target=True`` (Issue #505), the target may instead be
        met at any point DURING the demand window via solar, so the penalty stays at the
        horizon boundary (``dp[n_slots]``) as before — relocating it to the entry would
        wrongly force pre-charge that mid-DW solar was meant to cover.

        Returns ``(dp, terminal_penalty_by_bin)`` where ``terminal_penalty_by_bin`` maps
        soc-bin index -> shortfall penalty to add at ``terminal_penalty_idx`` (empty when
        there is no demand window, or when the penalty stays at the horizon boundary).
        """

        dp: list[dict[int, tuple[float, PlannerAction, int, float, float, float]]] = [
            {} for _ in range(n_slots + 1)
        ]

        # Horizon-end boundary carries no target (Issue #811/#816) — but it does
        # carry a bounded residual-energy salvage credit (also Issue #811): residual
        # SOC above the floor displaces a post-horizon grid import once the rolling
        # horizon advances, so pricing it at exactly zero made the planner too
        # willing to dump value near the end of the modeled horizon. The credit is
        # bounded (at most half the cheapest observed buy price, capped absolutely)
        # so charging to harvest it can never pay, and it never touches the
        # strict-mode DW-entry penalty rows.
        salvage_buy_price = (
            min(slot.buy_price for slot in inputs.slots) if inputs.slots else 0.0
        )
        for bin_idx, soc in enumerate(soc_grid):
            salvage_credit = (
                _cost_terminal_salvage_value(soc, config, salvage_buy_price)
                if config.terminal_salvage_enabled
                else 0.0
            )
            dp[n_slots][bin_idx] = (
                -salvage_credit,
                PlannerAction.HOLD,
                bin_idx,
                0.0,
                0.0,
                0.0,
            )

        terminal_penalty_by_bin: dict[int, float] = {}

        if terminal_penalty_idx is not None:
            target = config.demand_window_target_soc_pct

            # Issue #987: there is no beyond-horizon solar credit here. The penalty
            # slot is inside the horizon, so no Solcast time lies between the last
            # slot and DW entry; the old #619 credit always summed an empty window.

            # Issue #624: Hard constraint in self_consumption mode

            # Use a very high penalty (effectively infinite) for states below target

            # to force the optimizer to find a path that reaches the target.

            # We use a finite value instead of float('inf') to handle infeasible cases gracefully.

            use_hard_constraint = config.optimization_mode == "self_consumption"

            # Calculate max possible grid cost to set penalty above it

            # Max SOC gain needed = 100%, battery capacity in kWh

            # Max cost = capacity_kwh * max_price * 2 (safety factor)

            max_grid_cost = config.battery_capacity_kwh * 0.30 * 2  # ~$8 for 13.5kWh

            hard_constraint_penalty = max_grid_cost * 10  # 10x the max cost

            # Issue #785 / #1132: logged only. Not applied below.
            forecast_accuracy = get_forecast_accuracy(inputs.solar_accuracy_tracker)
            accuracy_discount = max(0.5, min(1.0, forecast_accuracy))

            _LOGGER.debug(
                "Terminal cost: forecast_accuracy=%.1f%%, discount=%.2f",
                forecast_accuracy * 100,
                accuracy_discount,
            )

            for bin_idx, soc in enumerate(soc_grid):
                # Hard DW-target feasibility gate (issue #885). When a hard floor is set
                # (strict mode, solar insufficient), DW-entry states below the floor are
                # pruned with the effectively-infinite penalty so backward induction MUST
                # route a charging path that clears it. The floor is min(target, max
                # feasible), so an unreachable target degrades gracefully — every bin up to
                # the max feasible SOC is admitted and the DP charges as far as it can.
                # The penalty is monotonic in the gap, so among below-floor states the DP
                # still prefers the highest reachable SOC (no infeasible/empty plan).
                if hard_target_floor is not None and soc < hard_target_floor:
                    # Issue #903: measure the gap to TARGET, then ADD the floor breach —
                    # never the gap to the floor alone. The floor is min(target, max
                    # feasible), so when it degrades below target a gap-to-floor penalty
                    # is SMALLER than the gap-to-target penalty applied just above the
                    # floor: the schedule stepped UP at the boundary (measured $3.24 just
                    # below vs $615.60 just above) and made the degraded floor an
                    # attractor the DP deliberately parked under, forgoing reachable cheap
                    # SOC. Summing keeps the penalty non-increasing in SOC across the
                    # whole below-target range and continuous at the floor (the breach
                    # term vanishes there), while still making a breach strictly worse.
                    shortfall = target - soc
                    breach = hard_target_floor - soc
                    shortfall_penalty = (shortfall + breach) * hard_constraint_penalty
                elif use_hard_constraint and soc < target:
                    shortfall = target - soc
                    shortfall_penalty = shortfall * hard_constraint_penalty
                else:
                    shortfall_penalty = _cost_terminal_cost(soc, target, config)

                if config.allow_dw_entry_under_target and solar_can_reach_target:
                    # Issue #505 / #1266: only when solar can reach target in the DW: target may be met mid-DW via solar — keep the penalty
                    # at the horizon boundary (legacy behaviour) so it does not force
                    # pre-charge before the demand window. Issue #811: net the bounded
                    # residual salvage credit against it (raw bin soc — post-horizon
                    # solar gain is not bankable energy at the boundary).
                    salvage_credit = (
                        _cost_terminal_salvage_value(soc, config, salvage_buy_price)
                        if config.terminal_salvage_enabled
                        else 0.0
                    )
                    dp[n_slots][bin_idx] = (
                        shortfall_penalty - salvage_credit,
                        PlannerAction.HOLD,
                        bin_idx,
                        0.0,
                        0.0,
                        0.0,
                    )
                else:
                    # Issue #811/#816: strict mode — apply at the DW entry during backward
                    # induction, not at the arbitrary horizon boundary.
                    terminal_penalty_by_bin[bin_idx] = shortfall_penalty

        return dp, terminal_penalty_by_bin

    def _get_terminal_diagnostics(
        self,
        soc_pct: float,
        accuracy_discount: float,
        decisions: list[PlannedSlotDecision],
        terminal_penalty_idx: int | None,
    ) -> dict[str, Any]:
        """Extract diagnostic metrics for terminal cost calculation.

        Args:
            soc_pct: Current state of charge percentage
            accuracy_discount: Forecast accuracy floored at 0.5; reported, not
                applied to the plan (#1132)
            decisions: All optimizer decisions with predicted SOC
            terminal_penalty_idx: Index of terminal penalty slot

        Returns:

            Dictionary of diagnostic metrics

        """
        peak_soc = max(d.predicted_soc_pct for d in decisions) if decisions else soc_pct

        dw_entry_soc = None

        if (
            terminal_penalty_idx is not None
            and decisions
            and terminal_penalty_idx < len(decisions)
        ):
            # SOC entering the window (start of the entry slot) — consistent with the
            # terminal penalty / #885 hard floor and with _compute_terminal_shortfall.
            dw_entry_soc = self._dw_entry_soc(decisions, terminal_penalty_idx)

        return {
            "accuracy_discount_factor": round(accuracy_discount, 2),
            "peak_soc_pct": round(peak_soc, 2),
            # Issue #973: a legitimate 0.0 (battery enters the DW empty) is
            # falsy, so ``if dw_entry_soc`` silently dropped it to None —
            # check identity against None instead.
            "dw_entry_soc_pct": round(dw_entry_soc, 2)
            if dw_entry_soc is not None
            else None,
        }

    def _backward_induction(
        self,
        dp: list[dict],
        slots: list[SlotContext],
        soc_grid: list[float],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        inputs: OptimizerInputs,
        negative_fit_avoidance_context: NegativeFitAvoidanceContext | None = None,
        terminal_penalty_by_bin: dict[int, float] | None = None,
    ) -> int:
        """Perform backward induction to fill DP tables.

        Args:

            dp: DP tables
            slots: Slot contexts
            soc_grid: SOC grid
            config: Optimizer config
            terminal_penalty_idx: Terminal penalty index
            inputs: Optimizer inputs
            terminal_penalty_by_bin: Per-bin shortfall penalty applied at the DW-entry
                slot (Issue #811/#816); the cost of entering the demand window at that
                bin's SOC. Constant across actions at that slot, so it is added after
                action selection.

        Returns:

            Number of states explored

        """

        n_slots = len(slots)
        states_explored = 0
        penalty_by_bin = terminal_penalty_by_bin or {}

        for slot_idx in range(n_slots - 1, -1, -1):
            slot = slots[slot_idx]
            apply_terminal_penalty = slot_idx == terminal_penalty_idx

            for bin_idx, soc in enumerate(soc_grid):
                best, action_count = self._compute_best_action(
                    dp,
                    slot_idx,
                    slot,
                    soc,
                    soc_grid,
                    config,
                    terminal_penalty_idx,
                    slots,
                    inputs,
                    negative_fit_avoidance_context,
                )
                if apply_terminal_penalty:
                    # Cost of entering the demand window at this SOC (Issue #811/#816).
                    penalty = penalty_by_bin.get(bin_idx, 0.0)
                    if penalty:
                        best = (best[0] + penalty, *best[1:])
                dp[slot_idx][bin_idx] = best
                states_explored += action_count

        return states_explored

    def _compute_best_action(
        self,
        dp: list[dict],
        slot_idx: int,
        slot: SlotContext,
        soc: float,
        soc_grid: list[float],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        slots: list[SlotContext],
        inputs: OptimizerInputs,
        negative_fit_avoidance_context: NegativeFitAvoidanceContext | None = None,
    ) -> tuple[tuple[float, PlannerAction, int, float, float, float], int]:
        """Compute best action for a state.

        Args:

            dp: DP tables
            slot_idx: Slot index
            slot: Slot context
            soc: Current SOC
            soc_grid: SOC grid
            config: Optimizer config
            terminal_penalty_idx: Terminal penalty index
            slots: All slots
            inputs: Optimizer inputs

        Returns:

            Tuple of (best result tuple, actions explored count)

        """

        actions = _constraints_feasible_actions(
            soc,
            slot,
            config,
            slot_idx=slot_idx,
            slots=slots,
            terminal_penalty_idx=terminal_penalty_idx,
            negative_fit_avoidance_context=negative_fit_avoidance_context,
        )
        best_cost = float("inf")
        best_action = PlannerAction.HOLD
        best_next_bin = 0
        best_import = 0.0
        best_export = 0.0
        best_next_soc = soc
        states_explored = 0
        hold_total_cost: float | None = None

        # is_urgency_precharge depends only on loop-invariant quantities, so hoist it.
        urgency_precharge = _is_urgency_precharge(
            slot_idx, soc, slot.buy_price, terminal_penalty_idx, config
        )

        dp_next = dp[slot_idx + 1]

        for action in actions:
            next_soc, next_bin, grid_import, grid_export, charge_kwh, total_cost = (
                _evaluate_action_cost(
                    action,
                    soc,
                    slot,
                    slot_idx,
                    slots,
                    soc_grid,
                    dp_next,
                    config,
                    inputs,
                    terminal_penalty_idx,
                )
            )

            if action == PlannerAction.HOLD:
                hold_total_cost = total_cost
            elif _min_cycle_saving_blocks(
                action,
                charge_kwh,
                total_cost,
                hold_total_cost,
                urgency_precharge,
                config,
            ):
                states_explored += 1
                continue
            elif _min_hold_saving_blocks(action, total_cost, hold_total_cost, config):
                states_explored += 1
                continue

            if _floor_guard_blocks(
                action, soc, next_soc, slot_idx, terminal_penalty_idx, config
            ):
                states_explored += 1
                continue

            if total_cost < best_cost or (
                total_cost == best_cost
                and _ACTION_PRIORITY.get(action, 99)
                < _ACTION_PRIORITY.get(best_action, 99)
            ):
                best_cost = total_cost
                best_action = action
                best_next_bin = next_bin
                best_import = grid_import
                best_export = grid_export
                best_next_soc = next_soc

            states_explored += 1

        return (
            (
                best_cost,
                best_action,
                best_next_bin,
                best_import,
                best_export,
                best_next_soc,
            ),
            states_explored,
        )

    def _forward_reconstruct(
        self,
        dp: list[dict],
        inputs: OptimizerInputs,
        slots: list[SlotContext],
        soc_grid: list[float],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        negative_fit_avoidance_context: NegativeFitAvoidanceContext | None = None,
    ) -> tuple[list[PlannedSlotDecision], dict[str, float], dict[str, int]]:
        """Reconstruct optimal path forward.

        Args:

            dp: DP tables
            inputs: Optimizer inputs
            slots: Slot contexts
            soc_grid: SOC grid
            config: Optimizer config
            terminal_penalty_idx: Terminal penalty index

        Returns:

            Tuple of (decisions, totals, reason_histogram)

        """

        decisions: list[PlannedSlotDecision] = []
        current_soc = inputs.initial_soc_pct
        current_bin = _map_soc_to_bin(current_soc, soc_grid)
        totals = {"import": 0.0, "export": 0.0, "net_cost": 0.0}
        reason_histogram: dict[str, int] = {}

        for slot_idx, slot in enumerate(slots):
            if current_bin not in dp[slot_idx]:
                action = PlannerAction.HOLD

            else:
                _, action, _, _, _, _ = dp[slot_idx][current_bin]

            next_soc, grid_import, grid_export = _transition(
                current_soc, action, slot, config
            )
            next_soc = max(config.min_soc_pct, min(config.max_soc_pct, next_soc))

            is_switch = (
                slot_idx == 0
                and inputs.current_action is not None
                and action != inputs.current_action
            )

            # Issue #610: horizon-aware solar opportunity cost

            solar_opp_factor = get_solar_opportunity_penalty_factor(
                action=action,
                grid_import_kwh=grid_import,
                slot=slot,
                slot_idx=slot_idx,
                slots=slots,
                config=config,
                terminal_penalty_idx=terminal_penalty_idx,
                all_solcast=inputs.all_solcast,
            )

            # Issue #638: futile cycling penalty

            recon_charge_kwh = (
                max(0.0, next_soc - current_soc) / 100.0 * config.battery_capacity_kwh
            )

            recon_futile_factor = get_futile_cycling_penalty_factor(
                action=action,
                slot_idx=slot_idx,
                slots=slots,
                config=config,
                soc_after_charge_pct=next_soc,
                charge_kwh=recon_charge_kwh,
                terminal_penalty_idx=terminal_penalty_idx,
            )
            # Issue #918: mirror the DP-pass relief here so the reconstructed
            # plan's stage costs agree with the value function that chose them.
            if recon_futile_factor > 0.0 and cheap_recovery_charge_relief(
                slot_idx=slot_idx,
                slots=slots,
                config=config,
                terminal_penalty_idx=terminal_penalty_idx,
            ):
                recon_futile_factor = 0.0

            stage = _cost_stage_cost(
                action,
                grid_import,
                grid_export,
                slot,
                config,
                soc_pct=current_soc,
                is_switch=is_switch,
                solar_opportunity_penalty_factor=solar_opp_factor,
                futile_cycling_penalty_factor=recon_futile_factor,
            )

            reason = classify_reason(
                action,
                slot,
                slot_idx,
                slots,
                current_soc,
                next_soc,
                config,
                terminal_penalty_idx,
                stage,
                inputs=inputs,
                negative_fit_avoidance_context=negative_fit_avoidance_context,
            )

            decision = PlannedSlotDecision(
                slot_index=slot.slot_index,
                timestamp_iso=slot.timestamp_iso,
                slot_interval_minutes=slot.slot_interval_minutes,
                action=action,
                reason_code=reason,
                objective_terms=stage,
                predicted_soc_pct=next_soc,
                grid_import_kwh=grid_import,
                grid_export_kwh=grid_export,
                solar_kwh=slot.solar_kwh,
                consumption_kwh=slot.consumption_kwh,
                buy_price=slot.buy_price,
                sell_price=slot.sell_price,
                export_floor_pct=slot.export_floor_pct,
                is_demand_window=slot.is_demand_window_slot,
            )
            decisions.append(decision)

            totals["import"] += grid_import
            totals["export"] += grid_export
            totals["net_cost"] += stage.net_cost

            reason_key = reason.value
            reason_histogram[reason_key] = reason_histogram.get(reason_key, 0) + 1

            current_soc = next_soc
            current_bin = _map_soc_to_bin(current_soc, soc_grid)

        return decisions, totals, reason_histogram

    def _compute_terminal_shortfall(
        self,
        inputs: OptimizerInputs,
        decisions: list[PlannedSlotDecision],
        config: OptimizerConfig,
        terminal_penalty_idx: int | None,
        demand_bounds: dict[str, int | None] | None = None,
        solar_capable: bool = False,
    ) -> float:
        """Compute terminal shortfall.

        Args:

            inputs: Optimizer inputs
            decisions: Planned decisions
            config: Optimizer config
            terminal_penalty_idx: Terminal penalty index

            demand_bounds: Demand window bounds (entry_idx, end_idx) for first DW block.

                Used to scope the solar simulation to the first DW block only (Issue #633).

        Returns:

            Terminal shortfall percentage

        """

        if terminal_penalty_idx is None:
            return 0.0

        target = config.demand_window_target_soc_pct

        if config.allow_dw_entry_under_target and solar_capable:
            max_soc_in_dw = _simulate_max_soc_in_demand_window(
                inputs.initial_soc_pct, inputs.slots, config, demand_bounds
            )

            # In-window SOC only (#1270). The -inf case (no window slot in the horizon)
            # is unreachable live: solar_capable is only True with an in-window slot.
            # Kept as a guard so it falls through to the DW-entry SOC.
            if max_soc_in_dw != float("-inf"):
                return max(0.0, target - max_soc_in_dw)

        if terminal_penalty_idx < len(decisions):
            terminal_soc = self._dw_entry_soc(decisions, terminal_penalty_idx)

            return max(0.0, target - terminal_soc)

        return 0.0

    @staticmethod
    def _dw_entry_soc(
        decisions: list[PlannedSlotDecision], terminal_penalty_idx: int
    ) -> float:
        """SOC entering the demand window — the SOC at the START of the DW-entry slot.

        The DP applies the target/shortfall penalty and the #885 hard floor to
        ``dp[terminal_penalty_idx][bin]``, which is keyed by the SOC at the START of the
        entry slot (= the end-of-slot SOC of ``terminal_penalty_idx - 1``), NOT the SOC
        after the entry slot's own consumption has drained it. Measuring the shortfall at
        that same point keeps the reported ``terminal_shortfall_pct`` / ``dw_entry_soc_pct``
        consistent with what the optimizer actually controls; measuring post-decay instead
        booked a phantom ~1 slot of load as an unavoidable shortfall even when the battery
        entered the window exactly at target (issue #885).

        Falls back to the entry slot's own predicted SOC when the entry is slot 0 (nothing
        precedes it — the in-progress-DW edge handled by ``_find_demand_window_bounds``).
        """
        if terminal_penalty_idx <= 0:
            return decisions[terminal_penalty_idx].predicted_soc_pct
        return decisions[terminal_penalty_idx - 1].predicted_soc_pct

    # ------------------------------------------------------------------

    # Pure primitive functions (to be expanded in Phase C of #403)

    # ------------------------------------------------------------------
