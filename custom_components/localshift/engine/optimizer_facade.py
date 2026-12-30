"""Optimizer facade for DP planner/runner orchestration."""

from __future__ import annotations

import dataclasses
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from ..const import (
    CONF_PLANNER_KNOWS_CURRENT_MODE,
    SWITCH_DEFAULTS,
    SWITCH_PLANNER_KNOWS_CURRENT_MODE,
)
from ..const import BatteryMode as _BatteryMode
from ..coordinator.data import CoordinatorData
from ..forecast.solar import get_solar_for_slot_by_interval
from ..utils.entity_configs import stale_battery_inputs
from .booked_load import (
    active_loads,
    booked_load_capture,
    with_booked_load,
)
from .core import DPPlanner
from .optimizer_runner import (
    OptimizerSafetyGate,
    _build_optimizer_config,
    _build_summary,
    _current_slot_debug_info,
    _derive_runtime_apply_plan,
    _find_current_slot_index,
    _normalize_initial_soc,
    _serialize_decision,
    _serialize_result,
)
from .outcomes import LEGACY_MODE_TO_ACTION
from .slots import SlotBuilder
from .tesla_hold import TeslaHoldDetector
from .types import OptimizerInputs, PlannerAction

_LOGGER = logging.getLogger(__name__)

# Format string of the warning ``run_inline`` logs when it swallows an exception.
# Named because the test suite's swallowed-failure tripwire (tests/swallow_tripwire.py)
# matches on it: a cycle that lands here has no plan, and nothing else fails.
INLINE_OPTIMIZER_FAILED_MSG = "Inline DP optimizer failed (non-blocking): %s"

# Projected DW-entry shortfall (%-points) above which the execution backstop takes
# over from the token-gated commit path (2026-07-27 incident). Deliberately NOT a
# config entity: this is a failure detector, not a tuning knob — it only fires when
# the plan already wants a pre-DW charge that the decision token never sampled.
PRECHARGE_BACKSTOP_SHORTFALL_PCT = 5.0

# FLOOR on the extra runway slack (minutes) required to RELEASE the runway backstop once
# it is holding, on top of ``precharge_runway_margin_min``. Without a band the arm sits
# exactly on its own threshold: boost charging holds slack roughly constant (the gap
# closes at the same rate the runway shortens), so slack hovers at the margin and the arm
# chatters on/off every cycle.
#
# A floor, not the band itself: the published slack is quantized to slot 0's width, so the
# effective band is ``max(this, precharge_runway_quantum_min)`` — see
# ``_runway_slack_below_margin``. 10 minutes clears a 5-minute slot 0; nothing about it
# clears a 30-minute one, which is what the horizon opens with when there is no 5-minute
# Amber data.
PRECHARGE_RUNWAY_HYSTERESIS_MIN = 10.0

# Modes that constitute "the battery is being charged from the grid". Mirrors
# ``state.machine._CHARGE_MODES``; a decision token granted purely because the plan
# wanted to START charging may commit one of these and nothing else.
_CHARGE_MODES = (_BatteryMode.GRID_CHARGING, _BatteryMode.BOOST_CHARGING)
_CHARGE_MODE_VALUES = frozenset(m.value for m in _CHARGE_MODES)

# Issue #1282: modes in which LocalShift expects the battery to take surplus
# solar. Only there can an idle battery while exporting be Tesla's hold; in
# PROACTIVE_EXPORT, HOLD, DEMAND_BLOCK and the rest LocalShift asked for it.
_HOLD_OBSERVABLE_MODES = frozenset({
    _BatteryMode.SELF_CONSUMPTION,
    _BatteryMode.GRID_CHARGING,
    _BatteryMode.BOOST_CHARGING,
})

# How long after the first plan an unread SOC is expected rather than a failure
# (#1143): the SOC entity is routinely not loaded for the first second or two of a
# start. Matches the coordinator's 30-second startup grace (#551). Past it, an
# invalid SOC warns on every skipped plan as before.
_STARTUP_SOC_GRACE = timedelta(seconds=30)


def _current_action(
    data: CoordinatorData, config_options: dict[str, Any]
) -> PlannerAction | None:
    """The commanded mode as a planner action, for the slot-0 switching penalty.

    Issue #1158. Only while switch.localshift_planner_knows_current_mode is on;
    off (the default), the planner is told nothing and slot 0 carries no
    switching penalty, as before. A mode with no planner action (manual,
    demand block) is None too.
    """
    if not config_options.get(
        CONF_PLANNER_KNOWS_CURRENT_MODE,
        SWITCH_DEFAULTS[SWITCH_PLANNER_KNOWS_CURRENT_MODE],
    ):
        return None
    return LEGACY_MODE_TO_ACTION.get(data.active_mode)


