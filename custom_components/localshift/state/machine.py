"""State machine for battery mode evaluation and transitions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..const import (
    BACKUP_RESERVE_MAX_VALID,
    CHARGE_START_GATE_MAX_WAIT_S,
    CHARGE_START_GATE_PRE_BOUNDARY_S,
    CONF_AWAY_RESERVE,
    CONF_BATTERY_TARGET,
    CONF_DEMAND_WINDOW_END,
    CONF_DEMAND_WINDOW_START,
    CONF_MANUAL_OVERRIDE_TIMEOUT,
    CONF_MINIMUM_TARGET_SOC,
    DEFAULT_AWAY_RESERVE,
    DEFAULT_BATTERY_TARGET,
    DEFAULT_DEMAND_WINDOW_END,
    DEFAULT_DEMAND_WINDOW_START,
    DEFAULT_MANUAL_OVERRIDE_TIMEOUT,
    DEFAULT_MINIMUM_TARGET_SOC,
    EXPORT_INVERSION_CONFIRM_SECONDS,
    EXPORT_INVERSION_HOLDOFF_MINUTES,
    EXPORT_INVERSION_POWER_KW,
    GRID_CHARGING_LISTENER_BACKOFF_RESET_SECONDS,
    GRID_CHARGING_LISTENER_MAX_INTERVAL_SECONDS,
    GRID_CHARGING_LISTENER_MIN_INTERVAL_SECONDS,
    GRID_CHARGING_UNATTENDED_ALERT_SECONDS,
    PLAN_MISSING_LIMIT_MINUTES,
    PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_PERCENT,
    PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_SPIKE_PERCENT,
    PROACTIVE_EXPORT_SOC_BUFFER_PERCENT,
    READINESS_FALLBACK_RETRY_CAP_MINUTES,
    READINESS_GATE_INPUTS,
    READINESS_LOSS_CONFIRM_SECONDS,
    READINESS_RECOVERY_CONFIRM_SECONDS,
    STATE_MACHINE_MIN_CORRECTION_INTERVAL_MINUTES,
    STATE_MACHINE_TRANSITION_GRACE_SECONDS,
    TESLA_OVERRIDE_RELEASE_COOLDOWN_MINUTES,
    TESLA_OVERRIDE_REPROBE_INTERVAL_MINUTES,
    TESLA_OVERRIDE_RESERVE_PERCENT,
    TESLA_OVERRIDE_SELF_COMMAND_GRACE_MINUTES,
    TESLA_OVERRIDE_TOLERANCE_PERCENT,
    TESLEMETRY_EXPORT_BATTERY_OK,
    TESLEMETRY_EXPORT_PV_ONLY,
    BatteryMode,
)
from ..coordinator.data import CoordinatorData, PhysicalResponseWatch
from ..integration.client import call_service_bounded
from ..utils.export_availability import export_available_at
from .mode_configs import (
    MODE_CONFIG_BUILDERS,
    MODE_EXECUTORS,
    ModeConfig,
    calculate_proactive_export_reserve,
    calculate_self_consumption_reserve,
    resolve_away_reserve_pct,
)

if TYPE_CHECKING:
    from ..computation_engine import ComputationEngine
    from ..engine.outcomes import DecisionOutcomeTracker
    from ..integration.controller import BatteryController
    from ..services.notification_service import NotificationService
    from ..utils.validation import EntityValidator


_LOGGER = logging.getLogger(__name__)

# Plan-disagreement trigger (2026-07-27 pre-charge incident): the modes whose
# *start* the plan may ask for while the decision is frozen. The trigger is
# deliberately ONE-DIRECTIONAL — only a wanted START of charging may grant a
# token; a wanted STOP never does. Charging late costs money; charging one
# extra interval does not, and the asymmetry is what makes the trigger
# flap-free (see _update_plan_charge_epoch).
_CHARGE_MODES = (BatteryMode.GRID_CHARGING, BatteryMode.BOOST_CHARGING)
_CHARGE_MODE_VALUES = frozenset(m.value for m in _CHARGE_MODES)
# Issue #1159: grants the price-boundary charge-start gate never defers.
_START_GATE_EXEMPT_SOURCES = frozenset({"spike", "demand_window", "soc_floor"})
# Issue #1216: modes that never charge from the grid, so the grid-charging
# listener corrects a reversion under them (commanded, or picked while MANUAL).
_GRID_CHARGING_DEFENDED_MODES = frozenset({
    BatteryMode.SELF_CONSUMPTION,
    BatteryMode.DEMAND_BLOCK,
    BatteryMode.SPIKE_DISCHARGE,
    BatteryMode.PROACTIVE_EXPORT,
    BatteryMode.HOLD,
})

# Issue #508: modes whose physical battery response is observable in the
# battery power sensor. Charging modes respond by drawing power (negative
# battery power), discharging modes by exporting it (positive battery power).
# Modes absent from this table (self-consumption family, HOLD, MANUAL) produce
# no predictable power signature, so their physical lag is unobservable.
PHYSICAL_RESPONSE_DIRECTIONS: dict[BatteryMode, Literal["charging", "discharging"]] = {
    BatteryMode.GRID_CHARGING: "charging",
    BatteryMode.BOOST_CHARGING: "charging",
    BatteryMode.SPIKE_DISCHARGE: "discharging",
    BatteryMode.PROACTIVE_EXPORT: "discharging",
}

# Issue #508: how long to wait for the physical response before giving up.
PHYSICAL_RESPONSE_TIMEOUT = timedelta(minutes=10)

# Issue #942/#990: per-grant-source window for boundary_lag_history. 200 is
# what #510 slice 3 needs to estimate the Amber-latency distribution per grant
# source: a 50-sample price bucket is roughly two days of transitions, too
# thin a population for a tail estimate. Worst case is about 9 sources × 200 =
# 1800 dicts — still trivial in memory, and never serialised in full since the
# sensor attribute exposes only the flattened last 20 (`_flatten_boundary_lag_
# history`). Caps live inline in this module, not in const.py.
_BOUNDARY_LAG_PER_SOURCE_CAP = 200


class StateMachine:
    """Manages battery mode state machine evaluation and transitions."""

    def __init__(
        self,
        battery_controller: BatteryController,
        notification_service: NotificationService,
        get_switch_state_func: Callable[[str], bool],
        get_option_func: Callable[[str, Any], Any],
        entity_validator: EntityValidator,
        decision_tracker: DecisionOutcomeTracker | None = None,
    ) -> None:
        """Initialize the state machine.

        Args:
            battery_controller: Battery controller instance
            notification_service: Notification service instance
            get_switch_state_func: Function to get switch states
            get_option_func: Function to get configuration options
            entity_validator: Entity validator instance for availability checks
            decision_tracker: Decision outcome tracker for learning system (Issue #170 Phase 1)

        """
        self._battery_controller = battery_controller
        self._notification_service = notification_service
        self._get_switch_state = get_switch_state_func
        self._get_option = get_option_func
        self.entity_validator = entity_validator
        self._decision_tracker = decision_tracker
        self._commanded_mode: BatteryMode = BatteryMode.SELF_CONSUMPTION
        self._mode_desired_since: dict[BatteryMode, datetime] = {}
        self._startup_grace_until: datetime | None = None
        # Issue #1306: the instant this evaluation judged the grace, before its
        # token. The grace-end handler uses the same one.
        self._grace_checked_at: datetime | None = None
        # Issue #1306: set at grace end, when inputs first arrive after it and
        # when an outage closes, until an evaluation with a real plan has decided.
        self._restart_undecided = False
        # Issue #1406: how long the optimizer has produced no plan, whether that
        # counts as a missing input, and what has been said about it.
        self._plan_lost_since: datetime | None = None
        self._plan_missing = False
        self._compute_failed = False
        # The commanded mode was guessed at grace end with computing failing, so
        # from hardware flags nothing had worked out.
        self._mode_inferred_blind = False
        self._compute_failure_logged = False
        self._plan_fallback_alerted = False
        # Issue #1318: the latest the grid-charging listener waits for the mode
        # to be established, and the last plan's demand-window flag.
        self._listener_quiet_until: datetime | None = None
        self._flagged_demand_window = False
        # Issue #1228: when automation readiness was first seen lost, and
        # whether the SELF_CONSUMPTION fallback has been issued for that outage.
        self._readiness_lost_since: datetime | None = None
        self._readiness_fallback_done = False
        self._readiness_warned = False
        # Set at grace end: the hardware was never verified, so the fallback
        # must write even though the commanded mode already reads SELF_CONSUMPTION.
        self._readiness_hardware_unverified = False
        self._readiness_ok_since: datetime | None = None
        self._readiness_last_attempt: datetime | None = None
        self._readiness_failures = 0
        self._quiet_transition_errors = False
        self._evaluate_lock = asyncio.Lock()
        # Issue #1149: set on unload, see stop().
        self._stopped = False
        # Issue #1152: the task holding the evaluation lock, cancelled by stop().
        self._evaluation_task: asyncio.Task[Any] | None = None
        self._in_mode_transition: bool = False
        # Issue #1295: the recipe in flight, so a manual write can cancel it.
        self._transition_task: asyncio.Task[bool] | None = None
        # Manual writes cancelling or waiting for the recipe, and whether the
        # last recipe was cut short by one (consumed by each caller right after
        # _execute_mode_transition, which resets it).
        self._manual_waiters: int = 0
        self._cancelled_for_manual: asyncio.Task[bool] | None = None
        self._recipe_superseded: bool = False
        self._manual_override_set_at: datetime | None = None
        # Track dynamic reserve for PROACTIVE_EXPORT mode
        self._proactive_export_reserve: float | None = None
        # Issue #1118: SOC when that reserve was last written (entry or step).
        # The spike trigger only acts on drain measured from here, so a reserve
        # the export floor raised is not stepped straight back down.
        self._proactive_export_reserve_soc: float | None = None
        # Issue #1097: when the battery was first seen charging off the grid
        # during PROACTIVE_EXPORT (export-inversion watchdog).
        self._export_inversion_since: datetime | None = None
        # Issue #972: the reserve SPIKE_DISCHARGE actually wrote, so the health
        # check expects it instead of a hardcoded 10 and stops correcting a
        # conservative spike every 5 minutes.
        self._spike_discharge_reserve: float | None = None
        # Track grid charging target reserve (clamped for Tesla firmware compatibility)
        self._grid_charging_reserve: int | None = None
        # Track self_consumption reserve (10, or the away reserve when away)
        # Issue #375: Health check was using hardcoded 10, causing false mismatches
        self._self_consumption_reserve: float | None = None
        # Cooldown for health-check corrections (prevents command spam when
        # Teslemetry cloud lags in reflecting a legitimate transition)
        self._last_health_correction: datetime | None = None
        # Listener for reactive grid_charging correction (#491)
        self._grid_charging_listener: Callable | None = None
        # Issue #1216: the mode last placed by a manual pick this session, so
        # the listener can tell a non-charge pick from a charging one while
        # the commanded mode reads MANUAL. None until a pick or after hand-back.
        self._manual_mode: BatteryMode | None = None
        # Issue #1208: the listener's own guard and its one pending re-check.
        self._last_listener_correction: datetime | None = None
        self._grid_charging_recheck: Callable | None = None
        # Issue #1211: the 15-minute unattended-charging timer, and whether this
        # episode (grid charging on, until a real "off") has already alerted.
        self._unattended_timer: Callable | None = None
        self._unattended_alerted: bool = False
        self._listener_guard_seconds: int = GRID_CHARGING_LISTENER_MIN_INTERVAL_SECONDS
        # Issue #510 slice 1: one-shot tag for transitions issued outside the
        # decision path (Tesla re-probe, health-check correction). Set immediately
        # before the call, cleared immediately after — never left armed.
        self._transition_source_override: str | None = None
        # Issue #941: a mode whose last transition attempt failed or was blocked
        # by the entity validator, so the next attempt at that SAME mode is a
        # retry rather than a fresh price-granted decision. Mode-scoped (not a
        # bool) on purpose: a bool would inherit exactly the stickiness bug this
        # exists to fix, relabelling a later transition to a different mode.
        self._pending_retry_mode: BatteryMode | None = None
        # Decision-token gating (#622 gate replacement): the mode may be
        # re-decided at most once per discrete decision-context change. The
        # fingerprint is consumed by the *evaluation* that observes the change
        # (not by a transition), which kills the old deferred-redemption bug
        # where a stale token was redeemed minutes later by a non-price input.
        self._last_evaluated_fingerprint: str | None = None
        # The price/spike/DW/floor half of the fingerprint from the last granted
        # evaluation, kept separately so a grant can be attributed: same base +
        # different epoch ⇒ the grant came from the plan alone.
        self._last_evaluated_base: str | None = None
        # Issue #510 slice 1 (measurement only): the grant source attributed at
        # token-grant time. Captured in _apply_decision_token because the base it
        # is derived from is overwritten there — by transition time the "previous"
        # base is already the current one.
        self._last_grant_source: str | None = None
        # Plan-disagreement trigger (2026-07-27 pre-charge incident): the plan is
        # itself a decision input. ``_plan_charge_epoch`` is a MONOTONE counter
        # incremented on the rising edge of "the plan wants to START charging while
        # the decision is frozen", and is the 6th fingerprint component.
        #
        # The bound is enforced by BUDGET, not by edge memory. An earlier revision
        # tracked only the last qualifying pending value; because a granted
        # evaluation clears ``debug_plan_mode_pending``, that memory reset itself on
        # the very next tick and the "rising edge" re-armed every 2 ticks —
        # commit → pending clears → pending re-set → fresh rising edge, forever,
        # inside one unchanged price context (measured: 11 grants over 21 ticks).
        # ``_plan_charge_context`` + ``_plan_charge_granted`` instead spend at most
        # one COMMITTED charge per (price context × wanted-charge mode) and refuse
        # to re-grant after that until the price/spike/DW/floor context changes.
        # A grant that commits no charge is refunded (#1172), so grants that keep
        # landing on a drifted hold may repeat; only committed charges are bounded.
        self._plan_charge_context: str | None = None
        self._plan_charge_granted: set[str] = set()
        self._plan_charge_epoch: int = 0
        # Issue #1172: the charge mode this evaluation spent the budget on, so it
        # can be refunded when the evaluation commits no charge; and which
        # plan-charge log lines have already logged at INFO in this context.
        self._plan_charge_grant_mode: str | None = None
        self._plan_charge_logged: set[str] = set()
        # One-shot suppression for callers that explicitly must not grant a mode
        # change (async_recompute_and_evaluate(invalidate_decision=False)).
        self._suppress_plan_charge_grant: bool = False
        # Issue #1119: the planner will not START an export on an unconfirmed
        # price. Amber confirming it is an attribute update, so when the
        # confirmed price equals the carried one nothing in the price context
        # moves and no token follows. ``_export_start_owed`` is set when a token
        # was spent while that deferral was in force; when the deferral lifts
        # (confirmed, or the grace ran out) ``_export_start_epoch`` advances
        # once, granting one decision that may only start the export (see
        # _update_export_start_epoch).
        self._export_start_owed: bool = False
        self._export_start_epoch: int = 0
        # Issue #1159: the token before this evaluation's grant, restored when the
        # facade defers a charge start; the flag only tags the next grant.
        self._pre_grant: tuple[Any, ...] = (None, None, None)
        self._start_gate_refunded: bool = False
        self._MIN_CORRECTION_INTERVAL = timedelta(
            minutes=STATE_MACHINE_MIN_CORRECTION_INTERVAL_MINUTES
        )
        # Flag to skip debounce on first transition after startup grace
        self._skip_next_debounce: bool = False
        # Track last successful transition for health check intelligence
        self._last_successful_transition: datetime | None = None
        # Last reserve-only write (away re-step/release, #1082 export re-step).
        # Not a transition, so it must not arm the transition grace, but it is
        # still LocalShift's own command for Tesla-override suppression (#1093).
        self._last_reserve_step: datetime | None = None
        # Grace period after successful transition before health checks trigger corrections
        self._TRANSITION_GRACE_PERIOD = timedelta(
            seconds=STATE_MACHINE_TRANSITION_GRACE_SECONDS
        )
        # Tesla Override Detection
        # When Tesla activates Storm Watch, Grid Events, or VPP events, they take
        # control of the Powerwall and ignore external API commands.
        self._tesla_override_detected: bool = False
        self._tesla_override_detected_at: datetime | None = None
        self._tesla_override_released_at: datetime | None = (
            None  # Track when Tesla released control
        )
        # True when detection was corroborated by a real Tesla signal
        # (grid services / storm watch ON); False when yielding purely on the
        # uncorroborated heuristic (both signals unavailable). Drives the
        # re-probe decision below.
        self._tesla_override_corroborated: bool = False
        # Last time an uncorroborated override was re-probed (commanded mode
        # re-issued to test whether control returned).
        self._tesla_override_last_probe_at: datetime | None = None
        # Suppression window: if LocalShift itself commanded a reserve≈80
        # self_consumption state within this window, treat a matching signature
        # as our own leftovers rather than a Tesla override.
        self._SELF_COMMAND_GRACE = timedelta(
            minutes=TESLA_OVERRIDE_SELF_COMMAND_GRACE_MINUTES
        )
        self._REPROBE_INTERVAL = timedelta(
            minutes=TESLA_OVERRIDE_REPROBE_INTERVAL_MINUTES
        )
        self._RELEASE_COOLDOWN = timedelta(
            minutes=TESLA_OVERRIDE_RELEASE_COOLDOWN_MINUTES
        )

    def _matches_override_signature(self, data: CoordinatorData) -> bool:
        """Return True if hardware shows the Tesla-override signature.

        Signature: operation_mode=self_consumption with backup_reserve≈80%.
        Tesla sets this during Storm Watch, Grid Events, and VPP — but
        LocalShift's own daily force-charge clamp (81-99 -> 80) can reach the
        same state, so a signature match alone is not proof of an override.
        """
        if data.operation_mode == "self_consumption":
            reserve = data.backup_reserve
            if (
                reserve is not None
                and abs(reserve - TESLA_OVERRIDE_RESERVE_PERCENT)
                < TESLA_OVERRIDE_TOLERANCE_PERCENT
            ):
                return True
        return False

    def _is_signature_self_inflicted(self, now: datetime) -> bool:
        """Return True if LocalShift itself explains the reserve≈80 signature.

        Used only when Tesla's corroboration signals are unavailable. Two ways
        the signature can be our own doing:
          (i) the mode LocalShift currently commands expects a self_consumption
              reserve ≈80 (e.g. HOLD preserving an ~80% SOC), or
          (ii) LocalShift completed a transition recently and a reserve write
               may still be settling or was reverted by Tesla just after
               acceptance (the incident's revert-after-validation race).
        """
        expected_op, expected_reserve, _, _ = self._get_expected_state_for_mode(
            self._commanded_mode
        )
        if (
            expected_op == "self_consumption"
            and abs(expected_reserve - TESLA_OVERRIDE_RESERVE_PERCENT)
            < TESLA_OVERRIDE_TOLERANCE_PERCENT
        ):
            return True
        return any(
            stamp is not None and now - stamp < self._SELF_COMMAND_GRACE
            for stamp in (self._last_successful_transition, self._last_reserve_step)
        )

    def _detect_tesla_override(self, data: CoordinatorData, now: datetime) -> bool:
        """Detect if Tesla has taken control (Storm Watch, Grid Event, VPP).

        Corroborates the hardware signature against Tesla's grid-services and
        storm-watch signals, falling back to self-awareness heuristics only when
        those signals are unavailable:

        - signature absent                      -> no override
        - either signal ON                      -> override (real event, yield)
        - both signals known-OFF                -> no override (drift, not event)
        - signals unavailable + self-inflicted  -> no override (our own leftovers)
        - signals unavailable + not self-caused -> override (legacy heuristic)

        Args:
            data: Coordinator data with current hardware state and signals.
            now: Current time, for the self-command suppression window.

        Returns:
            True if a Tesla override is detected, False otherwise.

        """
        if not self._matches_override_signature(data):
            return False

        signals = (data.grid_services_active, data.storm_watch_active)
        if any(signal is True for signal in signals):
            # A real Tesla event is active — genuinely yield control.
            return True
        if all(signal is False for signal in signals):
            # Both signals explicitly report no event: the signature is drift
            # (e.g. a reverted reserve write), not a Tesla override.
            return False

        # At least one signal is unavailable and none reports an active event.
        # Fall back to self-awareness: suppress if this is our own doing.
        return not self._is_signature_self_inflicted(now)

    def is_tesla_override_active(self) -> bool:
        """Check if Tesla override is currently active.

        Returns:
            True if Tesla override is detected, False otherwise.

        """
        return self._tesla_override_detected

    def get_tesla_override_info(self) -> dict[str, Any]:
        """Return Tesla override state for observability (binary sensor attrs)."""
        return {
            "active": self._tesla_override_detected,
            "detected_at": self._tesla_override_detected_at,
            "corroborated": self._tesla_override_corroborated,
            "last_probe_at": self._tesla_override_last_probe_at,
            "released_at": self._tesla_override_released_at,
        }

    def _update_plan_charge_epoch(
        self, data: CoordinatorData, context: str | None = None
    ) -> None:
        """Advance the plan-disagreement epoch (2026-07-27 pre-charge incident).

        The original fingerprint enumerated price/spike/DW/floor as the only
        legitimate re-decision triggers, silently assuming the plan is stable
        between them. It is not: the DP's slot-0 action oscillates hold↔charge on
        every replan because ``first_charge`` chases the cheapest slot forward.
        The token therefore sampled the plan on a ~5-min stride and, on
        2026-07-27, nearly every sample landed on a hold-phase plan — the wanted
        charge was recorded in ``debug_plan_mode_pending`` dozens of times and
        never committed (DW entered at 64% against a 95% target).

        ``debug_plan_mode_pending`` is the value written by the *previous* tick's
        facade run — the same documented 1-tick-lag pattern already used for
        ``dw_active``/``soc_floor_breached`` (all are read pre-refresh).

        Three gates decide whether a pending value qualifies:

        1. it names a CHARGE mode — asymmetry gate #1, only a wanted *start*;
        2. the committed mode is not already charging — asymmetry gate #2, which
           is what makes a wanted *stop* ungrantable (a stop waits for the next
           natural fingerprint change, ≤1 Amber tick);
        3. SOC is below the battery target — nothing to grant at/above target.

        The bound is a per-context BUDGET, not an edge detector. Edge detection
        does not work here: a granted evaluation clears
        ``debug_plan_mode_pending`` (``_commit_or_hold_mode``), so any memory of
        "the last pending value" is reset by the very grant it is meant to gate,
        the next frozen tick re-sets the pending value, and the tick after that
        looks like a fresh rising edge. That re-arms every 2 ticks and re-grants
        forever inside one unchanged price context — the #622 flap, restored.

        Instead: each (price context × wanted-charge mode) pair may spend the
        epoch exactly once. ``_plan_charge_granted`` records which charge modes
        have already been granted in ``_plan_charge_context``, and is cleared only
        when the price/spike/DW/floor context genuinely changes.

        ⇒ at most ONE committed charge per (price context × wanted-charge mode) —
        two charge modes exist, so at most two per context — and a grant can only
        start charging. No charge→hold→charge cycle is reachable inside a single price
        context, and no unbounded re-grant loop is either.

        Issue #1172: an evaluation that spends the budget but commits no charge
        mode (slot 0 drifted to hold, safety gate, early exit; ordinary grant or
        not) is refunded (``_refund_unspent_plan_charge``). A grant that commits
        a charge stays spent, so the bound above is a bound on committed charges.

        Args:
            data: Coordinator data (read-only here).
            context: The price/spike/DW/floor half of the decision fingerprint.
                None (price sensor unavailable) resets the budget: we are frozen
                anyway, and the next real context must not inherit a spent budget.

        """
        if self._suppress_plan_charge_grant:
            # Explicit "may update the plan but must NOT grant a mode change"
            # caller. Still re-baseline the context so the next real evaluation
            # is not judged against a stale one.
            self._plan_charge_context = context
            self._plan_charge_granted.clear()
            self._plan_charge_logged.clear()
            return

        if context != self._plan_charge_context:
            self._plan_charge_context = context
            self._plan_charge_granted.clear()
            self._plan_charge_logged.clear()

        pending = data.debug_plan_mode_pending
        battery_target = float(
            self._get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )

        qualifies = (
            context is not None
            and pending in _CHARGE_MODE_VALUES
            and data.active_mode not in _CHARGE_MODES
            and data.soc is not None
            and data.soc < battery_target
        )

        if (
            qualifies
            and pending is not None
            and pending not in self._plan_charge_granted
        ):
            self._plan_charge_granted.add(pending)
            self._plan_charge_epoch += 1
            self._log_plan_charge(
                "epoch",
                "Plan-charge disagreement epoch %d (plan wants %s, committed %s)",
                self._plan_charge_epoch,
                pending,
                data.active_mode.value,
            )

    @staticmethod
    def _export_start_deferred(data: CoordinatorData) -> bool:
        """Whether the last plan held slot 0 back from starting an export (#1119).

        Read from the summary the optimizer facade wrote on its last run.
        """
        summary = getattr(data, "optimizer_summary", None)
        slot0_price = summary.get("slot0_price") if isinstance(summary, dict) else None
        return (
            isinstance(slot0_price, dict)
            and slot0_price.get("export_start_deferred") is True
        )

    def _note_export_start_deferral(self, data: CoordinatorData) -> None:
        """Record whether THIS evaluation's token was spent under a deferral.

        Called in-lock straight after the facade has run. Only an evaluation
        that held a token writes the latch: a deferral on a frozen evaluation
        cost nothing (no decision was available to it), so it owes nothing. A
        later token spent on a confirmed price clears the latch the same way.
        """
        if data.mode_decision_allowed:
            self._export_start_owed = self._export_start_deferred(data)

    def _update_export_start_epoch(
        self, data: CoordinatorData, context: str | None
    ) -> bool:
        """Advance the export-start epoch when an owed deferral has lifted (#1119).

        The deferral flag read here was written by the PREVIOUS evaluation's
        facade run — the same one-tick lag as ``debug_plan_mode_pending``.

        Bounded by construction: the epoch advances only to repay a token that
        was spent under a deferral, the latch is cleared as it does so, and the
        grant it produces is restricted to starting an export
        (``mode_decision_export_start_only``). A grant that starts the export
        cannot re-arm the latch (a running export is never deferred), and one
        that does not commit anything changes nothing, so no cycle is reachable.

        Returns:
            True when the epoch advanced on this evaluation.

        """
        if not self._export_start_owed:
            return False
        if context is None or self._export_start_deferred(data):
            # Prices unavailable (frozen anyway) or still deferred: keep waiting.
            return False
        self._export_start_owed = False
        if data.active_mode == BatteryMode.PROACTIVE_EXPORT:
            return False
        self._export_start_epoch += 1
        _LOGGER.debug(
            "Export-start epoch %d: the unconfirmed price that deferred an "
            "export start has been confirmed or outlived its grace",
            self._export_start_epoch,
        )
        return True

    def _get_decision_fingerprint(self, data: CoordinatorData) -> str | None:
        """Generate the discrete decision-context fingerprint.

        #622 gate replacement: the mode may be re-decided only when the discrete
        decision context changes. This fingerprint enumerates every legitimate
        re-decision trigger so the once-per-context invariant holds by
        construction — no timers, no dwell:

        - buy/sell price (Amber's 5-min interval is the primary trigger)
        - spike: price-spike onset
        - dw_active: demand-window boundary crossing
        - soc_floor_breached: SOC dropped below the optimizer's minimum target
        - plan_charge_epoch: the optimizer plan wants to START charging while the
          committed decision is frozen (one-directional; see
          _update_plan_charge_epoch)
        - export_start_epoch: an export start that was held back on an
          unconfirmed price is no longer held back (one-directional; see
          _update_export_start_epoch)

        ``dw_active`` and ``soc_floor_breached`` are read from ``data`` *before*
        compute_derived_values refreshes them this tick. The resulting 1-tick
        detection lag is acceptable and intended: the very next evaluation (≤1
        min away) carries the refreshed values, and treating the pre-refresh
        snapshot as the decision context keeps the fingerprint consistent with
        the prices read at the same instant.

        The same 1-tick lag applies to the plan-charge epoch: the pending plan
        mode it is derived from was written by the previous tick's facade run.
        Only the rising edge of a wanted charge is visible in the fingerprint —
        the falling edge (the disagreement resolving) is deliberately invisible,
        which is what makes the trigger flap-free.

        This method is side-effect-free: it *reads* the two epochs and never
        updates them (``_apply_decision_token`` calls
        ``_update_plan_charge_epoch`` and ``_update_export_start_epoch`` first). Tests call it out-of-band to
        enumerate distinct contexts; a mutating fingerprint would corrupt them.

        Args:
            data: Coordinator data with current prices and state.

        Returns:
            Fingerprint string or None if prices are unavailable. None must NOT
            count as a context change (the caller freezes on None).

        """
        base = self._get_decision_context(data)
        if base is None:
            return None
        return f"{base}|{self._plan_charge_epoch}|{self._export_start_epoch}"

    def _get_decision_context(self, data: CoordinatorData) -> str | None:
        """The price/spike/DW/floor half of the fingerprint, without the epoch.

        Split out so two things can be said precisely: which grants came from the
        plan alone (same context, different epoch — see
        ``mode_decision_plan_charge_only``), and when the plan-charge budget
        should be refilled (``_update_plan_charge_epoch``). Both would be circular
        if they had to read the full fingerprint, which contains the epoch.
        """
        buy = data.general_price
        sell = data.feed_in_price
        spike = data.price_spike

        if buy is None or sell is None:
            return None

        dw_active = data.demand_window_active
        min_target_soc = float(
            self._get_option(CONF_MINIMUM_TARGET_SOC, DEFAULT_MINIMUM_TARGET_SOC)
        )
        soc_floor_breached = data.soc is not None and data.soc < min_target_soc

        return f"{buy:.4f}|{sell:.4f}|{spike}|{dw_active}|{soc_floor_breached}"

    def _get_mode_config(
        self, target: BatteryMode, data: CoordinatorData
    ) -> ModeConfig | None:
        """Get complete configuration for a mode transition.

        Returns None for MANUAL mode (no commands, no state tracking).
        """
        if target == BatteryMode.MANUAL:
            return None
        builder_name = MODE_CONFIG_BUILDERS.get(target)
        return getattr(self, builder_name)(data) if builder_name else None

    def _resolve_away_reserve_pct(self, data: CoordinatorData) -> float | None:
        """Return the clamped away reserve while away is active, else None.

        ``is True`` rather than truthy: test data built from a bare
        ``MagicMock``/``SimpleNamespace`` carries a truthy ``away_active``
        attribute even when nothing set it, and that must not silently arm
        the away reserve (docs/holiday-away/plan.md item 4, same guard as
        ``optimizer_runner._build_optimizer_config``).
        """
        if getattr(data, "away_active", False) is not True:
            return None
        return resolve_away_reserve_pct(
            self._get_option(CONF_AWAY_RESERVE, DEFAULT_AWAY_RESERVE)
        )

    def _build_self_consumption_config(self, data: CoordinatorData) -> ModeConfig:
        """Build SELF_CONSUMPTION / DEMAND_BLOCK config."""
        backup_reserve = calculate_self_consumption_reserve(
            None, self._resolve_away_reserve_pct(data)
        )
        return ModeConfig(
            operation_mode="self_consumption",
            backup_reserve=backup_reserve,
            export_mode=TESLEMETRY_EXPORT_PV_ONLY,
            grid_charging_allowed=False,
            self_consumption_reserve=backup_reserve,
        )

    def _build_grid_charging_config(self, data: CoordinatorData) -> ModeConfig:
        """Build GRID_CHARGING config."""
        battery_target = float(
            self._get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )
        if battery_target <= BACKUP_RESERVE_MAX_VALID:
            backup_reserve = int(battery_target)
        elif battery_target >= 100:
            backup_reserve = 100
        else:
            backup_reserve = BACKUP_RESERVE_MAX_VALID
        return ModeConfig(
            operation_mode="backup",
            backup_reserve=float(backup_reserve),
            export_mode=TESLEMETRY_EXPORT_PV_ONLY,
            grid_charging_allowed=True,
            grid_charging_reserve=backup_reserve,
        )

    def _build_boost_charging_config(self, data: CoordinatorData) -> ModeConfig:
        """Build BOOST_CHARGING config (solar-only when the facade says so, #1282)."""
        return ModeConfig(
            operation_mode="autonomous",
            backup_reserve=100.0,
            export_mode=TESLEMETRY_EXPORT_PV_ONLY,
            grid_charging_allowed=not data.boost_solar_only,
        )

    def _build_spike_discharge_config(self, data: CoordinatorData) -> ModeConfig:
        """Build SPIKE_DISCHARGE config."""
        # Issue #972: CONF_/DEFAULT_ (20), not the literal "minimum_target_soc"
        # with a 10 default — BatteryController._get_minimum_target_soc uses the
        # DEFAULT, so the two halves of the same transition disagreed.
        min_target_soc = float(
            self._get_option(CONF_MINIMUM_TARGET_SOC, DEFAULT_MINIMUM_TARGET_SOC)
        )
        backup_reserve = (
            data.spike_reserve_soc
            if data.spike_in_conservative_mode and data.spike_reserve_soc is not None
            else min_target_soc
        )
        return ModeConfig(
            operation_mode="autonomous",
            backup_reserve=backup_reserve,
            export_mode=TESLEMETRY_EXPORT_BATTERY_OK,
            grid_charging_allowed=False,
            # Issue #972: published so _update_transition_reserves can track it
            # and the health check expects what was written.
            spike_discharge_reserve=backup_reserve,
        )

    def _proactive_export_floor(self, data: CoordinatorData) -> float:
        """Return the PROACTIVE_EXPORT reserve floor: the highest of
        minimum_target_soc, the planner's export floor, and the away reserve
        while away.

        Shared by the entry builder and the #1082 re-step, so a re-step while away
        can never walk the reserve below the away floor.
        """
        min_target_soc = float(
            self._get_option(CONF_MINIMUM_TARGET_SOC, DEFAULT_MINIMUM_TARGET_SOC)
        )
        # The planner's load-sized export floor only ever raises this.
        floor = max(min_target_soc, float(data.planner_export_floor_pct))
        away_reserve_pct = self._resolve_away_reserve_pct(data)
        if away_reserve_pct is None:
            return floor
        return max(floor, away_reserve_pct)

    def _build_proactive_export_config(self, data: CoordinatorData) -> ModeConfig:
        """Build PROACTIVE_EXPORT config."""
        # Issue #974: one shared formula with BatteryController.set_proactive_export,
        # floored at minimum_target_soc rather than the absolute 4% — the old floor
        # let SOC just above the configured minimum discharge below it.
        #
        # docs/holiday-away/plan.md item 4: while away, PROACTIVE_EXPORT is picked
        # automatically by the planner, so its reserve must also floor at the away
        # value — otherwise it steps down to minimum_target_soc while away, which
        # can sit well under the away reserve.
        backup_reserve = calculate_proactive_export_reserve(
            data.soc, self._proactive_export_floor(data)
        )
        return ModeConfig(
            operation_mode="autonomous",
            backup_reserve=backup_reserve,
            export_mode=TESLEMETRY_EXPORT_BATTERY_OK,
            grid_charging_allowed=False,
            proactive_export_reserve=backup_reserve,
        )

    def _build_hold_config(self, data: CoordinatorData) -> ModeConfig:
        """Build HOLD config."""
        # Issue #972: same CONF_/DEFAULT_ correction as the spike builder.
        min_soc = float(
            self._get_option(CONF_MINIMUM_TARGET_SOC, DEFAULT_MINIMUM_TARGET_SOC)
        )
        fresh_soc = self._battery_controller.read_fresh_soc()
        if fresh_soc is not None:
            backup_reserve = max(min_soc, fresh_soc)
            _LOGGER.info(
                "HOLD mode: using fresh SOC %.1f%% (cached was %.1f%%), reserve=%.1f%%",
                fresh_soc,
                data.soc,
                backup_reserve,
            )
        else:
            backup_reserve = max(min_soc, data.soc)
            _LOGGER.warning(
                "HOLD mode: fresh SOC read failed, using cached %.1f%%, reserve=%.1f%%",
                data.soc,
                backup_reserve,
            )
        # docs/holiday-away/plan.md item 4: HOLD reserve = max(away, min_soc, SOC).
        # A trip's HOLD slots must never park the Powerwall under the away floor,
        # even when it sits above the demand-window target (e.g. away=80, target=70).
        away_reserve_pct = self._resolve_away_reserve_pct(data)
        if away_reserve_pct is not None:
            backup_reserve = max(backup_reserve, away_reserve_pct)
        return ModeConfig(
            operation_mode="self_consumption",
            backup_reserve=backup_reserve,
            export_mode=TESLEMETRY_EXPORT_PV_ONLY,
            grid_charging_allowed=False,
            self_consumption_reserve=backup_reserve,
        )

    def infer_current_hardware_mode(self, data: CoordinatorData) -> BatteryMode:
        """Infer the current battery mode from Teslemetry hardware state.

        Used at startup to sync commanded mode so we don't issue
        a redundant command on the first evaluation.
        """
        if data.force_discharge_active:
            return BatteryMode.SPIKE_DISCHARGE
        if data.boost_charge_active:
            # Issue #1282: a solar-only boost looks the same apart from the grid
            # switch. Take the flag from it, so the health check does not turn the
            # grid on before the next commit. Unreadable means grid, as before.
            switch = self._battery_controller._read_switch(  # noqa: SLF001
                self._battery_controller._get_entity_id(  # noqa: SLF001
                    "teslemetry_allow_charging_from_grid"
                )
            )
            data.boost_solar_only = switch is False
            return BatteryMode.BOOST_CHARGING
        if data.force_charge_active:
            return BatteryMode.GRID_CHARGING
        return BatteryMode.SELF_CONSUMPTION

    def get_debounce_for_transition(
        self, _from_mode: BatteryMode, to_mode: BatteryMode
    ) -> timedelta:
        """Return the required debounce duration for a mode transition.

        All transitions are immediate except PROACTIVE_EXPORT (2-min debounce).
        Hysteresis in computation_engine prevents oscillation.
        """
        # (backlog-high-021) PROACTIVE_EXPORT needs debounce to prevent rapid cycling
        # when forecast oscillates near the export threshold
        if to_mode == BatteryMode.PROACTIVE_EXPORT:
            return timedelta(minutes=2)

        # All other transitions: immediate (hysteresis prevents oscillation)
        return timedelta(0)

    def _handle_startup_grace_period(
        self, data: CoordinatorData, now: datetime
    ) -> bool:
        """Handle startup grace period logic.

        Returns True if evaluation should return early.
        """
        if self._startup_grace_until is None:
            return False

        if now < self._startup_grace_until:
            _LOGGER.debug("State machine in startup grace period, skipping")
            return True

        self._startup_grace_until = None
        if self._compute_failed or self._mode_unreadable(data):
            self._mode_inferred_blind = True
            self._readiness_hardware_unverified = True

        # Issue #349: Check if automation is ready before inferring mode
        # At startup, entities may not be populated, leading to incorrect mode inference
        if not data.automation_ready:
            _LOGGER.warning(
                "Startup grace ended but automation not ready - missing: %s. "
                "No mode decision until inputs are valid.",
                ", ".join(data.automation_ready_missing)
                if data.automation_ready_missing
                else "unknown",
            )
            # Stay in SELF_CONSUMPTION mode - don't infer from potentially stale hardware
            # state. A charge already running is the exception: calling it
            # SELF_CONSUMPTION would let the health check stop it before any ready
            # evaluation has decided (#1306). The fallback below still ends it.
            hardware_mode = self.infer_current_hardware_mode(data)
            self._commanded_mode = (
                hardware_mode
                if hardware_mode in _CHARGE_MODES
                else BatteryMode.SELF_CONSUMPTION
            )
            self._skip_next_debounce = True
            # Issue #1228: the per-tick readiness gate carries on from here. The
            # warning above is the outage's one warning, but nothing was sent to
            # the hardware (it may be mid grid-charge after a restart), so the
            # gate still writes SELF_CONSUMPTION once the confirm window ends.
            self._readiness_lost_since = now
            self._readiness_warned = True
            self._readiness_hardware_unverified = True
            return True

        self._commanded_mode = self.infer_current_hardware_mode(data)
        # Skip debounce on first transition after startup to quickly
        # correct any mismatch between hardware state and desired mode
        self._skip_next_debounce = True
        _LOGGER.info(
            "Startup grace ended, inferred mode: %s (skip_next_debounce=True)",
            self._commanded_mode.value,
        )
        return False

    def _gate_missing(self, data: CoordinatorData) -> list[str]:
        """Inputs that are missing, for the issue #1228 gate.

        The gate covers SOC, prices, operation mode and backup reserve. A
        forecast outage is deliberately not one: the optimizer handles a missing
        forecast itself, and falling back to SELF_CONSUMPTION for it mid-day is
        wrong. ``data.automation_ready`` (the startup check) still includes it.
        """
        plan = ["plan"] if self._plan_missing else []
        if data.automation_ready:
            return plan
        status = data.automation_ready_status
        if not status:
            return (list(data.automation_ready_missing) or ["unknown"]) + plan
        return [k for k in READINESS_GATE_INPUTS if status.get(k) is False] + plan

    def _mode_unreadable(self, data: CoordinatorData) -> bool:
        """The gate's verdict that the hardware's mode cannot be read."""
        return "operation_mode" in self._gate_missing(data)

    def _note_plan(self, data: CoordinatorData, failed: bool) -> None:
        """Decide whether having no plan counts as a missing input (#1406).

        It does once there has been none for PLAN_MISSING_LIMIT_MINUTES, at once
        for a charge inside the demand window, and at once while an outage has
        already been acted on, so a single good cycle does not restart anything.
        Manual picks, automation off and the startup grace never count.
        """
        now = dt_util.now()
        if (
            (data.plan_made and not failed)
            or data.manual_override
            or not self._get_switch_state("automation_enabled")
            or (
                self._startup_grace_until is not None
                and now < self._startup_grace_until
            )
        ):
            self._plan_lost_since = None
            self._plan_missing = False
            data.plan_missing_since = None
            return
        if self._plan_lost_since is None:
            self._plan_lost_since = now
        self._plan_missing = (
            self._readiness_fallback_done
            or now - self._plan_lost_since
            >= timedelta(minutes=PLAN_MISSING_LIMIT_MINUTES)
            or self._charging_in_demand_window(data)
        )
        data.plan_missing_since = self._plan_lost_since if self._plan_missing else None

    def _charging_in_demand_window(self, data: CoordinatorData) -> bool:
        """A grid charge or boost, running or wanted, inside the demand window.

        The window is the flag computing just set; only when computing raised is
        it judged from the clock and the last flag. A blind guess at the mode may
        be hiding a charge, so it counts as one.
        """
        if not self._get_switch_state("demand_window_block"):
            return False
        charging = (
            self._mode_inferred_blind
            or self._commanded_mode in _CHARGE_MODES
            or data.active_mode in _CHARGE_MODES
        )
        if self._compute_failed:
            return charging and self._in_demand_window()
        return charging and data.demand_window_active is True

    def _warn_readiness_lost(self, missing: list[str], now: datetime) -> None:
        """The outage's one warning."""
        if self._readiness_warned:
            return
        self._readiness_warned = True
        if "plan" in missing:
            since = dt_util.as_local(self._plan_lost_since or now)
            _LOGGER.warning(
                "No optimizer plan since %s. Falling back to SELF_CONSUMPTION "
                "until there is one.",
                since.strftime("%H:%M"),
            )
            return
        _LOGGER.warning(
            "Automation readiness lost for %ss - missing: %s. Falling "
            "back to SELF_CONSUMPTION until inputs are valid.",
            READINESS_LOSS_CONFIRM_SECONDS,
            ", ".join(missing),
        )

    async def _handle_readiness_gate(
        self, data: CoordinatorData, now: datetime
    ) -> bool:
        """Gate mode decisions on automation readiness, every evaluation.

        Issue #1228: readiness used to be checked once, where the startup grace
        ends, so a later outage of prices, SOC or the operation mode reached the
        optimizer as placeholder data (price 0.0, no forecasts).

        While inputs are missing no decision is made and none is acted on. The
        commanded mode is held for READINESS_LOSS_CONFIRM_SECONDS, so a feed
        that drops for seconds causes no battery write. If the outage outlasts
        that, warn once and fall back to SELF_CONSUMPTION with one write (see
        _attempt_readiness_fallback). Once inputs return they must stay valid
        for READINESS_RECOVERY_CONFIRM_SECONDS before decisions resume
        (_note_readiness_restored).

        Returns True if evaluation should return early.
        """
        missing = self._gate_missing(data)
        if not missing:
            # Inputs are back but the outage has not been closed yet: still in
            # the recovery confirm window, so keep holding. Override detection
            # and health checks are not run in this hold: it lasts about a
            # minute, and a tick or two of delay in either is harmless.
            if self._readiness_lost_since is None:
                return False
            await self._retry_stop_during_recovery(data, now)
            return True

        self._readiness_ok_since = None
        if self._readiness_lost_since is None:
            self._readiness_lost_since = now
        no_plan = "plan" in missing
        if no_plan:
            # The held mode came from a plan that is no longer there: nothing may
            # drive the hardware back to it.
            data.active_mode = BatteryMode.SELF_CONSUMPTION

        # The gate skips the normal health check, which is where Tesla override
        # detection lives. When the health check is run from here (below) it
        # does the detection itself; otherwise run it, probing with
        # SELF_CONSUMPTION so a re-probe never re-issues a pre-outage charge mode.
        run_health = self._health_check_possible_while_gated(data)
        override_skip = False
        if not run_health:
            override_skip = await self._handle_tesla_override_state(
                data, now, probe_mode=BatteryMode.SELF_CONSUMPTION
            )

        holding = False
        if not self._readiness_fallback_done:
            # No plan has had its wait already.
            if not no_plan and now - self._readiness_lost_since < timedelta(
                seconds=READINESS_LOSS_CONFIRM_SECONDS
            ):
                _LOGGER.debug("Automation not ready, holding %s", self._commanded_mode)
                holding = True
            else:
                self._readiness_fallback_done = True
                self._warn_readiness_lost(missing, now)

        if not holding and (
            self._commanded_mode != BatteryMode.SELF_CONSUMPTION
            or self._readiness_hardware_unverified
        ):
            await self._attempt_readiness_fallback(data, now, override_skip)
            await self._alert_charge_stuck_in_window(data, override_skip)
        elif run_health and not self._compute_failed:
            # Nothing else corrects drift during a prices-only outage, e.g.
            # Tesla re-enabling grid charging behind a SELF_CONSUMPTION command.
            await self._perform_health_check(data)
        return True

    async def _retry_stop_during_recovery(
        self, data: CoordinatorData, now: datetime
    ) -> None:
        """Retry a failed or vetoed stop that cannot wait out the recovery.

        Only a charge still running in the demand window (#1406).
        """
        if not (
            self._readiness_fallback_done
            and self._commanded_mode in _CHARGE_MODES
            and self._charging_in_demand_window(data)
        ):
            return
        override_skip = await self._handle_tesla_override_state(
            data, now, probe_mode=BatteryMode.SELF_CONSUMPTION
        )
        await self._attempt_readiness_fallback(data, now, override_skip)

    def _health_check_possible_while_gated(self, data: CoordinatorData) -> bool:
        """True when the normal health check can run during a gated outage.

        It needs a verified SELF_CONSUMPTION command and readable operation
        mode and reserve (the two things it compares); prices play no part.
        """
        status = data.automation_ready_status
        return (
            self._commanded_mode == BatteryMode.SELF_CONSUMPTION
            and not self._readiness_hardware_unverified
            and not self._get_switch_state("dry_run")
            and status.get("operation_mode") is True
            and status.get("backup_reserve") is True
        )

    async def _attempt_readiness_fallback(
        self, data: CoordinatorData, now: datetime, override_skip: bool
    ) -> None:
        """Write SELF_CONSUMPTION for a readiness outage (issue #1228).

        Deliberately not _handle_desired_mode_transition: its failure path
        warns and notifies on every attempt, and with the operation mode or
        reserve unreadable the post-write check fails every time. One attempt
        when the window ends, then backing off (a health-correction interval,
        doubling, capped at READINESS_FALLBACK_RETRY_CAP_MINUTES); failures are
        debug-logged, the outage has had its one warning. ``override_skip`` is
        the Tesla override handler's verdict: no write while Tesla has control
        or during its release cooldown.
        """
        if override_skip:
            return
        # A silent energy site reads `unavailable` (or `unknown`): a command now
        # would go nowhere or land on stale state. Wait for the site to answer;
        # a later tick retries, without spending a backoff attempt.
        if data.operation_mode in (None, "", "unknown", "unavailable"):
            _LOGGER.debug(
                "Readiness fallback waiting: operation mode reads %r",
                data.operation_mode,
            )
            return
        last = self._readiness_last_attempt
        if last is not None:
            cap = timedelta(minutes=READINESS_FALLBACK_RETRY_CAP_MINUTES)
            interval = self._MIN_CORRECTION_INTERVAL
            # Stop doubling before the timedelta multiplication can overflow.
            max_doublings = (cap // interval).bit_length()
            doublings = min(self._readiness_failures - 1, max_doublings)
            wait = min(interval * 2**doublings, cap)
            # A charge in the demand window is grid import for every minute of
            # backoff, earned there or before (#1406): try on every evaluation.
            if self._charging_in_demand_window(data):
                wait = timedelta(0)
            if now - last < wait:
                return
        # Only the control entities can veto this write: the price and SOC
        # inputs whose loss started the outage must not (#1289).
        if not self.entity_validator.should_allow_control_writes(log=False):
            _LOGGER.debug("Readiness fallback blocked by the entity validator")
            return
        self._readiness_last_attempt = now
        old_mode = self._commanded_mode
        self._transition_source_override = "backstop"
        self._quiet_transition_errors = True
        try:
            success = await self._execute_mode_transition(
                data, BatteryMode.SELF_CONSUMPTION
            )
        finally:
            self._transition_source_override = None
            self._quiet_transition_errors = False
        if not success and self._recipe_superseded:
            return  # a manual write took over: not a failure to back off from
        if not success:
            self._readiness_failures += 1
            _LOGGER.debug("Readiness fallback write failed, will retry")
            return
        self._readiness_hardware_unverified = False
        self._readiness_failures = 0
        await self._finalize_successful_transition(
            data, BatteryMode.SELF_CONSUMPTION, old_mode
        )

    async def _alert_charge_stuck_in_window(
        self, data: CoordinatorData, override_skip: bool
    ) -> None:
        """Tell the user, once, that a charge with no plan could not be stopped.

        The fallback is quiet by design and keeps retrying; inside the demand
        window every minute of that is grid import, so this one is not (#1406).
        """
        if (
            self._plan_fallback_alerted
            or override_skip
            or not self._plan_missing
            or not self._charging_in_demand_window(data)
        ):
            return
        self._plan_fallback_alerted = True
        _LOGGER.warning(
            "No optimizer plan and SELF_CONSUMPTION could not be written inside "
            "the demand window; the battery may still be grid charging (%s). "
            "Retrying.",
            self._commanded_mode.value,
        )
        await self._notification_service.send_transition_failed_notification(
            BatteryMode.SELF_CONSUMPTION, data
        )

    def _note_readiness_restored(self, data: CoordinatorData) -> None:
        """Close an outage when the inputs are back (issue #1228).

        Runs before the decision token is consumed, so the first evaluation
        after the outage is itself an allowed decision rather than one tick
        late. An outage that cleared inside the confirm window issued nothing
        and closes at once. After a fallback the inputs must stay valid for
        READINESS_RECOVERY_CONFIRM_SECONDS first, so a one-tick blip between
        two outages neither resumes decisions nor re-arms the fallback.
        """
        if self._gate_missing(data) or self._readiness_lost_since is None:
            return
        now = dt_util.now()
        if self._readiness_fallback_done:
            if self._readiness_ok_since is None:
                self._readiness_ok_since = now
            if now - self._readiness_ok_since < timedelta(
                seconds=READINESS_RECOVERY_CONFIRM_SECONDS
            ):
                return
            _LOGGER.info(
                "Automation readiness restored after %s, resuming normal mode "
                "decisions",
                now - self._readiness_lost_since,
            )
            # Owed until a real plan has used it: this cycle may produce none.
            self._restart_undecided = True
            self.invalidate_decision_fingerprint("readiness restored (#1228)")
        else:
            _LOGGER.debug(
                "Automation readiness restored inside the %ss confirm window",
                READINESS_LOSS_CONFIRM_SECONDS,
            )
            if self._readiness_hardware_unverified:
                # Not ready at grace end, so nothing has been decided on usable
                # inputs yet: this evaluation decides (#1306).
                self._restart_undecided = True
                self.invalidate_decision_fingerprint("ready after startup grace")
        unverified = self._readiness_hardware_unverified and self._mode_inferred_blind
        self._reset_readiness_outage()
        self._readiness_hardware_unverified = unverified

    def _reset_readiness_outage(self) -> None:
        self._readiness_lost_since = None
        self._readiness_ok_since = None
        self._readiness_fallback_done = False
        self._readiness_warned = False
        self._readiness_hardware_unverified = False
        self._readiness_last_attempt = None
        self._plan_fallback_alerted = False
        self._readiness_failures = 0

    def _handle_automation_disabled(self) -> bool:
        """Handle automation disabled state.

        Returns True if evaluation should return early.
        """
        if self._get_switch_state("automation_enabled"):
            self._manual_mode = None
            return False

        self._commanded_mode = BatteryMode.MANUAL
        self._mode_inferred_blind = False
        self._mode_desired_since.clear()
        # Issue #966: the pending retry belongs to the automation run that just
        # ended; it must not relabel a post-re-enable transition as a retry.
        self._pending_retry_mode = None
        return True

    async def _handle_manual_override_timeout(
        self, data: CoordinatorData, now: datetime
    ) -> None:
        """Handle automatic manual override timeout clearing.

        Issue #934: entry into manual can be stamped on either
        ``self._manual_override_set_at`` (set directly by callers that hold a
        StateMachine reference) or ``data.manual_override_set_at`` (set by
        ``LocalShiftCoordinator.set_manual_override`` — the single stamped
        entry point the select entity now routes every override write
        through, and which mirrors onto the state machine attribute only when
        one exists yet). Resolving either means the timeout applies no matter
        which side stamped it.

        A manual override observed with NEITHER stamped is exactly the
        original defect (some path entered manual without going through the
        stamped entry point) rather than proof none exists — self-heal by
        stamping `now` on both and arming the clock from this tick, instead of
        leaving the override un-timeoutable forever.
        """
        if not data.manual_override:
            return

        stamp = self._manual_override_set_at or data.manual_override_set_at
        if stamp is None:
            _LOGGER.info(
                "Manual override active with no timeout stamp — arming timeout from now"
            )
            self._manual_override_set_at = now
            data.manual_override_set_at = now
            return

        timeout_hours = float(
            self._get_option(
                CONF_MANUAL_OVERRIDE_TIMEOUT,
                DEFAULT_MANUAL_OVERRIDE_TIMEOUT,
            )
        )
        if timeout_hours <= 0:
            return

        elapsed = now - stamp
        if elapsed < timedelta(hours=timeout_hours):
            return

        _LOGGER.info(
            "Manual override timeout (%.1f hours) elapsed, clearing",
            timeout_hours,
        )
        data.manual_override = False
        data.manual_override_set_at = None
        self._manual_override_set_at = None
        # Issue #1279, as in coordinator.set_manual_override: a MANUAL pin left
        # behind stays wanted if the planner then commits no decision, and the
        # Powerwall keeps the manual mode. SELF_CONSUMPTION runs its recipe.
        if data.active_mode == BatteryMode.MANUAL:
            data.active_mode = BatteryMode.SELF_CONSUMPTION
        # #622 gate replacement: the timeout is a deliberate re-decision point.
        # Without invalidating the fingerprint the facade would keep pinning
        # active_mode at MANUAL until the next genuine price change (up to ~5
        # min away), because an unchanged decision context grants no token.
        # Invalidate so the very next evaluation is decision-allowed.
        self.invalidate_decision_fingerprint("manual override timeout")
        # Send notification about manual override timeout. Report the
        # automation switch's real state (issue #934 review): clearing
        # manual_override does not flip the switch back on, and manual entry
        # via the select always turns it off first, so the notification must
        # not claim "automation resuming" when the switch is still off.
        await self._notification_service.send_manual_override_timeout_notification(
            data,
            timeout_hours,
            automation_enabled=self._get_switch_state("automation_enabled"),
        )
        # Do NOT call compute_derived_values() again here.
        # A full recompute already ran at the top of this lock
        # (Item 5 fix).
        # desired remains MANUAL this cycle; the next periodic tick
        # (at most 1 minute away) will recompute the correct mode — now that the
        # fingerprint is invalidated, that tick is decision-allowed and the
        # optimizer mode commits instead of staying pinned at MANUAL.

    def _log_soc_target_reached(self, data: CoordinatorData) -> None:
        """Log that a charging mode has reached the battery target SOC.

        Log-only: the optimizer, not this check, decides when to leave the mode.
        """
        if self._commanded_mode not in (
            BatteryMode.GRID_CHARGING,
            BatteryMode.BOOST_CHARGING,
        ):
            return

        battery_target = float(
            self._get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )

        # Determine if SOC monitoring is needed:
        # - BOOST_CHARGING: always (uses reserve=100)
        # - GRID_CHARGING: only when target is 81-99% (reserve clamped to 80)
        needs_soc_monitoring = self._commanded_mode == BatteryMode.BOOST_CHARGING or (
            self._commanded_mode == BatteryMode.GRID_CHARGING
            and BACKUP_RESERVE_MAX_VALID < battery_target < 100
        )

        if not (
            needs_soc_monitoring and data.soc is not None and data.soc >= battery_target
        ):
            return

        # SOC target reached, but we respect optimizer control.
        # Hardware will naturally stop charging when backup reserve is reached.
        # Do not transition; let the optimizer decide when to change modes.
        _LOGGER.info(
            "SOC %.1f%% reached battery target %.0f%% but remaining in %s (optimizer control)",
            data.soc,
            battery_target,
            self._commanded_mode.value,
        )

    def _get_debounce_duration(
        self, desired: BatteryMode, data: CoordinatorData | None = None
    ) -> timedelta:
        """Get debounce duration for a desired transition."""
        if self._skip_next_debounce:
            self._skip_next_debounce = False
            # An export START keeps its debounce, straight after a restart too.
            if desired != BatteryMode.PROACTIVE_EXPORT:
                _LOGGER.info("Skipping debounce (first transition after startup)")
                return timedelta(0)

        if desired == BatteryMode.PROACTIVE_EXPORT and self._spike_export_confirmed(
            data
        ):
            return timedelta(0)

        return self.get_debounce_for_transition(self._commanded_mode, desired)

    @staticmethod
    def _spike_export_confirmed(data: CoordinatorData | None) -> bool:
        """Whether the plan's export start is a genuine spike on a confirmed price.

        Issue #1120. A price spike lasts one 5-minute interval, and the
        2-minute export debounce (on top of the #1119 confirmation wait) left
        about two of those minutes to export in.

        The debounce exists to stop rapid cycling "when forecast oscillates
        near the export threshold". This exemption cannot bring that back:

        - It is only set for a slot the planner admitted as a spike: a sell
          price at least four times the horizon's median buy price that also
          beats the dearest later buy price after round-trip losses
          (engine/spike_export.py). An export near the ordinary threshold
          fails that by a wide factor and keeps the full debounce.
        - It needs Amber's ``estimate`` flag to be False. A price carried over
          from the previous interval, or one with no flag, keeps the debounce,
          so a stale $24 cannot start an export in the seconds before the real
          price lands.
        - It adds no decisions. ``desired`` only changes on a decision token
          (once per price change), so this can move an export start earlier
          but cannot create a transition the debounce would not also have
          made, unless a second token inside the same two minutes takes the
          export away again, which needs the confirmed price itself to change.

        Read from the summary the optimizer facade wrote on its last run.
        """
        summary = getattr(data, "optimizer_summary", None)
        spike = summary.get("spike_export") if isinstance(summary, dict) else None
        return isinstance(spike, dict) and spike.get("skip_debounce") is True

    async def evaluate_state_machine(
        self,
        data: CoordinatorData,
        computation_engine: ComputationEngine,
        read_state_func: Callable[[], None] | None = None,
        notify_func: Callable[[], None] | None = None,
        check_automation_ready_func: Callable[[CoordinatorData], Any] | None = None,
    ) -> None:
        """Compare desired mode with commanded mode and execute transitions.

        Handles debounce, command issuance, flag management, and notifications.

        ``read_state_func`` and ``notify_func`` are called inside the lock so
        that queued evaluations always operate on fresh post-transition state
        rather than a stale snapshot captured before the previous transition
        completed.  This eliminates the race condition where a second
        evaluation could immediately revert a transition because it was working
        from pre-transition hardware state.

        """
        async with self._evaluate_lock:
            if self._stopped:
                # Issue #1149: this evaluation was waiting for the lock,
                # behind a transition, when the entry was unloaded. The
                # coordinator's own check was already behind it.
                _LOGGER.debug("Skipping evaluation: state machine is stopped")
                return
            _LOGGER.debug(
                "State machine evaluate: desired=%s, commanded=%s, hardware_op=%s",
                data.active_mode.value if hasattr(data, "active_mode") else "unknown",
                self._commanded_mode.value,
                data.operation_mode,
            )
            if read_state_func is not None:
                read_state_func()
            if check_automation_ready_func is not None:
                # Issue #1228: every evaluation, not only while not ready. The
                # gate in _evaluate_core owns the one warning per outage.
                check_automation_ready_func(data, suppress_warning=True)

            self._note_readiness_restored(data)

            # #622 gate replacement: consume the decision token at evaluation
            # time, from fresh post-read_state data, BEFORE compute_derived_values
            # runs the optimizer facade. The facade reads data.mode_decision_allowed
            # to decide whether it may re-select active_mode this tick.
            #
            # Grace end is a re-decision point (enumerated exception): a token
            # may already have been burned inside the grace, e.g. on the safety
            # gate's SC fallback. Invalidated here, ahead of the token, so the
            # evaluation that ends the grace re-decides before it commands
            # (Issue #1306).
            self._grace_checked_at = None
            if self._startup_grace_until is not None:
                checked_at = self._grace_checked_at = dt_util.now()
                if checked_at >= self._startup_grace_until:
                    self._restart_undecided = True
                    self.invalidate_decision_fingerprint("startup grace ended")
            self._apply_decision_token(data)

            self._evaluation_task = asyncio.current_task()
            try:
                # Inside the try: compute_derived_values runs the optimizer facade,
                # and an exception from any post-facade step used to escape with
                # mode_decision_allowed / mode_backstop_allowed still True — leaving
                # the out-of-lock recompute armed to force a charge.
                self._compute_failed = not self._compute(data, computation_engine)
                if not self._compute_failed:
                    self._refund_deferred_charge_start(data)
                    self._refund_unspent_plan_charge(data)
                    self._note_export_start_deferral(data)
                    self._settle_restart_decision(data)
                    self._check_blind_inference(data)
                elif self._restart_undecided and data.mode_decision_allowed:
                    self.invalidate_decision_fingerprint(
                        "computing raised",
                        logging.DEBUG if data.manual_override else logging.INFO,
                    )
                self._note_plan(data, self._compute_failed)
                # Issue #1305: the facade has run, so close the window before the
                # transition awaits. They hold the lock for many seconds, and an
                # out-of-lock recompute in that time must find it shut.
                data.mode_decision_allowed = False
                data.mode_backstop_allowed = False
                await self._evaluate_core(data, computation_engine)
            finally:
                # #622 gate replacement (transience guarantee): the decision
                # token — and the pre-charge backstop permission that rides the
                # same window — are valid ONLY within this in-lock window, from
                # _apply_decision_token above to here. Resetting both (even on
                # exception) guarantees neither flag is True for the OUT-OF-LOCK
                # compute_derived_values call at the top of
                # coordinator.async_recompute_and_evaluate — so a load-deviation
                # or solar reoptimize can never commit an ungated mode decision
                # nor force one through the backstop.
                data.mode_decision_allowed = False
                data.mode_decision_plan_charge_only = False
                data.mode_decision_export_start_only = False
                data.mode_decision_charge_start_gated = False
                data.mode_decision_unspent = False
                data.mode_backstop_allowed = False
                self._evaluation_task = None
                if notify_func is not None:
                    notify_func()

    def _compute(
        self, data: CoordinatorData, computation_engine: ComputationEngine
    ) -> bool:
        """Run the computation engine; False if it raised (#1406).

        The evaluation carries on as far as the readiness gate, so that a fault
        here cannot pin the running mode. The traceback is logged once until a
        cycle succeeds with no outage open.
        """
        try:
            computation_engine.compute_derived_values(data)
        except Exception:  # noqa: BLE001
            if not self._compute_failure_logged:
                self._compute_failure_logged = True
                _LOGGER.exception("Computing derived values failed")
            return False
        if self._readiness_lost_since is None:
            self._compute_failure_logged = False
        return True

    def _apply_decision_token(self, data: CoordinatorData) -> None:
        """Consume the decision token for this evaluation (#622 gate replacement).

        Computes the discrete decision-context fingerprint from fresh data and
        sets ``data.mode_decision_allowed`` accordingly. The token is consumed by
        the evaluation that *observes* a context change — not by a later
        transition — so a stale token can never be redeemed by a non-price input
        on a subsequent tick (the original deferred-redemption bug).

        A None fingerprint (price sensor unavailable) never grants a decision and
        never overwrites the stored fingerprint: we stay frozen on the last known
        context until a genuinely new value arrives.

        A plan-disagreement grant (the plan wants to start charging while frozen)
        behaves identically: it is consumed by the evaluation that observes it
        and does NOT create a deferrable credit for a later tick. It is also
        *attributed*: when the price/spike/DW/floor context is unchanged and only
        the epoch moved, ``mode_decision_plan_charge_only`` tells the facade this
        grant may commit a charge mode and nothing else.
        """
        # Plan-disagreement trigger: fold the plan into the decision context
        # BEFORE fingerprinting, so the fingerprint computed here reflects the
        # epoch this grant is based on. The context is passed in so the epoch's
        # per-context budget and the fingerprint agree on what "context" means.
        context = self._get_decision_context(data)
        plan_epoch_before = self._plan_charge_epoch
        self._update_plan_charge_epoch(data, context)
        self._suppress_plan_charge_grant = False
        plan_epoch_moved = self._plan_charge_epoch != plan_epoch_before
        export_epoch_moved = self._update_export_start_epoch(data, context)

        # After both epoch updates: the fingerprint reads the epochs, it does
        # not advance them.
        fingerprint = self._get_decision_fingerprint(data)
        decision_allowed = (
            fingerprint is not None and fingerprint != self._last_evaluated_fingerprint
        )
        # Same price/spike/DW/floor context as the last grant ⇒ only an epoch
        # moved ⇒ the grant is restricted to what that epoch exists to start.
        # Issue #1119: the export-start epoch is attributed separately, so its
        # grant is not mistaken for a plan-charge one (and vice versa).
        same_base = decision_allowed and context == self._last_evaluated_base
        export_start_only = same_base and export_epoch_moved
        plan_charge_only = same_base and (plan_epoch_moved or not export_epoch_moved)
        self._pre_grant = (
            self._last_evaluated_fingerprint,
            self._last_evaluated_base,
            self._pending_retry_mode,
        )
        if decision_allowed:
            # Issue #510 slice 1 (measurement only): attribute the grant BEFORE
            # _last_evaluated_base is overwritten below — by transition time the
            # "previous" base is already this one, so the comparison must happen
            # here or the tag is unrecoverable.
            self._last_grant_source = self._classify_grant_source(
                context, export_start_only and not plan_epoch_moved
            )
            # Issue #966: a fresh token is a new decision by construction, so
            # whatever attempt failed before it is no longer pending. Cleared
            # only here (never unconditionally) — a non-granting evaluation
            # leaves it armed, else a genuine retry on the next quiet tick
            # would lose its tag and land in the price baseline.
            self._pending_retry_mode = None
            # Consume immediately: the evaluation, not the transition, spends the
            # token. Covers every downstream path (including debounce-in-progress).
            self._last_evaluated_fingerprint = fingerprint
            self._last_evaluated_base = context
            _LOGGER.debug(
                "Decision token granted (fingerprint=%s, plan_charge_only=%s, "
                "export_start_only=%s)",
                fingerprint,
                plan_charge_only,
                export_start_only,
            )
        data.mode_decision_charge_start_gated = (
            decision_allowed
            and self._last_grant_source not in _START_GATE_EXEMPT_SOURCES
            and self._in_price_boundary_gap(data)
        )
        # Only the evaluation straight after a refund is its retry.
        refunded, self._start_gate_refunded = self._start_gate_refunded, False
        if (
            decision_allowed
            and refunded
            and self._last_grant_source not in _START_GATE_EXEMPT_SOURCES
        ):
            self._last_grant_source = "charge_start_gate"
        self._plan_charge_grant_mode = (
            data.debug_plan_mode_pending if plan_epoch_moved else None
        )
        data.mode_decision_allowed = decision_allowed
        data.mode_decision_plan_charge_only = plan_charge_only
        data.mode_decision_export_start_only = export_start_only
        # The pre-charge execution backstop is NOT a decision token, but it is
        # confined to the same in-lock window: opening it here (and closing it in
        # the evaluate finally block) guarantees the out-of-lock
        # compute_derived_values in coordinator.async_recompute_and_evaluate can
        # never trip it.
        data.mode_backstop_allowed = True

    @staticmethod
    def _in_price_boundary_gap(data: CoordinatorData) -> bool:
        """The last seconds of a 5-minute interval, or an estimate up to the cap
        past the boundary (#1159). A source with no estimate flag is never gated."""
        if data.price_estimate is None:
            return False
        into_s = dt_util.now().timestamp() % 300
        if into_s >= 300 - CHARGE_START_GATE_PRE_BOUNDARY_S:
            return True
        return data.price_estimate and into_s < CHARGE_START_GATE_MAX_WAIT_S

    def _refund_deferred_charge_start(self, data: CoordinatorData) -> None:
        """Hand back a token the facade did not spend (#1159).

        The confirmed price can equal the estimate to 4 dp and move nothing, so
        the pre-grant fingerprint is restored and the next evaluation grants.
        """
        if not data.mode_decision_unspent:
            return
        data.mode_decision_unspent = False
        data.mode_decision_allowed = False
        (
            self._last_evaluated_fingerprint,
            self._last_evaluated_base,
            self._pending_retry_mode,
        ) = self._pre_grant
        self._start_gate_refunded = True

    def _refund_unspent_plan_charge(self, data: CoordinatorData) -> None:
        """Return the plan-charge budget when no charge was committed (#1172).

        The budget is spent on the previous tick's plan, before the facade
        re-plans. Keyed on the committed mode, not on why none was committed: on
        14 Oct the price sat flat from 12:00 to 13:00 and, after one drifted
        replan, slot 0 asked for a charge from 12:40 that nothing could start.
        """
        mode, self._plan_charge_grant_mode = self._plan_charge_grant_mode, None
        if mode is not None and data.active_mode not in _CHARGE_MODES:
            self._plan_charge_granted.discard(mode)
            self._log_plan_charge(
                "refund",
                "Plan-charge grant for %s not spent (committed %s): refunded",
                mode,
                data.active_mode.value,
            )

    def _settle_restart_decision(self, data: CoordinatorData) -> None:
        """Keep the restart's re-decision until a real plan has used it (#1306).

        A token spent on the fallback (no plan, or the safety gate) decided
        nothing, so the next evaluation gets another.
        """
        self._flagged_demand_window = data.demand_window_active is True
        # False when frozen, or when the price-boundary gap handed the token back.
        if not (self._restart_undecided and data.mode_decision_allowed):
            return
        if data.manual_override:
            # Still owed when manual ends. Quiet: this repeats every evaluation.
            self.invalidate_decision_fingerprint(
                "decision owed until manual override ends", logging.DEBUG
            )
        elif data.debug_mode_source == "fallback" or not data.plan_made:
            self.invalidate_decision_fingerprint("no plan yet for an owed decision")
        else:
            self._restart_undecided = False

    def _check_blind_inference(self, data: CoordinatorData) -> None:
        """Guess the mode again, now that computing has read the hardware."""
        if not self._mode_inferred_blind or self._mode_unreadable(data):
            return
        self._mode_inferred_blind = False
        hardware_mode = self.infer_current_hardware_mode(data)
        if self._readiness_lost_since is not None or self._gate_missing(data):
            # Inputs still missing: as at a grace end that was not ready.
            if hardware_mode in _CHARGE_MODES:
                self._commanded_mode = hardware_mode
            return
        self._commanded_mode = hardware_mode
        self._readiness_hardware_unverified = False

    def _log_plan_charge(self, key: str, msg: str, *args: Any) -> None:
        """Log at INFO on the first occurrence per price context, then DEBUG."""
        level = logging.DEBUG if key in self._plan_charge_logged else logging.INFO
        self._plan_charge_logged.add(key)
        _LOGGER.log(level, msg, *args)

    def _classify_grant_source(
        self, context: str | None, export_start: bool = False
    ) -> str:
        """Attribute a grant to the fingerprint component that moved (Issue #510).

        Observation only — the return value gates nothing. Compares the new
        price/spike/DW/floor context positionally against the previously granted
        one. Precedence when several components move at once is deliberate: the
        non-price causes win, because the tag exists to EXCLUDE legitimately
        mid-interval transitions from the boundary-lag baseline. A DW crossing
        that happens to coincide with a price tick is not a clean sample.
        """
        previous = self._last_evaluated_base
        if previous is None or context is None:
            return "unknown"
        if previous == context:
            # Base unchanged ⇒ only an epoch moved. Issue #1119: a deferred
            # export start released by the price being confirmed lands tens of
            # seconds into the interval by design, so it gets its own tag.
            return "price_confirmed" if export_start else "plan_charge"
        old = previous.split("|")
        new = context.split("|")
        if len(old) != 5 or len(new) != 5:
            return "unknown"
        if old[4] != new[4]:
            return "soc_floor"
        if old[3] != new[3]:
            return "demand_window"
        if old[2] != new[2]:
            return "spike"
        if old[0] != new[0] or old[1] != new[1]:
            return "price"
        return "unknown"

    def _classify_transition_source(
        self, retrying: bool, debounce: timedelta, debounce_in_progress: bool
    ) -> str | None:
        """Classify a convergence transition that is NOT a fresh token grant (#941).

        ``_last_grant_source`` is sticky — written only when a decision token is
        granted, cleared only by ``invalidate_decision_fingerprint`` — so a
        debounce-completion or post-failure retry transition would otherwise
        inherit a stale ``price``/``spike``/``demand_window`` tag and pollute the
        Amber-latency baseline those buckets exist to measure.

        Returns None for an ordinary transition, which falls through the
        ``_transition_source_override or (_last_grant_source or "unknown")`` chain
        unchanged. Retry deliberately outranks debounce: it is the more specific
        cause, and either tag excludes the sample from the baseline.
        """
        if retrying:
            return "retry"
        if debounce_in_progress and debounce > timedelta(0):
            return "debounce"
        return None

    async def _evaluate_core(
        self, data: CoordinatorData, computation_engine: ComputationEngine
    ) -> None:
        """Core evaluation logic extracted from evaluate_state_machine."""
        now = dt_util.now()

        if self._handle_startup_grace_period(data, self._grace_checked_at or now):
            return

        # Issue #934: the timeout must run BEFORE the automation-disabled
        # early-return below. Entering manual override also turns the
        # automation switch off, so `_handle_automation_disabled` returns True
        # on every subsequent tick — if the timeout ran after it, a manual
        # override entered this way could never be reached to time out at all
        # (the live 10-hour freeze). Running it first means the override is
        # cleared even while automation stays off; the state machine still
        # issues no hardware commands afterward (full autonomy needs the
        # operator to pick "automatic"), but computed_at resumes advancing.
        await self._handle_manual_override_timeout(data, now)

        if self._handle_automation_disabled():
            # Not in control: no fallback to write, and no outage to carry over.
            self._reset_readiness_outage()
            return

        if await self._handle_readiness_gate(data, now):
            return

        # Issue #1406: a failed cycle leaves data half updated. Nothing but the
        # gate above acts on it.
        if self._compute_failed:
            return

        # #622 gate replacement: the convergence-while-frozen guarantee rests on
        # the optimizer facade (_commit_or_hold_mode), not on any local state
        # here. While frozen the facade holds data.active_mode at the last
        # committed decision, so ``desired`` below cannot name a new mode; a
        # frozen evaluation can only converge hardware toward that held decision
        # (debounce progression, failed/blocked-command retry, health checks).
        # On an allowed evaluation the facade has just (re-)selected
        # data.active_mode and the transition logic drives toward the new mode.
        # Issue #1306: after a restart the price-boundary gap (#1159) may hand
        # back the plan's charge. A charge already running is not a new start:
        # leave it for this evaluation. Nothing is stored, so it still ends if
        # the plan then goes away.
        if (
            self._restart_undecided
            and self._start_gate_refunded
            and self._commanded_mode in _CHARGE_MODES
        ):
            return

        desired = data.active_mode

        # Issue #1097: never drive the hardware into export, or leave it there,
        # while Tesla would hold or grid-charge instead. The planner stops
        # selecting export in these slots too; this covers the gap until its
        # next allowed decision, and an export already running when the tariff
        # period turns over.
        if desired == BatteryMode.PROACTIVE_EXPORT and not export_available_at(
            now, data.export_blocked_periods, data.export_suppressed_until
        ):
            desired = BatteryMode.SELF_CONSUMPTION

        if desired == self._commanded_mode:
            await self._handle_stable_mode(data)
        else:
            await self._handle_desired_mode_transition(data, desired, now)

    async def _handle_stable_mode(self, data: CoordinatorData) -> None:
        """Handle case where desired mode matches commanded mode."""
        self._mode_desired_since.clear()
        # Issue #941: the mode has converged (or was never divergent), so any
        # pending retry marker is stale — drop it here too, else it is as
        # sticky as the bug it exists to fix.
        self._pending_retry_mode = None
        self._skip_next_debounce = False

        self._log_soc_target_reached(data)

        if not self._get_switch_state("dry_run"):
            if await self._abandon_inverted_export(data):
                return
            if await self._step_proactive_export_reserve(data):
                return
            await self._perform_health_check(data)

    async def _abandon_inverted_export(self, data: CoordinatorData) -> bool:
        """Leave PROACTIVE_EXPORT when the battery is charging off the grid.

        Issue #1097: export hands control to Tesla's time-based control, which
        can do the opposite and grid-charge at full rate. The grid-charging
        switch the health check reads lags Tesla's real flag by minutes
        (2026-10-05: 8+ minutes of 5 kW charging with the switch reading off),
        so this acts on the power flows themselves: battery charging while the
        grid imports is never export.

        Returns True when export was abandoned, so the caller skips this tick's
        reserve step and health check.
        """
        if self._commanded_mode == BatteryMode.PROACTIVE_EXPORT and not (
            data.battery_power_available and data.grid_power_available
        ):
            # #1312: no reading neither confirms an inversion nor ends one.
            return False
        inverted = (
            self._commanded_mode == BatteryMode.PROACTIVE_EXPORT
            and data.battery_power_kw <= -EXPORT_INVERSION_POWER_KW
            and data.grid_power_kw >= EXPORT_INVERSION_POWER_KW
        )
        if not inverted:
            self._export_inversion_since = None
            return False

        now = dt_util.now()
        if self._export_inversion_since is None:
            self._export_inversion_since = now
            return False
        if now - self._export_inversion_since < timedelta(
            seconds=EXPORT_INVERSION_CONFIRM_SECONDS
        ):
            return False

        self._export_inversion_since = None
        suppressed_until = now + timedelta(minutes=EXPORT_INVERSION_HOLDOFF_MINUTES)
        data.export_suppressed_until = suppressed_until
        _LOGGER.warning(
            "PROACTIVE_EXPORT abandoned: battery charging %.1f kW while grid "
            "importing %.1f kW (SOC=%.1f%%). Export suppressed until %s.",
            -data.battery_power_kw,
            data.grid_power_kw,
            data.soc,
            suppressed_until.isoformat(),
        )
        # Let the planner re-decide now, with export off the table, instead of
        # holding the stale export decision until the next price tick.
        self.invalidate_decision_fingerprint("export inversion (#1097)")
        await self._handle_desired_mode_transition(
            data, BatteryMode.SELF_CONSUMPTION, now
        )
        return True

    async def _step_proactive_export_reserve(self, data: CoordinatorData) -> bool:
        """Re-step the PROACTIVE_EXPORT reserve as SOC drains toward it.

        Issue #1081: the reserve is written once on entry. When the planner keeps
        selecting export after SOC reaches it, the Powerwall pins at the reserve —
        importing house load and exporting PV — while the health check re-asserts
        the stale value. Step it with the shared #974 formula instead.

        Returns True when a new reserve was written, so the caller skips this
        tick's health check (it would read the pre-write hardware reserve).
        """
        tracked = self._proactive_export_reserve
        if self._commanded_mode != BatteryMode.PROACTIVE_EXPORT or tracked is None:
            return False

        floor = self._proactive_export_floor(data)
        fresh_soc = self._battery_controller.read_fresh_soc()
        soc = fresh_soc if fresh_soc is not None else data.soc
        # Issue #895: SOC 0 means an unpopulated entity, not an empty battery —
        # stepping on it would drop the reserve straight to the floor.
        if soc is None or soc <= 0.0:
            return False

        new_reserve = calculate_proactive_export_reserve(soc, floor)
        if tracked < floor:
            # Away started (or its slider rose) while export stayed selected:
            # lift the reserve to the away floor rather than waiting for a
            # mode change (docs/holiday-away/plan.md item 4).
            #
            # Issue #1118: a floor in 81-99 cannot be written, so the reserve
            # is already as high as Tesla allows; re-sending 80 every tick is
            # the rewrite loop this issue removes.
            if new_reserve <= tracked:
                return False
        else:
            # Issue #1118: during a price spike the trigger is wider than one
            # 5-minute SOC sample of drain, so the step lands before the battery
            # reaches the reserve.
            #
            # The wider trigger also needs SOC to have drained since the last
            # write by the spacing a SOC - 5 reserve implies (5 - 3 = 2 points).
            # For a reserve written as SOC - 5 that is the same condition. It
            # differs when the export floor raised the reserve (branch above):
            # SOC then sits within 3 points of it without having moved, and
            # stepping down would undo the raise on every floor change. Without
            # that drain the ordinary trigger applies, as before #1118.
            trigger = PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_PERCENT
            written_at = self._proactive_export_reserve_soc
            if (
                data.price_spike
                and written_at is not None
                and soc
                <= written_at
                - (
                    PROACTIVE_EXPORT_SOC_BUFFER_PERCENT
                    - PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_SPIKE_PERCENT
                )
            ):
                trigger = PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_SPIKE_PERCENT
            if soc > tracked + trigger:
                return False
            if new_reserve >= tracked:
                return False

        if not await self._battery_controller.set_proactive_export_reserve(
            new_reserve, self._get_switch_state("dry_run")
        ):
            _LOGGER.warning(
                "PROACTIVE_EXPORT reserve step %.1f%% -> %.1f%% failed (SOC=%.1f%%)",
                tracked,
                new_reserve,
                soc,
            )
            return False

        _LOGGER.info(
            "PROACTIVE_EXPORT reserve stepped %.1f%% -> %.1f%% (SOC=%.1f%%)",
            tracked,
            new_reserve,
            soc,
        )
        self._proactive_export_reserve = new_reserve
        self._proactive_export_reserve_soc = soc
        self._last_reserve_step = dt_util.now()
        return True

    async def _handle_desired_mode_transition(
        self, data: CoordinatorData, desired: BatteryMode, now: datetime
    ) -> None:
        """Handle mode transition with debounce logic."""
        self._clear_stale_debounce_timers(desired)

        debounce = self._get_debounce_duration(desired, data)
        debounce_in_progress = desired in self._mode_desired_since

        # #622 gate replacement: the "decide only on context change" gate now
        # lives at the facade (active_mode is pinned when frozen), so this path
        # is only reached when converging toward the already-decided mode —
        # either a fresh decision this tick, or an in-flight debounce / retry.
        # No price-fingerprint check here: starting/continuing the debounce and
        # retrying a failed or validator-blocked command are convergence, not
        # new decisions.
        if not debounce_in_progress:
            if self._start_debounce(desired, now, debounce):
                return

        if not await self._check_debounce_and_transition(data, desired, now, debounce):
            return

        # Issue #941: tag the convergence paths that did NOT land on a fresh
        # price grant, so an analyst can exclude them from the Amber-latency
        # baseline. None for an ordinary transition falls through the existing
        # `override or (_last_grant_source or "unknown")` chain untouched.
        # Reuses the debounce/debounce_in_progress already computed above —
        # _get_debounce_duration cannot be called twice, it consumes
        # _skip_next_debounce.
        retrying = self._pending_retry_mode == desired
        # Issue #941: read-and-clear. Consumed here; re-armed by
        # _handle_failed_transition or the validator-blocked early return in
        # _execute_transition_with_validation if this attempt does not land,
        # so a genuinely repeated retry is still tagged on the next tick.
        self._pending_retry_mode = None
        self._transition_source_override = self._classify_transition_source(
            retrying, debounce, debounce_in_progress
        )
        try:
            # try/finally is load-bearing (same contract as the two backstop
            # sites): _record_transition_metrics only runs on success, so a
            # failed or validator-blocked attempt would otherwise leave the
            # override armed and mislabel the next genuine transition. A None
            # override is a no-op, so it is set unconditionally.
            await self._execute_transition_with_validation(data, desired, now)
        finally:
            self._transition_source_override = None

    def _clear_stale_debounce_timers(self, desired: BatteryMode) -> None:
        """Clear debounce timers for modes no longer desired."""
        for mode in list(self._mode_desired_since.keys()):
            if mode != desired:
                self._mode_desired_since.pop(mode, None)
        # Issue #941: a retry marker for a mode that is no longer desired must
        # not outlive it — otherwise a later, unrelated transition to that same
        # mode (on a fresh grant) would be mislabelled retry forever.
        if self._pending_retry_mode not in (None, desired):
            self._pending_retry_mode = None

    async def _execute_transition_with_validation(
        self, data: CoordinatorData, desired: BatteryMode, now: datetime
    ) -> None:
        """Execute mode transition with entity validation and notifications."""
        old_mode = self._commanded_mode
        _LOGGER.info(
            "State machine transition: %s → %s (desired for %s)",
            old_mode.value,
            desired.value,
            now - self._mode_desired_since[desired],
        )

        if not self.entity_validator.should_allow_automation():
            _LOGGER.warning(
                "Automation blocked: Required entities unavailable. Maintaining current mode %s.",
                old_mode.value,
            )
            # Issue #941: this attempt at `desired` did not land, so the next
            # attempt at the SAME mode is a retry, not a fresh price grant.
            # The debounce timer is deliberately left alone here — blocked is
            # not failed, so the retry keeps its place in the debounce queue.
            self._pending_retry_mode = desired
            return

        transition_success = await self._execute_mode_transition(data, desired)

        if not transition_success:
            await self._handle_failed_transition(data, desired, old_mode)
            return

        await self._finalize_successful_transition(data, desired, old_mode)

    async def _handle_failed_transition(
        self, data: CoordinatorData, desired: BatteryMode, old_mode: BatteryMode
    ) -> None:
        """Handle failed mode transition."""
        if self._recipe_superseded:
            # Issue #1295: a manual write cancelled the recipe and owns the
            # hardware now. Not a failure to report or retry.
            self._mode_desired_since.pop(desired, None)
            return
        _LOGGER.warning(
            "Mode transition from %s to %s failed - keeping previous commanded mode",
            old_mode.value,
            desired.value,
        )
        await self._notification_service.send_transition_failed_notification(
            desired, data
        )
        self._mode_desired_since.pop(desired, None)
        # Issue #941: the command was rejected, so the next attempt at
        # `desired` is a retry, not a fresh price grant.
        self._pending_retry_mode = desired

    async def _finalize_successful_transition(
        self, data: CoordinatorData, desired: BatteryMode, old_mode: BatteryMode
    ) -> None:
        """Finalize successful mode transition."""
        self._commanded_mode = desired
        self._mode_inferred_blind = False
        self._mode_desired_since.clear()

        if self._decision_tracker is not None and not self._get_switch_state("dry_run"):
            self._decision_tracker.record_decision(data, desired, old_mode)

        await self._notification_service.send_transition_notification(
            old_mode, desired, data
        )

    def _start_debounce(
        self,
        desired: BatteryMode,
        now: datetime,
        debounce: timedelta,
    ) -> bool:
        """Start debounce timer for new desired mode.

        Returns True if caller should return (wait for debounce), False if debounce is 0.

        #622 gate replacement: the decision token is consumed in
        _apply_decision_token at evaluation time, not here — a debounce start is
        convergence toward the decided mode, never a fresh decision.
        """
        self._mode_desired_since[desired] = now
        if debounce > timedelta(0):
            _LOGGER.info(
                "Mode %s desired, debounce %s starts now",
                desired.value,
                debounce,
            )
            return True
        return False

    async def _check_debounce_and_transition(
        self,
        data: CoordinatorData,
        desired: BatteryMode,
        now: datetime,
        debounce: timedelta,
    ) -> bool:
        """Check if debounce is satisfied. Returns False if still waiting."""
        desired_since = self._mode_desired_since[desired]
        elapsed = now - desired_since

        if elapsed < debounce:
            _LOGGER.info(
                "Mode %s desired for %s, need %s — waiting",
                desired.value,
                elapsed,
                debounce,
            )
            return False
        return True

    async def _run_dispatch(
        self,
        target: BatteryMode,
        data: CoordinatorData,
        config: Any,
        dry_run: bool,
    ) -> bool:
        """Run the recipe as a task a manual write can cancel (Issue #1295).

        Only the recipe is cancelled, never the evaluation around it, so the
        caller sees an ordinary failed transition and the lock is released.
        """
        if self._manual_waiters > 0:
            # A manual write is waiting for the lock: do not start a recipe it
            # would have to cancel.
            self._recipe_superseded = True
            return False
        task = asyncio.ensure_future(
            self._dispatch_mode_transition(target, data, config, dry_run)
        )
        self._transition_task = task
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self._cancelled_for_manual is not task or (
                current is not None and current.cancelling()
            ):
                # Not a takeover, or this evaluation itself is being cancelled
                # (stop(), shutdown): propagate (Issue #1152).
                raise
            self._recipe_superseded = True
            _LOGGER.info("%s recipe cancelled: a manual write took over", target.value)
            return False
        finally:
            self._transition_task = None
            self._cancelled_for_manual = None

    async def _execute_mode_transition(
        self, data: CoordinatorData, target: BatteryMode
    ) -> bool:
        """Issue battery commands and set state flags for *target* mode.

        Returns:
            True if transition completed successfully, False otherwise.

        """
        dry_run = self._get_switch_state("dry_run")
        self._in_mode_transition = True
        self._recipe_superseded = False
        transition_success = True
        # #1315: a failure before the first write (an exception, a mode with no
        # executor) must not report an earlier attempt's reason.
        self._battery_controller.clear_write_failure()

        try:
            _LOGGER.info(
                "Executing mode transition to %s (dry_run=%s)", target.value, dry_run
            )
            config = self._get_mode_config(target, data)
            if config is None:
                _LOGGER.info("Manual mode transition completed (no commands)")
                transition_success = True
            else:
                transition_success = await self._run_dispatch(
                    target, data, config, dry_run
                )
                if (
                    not transition_success
                    and self._battery_controller.stopped_by_dry_run is True
                ):
                    # Issue #1374: Dry Run went on mid-recipe and the controller
                    # stopped it. Not a failure to report or retry, as for a
                    # recipe a manual write superseded (#1368): the commanded
                    # mode stays put, and the retry and health check correct any
                    # half-applied step once Dry Run is off again.
                    self._recipe_superseded = True
                if transition_success:
                    self._update_transition_reserves(config)
                    self._proactive_export_reserve_soc = (
                        data.soc
                        if config.proactive_export_reserve is not None
                        else None
                    )
                    _LOGGER.info(
                        "%s mode transition completed (reserve=%s)",
                        target.value,
                        config.backup_reserve,
                    )
                else:
                    _LOGGER.log(
                        logging.INFO
                        if self._recipe_superseded
                        else logging.DEBUG
                        if self._quiet_transition_errors
                        else logging.ERROR,
                        "%s mode transition FAILED",
                        target.value,
                    )

        except Exception as e:
            _LOGGER.error(
                "Exception during mode transition to %s: %s",
                target.value,
                e,
                exc_info=True,
            )
            transition_success = False
        finally:
            _LOGGER.debug("Mode transition flag cleared, allowing re-evaluation")
            self._in_mode_transition = False
            # Issue #508: a failed transition abandons the pending decision —
            # clear lag tracking so a stale watch never fires. The coordinator
            # removes its listener when it sees the watch cleared.
            if not transition_success and data.decision_mode == target:
                data.decision_timestamp = None
                data.decision_mode = None
                data.physical_response_watch = None

        if transition_success:
            self._record_transition_metrics(data, target, dry_run)

        return transition_success

    async def _dispatch_mode_transition(
        self,
        target: BatteryMode,
        data: CoordinatorData,
        config: ModeConfig,
        dry_run: bool,
    ) -> bool:
        """Dispatch to the appropriate transition executor."""
        executor_name = MODE_EXECUTORS.get(target)
        if executor_name:
            return await getattr(self, executor_name)(data, config, dry_run)
        return False

    async def _execute_self_consumption_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute SELF_CONSUMPTION / DEMAND_BLOCK transition."""
        return await self._battery_controller.set_self_consumption(
            data, dry_run, preserve_soc=config.backup_reserve
        )

    async def _execute_grid_charging_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute GRID_CHARGING transition."""
        battery_target = float(
            self._get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )
        return await self._battery_controller.set_force_charge(
            data, dry_run, target_soc=battery_target
        )

    async def _execute_boost_charging_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute BOOST_CHARGING transition."""
        return await self._battery_controller.set_boost_charge(
            data, dry_run, grid_charging=config.grid_charging_allowed
        )

    async def _execute_spike_discharge_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute SPIKE_DISCHARGE transition."""
        reserve_soc = (
            data.spike_reserve_soc if data.spike_in_conservative_mode else None
        )
        return await self._battery_controller.set_force_discharge(
            data, dry_run, reserve_soc=reserve_soc
        )

    async def _execute_proactive_export_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute PROACTIVE_EXPORT transition."""
        return await self._battery_controller.set_proactive_export(data, dry_run)

    async def _execute_hold_transition(
        self, data: CoordinatorData, config: ModeConfig, dry_run: bool
    ) -> bool:
        """Execute HOLD transition."""
        return await self._battery_controller.set_self_consumption(
            data, dry_run, preserve_soc=config.backup_reserve
        )

    def _update_transition_reserves(self, config: ModeConfig) -> None:
        """Update reserve tracking after successful transition."""
        self._self_consumption_reserve = config.self_consumption_reserve
        self._grid_charging_reserve = config.grid_charging_reserve
        self._proactive_export_reserve = config.proactive_export_reserve
        self._spike_discharge_reserve = config.spike_discharge_reserve

    def _record_transition_metrics(
        self, data: CoordinatorData, target: BatteryMode, dry_run: bool
    ) -> None:
        """Record two-phase transition timing metrics (Issue #508).

        Phase 1 (command lag): decision -> control command completion.
        Phase 2 (physical lag): starts a watch here; the coordinator observes
        the battery power crossing the mode-appropriate threshold.
        """
        transition_time = dt_util.now()
        if not dry_run:
            self._last_successful_transition = transition_time
            # Issue #510 slice 1: measured for EVERY successful non-dry-run
            # transition, including the ones the decision_mode guard below
            # skips (debounce completion, retry, re-probe, health correction).
            self._record_boundary_lag(data, target, transition_time)

        # Issue #508: dry runs execute no real commands and drive no physical
        # change, so neither phase is recorded.
        if (
            not dry_run
            and data.decision_timestamp is not None
            and data.decision_mode == target
        ):
            command_end = data.command_completion_timestamp or transition_time
            command_lag = (command_end - data.decision_timestamp).total_seconds()
            data.decision_lag_seconds = command_lag

            observable = self._start_physical_response_watch(data, target, dry_run)

            # Issue #967 (same fix as boundary_lag_history's #940): NOT
            # data.active_mode — _evaluate_core sets `desired = data.active_mode`,
            # so active_mode is always identical to `target` on every reachable
            # path, making it a dead field that always echoed the destination
            # back as the origin. `self._commanded_mode` still holds the genuine
            # previous mode here: _finalize_successful_transition only reassigns
            # it after _execute_mode_transition returns, and this method runs
            # from inside that same call chain, before the reassignment. The two
            # lag rings must agree on what from_mode means.
            history_entry = {
                "from_mode": self._commanded_mode.value,
                "to_mode": target.value,
                "command_lag": round(command_lag, 2),
                "physical_lag": None,
                "decision_time": data.decision_timestamp.isoformat(),
                "command_time": command_end.isoformat(),
                "observable": observable,
                "timed_out": False,
            }
            data.decision_lag_history.append(history_entry)
            if len(data.decision_lag_history) > 50:
                data.decision_lag_history = data.decision_lag_history[-50:]

            _LOGGER.info(
                "Decision lag: %s → %s commanded in %.2fs (physical watch %s)",
                data.decision_mode.value if data.decision_mode else "unknown",
                target.value,
                command_lag,
                "started" if observable else "not started",
            )
            data.decision_timestamp = None
            data.decision_mode = None

        _LOGGER.debug(
            "Recorded successful transition to %s at %s",
            target.value,
            transition_time.strftime("%H:%M:%S"),
        )

    def _record_boundary_lag(
        self, data: CoordinatorData, target: BatteryMode, transition_time: datetime
    ) -> None:
        """Measure how far into its 5-minute price interval a transition landed.

        Issue #510 slice 1 — telemetry only, changes no decision. The interval
        start is derived in UTC: NEM time is a fixed UTC+10 offset, so a UTC
        floor is correct by construction and a DST transition is a non-event.
        """
        utc_time = dt_util.as_utc(transition_time)
        interval_start = utc_time.replace(
            minute=(utc_time.minute // 5) * 5, second=0, microsecond=0
        )
        boundary_lag = (utc_time - interval_start).total_seconds()
        grant_source = self._transition_source_override or (
            self._last_grant_source or "unknown"
        )

        data.boundary_lag_seconds = boundary_lag
        # #942: one bounded ring PER grant source, keyed on whatever string
        # arrives (setdefault, never an allowlist — new sources need no change
        # here). Buckets are mutated in place so a concurrent write to another
        # bucket is never dropped by a rebind.
        bucket = data.boundary_lag_history.setdefault(grant_source, [])
        bucket.append({
            # Issue #940: NOT data.active_mode — _evaluate_core sets
            # `desired = data.active_mode`, so active_mode is always identical
            # to `target` on every reachable path, making it a dead field that
            # always echoed the destination back as the origin.
            # `self._commanded_mode` still holds the genuine previous mode
            # here: `_finalize_successful_transition` only reassigns it after
            # `_execute_mode_transition` returns, and this method runs from
            # inside that same call chain, before the reassignment. On a
            # backstop correction (health-check, Tesla re-probe) the commanded
            # mode is re-issued to itself, so from_mode == to_mode there by
            # construction — that is a correction, not a mode change.
            "from_mode": self._commanded_mode.value,
            "to_mode": target.value,
            "boundary_lag": round(boundary_lag, 2),
            "grant_source": grant_source,
            # Key is explicitly _utc: interval_start is derived in UTC (NEM is a
            # fixed UTC+10 offset, so a UTC floor is correct by construction and
            # DST is a non-event), while transition_time is local wall clock like
            # every other timestamp in decision_lag_history. Naming the difference
            # beats normalising it — converting the interval to local would make
            # the two DST tests pass trivially and hide the property they pin.
            "interval_start_utc": interval_start.isoformat(),
            "transition_time": transition_time.isoformat(),
        })
        # Per-source cap (#942): the old single 200-entry ring was shared by
        # every grant source, and a backstop burst alone (up to 288 corrections
        # a day at the 5-minute cooldown) would evict every price-tagged
        # sample slice 3 of #510 measures. 200 per source (#990) is what that
        # slice needs to estimate the Amber-latency distribution per grant
        # source — 50 was roughly two days of price transitions, too thin a
        # tail-estimate population; worst case ~9 sources × 200 = 1800
        # entries, still trivial.
        if len(bucket) > _BOUNDARY_LAG_PER_SOURCE_CAP:
            del bucket[:-_BOUNDARY_LAG_PER_SOURCE_CAP]

        # Issue #943: health-check corrections and Tesla re-probes ("backstop")
        # fire up to once per 5 minutes for the length of a drift episode and
        # carry no analytic signal for the Amber-latency baseline, so they are
        # demoted to DEBUG. Every decision-granted transition (price, spike,
        # demand_window, soc_floor, plan_charge, price_confirmed, debounce,
        # retry, unknown)
        # stays at INFO.
        level = logging.DEBUG if grant_source == "backstop" else logging.INFO
        _LOGGER.log(
            level,
            "Boundary lag: %s landed %.2fs into interval %s (source=%s)",
            target.value,
            boundary_lag,
            interval_start.isoformat(),
            grant_source,
        )

    def _start_physical_response_watch(
        self, data: CoordinatorData, target: BatteryMode, dry_run: bool
    ) -> bool:
        """Start the phase-2 physical response watch for *target*.

        Returns True when a watch was started (physical lag observable).
        Skipped for dry runs, unobservable modes, and charging decisions made
        when the battery is already at its target SOC (no power will flow).
        """
        direction = PHYSICAL_RESPONSE_DIRECTIONS.get(target)
        decision = data.decision_timestamp
        if dry_run or direction is None or decision is None:
            return False
        if direction == "charging" and data.soc >= data.battery_target_soc:
            _LOGGER.debug(
                "Physical watch skipped for %s: SOC %.1f%% already at target %.1f%%",
                target.value,
                data.soc,
                data.battery_target_soc,
            )
            return False
        data.physical_response_watch = PhysicalResponseWatch(
            decision_timestamp=decision,
            expected_direction=direction,
            target_mode=target,
            timeout_at=decision + PHYSICAL_RESPONSE_TIMEOUT,
        )
        return True

    def _get_expected_state_for_mode(
        self, mode: BatteryMode, data: CoordinatorData | None = None
    ) -> tuple[str, int, str, bool]:
        """Get the expected hardware state for a given mode.

        Returns:
            Tuple of (operation_mode, backup_reserve, export_mode, grid_charging_allowed)

        """
        if mode == BatteryMode.SELF_CONSUMPTION:
            # Use tracked reserve (10, or the away reserve when away)
            reserve = (
                int(self._self_consumption_reserve)
                if self._self_consumption_reserve is not None
                else 10
            )
            return ("self_consumption", reserve, TESLEMETRY_EXPORT_PV_ONLY, False)
        elif mode == BatteryMode.DEMAND_BLOCK:
            # Demand block uses same reserve tracking as self_consumption
            reserve = (
                int(self._self_consumption_reserve)
                if self._self_consumption_reserve is not None
                else 10
            )
            return ("self_consumption", reserve, TESLEMETRY_EXPORT_PV_ONLY, False)
        elif mode == BatteryMode.GRID_CHARGING:
            # Grid charging uses backup mode for 3.3 kW rate.
            # Reserve is clamped for Tesla firmware compatibility (81-99% → 80).
            # The actual reserve is tracked in _grid_charging_reserve.
            # Grid charging must be enabled for this mode.
            return ("backup", -1, TESLEMETRY_EXPORT_PV_ONLY, True)  # reserve is dynamic
        elif mode == BatteryMode.BOOST_CHARGING:
            # Boost charging needs grid charging enabled for fast charging, except
            # the issue #1282 solar-only top-up. Reading the flag here is what lets
            # the health check flip the switch when a boost changes between the two
            # without a mode change.
            solar_only = bool(getattr(data, "boost_solar_only", False))
            return ("autonomous", 100, TESLEMETRY_EXPORT_PV_ONLY, not solar_only)
        elif mode == BatteryMode.SPIKE_DISCHARGE:
            # Discharge modes don't need grid charging
            return ("autonomous", 10, TESLEMETRY_EXPORT_BATTERY_OK, False)
        elif mode == BatteryMode.PROACTIVE_EXPORT:
            # Reserve is dynamic (max(4, SOC-5)), so use 10 as expected for health check
            # The actual reserve will be set based on current SOC
            # Export modes don't need grid charging
            return ("autonomous", 10, TESLEMETRY_EXPORT_BATTERY_OK, False)
        elif mode == BatteryMode.HOLD:
            # HOLD uses self_consumption mode with elevated reserve (preserve_soc)
            # The actual reserve is tracked in _self_consumption_reserve
            reserve = (
                int(self._self_consumption_reserve)
                if self._self_consumption_reserve is not None
                else 10
            )
            return ("self_consumption", reserve, TESLEMETRY_EXPORT_PV_ONLY, False)
        else:  # MANUAL or unknown
            return ("", -1, "", False)

    async def _handle_tesla_override_state(
        self,
        data: CoordinatorData,
        now: datetime,
        probe_mode: BatteryMode | None = None,
    ) -> bool:
        """Handle Tesla override detection, bounded yield, and cooldown.

        ``probe_mode`` overrides the mode a re-probe re-issues (default: the
        commanded mode). The readiness gate (#1228) passes SELF_CONSUMPTION so
        a re-probe mid-outage never re-issues a pre-outage charge mode.

        Returns True if health checks should be skipped.
        """
        # --- Tesla Override Detection ---
        # Check if Tesla has taken control (Storm Watch, Grid Event, VPP)
        if self._detect_tesla_override(data, now):
            corroborated_now = (
                data.grid_services_active is True or data.storm_watch_active is True
            )
            if not self._tesla_override_detected:
                # First time detecting Tesla override
                self._tesla_override_detected = True
                self._tesla_override_detected_at = now
                self._tesla_override_corroborated = corroborated_now
                self._tesla_override_last_probe_at = now
                _LOGGER.warning(
                    "[TESLA OVERRIDE] Detected Tesla has taken control of Powerwall "
                    "(Storm Watch, Grid Event, or VPP). Hardware state: "
                    "op=%s, reserve=%.1f%%, corroborated=%s. Yielding control.",
                    data.operation_mode,
                    data.backup_reserve,
                    corroborated_now,
                )
                await self._notification_service.send_tesla_override_notification(
                    data, detected=True, corroborated=corroborated_now
                )
                return True

            # Already in override — refresh corroboration (an initially
            # uncorroborated detection can become corroborated later).
            self._tesla_override_corroborated = (
                self._tesla_override_corroborated or corroborated_now
            )
            duration = (
                now - self._tesla_override_detected_at
                if self._tesla_override_detected_at
                else timedelta(0)
            )

            if corroborated_now:
                # Real event: never fight it. Keep yielding, hold the probe timer.
                self._tesla_override_last_probe_at = now
                _LOGGER.info(
                    "[TESLA OVERRIDE] Still active (corroborated) for %s. "
                    "Skipping health check corrections.",
                    duration,
                )
                return True

            # Uncorroborated yield: periodically re-probe to bound a false
            # positive instead of yielding indefinitely.
            last_probe = (
                self._tesla_override_last_probe_at or self._tesla_override_detected_at
            )
            if last_probe is not None and now - last_probe >= self._REPROBE_INTERVAL:
                self._tesla_override_last_probe_at = now
                _LOGGER.warning(
                    "[TESLA OVERRIDE] Re-probing after %s: re-issuing commanded mode "
                    "%s to test whether control has returned.",
                    duration,
                    (probe_mode or self._commanded_mode).value,
                )
                # Issue #510 slice 1: tag as backstop — a re-probe is not a
                # decision-token grant, so _last_grant_source would be stale
                # here without an explicit override.
                self._transition_source_override = "backstop"
                target = probe_mode or self._commanded_mode
                try:
                    probe_success = await self._execute_mode_transition(data, target)
                finally:
                    # try/finally is load-bearing: _record_transition_metrics only
                    # runs on success, so a failed probe would otherwise leave the
                    # override armed and mislabel the next genuine transition.
                    self._transition_source_override = None
                if probe_success:
                    _LOGGER.info(
                        "[TESLA OVERRIDE] Re-probe succeeded after %s — control "
                        "restored, resuming health checks.",
                        duration,
                    )
                    if probe_mode is not None:
                        self._commanded_mode = probe_mode
                        self._mode_inferred_blind = False
                        self._readiness_hardware_unverified = False
                    self._tesla_override_detected = False
                    self._tesla_override_detected_at = None
                    self._tesla_override_corroborated = False
                    self._tesla_override_last_probe_at = None
                    # Hardware just validated under our command — no cooldown.
                    self._tesla_override_released_at = None
                    await self._notification_service.send_tesla_override_notification(
                        data,
                        detected=False,
                        corroborated=False,
                        duration=duration,
                        release_reason="re-probe succeeded",
                    )
                    return False
                self._warn_reprobe_failed()
                return True

            _LOGGER.info(
                "[TESLA OVERRIDE] Still active for %s. Skipping health check corrections.",
                duration,
            )
            return True

        # Tesla override has ended (signature cleared on its own)
        if self._tesla_override_detected:
            duration = (
                now - self._tesla_override_detected_at
                if self._tesla_override_detected_at
                else timedelta(0)
            )
            _LOGGER.info(
                "[TESLA OVERRIDE] Tesla has released control after %s. "
                "Applying %s cooldown before resuming health checks.",
                duration,
                self._RELEASE_COOLDOWN,
            )
            was_corroborated = self._tesla_override_corroborated
            self._tesla_override_detected = False
            self._tesla_override_released_at = now
            self._tesla_override_detected_at = None
            self._tesla_override_corroborated = False
            self._tesla_override_last_probe_at = None
            await self._notification_service.send_tesla_override_notification(
                data,
                detected=False,
                corroborated=was_corroborated,
                duration=duration,
                release_reason="hardware released",
            )

        # --- Tesla Override Cooldown ---
        # After Tesla releases control, wait for cooldown period before resuming
        if self._tesla_override_released_at is None:
            return False

        time_since_release = now - self._tesla_override_released_at
        if time_since_release < self._RELEASE_COOLDOWN:
            remaining = (self._RELEASE_COOLDOWN - time_since_release).total_seconds()
            _LOGGER.debug(
                "[HEALTH CHECK] Skipping - in Tesla override cooldown (%.0fs remaining)",
                remaining,
            )
            return True

        # Cooldown period has elapsed, clear the timestamp
        _LOGGER.info(
            "[TESLA OVERRIDE] Cooldown period elapsed, resuming normal health checks"
        )
        self._tesla_override_released_at = None
        return False

    def _should_skip_transition_grace(self, now: datetime) -> bool:
        """Check if health checks should be skipped during transition grace."""
        if self._last_successful_transition is None:
            return False

        time_since_transition = now - self._last_successful_transition
        if time_since_transition >= self._TRANSITION_GRACE_PERIOD:
            return False

        remaining = (
            self._TRANSITION_GRACE_PERIOD - time_since_transition
        ).total_seconds()
        _LOGGER.debug(
            "[HEALTH CHECK] Skipping - in transition grace period (%.0fs remaining)",
            remaining,
        )
        return True

    async def _should_skip_health_check(
        self, data: CoordinatorData, now: datetime
    ) -> bool:
        """Check if health check should be skipped."""
        # Skip health check during manual override - user is in control
        if data.manual_override:
            _LOGGER.debug("[HEALTH CHECK] Skipping - manual override active")
            return True

        if await self._handle_tesla_override_state(data, now):
            return True

        if self._should_skip_transition_grace(now):
            return True

        return False

    async def _step_self_consumption_reserve(self, data: CoordinatorData) -> bool:
        """Re-step the SELF_CONSUMPTION/DEMAND_BLOCK reserve mid-trip.

        docs/holiday-away/plan.md item 4: without this, the away reserve only
        takes effect on the *next mode change* — while the mode stays
        SELF_CONSUMPTION or DEMAND_BLOCK, ``_handle_stable_mode`` only runs the
        health check, which compares hardware against the stale tracked
        value. It would never step up when away starts, never release when
        away ends, and never pick up the slider being moved mid-trip.

        Runs right after the ``_should_skip_health_check`` guard, so it
        inherits the manual-override, Tesla-override and transition-grace
        skips without a second ``_handle_tesla_override_state`` call; dry run
        is already excluded by ``_handle_stable_mode``. Only fires for
        SELF_CONSUMPTION/DEMAND_BLOCK — GRID_CHARGING and BOOST_CHARGING use a
        different reserve entirely.

        Returns:
            True when it wrote a new reserve (this tick's health check is
            skipped — the reserve write itself is this tick's correction).

        """
        if self._commanded_mode not in (
            BatteryMode.SELF_CONSUMPTION,
            BatteryMode.DEMAND_BLOCK,
        ):
            return False

        fresh_reserve = calculate_self_consumption_reserve(
            None, self._resolve_away_reserve_pct(data)
        )
        tracked_reserve = (
            self._self_consumption_reserve
            if self._self_consumption_reserve is not None
            else 10.0
        )
        if fresh_reserve == tracked_reserve:
            return False

        success = await self._battery_controller.set_self_consumption_reserve(
            fresh_reserve, self._get_switch_state("dry_run")
        )
        if not success:
            _LOGGER.warning(
                "AWAY reserve step failed (%.0f%% -> %.0f%%); retrying next tick",
                tracked_reserve,
                fresh_reserve,
            )
            return False

        _LOGGER.info(
            "AWAY reserve %s %.0f%% -> %.0f%%",
            "stepped" if fresh_reserve > tracked_reserve else "released",
            tracked_reserve,
            fresh_reserve,
        )
        self._self_consumption_reserve = fresh_reserve
        self._last_reserve_step = dt_util.now()
        return True

    def _grid_charging_expected_reserve(self, data: CoordinatorData) -> int:
        """The reserve GRID_CHARGING wrote, clamped for Tesla firmware.

        Nothing tracked means the mode was inferred after a restart rather than
        written: expect what the recipe would write (Issue #1307).
        """
        if self._grid_charging_reserve is not None:
            return self._grid_charging_reserve
        config = self._get_mode_config(BatteryMode.GRID_CHARGING, data)
        return int(config.backup_reserve) if config else -1

    async def _perform_health_check(self, data: CoordinatorData) -> None:
        """Verify hardware state matches commanded mode.

        This runs every minute to detect drift from manual changes,
        power outages, or other issues that might cause the hardware
        state to diverge from what we think it is.

        If drift is detected, we attempt to correct it, unless Tesla
        has taken control (Storm Watch, Grid Event, VPP).

        SKIPPED when manual_override is True - user is in control and
        health checks would fight against their manual commands.
        """
        now = dt_util.now()
        if await self._should_skip_health_check(data, now):
            return

        if await self._step_self_consumption_reserve(data):
            return

        expected_op, expected_reserve, expected_export, expected_grid_charging = (
            self._get_expected_state_for_mode(self._commanded_mode, data)
        )

        # Skip if we don't have expected values
        if not expected_op:
            return

        # For PROACTIVE_EXPORT, use the tracked dynamic reserve
        if (
            self._commanded_mode == BatteryMode.PROACTIVE_EXPORT
            and self._proactive_export_reserve is not None
        ):
            expected_reserve = int(self._proactive_export_reserve)

        # Issue #972: SPIKE_DISCHARGE writes spike_reserve_soc (conservative) or
        # minimum_target_soc, never the hardcoded 10 the expectation carried, so
        # every conservative spike mismatched on each tick and re-issued the
        # transition with a notification every 5 minutes.
        if (
            self._commanded_mode == BatteryMode.SPIKE_DISCHARGE
            and self._spike_discharge_reserve is not None
        ):
            expected_reserve = int(self._spike_discharge_reserve)

        # For GRID_CHARGING, use the tracked clamped reserve
        if self._commanded_mode == BatteryMode.GRID_CHARGING:
            expected_reserve = self._grid_charging_expected_reserve(data)

        # Use quick verification from battery controller
        is_valid = await self._battery_controller.verify_current_state(
            expected_operation_mode=expected_op,
            expected_backup_reserve=expected_reserve,
            expected_export_mode=expected_export,
            expected_grid_charging_allowed=expected_grid_charging,
        )

        if not is_valid:
            # Check if we're in cooldown period
            if (
                self._last_health_correction is not None
                and now - self._last_health_correction < self._MIN_CORRECTION_INTERVAL
            ):
                remaining = (
                    self._MIN_CORRECTION_INTERVAL - (now - self._last_health_correction)
                ).total_seconds()
                _LOGGER.debug(
                    "[HEALTH CHECK] Mismatch detected but correction cooldown active (%.0fs remaining)",
                    remaining,
                )
                return

            # Log the mismatch with detailed diagnostics. Issue #1209: the
            # transition stamp is in-memory and only set by a real mode
            # transition, so None means none since restart, not never.
            last_transition_str = (
                self._last_successful_transition.strftime("%H:%M:%S")
                if self._last_successful_transition
                else "none since restart"
            )
            last_correction_str = (
                self._last_health_correction.strftime("%H:%M:%S")
                if self._last_health_correction
                else "never"
            )
            _LOGGER.warning(
                "[HEALTH CHECK] State mismatch detected for commanded mode %s. "
                "Last successful transition: %s, last correction: %s. Attempting correction...",
                self._commanded_mode.value,
                last_transition_str,
                last_correction_str,
            )

            # Collect mismatch details for intelligent notification filtering
            # Issue #394: Skip notification if only grid_charging flipped (Tesla cloud sync)
            # Issue #1217: read before correcting. Read after, the hardware
            # already matches and the suppression could never trigger.
            grid_charging_entity = self._battery_controller._get_entity_id(  # noqa: SLF001
                "teslemetry_allow_charging_from_grid"
            )
            # #1315: unreadable is a mismatch (None != expected), not "off".
            actual_grid_charging = self._battery_controller._read_switch(  # noqa: SLF001
                grid_charging_entity
            )

            mismatch_details = {
                "operation_mode": data.operation_mode != expected_op,
                "backup_reserve": abs((data.backup_reserve or 0) - expected_reserve)
                >= 1,
                "grid_charging_allowed": actual_grid_charging != expected_grid_charging,
            }

            # Attempt to correct the state
            # Issue #510 slice 1: tag as backstop — a health-check correction is
            # not a decision-token grant, so _last_grant_source would be stale
            # here without an explicit override.
            self._transition_source_override = "backstop"
            try:
                correction_success = await self._execute_mode_transition(
                    data, self._commanded_mode
                )
            finally:
                # try/finally is load-bearing: _record_transition_metrics only
                # runs on success, so a failed correction would otherwise leave
                # the override armed and mislabel the next genuine transition.
                self._transition_source_override = None
            self._last_health_correction = now

            await self._report_correction(correction_success, data, mismatch_details)

    def _warn_reprobe_failed(self) -> None:
        """Warn that a Tesla re-probe failed, unless a manual write cut it short."""
        if not self._recipe_superseded:
            _LOGGER.warning(
                "[TESLA OVERRIDE] Re-probe failed — still yielding control."
            )

    async def _report_correction(
        self,
        success: bool,
        data: CoordinatorData,
        mismatch_details: dict[str, bool],
    ) -> None:
        """Log and notify the outcome of a health-check correction.

        A correction a manual write cut short (Issue #1295) is neither a
        success nor a failure: nothing is logged or sent.
        """
        if self._recipe_superseded:
            return
        if not success:
            # #1315: "Correction applied" would be untrue, so a failed
            # correction gets its own notice naming why (a refused write to an
            # unavailable entity, or a write error). The health check's
            # correction cooldown limits it to one per attempt.
            _LOGGER.error(
                "[HEALTH CHECK] Correction FAILED for mode %s - will retry after cooldown",
                self._commanded_mode.value,
            )
            await self._notification_service.send_health_correction_failed_notification(
                self._commanded_mode,
                data,
                self._battery_controller.last_write_failure,
            )
            return
        _LOGGER.info(
            "[HEALTH CHECK] Correction successful for mode %s",
            self._commanded_mode.value,
        )
        # Send notification about health check correction (may be suppressed)
        await self._notification_service.send_health_correction_notification(
            self._commanded_mode, data, mismatch_details
        )

    @property
    def startup_grace_until(self) -> datetime | None:
        """Return the startup grace period deadline, if active."""
        return self._startup_grace_until

    def set_startup_grace(self, grace_seconds: int = 30) -> None:
        """Set startup grace period to wait for entities to populate."""
        until = dt_util.now() + timedelta(seconds=grace_seconds)
        self._startup_grace_until = until
        # Issue #1318: a deadline of its own, so the listener comes back even if
        # no evaluation gets far enough to clear the grace. Room for the first
        # evaluation after the grace and the readiness confirm window.
        self._listener_quiet_until = until + timedelta(
            seconds=2 * READINESS_LOSS_CONFIRM_SECONDS
        )

    def set_commanded_mode(self, mode: BatteryMode) -> None:
        """Set the commanded mode directly (used by manual button presses).

        This prevents race conditions where the health check might try to
        "correct" the mode after a button press changes hardware state
        but before the next evaluation cycle.

        Args:
            mode: The battery mode to set as commanded.

        """
        self._commanded_mode = mode
        self._mode_inferred_blind = False
        self._manual_mode = mode
        self._mode_desired_since.clear()
        # Issue #966: the user has taken over, so the automation's pending
        # retry is void — otherwise the first automated transition at that
        # mode after re-enabling would be mislabelled retry.
        self._pending_retry_mode = None
        _LOGGER.info(
            "Commanded mode set directly to %s (manual button press)",
            mode.value,
        )

    def invalidate_decision_fingerprint(
        self, reason: str, level: int = logging.INFO
    ) -> None:
        """Force the next evaluation to be an allowed decision (#622 gate replacement).

        Clears the stored decision-context fingerprint so the next evaluation
        sees a "changed" context and may re-select the mode. Used for deliberate
        re-decision points (user config changes, automation re-enable) where the
        plan genuinely needs to take effect now, independent of price movement.

        NOT called by the load-deviation / solar-event reoptimizers: those may
        update the plan but must not grant a mode change (the invariant holds).

        Args:
            reason: Human-readable reason for the invalidation.
            level: Log level for it.

        """
        _LOGGER.log(level, "Decision fingerprint invalidated: %s", reason)
        self._last_evaluated_fingerprint = None
        self._start_gate_refunded = False
        # Cleared with it, or the next grant would be misattributed to the plan
        # ("same base as last time") and restricted to charge modes only.
        self._last_evaluated_base = None
        # Issue #510 slice 1: a transition landing between this invalidation
        # and the next grant must not inherit a now-stale attribution.
        self._last_grant_source = None

    def suppress_next_plan_charge_grant(self, reason: str) -> None:
        """Bar the NEXT evaluation from granting on the plan-charge trigger.

        The contract of ``async_recompute_and_evaluate(invalidate_decision=False)``
        is "may update the plan but must NOT grant a mode change". That path runs
        ``compute_derived_values`` OUT OF LOCK immediately before evaluating, so
        the frozen facade writes ``debug_plan_mode_pending`` and the evaluation
        that follows would read it back with zero lag and grant — a mode change
        caused by a load-deviation reoptimize, which is exactly what the flag
        exists to prevent. The suppression is one-shot and is cleared by the
        evaluation it applies to.
        """
        _LOGGER.debug("Plan-charge grant suppressed for next evaluation: %s", reason)
        self._suppress_plan_charge_grant = True

    @property
    def in_mode_transition(self) -> bool:
        """Check if currently in a mode transition."""
        return self._in_mode_transition

    @asynccontextmanager
    async def manual_mode_write(self) -> AsyncIterator[None]:
        """Serialise a manual battery write with evaluations (Issue #1295).

        Cancels an automated recipe in flight, then takes the lock evaluations
        hold, so the two never interleave and the operator's write is the last
        one on the hardware. Also marks the write in flight (Issue #1160):
        set_commanded_mode runs only after the write lands, so without the flag
        the grid-charging listener reverts the write's own switch-on against
        the old commanded mode.
        """
        self._manual_waiters += 1
        try:
            task = self._transition_task
            if task is not None and not task.done():
                # Issue #1295: do not queue behind a recipe that would then
                # finish on top of the operator's write. Cancel it, then write.
                self._cancelled_for_manual = task
                task.cancel()
            async with self._evaluate_lock:
                self._in_mode_transition = True
                try:
                    yield
                finally:
                    self._in_mode_transition = False
        finally:
            self._manual_waiters -= 1

    def stop(self) -> None:
        """Refuse all further work on this instance (Issue #1149).

        Called on unload, after which a new coordinator and state machine
        command the same battery. Anything that has not started yet does not
        start, and an evaluation already in flight is cancelled at its next
        await, so it issues no further write (Issue #1152). That can leave a
        transition half-applied; the new instance's health check corrects it.
        Unload does not wait for the cancelled evaluation to unwind.
        """
        self._stopped = True
        if self._evaluation_task is not None:
            self._evaluation_task.cancel()

    def start_grid_charging_listener(self, hass: Any) -> None:
        """Register a state-change listener on the grid_charging switch.

        The listener corrects the switch immediately when Teslemetry's hourly
        cloud sync re-enables grid charging while LocalShift expects it off.
        Issue #1208: it has its own short guard rather than the health
        check's cooldown; see ``_reactive_correct_grid_charging``.
        """
        if self._grid_charging_listener is not None:
            return

        entity_id = self._battery_controller._get_entity_id(  # noqa: SLF001
            "teslemetry_allow_charging_from_grid"
        )

        @callback
        def _on_grid_charging_state_change(event: Event) -> None:
            new_state = event.data.get("new_state")
            if new_state is None or new_state.state not in ("on", "off"):
                return
            self._track_unattended_grid_charging(hass, new_state.state)
            # Only react to the switch turning ON (reversion)
            if new_state.state != "on":
                return
            # Issue #1160: the event context identifies the writer.
            old_state = event.data.get("old_state")
            _LOGGER.info(
                "[GRID CHARGING LISTENER] Switch turned on: context_id=%s "
                "parent_id=%s user_id=%s old_state=%s in_transition=%s "
                "commanded_mode=%s",
                event.context.id,
                event.context.parent_id,
                event.context.user_id,
                old_state.state if old_state is not None else None,
                self._in_mode_transition,
                self._commanded_mode.value,
            )
            # Issue #1160: mid-transition this is LocalShift's own write;
            # _commanded_mode is only updated once every write has landed.
            if self._in_mode_transition:
                return
            hass.async_create_task(
                self._reactive_correct_grid_charging(hass, entity_id)
            )

        self._grid_charging_listener = async_track_state_change_event(
            hass, [entity_id], _on_grid_charging_state_change
        )
        _LOGGER.debug("Registered grid_charging state listener on %s (#491)", entity_id)
        # Issue #1211: already on at startup starts the timer now.
        current = hass.states.get(entity_id)
        if current is not None:
            self._track_unattended_grid_charging(hass, current.state)

    def _track_unattended_grid_charging(self, hass: Any, state: str) -> None:
        """Run the 15-minute unattended-charging timer off the listener's events.

        Issue #1211: only a real on/off moves the episode. The listener drops
        unavailable/unknown before it gets here, so a blip neither restarts
        the timer nor re-arms an alert that already fired.
        """
        if state == "off":
            self._cancel_unattended_timer()
            self._unattended_alerted = False
        elif (
            state == "on"
            and self._unattended_timer is None
            and not self._unattended_alerted
        ):
            self._arm_unattended_timer(hass)

    def _arm_unattended_timer(self, hass: Any) -> None:
        @callback
        def _check(_now: datetime) -> None:
            self._unattended_timer = None
            if self._stopped:
                return
            if self._get_switch_state("automation_enabled") and not (
                self._get_switch_state("dry_run") or self.is_tesla_override_active()
            ):
                # In control, and still on: look again in case control is lost.
                self._arm_unattended_timer(hass)
                return
            self._unattended_alerted = True
            hass.async_create_task(
                self._notification_service.send_grid_charging_unattended_notification()
            )

        self._unattended_timer = async_call_later(
            hass, GRID_CHARGING_UNATTENDED_ALERT_SECONDS, _check
        )

    def _cancel_unattended_timer(self) -> None:
        if self._unattended_timer is not None:
            self._unattended_timer()
            self._unattended_timer = None

    def stop_grid_charging_listener(self) -> None:
        """Unregister the reactive grid_charging state listener."""
        self._cancel_unattended_timer()
        if self._grid_charging_recheck is not None:
            self._grid_charging_recheck()
            self._grid_charging_recheck = None
        if self._grid_charging_listener is not None:
            self._grid_charging_listener()
            self._grid_charging_listener = None
            _LOGGER.debug("Unregistered grid_charging state listener (#491)")

    def _grid_charging_defended_mode(self) -> BatteryMode | None:
        """Return the mode whose grid charging the listener corrects, else None.

        Issue #1216: under automation that is the commanded mode when it never
        charges from the grid. In MANUAL (a manual pick turns automation off)
        it is the picked mode on the same terms, so a self-consumption or
        export pick still means "never charge from the grid"; a manual
        grid-charging or boost pick is left alone. After a restart nothing was
        picked in memory, so the persisted pick on the battery-mode select
        stands in (self consumption when none was ever saved).

        Under automation the mode may not be established yet after a restart
        (Issue #1318): see _listener_may_wait.
        """
        mode = self._commanded_mode
        # Automation saved off means the pick rules even while the commanded
        # mode has not reached MANUAL yet (startup grace after a restart).
        if mode == BatteryMode.MANUAL or not self._get_switch_state(
            "automation_enabled"
        ):
            mode = self._manual_mode
            if mode is None:
                try:
                    mode = BatteryMode(
                        self._get_option(
                            "manual_battery_mode", BatteryMode.SELF_CONSUMPTION.value
                        )
                    )
                except ValueError:
                    return None
        elif self._mode_unestablished():
            if self._listener_may_wait():
                return None
            if self._readiness_hardware_unverified:
                # The commanded mode is only what the hardware was found doing.
                mode = BatteryMode.SELF_CONSUMPTION
        return mode if mode in _GRID_CHARGING_DEFENDED_MODES else None

    def _mode_unestablished(self) -> bool:
        """Whether no evaluation on usable inputs has set the mode since start."""
        return (
            self._startup_grace_until is not None or self._readiness_hardware_unverified
        )

    def _listener_may_wait(self) -> bool:
        """Whether a running grid charge may be left for the first decision.

        Only for a bounded time (Issue #1318): not past the deadline, not once
        the readiness fallback is due, and never inside the demand window.
        """
        until = self._listener_quiet_until
        return (
            until is not None
            and dt_util.now() < until
            and not self._readiness_fallback_done
            and not self._in_demand_window()
        )

    def _in_demand_window(self) -> bool:
        """The configured clock window, or the flag the last plan carried."""

        def _option(key: str, default: str) -> time:
            value = dt_util.parse_time(str(self._get_option(key, default)))
            return value or time.fromisoformat(default)

        start = _option(CONF_DEMAND_WINDOW_START, DEFAULT_DEMAND_WINDOW_START)
        end = _option(CONF_DEMAND_WINDOW_END, DEFAULT_DEMAND_WINDOW_END)
        return self._flagged_demand_window or start <= dt_util.now().time() < end

    async def _reactive_correct_grid_charging(self, hass: Any, entity_id: str) -> None:
        """Turn off grid_charging when it was re-enabled unexpectedly.

        Issue #1208: not gated by the health check's cooldown, which dropped
        the second flip of a pair, and it does not stamp that cooldown either,
        so the health check keeps correcting mode and reserve drift on its own
        cadence. A flip inside the listener's own guard is re-checked once
        when the guard expires; the guard doubles while the switch keeps
        reverting, up to the health check's cooldown (see
        ``_advance_listener_guard``). Skips when a Tesla override is active,
        in dry run, or while a write is in flight (#1160).
        """
        now = dt_util.now()
        if self._get_switch_state("dry_run"):
            return
        if self._in_mode_transition:
            self._recheck_while_unestablished(hass, entity_id)
            return
        if self.is_tesla_override_active():
            _LOGGER.debug("[GRID CHARGING LISTENER] Skipping — Tesla override active")
            self._recheck_while_unestablished(hass, entity_id)
            return
        defended_mode = self._grid_charging_defended_mode()
        if defended_mode is None:
            self._recheck_while_unestablished(hass, entity_id)
            return
        last = self._last_listener_correction
        guard = timedelta(seconds=self._listener_guard_seconds)
        if last is not None and now - last < guard:
            self._schedule_grid_charging_recheck(
                hass, entity_id, (guard - (now - last)).total_seconds()
            )
            return
        self._advance_listener_guard(now)

        _LOGGER.warning(
            "[GRID CHARGING LISTENER] Grid charging re-enabled while in "
            "mode %s — correcting immediately",
            defended_mode.value,
        )
        if self._stopped:  # Issue #1149: unloaded since this was queued
            return
        try:
            await call_service_bounded(
                hass, "switch", "turn_off", {"entity_id": entity_id}
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error(
                "[GRID CHARGING LISTENER] Failed to correct grid_charging: %s",
                exc,
                exc_info=True,
            )
        self._last_listener_correction = now

    def _recheck_while_unestablished(self, hass: Any, entity_id: str) -> None:
        """Look again at an "on" left alone before the mode is established.

        Issue #1318: it is reported once, so without this it is never revisited.
        """
        if self._get_switch_state("automation_enabled") and self._mode_unestablished():
            self._schedule_grid_charging_recheck(
                hass, entity_id, GRID_CHARGING_LISTENER_MIN_INTERVAL_SECONDS
            )

    def _advance_listener_guard(self, now: datetime) -> None:
        """Back the listener's guard off while grid charging keeps reverting.

        Review on #1230: a Powerwall that turns the switch straight back on
        would otherwise be corrected every minute indefinitely. A reversion
        within the reset window of the last correction doubles the guard, up
        to the health check's correction cooldown; one that comes after a
        correction held for the whole window resets it. Only reaching the cap
        is a sustained bounce worth a WARNING (once per episode); the hourly
        cloud pair (#1208) doubles the guard once and logs at DEBUG.
        """
        last = self._last_listener_correction
        reset = timedelta(seconds=GRID_CHARGING_LISTENER_BACKOFF_RESET_SECONDS)
        if last is None or now - last >= reset:
            self._listener_guard_seconds = GRID_CHARGING_LISTENER_MIN_INTERVAL_SECONDS
            return
        previous = self._listener_guard_seconds
        self._listener_guard_seconds = min(
            previous * 2, GRID_CHARGING_LISTENER_MAX_INTERVAL_SECONDS
        )
        if self._listener_guard_seconds == previous:
            return
        if self._listener_guard_seconds < GRID_CHARGING_LISTENER_MAX_INTERVAL_SECONDS:
            _LOGGER.debug(
                "[GRID CHARGING LISTENER] Reverted again; re-check guard now %ds",
                self._listener_guard_seconds,
            )
            return
        _LOGGER.warning(
            "[GRID CHARGING LISTENER] Grid charging keeps reverting; "
            "backed off to one correction every %ds until a correction "
            "holds for %ds",
            GRID_CHARGING_LISTENER_MAX_INTERVAL_SECONDS,
            GRID_CHARGING_LISTENER_BACKOFF_RESET_SECONDS,
        )

    def _schedule_grid_charging_recheck(
        self, hass: Any, entity_id: str, delay: float
    ) -> None:
        """Re-check the switch once the listener's guard expires (#1208)."""
        if self._grid_charging_recheck is not None:
            return
        _LOGGER.debug("[GRID CHARGING LISTENER] Re-checking in %.0fs", delay)

        @callback
        def _recheck(_now: datetime) -> None:
            self._grid_charging_recheck = None
            if self._battery_controller._read_bool(entity_id):  # noqa: SLF001
                hass.async_create_task(
                    self._reactive_correct_grid_charging(hass, entity_id)
                )

        self._grid_charging_recheck = async_call_later(hass, delay, _recheck)