class OptimizerFacade:
    """Facade that runs the DP optimizer and writes results to CoordinatorData."""

    def __init__(
        self,
        planner: DPPlanner | None = None,
        slot_builder_cls: type[Any] = SlotBuilder,
    ) -> None:
        """Initialize the optimizer facade.

        Args:
            planner: Optional DP planner instance (defaults to new DPPlanner).
            slot_builder_cls: Slot builder class for creating time slots.

        """
        self._planner = planner or DPPlanner()
        # The latest planning inputs before any booked load is laid on (#1238).
        self.booking_base: OptimizerInputs | None = None
        self.booking_base_at: datetime | None = None
        self._slot_builder_cls = slot_builder_cls
        self._solar_accuracy_tracker: Any = None
        # True while a forced BOOST from the pre-charge execution backstop is the
        # committed mode. The backstop commits OUTSIDE a fingerprint change, which
        # breaks the property every other commit has — that a change of mode implies
        # the decision context just moved, so another change is imminent. Without
        # this latch a forced boost can outlive its own conditions indefinitely on a
        # flat-price stretch or a stuck price sensor. See _release_backstop_hold.
        # Shared by both forcing arms (#901's floor-gated backstop and the runway arm)
        # — one latch, one MODE-release path (see _release_backstop_hold).
        self._backstop_holding: bool = False
        # The runway arm's OWN hold state, deliberately NOT the shared latch. Hysteresis
        # is release hysteresis: it may only widen the threshold of an arm that is
        # already holding. Reading _backstop_holding here would let a hold opened by
        # #901 widen the runway arm's *arming* threshold by
        # PRECHARGE_RUNWAY_HYSTERESIS_MIN, so a cycle in which #901 fired first would
        # force a grid charge at a slack this arm's own threshold says to ignore.
        # It also survives a transient block (price ceiling, unavailable prices, the
        # other arm's eligibility flag flickering) so a one-cycle blip cannot silently
        # reset the band to narrow — the failure the band exists to prevent.
        self._runway_holding: bool = False
        # Issue #1282: Tesla's midday charge hold, and the latch for the solar-only
        # nudge that releases it. The nudge latch keeps the boost committed once the
        # charge it starts has moved SOC off the hold plateau (which ends the hold).
        self._tesla_hold = TeslaHoldDetector()
        self._nudge_holding: bool = False
        # A nudge ends for good: it re-latches only through a fresh hold detection
        # (the detector letting go first), never from the same hold.
        self._nudge_spent: bool = False
        # A planned charge won a blind cycle: keep yielding to the plan while it
        # keeps charging, so slack flickering None/number cannot flap the mode.
        self._plan_won: bool = False
        self._last_hold_branch: str | None = None
        self._pending_hold_branch: str | None = None
        self._pending_hold_cycles: int = 0
        # This cycle the latched nudge stood aside for the plan: its release commit
        # is the plan winning, not a backstop release (decision-log source).
        self._yielded_to_plan: bool = False
        # When run_inline first ran, for _STARTUP_SOC_GRACE.
        self._first_run_at: datetime | None = None

    @property
    def planner(self) -> DPPlanner:
        return self._planner

    def set_solar_accuracy_tracker(self, tracker: Any) -> None:
        """Set the solar accuracy tracker for bias correction."""
        self._solar_accuracy_tracker = tracker

    def _record_forecasts_for_slots(
        self,
        slots: list[Any],
        weather_condition: str,
        is_boost: bool = False,
        all_solcast: list[Any] | None = None,
    ) -> None:
        """Record solar forecasts for accuracy tracking.

        Args:
            slots: List of time slots with solar forecast data.
            weather_condition: Current weather condition for tracking.
            all_solcast: Raw Solcast entries, used to capture the pure-P10
                energy for each period (issue #916 over-forecast learning).

        """
        if self._solar_accuracy_tracker is None:
            return

        recorded = 0
        for slot in slots:
            # Only 30-min slots represent a full accuracy period. The hybrid
            # schedule's near-term 5-min slots can land on a :00/:30 boundary
            # and would otherwise overwrite the pending with ~5 minutes of
            # forecast energy — compared against a 30-min actual, that reads
            # as a systematic ~6x under-forecast.
            if getattr(slot, "slot_interval_minutes", 30) != 30:
                continue
            period_start = datetime.fromisoformat(slot.timestamp_iso)
            if not self._is_backfillable_period_start(period_start):
                continue

            # Issue #1299: grade Solcast's own median, not slot.solar_kwh, which
            # build_slots has already blended toward P10 by the confidence the
            # tracker's accuracy sets. Grading the blend made the discount
            # grade itself and latch the ceiling low. Without Solcast entries
            # (tests, no data) the slot value is all there is.
            forecast_kwh = (
                get_solar_for_slot_by_interval(
                    all_solcast, period_start, 30, confidence=1.0
                )
                if all_solcast
                else slot.solar_kwh
            )
            forecast_p10_kwh = (
                get_solar_for_slot_by_interval(
                    all_solcast, period_start, 30, confidence=0.0
                )
                if all_solcast
                else 0.0
            )
            self._solar_accuracy_tracker.record_forecast(
                period_start=period_start,
                forecast_kwh=forecast_kwh,
                weather_condition=weather_condition,
                is_boost=is_boost,
                forecast_p10_kwh=forecast_p10_kwh,
            )
            recorded += 1

        if recorded > 0:
            _LOGGER.debug("Recorded %d solar forecasts for accuracy tracking", recorded)

    def _apply_bias_correction_to_slots(
        self, slots: list[Any], weather_condition: str
    ) -> None:
        """Apply bias correction to solar forecasts based on historical accuracy.

        Args:
            slots: List of time slots to correct.
            weather_condition: Current weather condition for bias lookup.

        """
        if self._solar_accuracy_tracker is None:
            return

        corrected = 0
        for slot in slots:
            slot_dt = datetime.fromisoformat(slot.timestamp_iso)
            time_of_day = self._get_time_of_day(slot_dt)
            season = self._get_season(slot_dt)
            original = slot.solar_kwh
            slot.solar_kwh = self._solar_accuracy_tracker.apply_bias_correction(
                slot.solar_kwh,
                time_of_day,
                weather_condition,
                season,
            )
            if abs(slot.solar_kwh - original) > 0.001:
                corrected += 1

        if corrected > 0:
            _LOGGER.info(
                "Applied solar bias correction for weather=%s to %d slots",
                weather_condition,
                corrected,
            )

    def _apply_cloud_scale_factor_to_slots(
        self, slots: list[Any], data: CoordinatorData, now_dt: datetime
    ) -> None:
        scale_factor = getattr(data, "cloud_event_solar_scale_factor", None)
        if scale_factor is None:
            return

        window_end = now_dt + timedelta(minutes=30)
        applied = 0
        for slot in slots:
            slot_dt = datetime.fromisoformat(slot.timestamp_iso)
            slot_end = slot_dt + timedelta(
                minutes=getattr(slot, "slot_interval_minutes", 30)
            )
            if slot_dt >= window_end or slot_end <= now_dt:
                continue
            slot.solar_kwh *= scale_factor
            applied += 1

        if applied > 0:
            _LOGGER.info(
                "Applied cloud event scale factor %.3f to %d slots",
                scale_factor,
                applied,
            )

    @staticmethod
    def _is_backfillable_period_start(period_start: datetime) -> bool:
        return period_start.minute in (0, 30)

    @staticmethod
    def _get_time_of_day(dt: datetime) -> str:
        if 6 <= dt.hour < 12:
            return "morning"
        if 12 <= dt.hour < 18:
            return "afternoon"
        if 18 <= dt.hour < 21:
            return "evening"
        return "night"

    @staticmethod
    def _get_season(dt: datetime) -> str:
        if dt.month in (12, 1, 2):
            return "summer"
        if dt.month in (3, 4, 5):
            return "autumn"
        if dt.month in (6, 7, 8):
            return "winter"
        return "spring"

    def run_inline(
        self, data: CoordinatorData, now_dt: Any, config_options: dict[str, Any]
    ) -> None:
        """Run DP optimizer inline so active_mode has no cycle lag."""
        if self._first_run_at is None:
            self._first_run_at = now_dt or dt_util.now()
        # A cycle that returns early must not leave the last cycle's booked load
        # looking like what the planner was handed (#1257).
        data.booked_load_capture = None
        try:
            ha_timezone = config_options.get("ha_timezone") or (
                str(dt_util.DEFAULT_TIME_ZONE)
                if dt_util.DEFAULT_TIME_ZONE
                else "Australia/Sydney"
            )
            slot_builder = self._slot_builder_cls(
                config_options=config_options,
                ha_timezone=ha_timezone,
                solar_accuracy_tracker=self._solar_accuracy_tracker,
            )
            slots, slot_metadata = slot_builder.build_slots(data, now_dt=now_dt)

            weather_condition = getattr(data, "weather_condition", None) or "unknown"
            self._record_forecasts_for_slots(
                slots,
                weather_condition,
                is_boost=getattr(data, "boost_charge_active", False),
                all_solcast=getattr(slot_metadata, "all_solcast", None),
            )
            self._apply_bias_correction_to_slots(slots, weather_condition)
            self._apply_cloud_scale_factor_to_slots(slots, data, now_dt)

            if not slots:
                _LOGGER.warning("DP optimizer: no slots available, skipping")
                self._mark_mode_debug_fallback(data)
                # Issue #956: an empty build is the WORST case the tracker
                # exists to catch -- the configured forecast source produced
                # nothing covering "now" at all, so _ensure_current_slot_coverage
                # never even ran to insert a synthetic slot. Record it as a
                # (non-covering) sample rather than skipping recording, or a
                # total forecast-source outage would never trip the rate,
                # never satisfy needs_startup_warning, and never degrade.
                data.synthetic_slot_health.record(True, now_dt or dt_util.now())
                return

            # Issue #956: sample the synthetic-slot-0 rate on every successful
            # build too, so the denominator covers every evaluation that
            # reached a price_source decision -- synthetic, real, or (above)
            # none at all.
            slot0_price_source = getattr(slot_metadata, "slot0_price_source", "unknown")
            data.synthetic_slot_health.record(
                slot0_price_source == "synthetic", now_dt or dt_util.now()
            )

            optimizer_config = _build_optimizer_config(data, config_options)

            initial_soc, soc_info = _normalize_initial_soc(data.soc, optimizer_config)
            if initial_soc is None:
                at_startup = (
                    self._first_run_at is not None
                    and (now_dt or dt_util.now()) - self._first_run_at
                    < _STARTUP_SOC_GRACE
                )
                _LOGGER.log(
                    logging.INFO if at_startup else logging.WARNING,
                    "DP optimizer: invalid SOC %s, skipping",
                    soc_info.get("error"),
                )
                self._mark_mode_debug_fallback(data)
                return

            cycle_id = uuid.uuid4().hex[:12]
            booked_slots = with_booked_load(
                slots, active_loads(getattr(data, "load_bookings", None))
            )
            data.booked_load_capture = booked_load_capture(
                getattr(data, "load_bookings", None)
            )
            # Read before _assign_active_mode below replaces the commanded mode.
            current_action = _current_action(data, config_options)
            inputs = OptimizerInputs(
                cycle_id=cycle_id,
                initial_soc_pct=initial_soc,
                # Booked loads (#1238) are known extra consumption; with none,
                # these are the very slots the builder made.
                slots=booked_slots,
                config=optimizer_config,
                current_action=current_action,
                all_solcast=slot_metadata.all_solcast,
                solcast_analysis_today=getattr(data, "solcast_analysis_today", None),
                solcast_analysis_tomorrow=getattr(
                    data, "solcast_analysis_tomorrow", None
                ),
                solar_absent_confidence=getattr(data, "solar_absent_confidence", 1.0),
                solar_accuracy_tracker=self._solar_accuracy_tracker,
                negative_fit_window_open=data.negative_fit_window_open,
                # Direct attribute access, not getattr: a renamed field or an
                # injected slot builder returning other metadata must fail
                # loudly, not switch the next-window tail off with every test
                # still green (issue #1033; the #959 shape).
                next_demand_window_gap_min=slot_metadata.next_demand_window_gap_min,
                minutes_since_window_end=getattr(
                    slot_metadata, "minutes_since_window_end", None
                ),
            )
            self.booking_base = dataclasses.replace(inputs, slots=slots)
            self.booking_base_at = now_dt or dt_util.now()
            result = self._planner.plan(inputs)

            # Issue #1103: carry the window's open/closed state to the next
            # cycle. A failed solve says nothing about the window, so it leaves
            # the carried state alone.
            if result.success:
                data.negative_fit_window_open = result.negative_fit_window_open

            self._write_optimizer_fields(
                data,
                result,
                slot_metadata,
                config_options,
                cycle_id,
                soc_info,
                optimizer_config,
            )

            self._assign_active_mode(data, result, optimizer_config, config_options)

            # Logged AFTER _assign_active_mode, not before: the line reports
            # optimizer_precharge_backstop_active, which _assign_active_mode is what
            # sets. Logging first reported the PREVIOUS cycle's backstop state on
            # every line — in a change whose whole purpose is making the next miss
            # reconstructable from the log alone.
            self._log_precharge_decision(data, result, initial_soc, optimizer_config)

            # Run shadow optimizer for comparison if enabled
            self._run_shadow_comparison(
                data, now_dt, config_options, slot_metadata, current_action
            )

        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(INLINE_OPTIMIZER_FAILED_MSG, exc, exc_info=True)
            self._mark_mode_debug_fallback(data)

    @staticmethod
    def _spike_export_summary(
        result: Any, optimizer_config: Any | None, slot0_price: dict[str, Any]
    ) -> dict[str, Any]:
        """Slot 0's spike-export verdict, for the sensor and the state machine.

        Issue #1120. ``rebuy_price`` is what the export was judged against and
        ``min_sell`` the sell price it had to reach, so a spike export (or a
        spike that was not exported) can be explained afterwards.

        ``skip_debounce`` tells the state machine this export start is a genuine
        spike on a CONFIRMED price and need not wait out the 2-minute export
        debounce. An estimate, or a price with no confirmation flag at all,
        never sets it. Nor does anything while the rule is switched off
        (``enabled`` False, ``switch.localshift_spike_discharge_enabled``):
        the verdict is then never ``admitted``, in either optimisation mode.
        """
        verdict = getattr(optimizer_config, "spike_export_now", None)
        summary: dict[str, Any] = dict(verdict) if isinstance(verdict, dict) else {}
        admitted = summary.get("admitted") is True
        decisions = getattr(result, "decisions", None) or []
        exporting = bool(
            admitted
            and decisions
            and decisions[0].action == PlannerAction.EXPORT_PROACTIVE
        )
        summary["enabled"] = bool(
            getattr(optimizer_config, "spike_export_enabled", True)
        )
        summary["admitted"] = admitted
        summary["exporting"] = exporting
        summary["skip_debounce"] = bool(
            exporting and slot0_price.get("sell_estimate") is False
        )
        return summary

    def _write_optimizer_fields(
        self,
        data: CoordinatorData,
        result: Any,
        slot_metadata: Any,
        config_options: dict[str, Any],
        cycle_id: str,
        initial_soc_info: dict[str, Any] | None = None,
        optimizer_config: Any | None = None,
    ) -> None:
        """Write optimizer results to coordinator data fields.

        Args:
            data: Coordinator data to update.
            result: Optimizer result object.
            slot_metadata: Metadata about the time slots.
            config_options: Configuration options dictionary.
            cycle_id: Unique identifier for this optimization cycle.
            initial_soc_info: SOC-normalization diagnostics from
                ``_normalize_initial_soc``. Threaded through so the summary's
                ``initial_soc_pct`` is populated on the live path (previously
                dropped — it read null while ``dw_entry_soc_pct`` was set).
            optimizer_config: The solved ``OptimizerConfig``. Threaded through for the
                same reason: the runway telemetry the DP writes onto it has no other
                route to the summary sensor. Optional so the batch/test callers that
                only need the result-derived fields are unaffected.

        """
        data.optimizer_result = _serialize_result(result)
        data.optimizer_decisions = [_serialize_decision(d) for d in result.decisions]
        data.optimizer_summary = _build_summary(
            result=result,
            cycle_id=cycle_id,
            cycle_timestamp_iso=dt_util.utcnow().isoformat(),
            parity_info=slot_metadata.to_parity_dict(),
            config_options=config_options,
            initial_soc_info=initial_soc_info,
        )

        # #1276: ``success`` only says the solver finished. When the integration
        # feeding the battery inputs has stopped reporting, the plan rests on
        # frozen values, so say so beside it.
        stale_inputs = stale_battery_inputs(data.entity_health)
        # Written only when something is stale, so a healthy run's summary (and
        # the replay baseline) is unchanged.
        if stale_inputs:
            data.optimizer_summary["stale_inputs"] = stale_inputs
            data.optimizer_summary["degraded"] = True

        # Actual DW-entry telemetry (2026-07-27). Injected here rather than inside
        # ``_build_summary`` because that is a pure result→dict function shared with
        # the batch/test path and has no coordinator handle. The CoordinatorData
        # fields remain the single source of truth; the summary only mirrors them so
        # the projected and actual DW-entry SOC sit side by side in one payload.
        dw_entry_actual_at = getattr(data, "dw_entry_actual_at", None)
        dw_entry_actual_date = getattr(data, "dw_entry_actual_date", None)
        data.optimizer_summary["dw_entry_actual_soc_pct"] = getattr(
            data, "dw_entry_actual_soc_pct", None
        )
        data.optimizer_summary["dw_entry_actual_at"] = (
            dw_entry_actual_at.isoformat() if dw_entry_actual_at is not None else None
        )
        data.optimizer_summary["dw_entry_actual_shortfall_pct"] = getattr(
            data, "dw_entry_actual_shortfall_pct", None
        )
        data.optimizer_summary["dw_entry_actual_target_pct"] = getattr(
            data, "dw_entry_actual_target_pct", None
        )
        data.optimizer_summary["dw_entry_actual_date"] = (
            dw_entry_actual_date.isoformat()
            if dw_entry_actual_date is not None
            else None
        )

        # Runway telemetry (2026-07-28). Injected here for the same reason as the block
        # above: these are solver-derived OptimizerConfig fields and ``_build_summary``
        # is a pure result→dict function with no config handle, so without this the
        # sensor's ``precharge_runway_slack_min`` / ``hard_floor_suppressed_by_solar``
        # attributes read null/false forever — including on the cycle the runway arm
        # force-commits BOOST and logs the slack as its reason. The operator needs to be
        # able to watch slack degrade toward the margin; that is the whole point of
        # publishing it.
        data.optimizer_summary["precharge_runway_slack_min"] = getattr(
            optimizer_config, "precharge_runway_slack_min", None
        )
        # Issue #1282: how long a solar-only top-up can still wait (None: solar
        # alone is not known to reach target, so the grid stays available).
        data.optimizer_summary["solar_topup_slack_min"] = getattr(
            optimizer_config, "solar_topup_slack_min", None
        )
        # Load-sized export floor: published for the operator and for the state
        # machine, whose PROACTIVE_EXPORT reserve must stop where the plan does.
        export_floor_pct = float(getattr(optimizer_config, "export_floor_pct_now", 0.0))
        data.planner_export_floor_pct = export_floor_pct
        data.planner_discharge_floor_pct = getattr(
            optimizer_config, "discharge_floor_pct", None
        )
        data.optimizer_summary["export_floor_pct"] = round(export_floor_pct, 1)
        data.optimizer_summary["hard_floor_suppressed_by_solar"] = bool(
            getattr(optimizer_config, "hard_floor_suppressed_by_solar", False)
        )
        data.optimizer_summary["precharge_runway_margin_min"] = getattr(
            optimizer_config, "precharge_runway_margin_min", None
        )

        # Issue #1119: what slot 0 was priced on -- the price, where it came
        # from, and whether Amber had confirmed it -- so a plan that commits on
        # a wrong or unconfirmed price is visible on the sensor, not inferred.
        slot0_price = getattr(slot_metadata, "slot0_price", None)
        data.optimizer_summary["slot0_price"] = (
            dict(slot0_price) if isinstance(slot0_price, dict) else {}
        )

        data.optimizer_summary["spike_export"] = self._spike_export_summary(
            result, optimizer_config, data.optimizer_summary["slot0_price"]
        )

        data.forecast_horizon_hours = slot_metadata.horizon_hours

        data.solar_can_reach_target = result.can_solar_reach_target
        allow_dw_under_target = config_options.get("allow_dw_entry_under_target", False)
        data.solar_can_reach_target_in_dw = (
            result.can_solar_reach_target_in_dw if allow_dw_under_target else False
        )

    def _log_precharge_decision(
        self,
        data: CoordinatorData,
        result: Any,
        initial_soc: float,
        optimizer_config: Any,
    ) -> None:
        """Emit one diagnostic line per cycle describing the pre-charge decision.

        Restores observability after the 2026-06-30 silent miss (battery entered
        the demand window at ~10% while the summary reported a healthy DW-entry
        SOC). Logs the SOC the planner actually used, the target, the planned
        DW-entry/peak SOC, and whether/when a grid charge is scheduled — so a
        future miss is diagnosable from the log alone. Never raises.

        Carries ``dw_entry_actual`` (2026-07-27) alongside the projection: the
        projected ``dw_entry_soc_pct`` rolls over to tomorrow's window the instant
        today's DW starts, which is what erased the 64%-vs-95% miss from the log.
        """
        try:
            decisions = getattr(result, "decisions", None) or []
            # Issue #1033: decisions from the tail start on are planned for the
            # window after the horizon. dw_entry_soc / shortfall on this line
            # describe the window before it, so the charge counts must too, or
            # the line reports charge slots that do nothing for the shortfall
            # beside them. The tail's are counted separately at the end.
            tail_start = getattr(result, "next_window_tail_start_idx", None)
            if not isinstance(tail_start, int):
                tail_start = len(decisions)
            charge_decisions = [
                d for d in decisions[:tail_start] if getattr(d, "grid_charge", False)
            ]
            tail_charge_slots = sum(
                1 for d in decisions[tail_start:] if getattr(d, "grid_charge", False)
            )
            tail_status = getattr(result, "next_window_tail_status", None)
            first_charge = charge_decisions[0] if charge_decisions else None
            target_soc = getattr(optimizer_config, "demand_window_target_soc_pct", None)
            dw_entry = getattr(result, "dw_entry_soc_pct", None)
            shortfall = getattr(result, "terminal_shortfall_pct", None)
            peak = getattr(result, "peak_soc_pct", None)
            _LOGGER.info(
                "Pre-charge decision: initial_soc=%.1f%% target=%s dw_entry_soc=%s "
                "peak_soc=%s shortfall=%s dw_active=%s charge_slots=%d "
                "first_charge=%s dw_entry_actual=%s backstop=%s "
                "next_window_tail=%s tail_charge_slots=%d",
                initial_soc,
                f"{target_soc:.0f}%" if target_soc is not None else "n/a",
                f"{dw_entry:.1f}%" if dw_entry is not None else "n/a",
                f"{peak:.1f}%" if peak is not None else "n/a",
                f"{shortfall:.1f}%" if shortfall is not None else "n/a",
                getattr(data, "demand_window_active", False),
                len(charge_decisions),
                getattr(first_charge, "timestamp_iso", None),
                self._format_dw_entry_actual(data),
                getattr(data, "optimizer_precharge_backstop_active", False),
                tail_status if isinstance(tail_status, str) else "n/a",
                tail_charge_slots,
            )
            self._warn_soc_divergence(data, initial_soc, dw_entry, target_soc)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Pre-charge decision log failed (non-fatal): %s", exc)

    @staticmethod
    def _format_dw_entry_actual(data: CoordinatorData) -> str:
        """Render today's captured DW-entry actual as ``64.0%@15:00``, or ``n/a``.

        ``getattr`` guarded because the capture is a coordinator-side concern: a
        cycle that runs before the first capture of the day (or a bare
        ``CoordinatorData`` in a unit test) simply reads ``n/a``.
        """
        soc = getattr(data, "dw_entry_actual_soc_pct", None)
        at = getattr(data, "dw_entry_actual_at", None)
        if soc is None or at is None:
            return "n/a"
        return f"{soc:.1f}%@{at:%H:%M}"

    def _warn_soc_divergence(
        self,
        data: CoordinatorData,
        initial_soc: float,
        dw_entry: float | None,
        target_soc: float | None,
    ) -> None:
        """Loudly flag the silent-failure mode in the log.

        Trips when a demand window is active but the real SOC is far below target
        — i.e. pre-charge appears to have been missed. Log-only: it emits a
        WARNING so the failure is never silent again; no sensor or attribute
        carries it, so look for "SOC UNDERPREPARED" in the Home Assistant log.

        The message carries the *captured* DW-entry actual as well as the live SOC
        (2026-07-27): by the time this trips, the battery may have recovered some
        charge inside the window, so the live number understates the miss.
        """
        threshold = target_soc if target_soc is not None else 95.0
        in_dw = getattr(data, "demand_window_active", False)
        # Materially short = more than 20 points below target while the DW is live.
        if in_dw and initial_soc < (threshold - 20.0):
            _LOGGER.warning(
                "SOC UNDERPREPARED: demand window active but battery at %.1f%% "
                "(target %.0f%%, planned DW-entry %s, entered at %s). Pre-charge "
                "appears to have been missed — verify the optimizer scheduled a "
                "charge.",
                initial_soc,
                threshold,
                f"{dw_entry:.1f}%" if dw_entry is not None else "n/a",
                self._format_dw_entry_actual(data),
            )

    def _assign_active_mode(
        self,
        data: CoordinatorData,
        result: Any,
        optimizer_config: Any,
        config_options: dict[str, Any],
    ) -> None:
        """Assign active battery mode based on optimizer decisions.

        Args:
            data: Coordinator data to update.
            result: Optimizer result with decisions.
            optimizer_config: Optimizer configuration.
            config_options: Configuration options dictionary.

        """
        # Surface the current-slot lookup that drives the apply plan. found=False
        # means the silent idx=0 fallback is in effect — exactly what these
        # debug fields exist to expose (Mode Source / Forecast Slot Found).
        current_slot_idx, slot_found, slot_hhmm, first_hhmm, gap_seconds = (
            _current_slot_debug_info(data)
        )
        data.debug_forecast_slot_found = slot_found
        data.debug_forecast_slot_time = slot_hhmm
        data.debug_first_forecast_slot_time = first_hhmm
        data.debug_time_gap_seconds = gap_seconds

        # Cleared up-front so the flag can never go stale on any branch below (the
        # safety-block return and the invalid-mode fallback both exit without
        # reaching the backstop check).
        data.optimizer_precharge_backstop_active = False

        # #622 gate replacement: the mode may be (re-)decided only on an allowed
        # evaluation. When frozen, every branch below records its block-status /
        # debug observability but must NOT touch active_mode, decision_timestamp
        # or decision_mode — the previously-decided mode is pinned. The would-be
        # plan mode is surfaced via debug_plan_mode_pending instead.
        decision_allowed = data.mode_decision_allowed

        safety_gate = OptimizerSafetyGate(config_options)
        gate_result = safety_gate.check_admission(data, result)

        if not gate_result.allowed:
            _LOGGER.info(
                "DP optimizer safety gate blocked: %s — defaulting to SELF_CONSUMPTION",
                gate_result.block_reason,
            )

            data.optimizer_last_apply_status = "blocked"
            self._commit_or_hold_mode(
                data,
                _BatteryMode.SELF_CONSUMPTION,
                decision_allowed,
                mode_source="fallback",
            )
            _LOGGER.warning(
                "Optimizer safety gate failed — defaulting to SELF_CONSUMPTION"
            )
            return

        apply_plan = _derive_runtime_apply_plan(
            data.optimizer_decisions, current_slot_idx, optimizer_config
        )
        data.optimizer_apply_plan = apply_plan

        battery_mode_str = apply_plan.get("battery_mode", "")
        try:
            new_mode = _BatteryMode(battery_mode_str)
            data.optimizer_last_apply_status = "ready_to_apply"
            data.plan_made = True

            # A token granted purely by an epoch is one-directional in what
            # raised it, so it must be one-directional in what it commits.
            # Otherwise a grant raised because the plan wanted to START charging
            # (plan-charge), or because a deferred export start was released
            # (Issue #1119), is spent on whatever slot-0 has drifted to by the
            # time the facade re-plans — including a discharge. Fall back to
            # frozen: the wanted mode stays visible on debug_plan_mode_pending
            # and the execution backstop (below) remains the deterministic path.
            if decision_allowed and not self._epoch_grant_permits(data, new_mode):
                _LOGGER.debug(
                    "Epoch grant not spent: fresh plan selected %s, which this "
                    "grant may not commit — holding",
                    battery_mode_str,
                )
                decision_allowed = False

            _LOGGER.info(
                "DP optimizer: selected %s (action=%s, slot=%d, decision_allowed=%s)",
                battery_mode_str,
                apply_plan.get("action"),
                current_slot_idx,
                decision_allowed,
            )
            forced, hold_waiting = self._apply_forced_modes(
                data, result, optimizer_config, current_slot_idx, new_mode
            )
            if forced:
                return
            # Waiting out Tesla's hold: no top-up toward target yet. The nudge
            # releases it; a cost-driven charge (before the urgency window, or at
            # a price of 0 or less) goes ahead.
            waiting = (
                hold_waiting
                and new_mode in _CHARGE_MODES
                and self._is_top_up(data, optimizer_config, current_slot_idx)
            )
            # A forced boost is released first, so waiting never pins it (#1286
            # review): while waiting, the release commits SELF_CONSUMPTION.
            if self._release_backstop_hold(data):
                self._commit_or_hold_mode(
                    data,
                    _BatteryMode.SELF_CONSUMPTION if waiting else new_mode,
                    True,
                    mode_source=(
                        "tesla_hold_plan_wins"
                        if self._yielded_to_plan
                        else "precharge_backstop_release"
                    ),
                )
                return
            if waiting:
                data.debug_plan_mode_pending = new_mode.value
                return
            # Issue #1159: no charge start in the price-boundary gap. Report the
            # grant unspent so the state machine refunds it.
            if (
                decision_allowed
                and data.mode_decision_charge_start_gated
                and new_mode in _CHARGE_MODES
                and data.active_mode not in _CHARGE_MODES
            ):
                first = data.debug_mode_source != "charge_start_gate"
                _LOGGER.log(
                    logging.INFO if first else logging.DEBUG,
                    "Charge start deferred: %s waits out the price-boundary gap",
                    new_mode.value,
                )
                data.debug_plan_mode_pending = new_mode.value
                data.debug_mode_source = "charge_start_gate"
                data.mode_decision_unspent = True
                return
            # Ordinary optimizer commit path. Releases are never held (#1227);
            # the 2026-07-30 flap is handled on the start side by #1159's gate.
            self._commit_or_hold_mode(
                data, new_mode, decision_allowed, mode_source="optimizer"
            )
        except ValueError:
            _LOGGER.warning(
                "DP optimizer: invalid battery_mode '%s' — defaulting to SELF_CONSUMPTION",
                battery_mode_str,
            )

            data.optimizer_last_apply_status = "fallback"
            self._commit_or_hold_mode(
                data,
                _BatteryMode.SELF_CONSUMPTION,
                decision_allowed,
                mode_source="fallback",
            )

    @staticmethod
    def _epoch_grant_permits(data: CoordinatorData, new_mode: _BatteryMode) -> bool:
        """Whether this evaluation's decision token may commit ``new_mode``.

        An ordinary token (price/spike/DW/floor moved) may commit anything. A
        token granted solely by an epoch may commit only what that epoch exists
        to start: a charge mode for the plan-charge epoch, PROACTIVE_EXPORT for
        the export-start epoch (Issue #1119).
        """
        plan_charge = getattr(data, "mode_decision_plan_charge_only", False)
        export_start = getattr(data, "mode_decision_export_start_only", False)
        if not (plan_charge or export_start):
            return True
        if plan_charge and new_mode in _CHARGE_MODES:
            return True
        return bool(export_start and new_mode == _BatteryMode.PROACTIVE_EXPORT)

    def _apply_forced_modes(
        self,
        data: CoordinatorData,
        result: Any,
        optimizer_config: Any,
        current_slot_idx: int,
        plan_mode: Any = None,
    ) -> tuple[bool, bool]:
        """Commit a forced charge when one is due; return ``(committed, hold_waiting)``.

        The backstops run first and exactly as on main, so a forced charge is never
        later than it was (the runway arm is the floor). Issue #1282: otherwise
        Tesla's midday hold is waited out, not read as a shortfall. While solar can
        still close the gap later, planned top-ups wait; once the solar runway falls
        under the margin, a solar-only nudge releases it. A backstop firing ends the
        nudge for good, so the grid is allowed as on main; it re-latches only
        through a fresh hold detection. The nudge is gated like main's backstops
        (see ``_nudge_permitted``).
        """
        # Execution backstop (2026-07-27): strictly after the safety gate, so a
        # blocked cycle can never reach it. Force-commits the pre-charge the plan
        # already contains when the token has starved it out.
        self._yielded_to_plan = False
        backstop_mode = self._precharge_backstop_mode(
            data, result, optimizer_config, current_slot_idx
        )
        backstop_source = "precharge_backstop"
        if backstop_mode is None:
            # #901's arm is gated on hard_target_floor, which the solver suppresses
            # on any day solar looks sufficient — so its None here is "no floor to
            # measure against", not "nothing to worry about". The runway arm covers
            # exactly that blind spot, keyed on physical slack instead of a floor.
            backstop_mode = self._runway_backstop_mode(
                data, optimizer_config, current_slot_idx
            )
            if backstop_mode is not None:
                backstop_source = "runway_backstop"

        nudge_mode, hold_waiting = self._tesla_hold_mode(
            data,
            optimizer_config,
            backstop_firing=backstop_mode is not None,
            plan_mode=plan_mode,
            runway_only=backstop_source == "runway_backstop",
        )
        data.optimizer_precharge_backstop_active = (
            backstop_mode is not None or nudge_mode is not None
        )
        if nudge_mode is not None:
            if backstop_mode is not None:
                # The solar-only nudge had first chance over the runway arm
                # (issue #1282); the arm's own latch must not widen against it.
                self._end_runway_hold("the solar-only nudge took over")
            self._backstop_holding = True
            self._commit_or_hold_mode(
                data, nudge_mode, True, mode_source="tesla_hold_nudge", solar_only=True
            )
            return True, False
        if backstop_mode is not None:
            self._backstop_holding = True
            self._commit_or_hold_mode(
                data, backstop_mode, True, mode_source=backstop_source
            )
            return True, False
        return False, hold_waiting

    @staticmethod
    def _solar_slack(optimizer_config: Any) -> float | None:
        """``solar_topup_slack_min`` as a number, or None when it is not known.

        Issue #1282. None means forecast surplus alone is not known to reach target
        before the DW. In a recognised hold that is still a wait (the backstops cover
        a true shortfall); it only prevents a nudge from latching.
        """
        slack = getattr(optimizer_config, "solar_topup_slack_min", None)
        if isinstance(slack, bool) or not isinstance(slack, int | float):
            return None
        return float(slack)

    def _is_top_up(
        self, data: CoordinatorData, optimizer_config: Any, current_slot_idx: int
    ) -> bool:
        """A charge toward target, not a cost decision (issue #1282).

        Only a charge inside the pre-DW urgency window tops up toward target. A
        charge planned earlier (overnight, a cheap price) or at an import price of 0
        or less is the planner's cost call and is left alone.
        """
        price = getattr(data, "general_price", None)
        if isinstance(price, int | float) and price <= 0.0:
            return False
        return (
            self._backstop_urgency_window(optimizer_config, current_slot_idx)
            is not None
        )

    def _tesla_hold_mode(
        self,
        data: CoordinatorData,
        optimizer_config: Any,
        backstop_firing: bool = False,
        plan_mode: Any = None,
        runway_only: bool = False,
    ) -> tuple[Any | None, bool]:
        """Decide what to do about Tesla's midday hold (issue #1282).

        Returns ``(mode, waiting)``. ``mode`` is BOOST_CHARGING when the solar-only
        nudge must be committed this cycle. ``waiting`` is True while the hold is
        recognised and waiting is permitted: no planned top-up toward target yet.
        That holds both while solar can still close the gap later and when the solar
        slack is unknown (solar alone is not known to reach target): the backstops
        are not stood down, they always run first and still cover a true shortfall,
        so the plan's own cost-driven grid charge must not pre-empt the hold.

        Timing is the owner's decision on #1282, "as late as safe": the nudge fires
        once ``solar_topup_slack_min`` (how long a solar-only top-up can still wait)
        falls under ``precharge_runway_margin_min``, the margin the runway arm
        already uses. Returns ``(None, False)`` when:

        * ``backstop_firing``: a backstop forces a charge this cycle, as it would
          have before #1282 (the runway arm with the grid allowed). The detector
          still updates, and a latched nudge ENDS for good (it re-latches only
          through a fresh hold detection), so after the backstop lets go the plan
          decides, as on main. Tesla ignoring the nudge, or a cloud the forecast
          missed, therefore brings the grid on when the old runway arm did, and it
          stays allowed.
        * the runway slack is None: the arm is blind, so the grid floor cannot be
          trusted. No nudge latches and a planned top-up is not held back. A
          nudge already latched is kept (the blind spot is transient as SOC
          moves), but a planned GRID_CHARGING always wins that cycle.
        * the nudge is not permitted (``_nudge_permitted``): main's backstop
          context and price-ceiling checks, plus an import price above 0.
        * the margin is 0, the operator's off switch for the runway arm: hold
          handling is off too (recognised and shown, never waited out or nudged).

        In-lock only (it advances the detector and the nudge latch). Never raises.
        """
        try:
            if not getattr(data, "mode_backstop_allowed", False):
                return None, False
            if getattr(data, "demand_window_active", False):
                self._clear_hold(data, "the demand window has started")
                return None, False
            if data.active_mode not in _HOLD_OBSERVABLE_MODES:
                self._clear_hold(data, f"LocalShift commanded {data.active_mode.value}")
                return None, False

            target = getattr(optimizer_config, "demand_window_target_soc_pct", None)
            soc = getattr(data, "soc", None)
            was_held = self._tesla_hold.held
            held = self._tesla_hold.update(
                dt_util.now(),
                soc,
                target,
                # #1312: an unreadable reading is None, never a 0.0 observation.
                data.battery_power_kw
                if getattr(data, "battery_power_available", True)
                else None,
                data.grid_power_kw
                if getattr(data, "grid_power_available", True)
                else None,
            )
            data.tesla_hold_active = held
            # Runway slack None means the arm is blind (no interpretable runway), so
            # the grid floor cannot be trusted: no nudge, no wait, plan as on main.
            blind = self._runway_slack(optimizer_config) is None
            permitted = self._nudge_permitted(data, optimizer_config)
            slack = self._solar_slack(optimizer_config)
            margin = float(
                getattr(optimizer_config, "precharge_runway_margin_min", 0.0) or 0.0
            )
            gap = self._live_target_gap_pct(data, optimizer_config)
            # The runway arm and the nudge share one margin, and on a tie the arm
            # used to win and spend the nudge. The solar-only nudge gets the first
            # chance; a latched nudge is still ended by a backstop.
            if (
                backstop_firing
                and runway_only
                and not self._nudge_holding
                and self._unlatched_hold_branch(
                    held, False, margin, slack, blind, permitted, gap
                )
                == "nudge"
            ):
                backstop_firing = False
            self._note_hold(data, held, was_held, backstop_firing, soc, target)
            if self._nudge_holding:
                mode = self._latched_nudge_mode(
                    data, optimizer_config, backstop_firing, permitted, blind, plan_mode
                )
                if (
                    mode is None
                    and not self._nudge_holding
                    and slack is None
                    and self._unlatched_hold_branch(
                        held, backstop_firing, margin, slack, blind, permitted, gap
                    )
                    == "wait"
                ):
                    # The latched nudge's slack turned unknown: wait, do not let the
                    # release commit the plan's grid charge (same rule as unlatched).
                    self._note_hold_branch(data, "wait", slack)
                    return None, True
                return mode, False

            branch = self._unlatched_hold_branch(
                held, backstop_firing, margin, slack, blind, permitted, gap
            )
            self._note_hold_branch(data, branch, slack)
            if branch == "wait":
                return None, True
            if branch != "nudge":
                return None, False

            self._nudge_holding = True
            _LOGGER.warning(
                "TESLA HOLD NUDGE: solar-only boost — soc=%.1f%% target=%.1f%% "
                "solar runway slack=%.1f min < margin %.1f min.",
                float(soc or 0.0),
                float(target or 0.0),
                slack,
                margin,
            )
            self._log_decision(
                data,
                f"Tesla hold released with a solar-only boost at {soc:.0f}%: "
                f"solar alone needs to start within {slack:.0f} min "
                f"(margin {margin:.0f} min). Grid charging stays off.",
            )
            return _BatteryMode.BOOST_CHARGING, False
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Tesla hold check failed (non-fatal): %s", exc)
            return None, False

    def _unlatched_hold_branch(
        self,
        held: bool,
        backstop_firing: bool,
        margin: float,
        slack: float | None,
        blind: bool,
        permitted: bool,
        gap: float | None = None,
    ) -> str:
        """Which branch an unlatched hold cycle takes (issue #1282).

        ``wait``: recognised, not blind, waiting permitted: no planned top-up
        toward target yet. That includes an unknown solar slack: with solar alone
        not known to reach target by the demand window, the plan's own grid charge
        must not pre-empt the hold either, because the backstops already ran first
        and still cover a true shortfall, but only a gap over their deadband
        (``PRECHARGE_BACKSTOP_SHORTFALL_PCT``): at or under it nothing else would
        catch a short entry, so the plan's own charge goes ahead (``deadband``),
        except in the live slot within ``NEAR_TARGET_NO_GRID_CHARGE_PCT`` of the
        target, where the planner no longer offers a grid charge (#1391).
        ``nudge``: slack is at or under the margin, so release the hold now.
        Anything else keeps main's behaviour.
        """
        if not held:
            return "no_hold"
        if backstop_firing:
            return "backstop"
        if margin <= 0.0:
            return "margin_off"
        if blind:
            return "blind"
        if self._nudge_spent:
            return "spent"
        if not permitted:
            return "not_permitted"
        if slack is None:
            if gap is None or gap <= PRECHARGE_BACKSTOP_SHORTFALL_PCT:
                return "deadband"
            return "wait"
        return "wait" if slack > margin else "nudge"

    def _note_hold_branch(
        self, data: CoordinatorData, branch: str, slack: float | None
    ) -> None:
        """Expose the hold branch and solar slack; log a change of branch.

        The optimizer sensor's attributes are too large for the recorder, so the
        slack and branch are invisible in history; the decision log is not.
        """
        data.tesla_hold_branch = branch
        data.tesla_hold_slack_min = slack
        if branch == self._last_hold_branch:
            self._pending_hold_branch = None
            return
        # A branch is logged once it has held for two cycles, so a flickering
        # runway slack does not fill the 50-entry decision log.
        if branch != self._pending_hold_branch:
            self._pending_hold_branch = branch
            self._pending_hold_cycles = 1
        else:
            self._pending_hold_cycles += 1
        if branch != "no_hold" and self._pending_hold_cycles < 2:
            return
        self._last_hold_branch = branch
        self._pending_hold_branch = None
        if branch == "no_hold":
            return
        shown = "unknown" if slack is None else f"{slack:.0f} min"
        self._log_decision(
            data, f"Tesla hold branch: {branch} (solar top-up slack {shown})."
        )

    def _nudge_permitted(self, data: CoordinatorData, optimizer_config: Any) -> bool:
        """The nudge may force BOOST only where main's backstops could (issue #1282).

        Same context and price-ceiling checks the backstops run, so a pre-window
        spike (PROACTIVE_EXPORT, SPIKE_DISCHARGE) wins over a latched nudge. An
        import price of 0 or less also defers to the plan: a planned grid charge
        then is a cost decision, and a solar-only boost would block it. A latched
        nudge pauses while not permitted and resumes when it is again.
        """
        if not self._backstop_context_permits(data):
            return False
        if self._price_above_precharge_ceiling(data, optimizer_config):
            return False
        price = getattr(data, "general_price", None)
        return not (isinstance(price, int | float) and price <= 0.0)

    def _latched_nudge_mode(
        self,
        data: CoordinatorData,
        optimizer_config: Any,
        backstop_firing: bool,
        permitted: bool,
        blind: bool,
        plan_mode: Any,
    ) -> Any | None:
        """The latched nudge's mode this cycle, or None once it ends or skips.

        A backstop firing ends it for good. A cycle where the nudge is not
        permitted (spike, price ceiling), or where a planned charge won a blind
        cycle and the plan is still charging, only skips it: the plan commits, the
        latch is kept and the nudge resumes when the plan lets go.
        """
        if backstop_firing:
            self._end_nudge("a backstop fired", spent=True)
            return None
        plan_charging = plan_mode in _CHARGE_MODES
        if not plan_charging:
            self._plan_won = False
        elif blind:
            self._plan_won = True
        mode = self._hold_nudge(data, optimizer_config)
        plan_wins = self._plan_won and plan_charging
        self._yielded_to_plan = plan_wins
        return mode if permitted and not plan_wins else None

    def _note_hold(
        self,
        data: CoordinatorData,
        held: bool,
        was_held: bool,
        backstop_firing: bool,
        soc: float | None,
        target: float | None,
    ) -> None:
        """Log a fresh recognition; a spent nudge needs the hold to end first.

        Any backstop firing during a recognised hold, waiting or latched, uses the
        hold up, so neither wait nor nudge saw-tooths after the arm lets go.
        """
        if not held:
            self._nudge_spent = False
            return
        if backstop_firing:
            self._nudge_spent = True
        if not was_held:
            self._log_decision(
                data,
                f"Tesla hold recognised at {soc:.0f}% (target {target:.0f}%): "
                "battery idle while exporting. Waiting it out, not a shortfall.",
            )

    def _hold_nudge(self, data: CoordinatorData, optimizer_config: Any) -> Any | None:
        """Keep the nudge latch, or end it and hand back to the backstops."""
        gap = self._live_target_gap_pct(data, optimizer_config)
        if gap is None or gap <= 0.0:
            self._end_nudge("the battery has reached target")
            return None
        margin = getattr(optimizer_config, "precharge_runway_margin_min", 0.0) or 0.0
        if not isinstance(margin, int | float) or margin <= 0.0:
            # The operator's off switch: no runway arm behind a solar-only boost,
            # so fall back to main's behaviour (review of #1286, round 3).
            self._end_nudge("the runway margin is 0 (hold handling off)")
            return None
        if self._solar_slack(optimizer_config) is None:
            self._end_nudge("surplus solar can no longer reach target")
            return None
        return _BatteryMode.BOOST_CHARGING

    def _clear_hold(self, data: CoordinatorData, reason: str) -> None:
        """Forget the hold and the nudge (DW started, or LocalShift's own mode)."""
        self._tesla_hold.reset()
        self._end_nudge(reason)
        self._nudge_spent = False
        data.tesla_hold_active = False
        data.tesla_hold_branch = None
        data.tesla_hold_slack_min = None
        self._last_hold_branch = None
        self._pending_hold_branch = None

    @staticmethod
    def _runway_slack(optimizer_config: Any) -> float | None:
        """``precharge_runway_slack_min`` as a number, or None when it is unreadable."""
        slack = getattr(optimizer_config, "precharge_runway_slack_min", None)
        if isinstance(slack, bool) or not isinstance(slack, int | float):
            return None
        return float(slack)

    def _end_nudge(self, reason: str, spent: bool = False) -> None:
        """End the nudge latch, logging the end once.

        ``spent`` (a backstop fired) also bars a re-latch from the same hold; the
        other ends (target reached, margin 0, slack unreadable or solar short) can
        re-latch once their condition clears.
        """
        if self._nudge_holding:
            _LOGGER.info("Tesla hold nudge ended: %s.", reason)
            self._nudge_spent = self._nudge_spent or spent
        self._nudge_holding = False
        self._plan_won = False

    @staticmethod
    def _log_decision(data: CoordinatorData, reason: str) -> None:
        """Append an event to the decision log (same shape and cap as elsewhere)."""
        data.decision_log.append({
            "timestamp": dt_util.utcnow().isoformat(),
            "old_mode": data.active_mode.value,
            "new_mode": data.active_mode.value,
            "reason": reason,
        })
        if len(data.decision_log) > 50:
            data.decision_log = data.decision_log[-50:]

    def _release_backstop_hold(self, data: CoordinatorData) -> bool:
        """Return True when a forced BOOST must be released this cycle.

        The backstop is the only path that commits a mode WITHOUT a decision-context
        change. Every other commit carries an implicit guarantee — the fingerprint
        just moved, so it will move again shortly and the mode will be revisited.
        A forced BOOST has no such guarantee: once its conditions clear
        (``soc >= hard_target_floor``, typically) the backstop simply returns None
        and the ordinary frozen path PINS the boost. On a flat-price stretch or a
        stuck price sensor the fingerprint never changes, the plan-charge trigger is
        one-directional and will not grant a wanted STOP, and the battery keeps
        force-charging at full import price until the demand window flips.

        So the release is made symmetric with the force: the same latch that opened
        an ungated commit closes it with one.
        """
        if not self._backstop_holding:
            return False
        # Confined to the same in-lock window as the force. The release is an ungated
        # commit too, so the out-of-lock compute_derived_values in
        # ``coordinator.async_recompute_and_evaluate`` — where the backstop returns
        # None purely because permission is closed, not because its conditions
        # cleared — must not consume the latch or command hardware.
        if not getattr(data, "mode_backstop_allowed", False):
            return False
        self._backstop_holding = False
        # Only an ungated release is needed while the forced boost is still what is
        # committed. If an ordinary grant already moved the mode on, there is nothing
        # to release — drop the latch and let the normal path decide.
        return data.active_mode in _CHARGE_MODES

    def _precharge_backstop_mode(
        self,
        data: CoordinatorData,
        result: Any,
        optimizer_config: Any,
        current_slot_idx: int,
    ) -> Any | None:
        """Return BOOST_CHARGING when the pre-charge execution backstop must fire.

        2026-07-27 incident: the demand window was entered at 64% against a 95%
        target. The DP planned the pre-charge correctly — ``first_charge=NOW`` on
        plan after plan — but the #622 decision token only grants on a
        price/spike/DW/floor change, and at every grant instant the freshly-computed
        plan's slot-0 action happened to be "hold" (the cheapest first-charge slot
        drifts forward on every replan). The wanted charge was recorded dozens of
        times in ``debug_plan_mode_pending`` and never committed.

        This is the executor-side backstop for that class of failure: when the plan
        *already contains* a pre-DW grid charge, the live SOC is below the #885 hard
        DW-target floor, we are inside the urgency window and the projected shortfall
        is material, the mode is force-committed regardless of the token. Every gate
        reuses an existing engine decision — notably ``hard_target_floor``, which is
        already dormant whenever pre-charge is not required (``allow_dw_entry_under_
        target``, solar alone reaches target, no demand window, non-self-consumption)
        — so this never invents charge intent it only executes intent the DP
        expressed. BOOST is the right mode because ``constraints.feasible_actions``
        unlocks boost under exactly this predicate (``soc_pct < hard_target_floor``
        in a pre-DW slot).

        Never raises (mirrors ``_log_precharge_decision``): a failing backstop check
        must never take down the optimizer cycle.
        """
        try:
            if not self._backstop_context_permits(data):
                return None

            # Primary reuse: the #885/#886 hard DW-target feasibility floor. None ⇒
            # pre-charge is not required today; the backstop is dormant with it.
            hard_floor = getattr(optimizer_config, "hard_target_floor", None)
            if hard_floor is None:
                return None

            soc = getattr(data, "soc", None)
            if soc is None or soc >= hard_floor:
                return None

            window = self._backstop_urgency_window(optimizer_config, current_slot_idx)
            if window is None:
                return None
            urgency_start_idx, terminal_penalty_idx = window

            shortfall = self._projected_shortfall_pct(result, optimizer_config)
            if shortfall <= PRECHARGE_BACKSTOP_SHORTFALL_PCT:
                return None

            pre_dw_charge_slots = self._count_pre_dw_charge_slots(
                data.optimizer_decisions, terminal_penalty_idx
            )
            if pre_dw_charge_slots == 0:
                return None

            if self._price_above_precharge_ceiling(data, optimizer_config):
                return None

            _LOGGER.warning(
                "PRE-CHARGE BACKSTOP: forcing BOOST_CHARGING — soc=%.1f%% "
                "hard_floor=%.1f%% projected shortfall=%.1f%% slot=%d "
                "(urgency window %d..%d), plan has %d pre-DW charge slot(s) but the "
                "decision token never committed one.",
                soc,
                hard_floor,
                shortfall,
                current_slot_idx,
                urgency_start_idx,
                terminal_penalty_idx,
                pre_dw_charge_slots,
            )
            return _BatteryMode.BOOST_CHARGING
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Pre-charge backstop check failed (non-fatal): %s", exc)
            return None

    def _runway_backstop_mode(
        self,
        data: CoordinatorData,
        optimizer_config: Any,
        current_slot_idx: int,
    ) -> Any | None:
        """Return BOOST_CHARGING when the runway-insurance arm must fire.

        Fast-follow to #901 (found live 2026-07-28). The #901 backstop is gated on
        ``hard_target_floor``, and ``_compute_hard_target_floor`` deliberately returns
        None on any day the solar-sufficiency check passes — don't fight #816/#849. So
        the backstop built to prevent a repeat of 2026-07-27 is FULLY DORMANT on exactly
        the days that look fine in the morning, with nothing to catch an afternoon cloud
        event that craters solar with too little runway left to close the gap at the PW3
        boost rate. Observed live: 59.1% SOC against a 95% target with 82 minutes to the
        demand window — recoverable only via a manual ``boost_charging`` override.

        The armed quantity is deliberately runway SLACK
        (``precharge_runway_slack_min``: minutes to DW entry minus minutes of boost
        charging needed to close the gap), NOT solar confidence — 2026-07-27 proved
        confidence unreliable (a blended "high" 0.87 against a 52% Solcast day
        confidence).

        Slack is a WORST-CASE question — "if solar stopped right now, could grid still
        reach target in time?" — and it is not self-limiting on a sunny day: the gap it
        measures is the LIVE gap, which projected solar has not yet closed. A low-SOC
        morning under a strong forecast therefore reads a small slack and can arm this
        arm even though solar alone would have reached target. That false-fire is the
        deliberate insurance premium of the design, and ``precharge_runway_margin_min``
        (0 ⇒ off) is the operator's control over how much of it to pay. Do not "fix" it
        by crediting projected solar into the gap: that reinstates exactly the forecast
        trust the arm exists to survive, and would have left 2026-07-28 uncovered.

        Every gate is shared with #901 except three deliberate differences:

        - ``_count_pre_dw_charge_slots`` is NOT checked. #901 requires a planned pre-DW
          grid charge so it "never invents intent" — but on a solar-sufficient day the
          plan contains no grid-charge slot at all. That absence IS the gap this arm
          exists to cover, so requiring the slot would make it as dormant as #901.
        - the shortfall is the LIVE gap (``target - soc``), not the plan's
          ``terminal_shortfall_pct``, which reads 0 on a solar-sufficient day — the same
          blind spot one level down.
        - the arm runs whenever pre-charge is required today
          (``_precharge_required_today``), not only when solar suppressed the floor. The
          call site reaches this arm only after #901 has declined, so gating on floor
          liveness left a live-floor / sub-deadband band uncovered. See that helper for
          the 2026-08-25 incident.

        The gates are ordered in two deliberate groups. The first group is the arm's OWN
        conditions: when one of them clears, the hold is genuinely over and
        ``_runway_holding`` drops. The second group is transient blocks — a price tick
        above the ceiling, an unavailable price sensor, the other arm's eligibility flag
        flickering as ``check_global_solar_sufficiency`` chatters on a marginal-solar
        afternoon. Those must stop the forced charge but MUST NOT clear the latch: doing
        so resets the hysteresis band to narrow, and the arm re-fires on the very next
        tick at a slack it was already holding through. That is the mode-flap this
        ordering exists to prevent.

        Never raises: a failing arm must degrade to "no backstop", never take down the
        optimizer cycle.
        """
        try:
            # Out-of-lock recomputes must observe without mutating: the latch is hold
            # state for the in-lock path only (mirrors _release_backstop_hold).
            if not getattr(data, "mode_backstop_allowed", False):
                return None

            # --- Group 1: the arm's own conditions. Clearing one ends the hold. ---
            gap = self._live_target_gap_pct(data, optimizer_config)
            if gap is None or gap <= PRECHARGE_BACKSTOP_SHORTFALL_PCT:
                self._end_runway_hold("the gap to target has closed")
                return None

            armed = self._runway_slack_below_margin(optimizer_config)
            if armed is None:
                # Slack recovered past the band, is uninterpretable, or the margin knob
                # disabled the arm — all genuine ends to the hold.
                self._end_runway_hold(
                    "runway slack is no longer under the release band (recovered, "
                    "unreadable, or the margin is 0)"
                )
                return None
            slack, threshold = armed

            # --- Group 2: transient blocks. They suppress, they do not release. ---
            if not self._backstop_context_permits(data):
                return None

            # A hold already opened by THIS arm survives the hard floor going live: #901
            # only fires on a material *projected* shortfall, so when the floor flickers
            # on it routinely declines too, and releasing here would drop the forced
            # boost for exactly one cycle before re-arming.
            if not (
                self._precharge_required_today(optimizer_config) or self._runway_holding
            ):
                return None

            window = self._backstop_urgency_window(optimizer_config, current_slot_idx)
            if window is None:
                return None
            urgency_start_idx, terminal_penalty_idx = window

            if self._price_above_precharge_ceiling(data, optimizer_config):
                return None

            # #1115: the hold is a held state, so only the cycle that opens it is a
            # WARNING. The repeats while it holds — about one per 40 s, 200 lines on
            # 2026-10-11 — drop to DEBUG.
            opening = not self._runway_holding
            self._runway_holding = True
            _LOGGER.log(
                logging.WARNING if opening else logging.DEBUG,
                "RUNWAY BACKSTOP: forcing BOOST_CHARGING — soc=%.1f%% target=%.1f%% "
                "gap=%.1f%% runway slack=%.1f min < %.1f min slot=%d (urgency window "
                "%d..%d, hard_floor=%s). The #901 pre-charge backstop declined this "
                "cycle — either the floor is suppressed because solar was projected "
                "sufficient, or the projected shortfall sits under its %.1f-point "
                "deadband — and there is no longer enough runway to reach target at "
                "boost rate if solar fails.",
                float(getattr(data, "soc", 0.0)),
                float(getattr(optimizer_config, "demand_window_target_soc_pct", 0.0)),
                gap,
                slack,
                threshold,
                current_slot_idx,
                urgency_start_idx,
                terminal_penalty_idx,
                getattr(optimizer_config, "hard_target_floor", None),
                PRECHARGE_BACKSTOP_SHORTFALL_PCT,
            )
            return _BatteryMode.BOOST_CHARGING
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Runway backstop check failed (non-fatal): %s", exc)
            return None

    def _end_runway_hold(self, reason: str) -> None:
        """Drop the runway arm's latch, logging the end of a hold once (#1115).

        Deliberately without the ``RUNWAY BACKSTOP`` marker: that marker is on the
        opening line only, so a grep for it counts holds rather than log lines.
        """
        if self._runway_holding:
            _LOGGER.info("Runway backstop hold ended: %s.", reason)
        self._runway_holding = False

    @staticmethod
    def _precharge_required_today(optimizer_config: Any) -> bool:
        """True when today genuinely needs a pre-charge, by either engine signal.

        Found live 2026-08-25. This predicate used to be the floor-suppressed-by-solar check
        alone, on the reasoning that "a live floor means #901 owns the cycle and this arm
        stays out of the way". That mutual exclusion was keyed on the wrong quantity. The
        call site already reaches this arm ONLY when ``_precharge_backstop_mode`` returned
        None, so by construction #901 has already declined by the time we get here —
        standing down again on floor *liveness* turns "#901 declined" into "nobody acts".

        That leaves an uncovered band, and it is not a narrow one: a LIVE hard floor, an
        SOC far below it, and a projected shortfall under #901's
        ``PRECHARGE_BACKSTOP_SHORTFALL_PCT`` deadband. On 2026-08-25 the system sat in it
        for half an hour — 22% SOC against a 95% target, hard floor live, projected
        shortfall 3.8–4.2% (under the 5.0 deadband, so #901 declined) and runway slack of
        2.0 minutes against a 15-minute margin. Both arms off. The DP re-planned every 5
        minutes and deferred ``first_charge`` each time (12:35 → 12:40 → 12:45) while the
        achievable DW entry decayed 96.1% → 94.5% → 90.8%. Recovered by a manual override.

        A deferral drift is exactly the shape the deadband cannot see: it adds ~1.5 points
        per replan and never steps past 5.0 in one cycle until the runway is already gone.
        The fix is NOT to lower the deadband — it exists to stop the mode flap — but to let
        the arm that measures physical slack speak when the arm that measures projected
        shortfall has passed.

        A live floor is itself the engine's statement that pre-charge is required today,
        so admitting it here cannot arm the backstop on a day pre-charge was not wanted:
        every policy/structural None-reason still yields a None floor AND a False
        suppression flag, and stays dormant.
        """
        if getattr(optimizer_config, "hard_target_floor", None) is not None:
            return True
        return bool(getattr(optimizer_config, "hard_floor_suppressed_by_solar", False))

    @staticmethod
    def _live_target_gap_pct(
        data: CoordinatorData, optimizer_config: Any
    ) -> float | None:
        """%-points between the live SOC and the DW target, or None if unreadable.

        Deliberately NOT ``result.terminal_shortfall_pct``: on a solar-sufficient day the
        plan believes solar closes the gap and publishes a shortfall of 0, which is the
        same blind spot that makes the hard floor dormant in the first place.
        """
        soc = getattr(data, "soc", None)
        target = getattr(optimizer_config, "demand_window_target_soc_pct", None)
        if soc is None or target is None:
            return None
        return float(target) - float(soc)

    def _runway_slack_below_margin(
        self, optimizer_config: Any
    ) -> tuple[float, float] | None:
        """Return ``(slack, threshold)`` when runway slack has fallen under the margin.

        ``precharge_runway_slack_min`` is None when the quantity is not interpretable (no
        demand window, unparseable timestamps, degenerate battery constants) — which is
        never the same thing as zero slack, so the arm stays dormant.

        The widening reads ``_runway_holding``, this arm's own latch, NOT the shared
        ``_backstop_holding``: release hysteresis may only widen the threshold of an arm
        that is already holding, and inheriting #901's latch would widen this arm's
        *arming* threshold on a cycle it never opened.

        The band is ``max(PRECHARGE_RUNWAY_HYSTERESIS_MIN, precharge_runway_quantum_min)``
        because the published slack carries a sawtooth of one slot-0 width: the DP has no
        clock, so the time term steps at slot boundaries while the SOC gap closes
        continuously. A fixed 10-minute band clears a 5-minute slot 0 and not a 30-minute
        one, which would re-arm the arm at every boundary for the whole pre-charge window.

        Applied only AFTER the kill switch: a margin of 0 disables the arm outright rather
        than leaving a hysteresis-wide band armed.
        """
        slack = getattr(optimizer_config, "precharge_runway_slack_min", None)
        if slack is None:
            return None
        margin = float(
            getattr(optimizer_config, "precharge_runway_margin_min", 0.0) or 0.0
        )
        if margin <= 0.0:
            return None
        threshold = margin
        if self._runway_holding:
            quantum = float(
                getattr(optimizer_config, "precharge_runway_quantum_min", 0.0) or 0.0
            )
            threshold += max(PRECHARGE_RUNWAY_HYSTERESIS_MIN, quantum)
        if float(slack) >= threshold:
            return None
        return float(slack), threshold

    @staticmethod
    def _backstop_context_permits(data: CoordinatorData) -> bool:
        """The three gates that depend only on coordinator state, not on the plan."""
        # In-lock only. Set by the state machine alongside the decision token and
        # cleared in its finally block, so the out-of-lock recompute in
        # ``coordinator.async_recompute_and_evaluate`` can never command hardware.
        if not getattr(data, "mode_backstop_allowed", False):
            return False

        # Issue #330: an unavailable price entity reads as general_price = 0.0, not
        # None, so the pre-charge price ceiling would wave the backstop through at a
        # completely unknown real price — potentially straight through a spike.
        # "Grid charging decisions will be deferred" applies to a forced charge most
        # of all.
        if not getattr(data, "prices_available", True):
            return False

        # Pre-DW only — once the DW is live the pre-charge is moot and forcing a
        # charge would fight the demand-block behaviour.
        return not getattr(data, "demand_window_active", False)

    @staticmethod
    def _backstop_urgency_window(
        optimizer_config: Any, current_slot_idx: int
    ) -> tuple[int, int] | None:
        """Return ``(urgency_start_idx, terminal_penalty_idx)`` when the current slot
        sits inside the urgency pre-charge window, else None.

        Same window the urgency-inflated pre-charge price is legitimate in, and
        strictly before the DW-entry slot — the scope
        ``constraints.hard_floor_needs_boost`` already uses at DP level. Either index
        being None ⇒ no demand window in the horizon (or a direct unit-test caller),
        so the backstop stays dormant.
        """
        urgency_start_idx = getattr(optimizer_config, "urgency_window_start_idx", None)
        terminal_penalty_idx = getattr(optimizer_config, "terminal_penalty_idx", None)
        if urgency_start_idx is None or terminal_penalty_idx is None:
            return None
        if not urgency_start_idx <= current_slot_idx < terminal_penalty_idx:
            return None
        return urgency_start_idx, terminal_penalty_idx

    @staticmethod
    def _projected_shortfall_pct(result: Any, optimizer_config: Any) -> float:
        """Worst of the two published DW-entry shortfall measures (%-points).

        The 2026-07-27 log carried both ``terminal_shortfall_pct`` and a
        ``target - dw_entry_soc_pct`` gap and they can diverge, so the backstop takes
        the max rather than trusting either alone.
        """
        shortfall = float(getattr(result, "terminal_shortfall_pct", None) or 0.0)
        target = getattr(optimizer_config, "demand_window_target_soc_pct", None)
        dw_entry = getattr(result, "dw_entry_soc_pct", None)
        if target is not None and dw_entry is not None:
            shortfall = max(shortfall, float(target) - float(dw_entry))
        return shortfall

    @staticmethod
    def _count_pre_dw_charge_slots(
        decisions: list[Any] | None, terminal_penalty_idx: int
    ) -> int:
        """Count charge slots the plan schedules before the demand-window entry.

        Reads the *serialized* decisions off ``data`` — ``_write_optimizer_fields``
        runs before ``_assign_active_mode``, so these are this cycle's plan. This is
        what keeps the backstop honest: it never invents charge intent, it only
        executes intent the DP already expressed but the token never sampled.

        A decision with no ``slot_index`` is NOT counted. Defaulting it to 0 would
        make a malformed decision read as a pre-DW charge and arm a forced boost off
        a plan that never located itself in time.
        """
        return sum(
            1
            for d in (decisions or [])
            if d.get("grid_charge")
            and isinstance(d.get("slot_index"), int)
            and d["slot_index"] < terminal_penalty_idx
        )

    @staticmethod
    def _price_above_precharge_ceiling(
        data: CoordinatorData, optimizer_config: Any
    ) -> bool:
        """True when the live price exceeds the operator's pre-charge ceiling.

        Reuses ``CONF_MAX_PRECHARGE_PRICE`` (already on the config) rather than
        introducing a backstop-specific price knob.
        """
        ceiling = getattr(optimizer_config, "max_precharge_price", None)
        price = getattr(data, "general_price", None)
        return ceiling is not None and price is not None and price > ceiling

    @staticmethod
    def _commit_or_hold_mode(
        data: CoordinatorData,
        new_mode: Any,
        decision_allowed: bool,
        mode_source: str,
        solar_only: bool = False,
    ) -> None:
        """Commit a freshly-decided mode, or hold the pinned mode when frozen.

        #622 gate replacement. On an allowed evaluation this commits ``new_mode``
        to ``data.active_mode`` (with decision-lag tracking) exactly as before.
        On a frozen evaluation it leaves ``active_mode`` / ``decision_timestamp``
        / ``decision_mode`` untouched and records the would-be mode in
        ``debug_plan_mode_pending`` so the dashboard can show "plan wants X,
        decision held at Y".

        ``decision_allowed=True`` is also passed by the pre-charge execution
        backstop, which is not a token grant but an in-lock override — see
        ``_precharge_backstop_mode``.
        """
        if not decision_allowed:
            # Frozen: pin the previously-decided mode, surface the pending plan.
            data.debug_plan_mode_pending = (
                new_mode.value if new_mode != data.active_mode else None
            )
            return

        if new_mode != data.active_mode:
            decision_time = dt_util.now()
            if decision_time is not None:
                data.decision_timestamp = decision_time
                data.decision_mode = new_mode
                _LOGGER.info(
                    "Decision lag tracking: mode change %s → %s at %s",
                    data.active_mode.value,
                    new_mode.value,
                    decision_time.isoformat(),
                )
        data.active_mode = new_mode
        # Issue #1282: only a boost can be solar-only; any other commit clears it.
        data.boost_solar_only = bool(
            solar_only and new_mode == _BatteryMode.BOOST_CHARGING
        )
        data.debug_mode_source = mode_source
        data.debug_plan_mode_pending = None

    @staticmethod
    def _mark_mode_debug_fallback(data: CoordinatorData) -> None:
        """Mark the mode-decision debug fields as a non-optimizer fallback.

        Called from run_inline early exits so the debug_* fields never go stale
        when the optimizer did not produce a decision this tick.

        ``debug_plan_mode_pending`` is cleared with them: a stale pending left by an
        earlier tick would otherwise feed the state machine's plan-charge epoch on a
        tick where the optimizer produced no decision at all — a phantom grant.
        """
        if data.debug_plan_mode_pending in _CHARGE_MODE_VALUES:
            # Dropping a legitimately-pending charge is the correct conservative
            # call — a token must never be granted off a plan that does not exist —
            # but it costs the plan-charge trigger one cycle, so say so rather than
            # discarding it silently.
            _LOGGER.info(
                "Pending plan charge (%s) discarded: this cycle produced no "
                "optimizer decision. The trigger re-arms on the next good plan.",
                data.debug_plan_mode_pending,
            )
        data.plan_made = False
        data.debug_mode_source = "fallback"
        data.debug_forecast_slot_found = False
        data.debug_forecast_slot_time = ""
        data.debug_plan_mode_pending = None
        data.optimizer_precharge_backstop_active = False

    def _run_shadow_comparison(
        self,
        data: CoordinatorData,
        now_dt: Any,
        config_options: dict[str, Any],
        slot_metadata: Any,
        current_action: PlannerAction | None = None,
    ) -> None:
        """Run shadow optimizer and compare decisions if comparison mode enabled."""
        comparison_mode = config_options.get("comparison_mode", "disabled")
        if comparison_mode != "enabled":
            return

        # Check if shadow prices are available
        if data.general_price_shadow <= 0:
            # Shadow unavailable - reset to neutral
            data.comparison_match = True
            data.price_delta = 0.0
            _LOGGER.debug("Shadow optimizer: shadow prices unavailable, skipping")
            return

        try:
            ha_timezone = config_options.get("ha_timezone") or (
                str(dt_util.DEFAULT_TIME_ZONE)
                if dt_util.DEFAULT_TIME_ZONE
                else "Australia/Sydney"
            )
            slot_builder = self._slot_builder_cls(
                config_options=config_options, ha_timezone=ha_timezone
            )

            # Build slots with shadow prices. Deliberately does NOT sample
            # data.synthetic_slot_health (Issue #956) -- only the live
            # (primary) build above feeds that tracker. Sampling both would
            # double-count every evaluation and skew the rate against
            # whichever comparison_mode happens to be enabled; the shadow
            # build's own success/failure is already surfaced separately via
            # comparison_match.
            shadow_slots, shadow_metadata = slot_builder.build_slots(
                data,
                now_dt=now_dt,
                override_general_forecast=data.general_forecast_shadow,
                override_feed_in_forecast=data.feed_in_forecast_shadow,
            )

            if not shadow_slots:
                _LOGGER.warning("Shadow optimizer: no slots available")
                return

            optimizer_config = _build_optimizer_config(data, config_options)
            initial_soc, soc_info = _normalize_initial_soc(data.soc, optimizer_config)
            if initial_soc is None:
                _LOGGER.warning("Shadow optimizer: invalid SOC")
                return

            cycle_id = f"shadow_{uuid.uuid4().hex[:12]}"
            inputs = OptimizerInputs(
                cycle_id=cycle_id,
                initial_soc_pct=initial_soc,
                slots=shadow_slots,
                config=optimizer_config,
                current_action=current_action,
                all_solcast=slot_metadata.all_solcast,
                solcast_analysis_today=getattr(data, "solcast_analysis_today", None),
                solcast_analysis_tomorrow=getattr(
                    data, "solcast_analysis_tomorrow", None
                ),
                solar_absent_confidence=getattr(data, "solar_absent_confidence", 1.0),
                # Same carried state as the primary solve, so the comparison is
                # like for like. The shadow run never writes it back.
                negative_fit_window_open=data.negative_fit_window_open,
                # From the shadow build: its feed can end at a different time.
                next_demand_window_gap_min=shadow_metadata.next_demand_window_gap_min,
            )
            result = self._planner.plan(inputs)

            # Extract shadow decision using same flow as primary
            shadow_decisions = [_serialize_decision(d) for d in result.decisions]
            if shadow_decisions:
                # Find current slot index for shadow run
                current_slot_idx = _find_current_slot_index(data)
                shadow_apply_plan = _derive_runtime_apply_plan(
                    shadow_decisions, current_slot_idx, optimizer_config
                )
                shadow_mode = shadow_apply_plan.get("battery_mode", "unknown")
            else:
                shadow_mode = "unknown"

            # Compare decisions
            primary_mode = data.active_mode.value if data.active_mode else ""
            data.comparison_match = primary_mode == shadow_mode

            # Calculate price delta
            data.price_delta = abs(data.general_price - data.general_price_shadow)

            # Log mismatch only
            if not data.comparison_match:
                self._log_comparison_mismatch(
                    data, primary_mode, shadow_mode, data.price_delta
                )
                _LOGGER.info(
                    "Shadow optimizer: decision mismatch - Primary=%s, Shadow=%s, Delta=$%.2f",
                    primary_mode,
                    shadow_mode,
                    data.price_delta,
                )

        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Shadow optimizer failed: %s", exc)

    def _log_comparison_mismatch(
        self,
        data: CoordinatorData,
        primary_mode: str,
        shadow_mode: str,
        price_delta: float,
    ) -> None:
        """Log comparison mismatch to decision_log."""
        entry = {
            "timestamp": dt_util.utcnow().isoformat(),
            "old_mode": primary_mode,
            "new_mode": shadow_mode,
            "reason": f"Decision mismatch: Primary={primary_mode}, Shadow={shadow_mode}, Delta=${price_delta:.2f}",
        }
        data.decision_log.append(entry)
        if len(data.decision_log) > 50:
            data.decision_log = data.decision_log[-50:]
